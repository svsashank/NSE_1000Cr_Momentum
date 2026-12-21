"""
diag_no_data.py — READ-ONLY diagnostic for the "Insufficient data" bucket.

Runs the production fetch → bhavcopy patch → indicators → screen pipeline
exactly as screener.py does, but NEVER writes to Supabase (no client is
created; credentials are placeholders). Output goes to diagnostic_output/.

Part A — why is each ticker in the no-data bucket?
  not_returned : ticker absent from the fetched data entirely (not shown in GUI today)
  all_nan      : column present but every close is NaN (batch failure masked as "available")
  stale        : has history but no close within 3 sessions of the screen date
  young        : fewer than 200 sessions between first close and screen date
  gap          : ≥200 sessions of life, but a run of >3 missing closes inside the
                 last 200 sessions breaks SMA200 (min_periods=200, ffill limit=3)
  other        : none of the above (investigate)

Part B — for "young" tickers, test the hypothesis that they are long-listed BSE
companies newly admitted to NSE: fetch .BO history, stitch rows before the first
NSE close (only where BSE and NSE closes agree, median deviation <= 1%), re-run
the screen and diff top-15 / hold zone vs baseline.
"""
import os, json, time
from collections import Counter

os.environ.setdefault('SUPABASE_URL', 'unused-diagnostic')
os.environ.setdefault('SUPABASE_KEY', 'unused-diagnostic')
os.environ.pop('SCREEN_PARAMS', None)

import numpy as np
import pandas as pd
import screener as S
from core.data_fetcher import fetch_ohlcv
from core.nse_bhavcopy import patch_latest_with_bhavcopy
from core.indicators import compute_indicators
from core.screener_engine import run_screen
from datetime import datetime, timedelta

OUT_DIR = 'diagnostic_output'
os.makedirs(OUT_DIR, exist_ok=True)
CFG = S.CONFIG
SMA_LONG = CFG['sma_long']
FFILL = 3


def pipeline(raw, tickers, shares, surv):
    available = set(raw['Close'].columns)
    screen_tickers = [t for t in tickers if t in available]
    close_for_mcap = raw['Close'][screen_tickers].astype(float).ffill(limit=FFILL)
    mcap = S.build_mcap_matrix(close_for_mcap, shares)
    ind = compute_indicators(raw, mcap, screen_tickers, CFG)
    res = run_screen(ind, CFG, surv)
    return ind, res


def longest_nan_run(s):
    best = cur = 0
    for v in s.isna().values:
        cur = cur + 1 if v else 0
        best = max(best, cur)
    return best


def classify(raw, tickers, no_data, screen_date):
    cols = set(raw['Close'].columns)
    close = raw['Close']
    idx = close.index
    sd = idx.get_indexer([screen_date], method='ffill')[0]
    rows = {}
    for t in tickers:
        if t not in cols:
            rows[t] = {'reason': 'not_returned'}
            continue
        if t not in no_data:
            continue
        s = close[t].astype(float).iloc[:sd + 1]
        fv = s.first_valid_index()
        if fv is None:
            rows[t] = {'reason': 'all_nan'}
            continue
        p_first = idx.get_loc(fv)
        life = sd - p_first + 1
        lv = s.last_valid_index()
        since_last = sd - idx.get_loc(lv)
        gap = longest_nan_run(s.iloc[max(p_first, sd - SMA_LONG + 1):sd + 1])
        info = {'first_date': str(fv.date()), 'last_date': str(lv.date()),
                'sessions_of_life': int(life), 'valid_closes': int(s.loc[fv:].notna().sum()),
                'longest_gap_last200': int(gap), 'sessions_since_last_close': int(since_last)}
        if since_last > FFILL:
            info['reason'] = 'stale'
        elif life < SMA_LONG:
            info['reason'] = 'young'
        elif gap > FFILL:
            info['reason'] = 'gap'
        else:
            info['reason'] = 'other'
        rows[t] = info
    return rows


