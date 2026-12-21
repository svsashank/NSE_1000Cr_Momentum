"""
fetch_industry.py — sector / industry classification per ticker (Yahoo Finance).

Why Yahoo: NSE's quote API returns HTTP 403 to scripts from GitHub Actions,
from Claude's workspace and from a home connection alike (verified
2026-12-21). Yahoo is reachable from GitHub through yfinance, which the
screener already uses.

Yahoo gives two levels: sector (~11) and industry (~145, e.g. "Gold",
"Drug Manufacturers - Specialty & Generic", "Specialty Industrial Machinery").

Classification is effectively static, so this is a ONE-TIME fetch plus an
incremental top-up: each run only looks up tickers in nse_universe.json that
are not yet in industry_map.json. If nothing is missing it exits without a
single network call.

Purely informational — nothing in the screener, ranking or rebalance reads it.

Fail-loudly rules:
  * Never invents a classification. If Yahoo answers but has no sector for a
    ticker (ETFs, some tiny companies) it is stored with empty fields and shows
    as 'Unclassified' — recorded so we don't re-ask every week.
  * A ticker whose lookup FAILS (network/rate limit) is not stored and is
    retried next run.
  * Progress is saved every 100 tickers, so a run cut short keeps its work.
  * Exits non-zero if tickers were missing and not one could be fetched.
"""

import json
import os
import sys
import time
from datetime import datetime, timezone

import yfinance as yf

HERE          = os.path.dirname(os.path.abspath(__file__))
UNIVERSE_FILE = os.path.join(HERE, 'nse_universe.json')
MAP_FILE      = os.path.join(HERE, 'industry_map.json')

SLEEP_S          = 0.3
SAVE_EVERY       = 100
MAX_CONSEC_FAILS = 40
RATE_LIMIT_WAIT  = 90     # seconds to back off on a rate-limit error
TIME_BUDGET_S    = int(os.environ.get('INDUSTRY_TIME_BUDGET_S', str(100 * 60)))


def sym(ticker):
    return ticker.replace('.NS', '').replace('.BO', '').upper()


def load_map():
    if not os.path.exists(MAP_FILE):
        return {}
    with open(MAP_FILE) as f:
        return json.load(f).get('tickers', {})


def save_map(tickers):
    if not tickers:
        return   # never write an empty map — downstream would treat it as built
    out = {
        '_comment': 'Sector/industry classification from Yahoo Finance. Written by '
                    'fetch_industry.py. Informational only — not used by ranking.',
        'source': 'yahoo',
        'updated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'count': len(tickers),
        'tickers': dict(sorted(tickers.items())),
    }
    tmp = MAP_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(out, f, indent=0, ensure_ascii=False)
    os.replace(tmp, MAP_FILE)


def is_rate_limit(e):
    s = f'{e.__class__.__name__} {e}'.lower()
    return 'ratelimit' in s or 'rate limit' in s or 'too many requests' in s or '429' in s


def fetch_one(symbol):
    """Returns (record | None, reason). Record may have empty sector (Yahoo has none)."""
    info = yf.Ticker(symbol + '.NS').info or {}
    if not info or (len(info) <= 2 and 'trailingPegRatio' in info):
        return None, 'empty info response'
    rec = {
        'sector'  : (info.get('sector') or '').strip(),
        'industry': (info.get('industry') or '').strip(),
        'name'    : (info.get('longName') or info.get('shortName') or '').strip(),
    }
    return rec, 'ok' if rec['sector'] else 'no sector on Yahoo'


def main():
    with open(UNIVERSE_FILE) as f:
        universe = [sym(t) for t in json.load(f)]
    have    = load_map()
    missing = [t for t in universe if t not in have]
    print(f'Universe: {len(universe)} · already looked up: {len(have)} · missing: {len(missing)}')
    if not missing:
        print('✅ Nothing new to classify — no network calls made.')
        return 0

    t0 = time.time()
    fetched, no_sector, failed, consec, why = 0, 0, {}, 0, ''
    for i, t in enumerate(missing, 1):
        if time.time() - t0 > TIME_BUDGET_S:
            print(f'⏱ Time budget reached after {i - 1} lookups — saving; next run continues.')
            break
        rec = None
        for attempt in range(2):
            try:
                rec, why = fetch_one(t)
                break
            except Exception as e:
                why = f'{e.__class__.__name__}: {str(e)[:80]}'
                if is_rate_limit(e) and attempt == 0:
                    print(f'   ⏸ rate limited at {t} — waiting {RATE_LIMIT_WAIT}s')
                    time.sleep(RATE_LIMIT_WAIT)
                    continue
                break
        if rec is not None:
            have[t] = rec
            fetched += 1
            no_sector += (not rec['sector'])
            consec = 0
        else:
            failed[t] = why
            consec += 1
        if i % SAVE_EVERY == 0:
            save_map(have)
            print(f'   … {i}/{len(missing)} · fetched {fetched} (no sector: {no_sector}) · failed {len(failed)}')
        if consec >= MAX_CONSEC_FAILS:
            print(f'❌ {consec} consecutive failures (last: {why}) — Yahoo appears to be blocking. Stopping.')
            break
        time.sleep(SLEEP_S)

    save_map(have)
    classified = sum(1 for v in have.values() if v.get('sector'))
    print(f'\nFetched {fetched} new ({no_sector} without a Yahoo sector) · '
          f'classified {classified}/{len(universe)}')
    if failed:
        print(f'⚠ {len(failed)} lookups failed this run (will retry next run):')
        for t, w in list(failed.items())[:40]:
            print(f'   {t:<14} {w}')
    if fetched == 0:
        print('❌ No ticker could be looked up — failing loudly.')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
