"""
sector_rotation.py — Industry-level view of where the universe's rank strength sits.

ACADEMIC / INFORMATIONAL ONLY. Reads stored screen_runs and industry_map.json,
writes sector_rotation.json for the Sector Rotation tab. It never writes to
Supabase and nothing in the screener, ranking or rebalance reads its output.

Method — an industry ranks higher when more of its stocks rank higher in the
full universe:
  • For each authoritative run, every stock with a rank_score gets a universe
    percentile: 100 = rank 1, 0 = last. Percentile (not raw rank) keeps runs
    comparable as universe size drifts.
  • Industry score = mean percentile of its member stocks. An industry whose
    stocks cluster near the top of the universe scores high; one whose stocks
    sit in the bottom half scores low.
  • Supporting breadth: members in the top 10% of the universe, and members in
    the passing list.
  • Tracking the score across runs shows rotation (rising / fading).
  • Median 1-month price change of members (whole universe vs. passing-only),
    taken from stored run prices ~20 runs apart.

Groups are computed at three NSE levels: sector (22), industry (59), basic
industry (197). Tickers without a classification are counted as
'Unclassified' and reported, never guessed.
"""

import json
import os
import statistics
from datetime import datetime, timezone
from collections import defaultdict

HERE      = os.path.dirname(os.path.abspath(__file__))
MAP_FILE  = os.path.join(HERE, 'industry_map.json')
OUT_FILE  = os.path.join(HERE, 'sector_rotation.json')

WINDOW    = int(os.environ.get('SECTOR_ROTATION_WINDOW', '60'))   # authoritative runs
RET_LAG   = 20      # runs ≈ 1 trading month
LEVELS    = ('sector', 'industry', 'basic')
TOP_PCT   = 90.0    # "top 10% of universe"


def sym(t):
    return t.replace('.NS', '').replace('.BO', '').upper()


def authoritative_runs(supabase, window):
    """[(id, run_date)] oldest-first; per run_date keep the latest triggered_at.
    Same selection rule as rank_velocity.py."""
    rows = (supabase.table('screen_runs')
            .select('id,run_date,triggered_at')
            .order('run_date', desc=True)
            .order('triggered_at', desc=True)
            .limit(window * 6)
            .execute()).data or []
    seen = {}
    for r in rows:
        rd = r.get('run_date')
        if rd and rd not in seen:
            seen[rd] = r['id']
    dates = sorted(sorted(seen, reverse=True)[:window])
    return [(seen[d], d) for d in dates]


def percentiles(records):
    """{SYM: (pct, price, passes)} for names with a rank_score. 100 = best."""
    ranked = [r for r in records if r.get('rank_score') is not None and r.get('ticker')]
    ranked.sort(key=lambda r: r['rank_score'], reverse=True)
    n = len(ranked)
    out = {}
    for i, r in enumerate(ranked):
        pct = 100.0 * (n - 1 - i) / (n - 1) if n > 1 else 100.0
        out[sym(r['ticker'])] = (pct, r.get('price'), bool(r.get('passes_all')))
    return out


def group_of(cls, level):
    if not cls:
        return 'Unclassified'
    return cls.get(level) or 'Unclassified'


def median_or_none(xs):
    return round(statistics.median(xs), 2) if xs else None


def compute(runs_data, cmap):
    """runs_data: [(run_date, {SYM: (pct, price, passes)})] oldest-first.
    Pure function — no I/O — so it can be tested offline."""
    dates = [d for d, _ in runs_data]
    T = len(dates)
    levels = {}
    for level in LEVELS:
        g = defaultdict(lambda: {k: [None] * T for k in
                                 ('n', 'score', 'top10', 'pass', 'ret1m', 'ret1m_pass')})
        for ti, (_, snap) in enumerate(runs_data):
            prev = runs_data[ti - RET_LAG][1] if ti >= RET_LAG else None
            buckets = defaultdict(list)
            for s, (pct, price, passes) in snap.items():
                buckets[group_of(cmap.get(s), level)].append((s, pct, price, passes))
            for name, mem in buckets.items():
                rec = g[name]
                pcts = [m[1] for m in mem]
                rec['n'][ti]     = len(mem)
                rec['score'][ti] = round(sum(pcts) / len(pcts), 2)
                rec['top10'][ti] = sum(1 for p in pcts if p >= TOP_PCT)
                rec['pass'][ti]  = sum(1 for m in mem if m[3])
                if prev is not None:
                    rets, rets_p = [], []
                    for s, _, price, passes in mem:
                        old = prev.get(s)
                        if old and old[1] and price:
                            r = (price / old[1] - 1) * 100
                            rets.append(r)
                            if passes:
                                rets_p.append(r)
                    rec['ret1m'][ti]      = median_or_none(rets)
                    rec['ret1m_pass'][ti] = median_or_none(rets_p)
        levels[level] = dict(sorted(g.items()))

    latest = runs_data[-1][1] if runs_data else {}
    unclassified = sorted(s for s in latest if s not in cmap)
    return {
        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'method': 'score = mean universe percentile (100 = rank 1) of member stocks',
        'ret_lag_runs': RET_LAG,
        'top_pct': TOP_PCT,
        'dates': dates,
        'universe_size': [len(s) for _, s in runs_data],
        'classified_in_latest': len(latest) - len(unclassified),
        'unclassified_latest': unclassified,
        'levels': levels,
    }


def main():
    from supabase import create_client
    if not os.path.exists(MAP_FILE):
        print('industry_map.json not present yet — run the Industry Classification '
              'workflow first. Skipping.')
        return
    with open(MAP_FILE) as f:
        cmap = json.load(f).get('tickers', {})
    print(f'Industry map: {len(cmap)} tickers classified')
    if not cmap:
        print('industry_map.json is empty — nothing to group by. Skipping.')
        return

    supabase = create_client(os.environ['SUPABASE_URL'], os.environ['SUPABASE_KEY'])
    runs = authoritative_runs(supabase, WINDOW)
    print(f'{len(runs)} authoritative runs: {runs[0][1] if runs else "-"} … {runs[-1][1] if runs else "-"}')

    runs_data = []
    for run_id, rd in runs:
        resp = supabase.table('screen_runs').select('all_universe').eq('id', run_id).execute()
        recs = (resp.data[0]['all_universe'] if resp.data else None) or []
        if not recs:
            print(f'  {rd}: empty all_universe — skipped')
            continue
        runs_data.append((rd, percentiles(recs)))

    if not runs_data:
        print('No usable runs — nothing written.')
        return

    out = compute(runs_data, cmap)
    with open(OUT_FILE, 'w') as f:
        json.dump(out, f, separators=(',', ':'))
    n_un = len(out['unclassified_latest'])
    print(f'✅ sector_rotation.json → {len(out["dates"])} runs, '
          f'{len(out["levels"]["sector"])} sectors, {len(out["levels"]["basic"])} basic industries; '
          f'{n_un} unclassified tickers in latest run')

    # Eyeball log: top sectors today
    sec = out['levels']['sector']
    cur = sorted(((v['score'][-1], k, v['n'][-1]) for k, v in sec.items()
                  if v['score'][-1] is not None and k != 'Unclassified'), reverse=True)
    print('\nSector scores (latest run):')
    for sc, k, n in cur:
        print(f'   {sc:6.1f}  {k} ({n})')


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        # Informational add-on — must never fail the screen workflow.
        import traceback
        print('sector_rotation FAILED (non-fatal):', e)
        traceback.print_exc()