def liquidity(raw, t, sd_idx, shares):
    try:
        c = raw['Close'][t].astype(float).ffill(limit=FFILL)
        v = raw['Volume'][t].astype(float).fillna(0)
        tv = (c * v / 1e7).iloc[max(0, sd_idx - 62):sd_idx + 1]
        adv = float(tv.mean()) if tv.notna().any() else None
        last = c.iloc[:sd_idx + 1].dropna()
        mc = float(last.iloc[-1]) * float(shares[t]) / 1e7 if (len(last) and shares.get(t)) else None
        return (round(adv, 2) if adv is not None else None), (round(mc) if mc else None)
    except Exception:
        return None, None


def main():
    t0 = time.time()
    tickers = S.load_universe()
    shares, _ = S.load_shares_outstanding()
    surv_hard, surv_warn = S.fetch_surveillance_tickers()

    # ── Baseline: identical to production ─────────────────────────────────
    raw, available = fetch_ohlcv(tickers, lookback_days=S.LOOKBACK_DAYS,
                                 batch_size=50, recover_time_budget=900)
    raw, price_source = patch_latest_with_bhavcopy(raw)
    ind, res = pipeline(raw, tickers, shares, surv_hard)
    top15, all_passing, universe_df, hold_zone, rej, screen_date, no_data = res
    sd_idx = raw['Close'].index.get_indexer([screen_date], method='ffill')[0]

    rows = classify(raw, tickers, set(no_data), screen_date)
    for t, r in rows.items():
        if t in raw['Close'].columns:
            r['adv_cr'], r['mcap_cr'] = liquidity(raw, t, sd_idx, shares)
        r['surveillance'] = 'BZ' if t.replace('.NS', '') in surv_hard else ('BE/ST' if t.replace('.NS', '') in surv_warn else None)
    counts = Counter(r['reason'] for r in rows.values())
    print('\n── No-data reasons (baseline) ──')
    for k, v in counts.most_common():
        print(f'   {k:<13}: {v}')

    # Write baseline now so a later failure can't lose it
    with open(f'{OUT_DIR}/no_data_diag_tickers.json', 'w') as f:
        json.dump({'baseline': rows}, f, indent=1, default=str)
    first_dates = Counter(r.get('first_date') for r in rows.values() if r['reason'] == 'young')
    print('\n── First NSE date of "young" tickers (top 15) ──')
    for d_, n in first_dates.most_common(15):
        print(f'   {d_}: {n}')

    # ── Part B: simulate BSE back-fill for "young" tickers ────────────────
    # Hypothesis: many "young" tickers are long-listed BSE companies newly
    # admitted to NSE. Fetch their .BO history (batch, production function),
    # keep only rows BEFORE the first NSE close, check price continuity at
    # the junction, splice in, re-run the screen.
    from core.data_fetcher import fetch_batch_with_retry
    young = [t for t, r in rows.items() if r['reason'] == 'young']
    bo = [t[:-3] + '.BO' for t in young if t.endswith('.NS')]
    end = (datetime.today().date() + timedelta(days=2))
    start = end - timedelta(days=S.LOOKBACK_DAYS)
    print(f'\n🔁 Fetching BSE history for {len(bo)} young tickers...')
    parts = []
    for i in range(0, len(bo), 50):
        d = fetch_batch_with_retry(bo[i:i+50], start.strftime('%Y-%m-%d'), end.strftime('%Y-%m-%d'))
        if d is not None:
            parts.append(d)
        time.sleep(1)
    bse = pd.concat(parts, axis=1) if parts else None
    if bse is not None:
        bse = bse.loc[:, ~bse.columns.duplicated()].sort_index()
    raw2 = raw.copy()
    stitched = []
    for t in young:
        b = t[:-3] + '.BO'
        r = rows[t]
        if bse is None or b not in bse['Close'].columns:
            r['bse'] = 'no_bse_data'; continue
        bc = bse['Close'][b].dropna()
        if bc.empty:
            r['bse'] = 'no_bse_data'; continue
        nse_first = pd.Timestamp(r['first_date'])
        pre = bc[bc.index < nse_first]
        r['bse_first_date'] = str(bc.index[0].date())
        r['bse_sessions_before_nse'] = int(len(pre))
        # Continuity: compare BSE vs NSE close on overlapping dates after NSE listing
        nsc = raw['Close'][t].dropna()
        ov = bc.index.intersection(nsc.index)
        if len(ov):
            dev = (bc[ov] / nsc[ov] - 1).abs()
            r['bse_nse_median_dev_pct'] = round(float(dev.median()) * 100, 3)
            r['bse_nse_max_dev_pct'] = round(float(dev.max()) * 100, 2)
        if len(pre) == 0:
            r['bse'] = 'no_pre_nse_history'; continue
        if r.get('bse_nse_median_dev_pct') is None or r['bse_nse_median_dev_pct'] > 1.0:
            r['bse'] = 'price_mismatch_not_stitched'; continue
        for f in ['Open', 'High', 'Low', 'Close', 'Volume']:
            if (f, b) in bse.columns and (f, t) in raw2.columns:
                src = bse[(f, b)].reindex(raw2.index)
                mask = (raw2.index < nse_first) & raw2[(f, t)].isna()
                raw2.loc[mask, (f, t)] = src[mask]
        r['bse'] = 'stitched'
        stitched.append(t)
    print(f'   stitched {len(stitched)} / {len(young)}; '
          + str(Counter(rows[t].get('bse') for t in young)))
    refetch, got = young, stitched
    raw2, _ = patch_latest_with_bhavcopy(raw2)
    ind2, res2 = pipeline(raw2, tickers, shares, surv_hard)
    top15b, all_passing_b, universe_b, hold_b, rej_b, sd_b, no_data_b = res2
    rows_after = classify(raw2, tickers, set(no_data_b), sd_b)
    bse_counts = Counter(rows[t].get('bse') for t in young)
    counts_after = Counter(r['reason'] for r in rows_after.values())

    newly_valid = sorted(set(no_data) - set(no_data_b))
    nv = universe_b[universe_b['ticker'].isin(newly_valid)]
    newly_passing = nv[nv['passes_all'] == True]['ticker'].tolist() if len(nv) else []

    def tl(df):
        return df['ticker'].tolist() if len(df) else []

    summary = {
        'generated_utc': datetime.utcnow().isoformat(timespec='seconds'),
        'screen_date': str(screen_date.date()), 'screen_date_after': str(sd_b.date()),
        'universe_size': len(tickers),
        'baseline': {'no_data_count_shown_in_gui': len(no_data),
                     'not_returned_not_shown_in_gui': counts.get('not_returned', 0),
                     'reasons': dict(counts), 'rejections': rej,
                     'top15': tl(top15), 'hold_zone': tl(hold_zone), 'all_passing': len(all_passing)},
        'after_bse_backfill': {'young_checked': len(refetch), 'stitched': len(got), 'bse_outcomes': dict(bse_counts),
                               'first_nse_date_clusters': dict(first_dates.most_common(10)),
                                'no_data_count': len(no_data_b), 'reasons': dict(counts_after),
                                'rejections': rej_b, 'top15': tl(top15b), 'hold_zone': tl(hold_b),
                                'all_passing': len(all_passing_b)},
        'diff': {'newly_valid_count': len(newly_valid),
                 'newly_valid_passing_all_filters': newly_passing,
                 'top15_added': [t for t in tl(top15b) if t not in tl(top15)],
                 'top15_removed': [t for t in tl(top15) if t not in tl(top15b)],
                 'hold_zone_added': [t for t in tl(hold_b) if t not in tl(hold_zone)],
                 'hold_zone_removed': [t for t in tl(hold_zone) if t not in tl(hold_b)]},
        'runtime_min': round((time.time() - t0) / 60, 1),
    }
    with open(f'{OUT_DIR}/no_data_diag_summary.json', 'w') as f:
        json.dump(summary, f, indent=2, default=str)
    with open(f'{OUT_DIR}/no_data_diag_tickers.json', 'w') as f:
        json.dump({'baseline': rows, 'after': rows_after}, f, indent=1, default=str)
    if len(nv):
        nv.to_csv(f'{OUT_DIR}/no_data_diag_newly_valid.csv', index=False)
    print('\n' + json.dumps(summary, indent=2, default=str))


if __name__ == '__main__':
    main()
