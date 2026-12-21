"""
fetch_industry.py — NSE official 4-tier industry classification per ticker.

  Macro-Economic Sector (12) → Sector (22) → Industry (59) → Basic Industry (197)

Classification is effectively static, so this is a ONE-TIME fetch plus an
incremental top-up: on every run it only looks up tickers in nse_universe.json
that are not yet in industry_map.json. If nothing is missing it exits without
making a single network call.

Purely informational — nothing in the screener, ranking or rebalance reads it.

Fail-loudly rules:
  * Never invents or guesses a classification. A ticker that can't be fetched
    is simply left out and listed in the log; the next run retries it.
  * Progress is saved every 100 tickers, so a run that gets blocked midway
    keeps what it already fetched.
  * Exits non-zero if tickers were missing and NOT A SINGLE one could be
    fetched (i.e. NSE is blocking us) so the workflow shows red.
"""

import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timezone

import requests

HERE          = os.path.dirname(os.path.abspath(__file__))
UNIVERSE_FILE = os.path.join(HERE, 'nse_universe.json')
MAP_FILE      = os.path.join(HERE, 'industry_map.json')

BASE   = 'https://www.nseindia.com'
QUOTE  = BASE + '/api/quote-equity?symbol={sym}'
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/124 Safari/537.36',
    'Accept': 'application/json, text/plain, */*',
    'Accept-Language': 'en-US,en;q=0.9',
    'Referer': BASE + '/get-quotes/equity',
}
SLEEP_S          = 0.35   # polite throttle between quotes
REPRIME_EVERY    = 150    # refresh session cookies periodically
SAVE_EVERY       = 100
MAX_CONSEC_FAILS = 40     # treat as blocked after this many failures in a row


def sym(ticker):
    return ticker.replace('.NS', '').replace('.BO', '').upper()


def load_map():
    if not os.path.exists(MAP_FILE):
        return {}
    with open(MAP_FILE) as f:
        data = json.load(f)
    return data.get('tickers', {})


def save_map(tickers):
    if not tickers:
        return   # never write an empty map — downstream would treat it as 'classified'
    out = {
        '_comment': 'NSE Indices 4-tier classification (macro/sector/industry/basic). '
                    'Written by fetch_industry.py. Informational only — not used by ranking.',
        'updated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'count': len(tickers),
        'tickers': dict(sorted(tickers.items())),
    }
    tmp = MAP_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(out, f, indent=0, ensure_ascii=False)
    os.replace(tmp, MAP_FILE)


def new_session():
    s = requests.Session()
    s.headers.update(HEADERS)
    # Landing pages set the cookies the API requires
    for url in (BASE, BASE + '/get-quotes/equity?symbol=RELIANCE'):
        try:
            s.get(url, timeout=20)
        except requests.RequestException as e:
            print(f'   ⚠ cookie prime {url} failed: {e}')
    return s


def fetch_one(s, symbol):
    """Returns (record | None, reason)."""
    url = QUOTE.format(sym=urllib.parse.quote(symbol, safe=''))
    try:
        r = s.get(url, timeout=20)
    except requests.RequestException as e:
        return None, f'network: {e.__class__.__name__}'
    if r.status_code != 200:
        return None, f'http {r.status_code}'
    try:
        j = r.json()
    except ValueError:
        return None, 'non-json response'
    ii = j.get('industryInfo') or {}
    rec = {
        'macro'   : (ii.get('macro') or '').strip(),
        'sector'  : (ii.get('sector') or '').strip(),
        'industry': (ii.get('industry') or '').strip(),
        'basic'   : (ii.get('basicIndustry') or '').strip(),
        'name'    : ((j.get('info') or {}).get('companyName') or '').strip(),
    }
    if not rec['sector'] and not rec['basic']:
        return None, 'no industryInfo in response'
    return rec, 'ok'


def main():
    with open(UNIVERSE_FILE) as f:
        universe = [sym(t) for t in json.load(f)]
    have    = load_map()
    missing = [t for t in universe if t not in have]
    print(f'Universe: {len(universe)} · already classified: {len(have)} · missing: {len(missing)}')
    if not missing:
        print('✅ Nothing new to classify — no network calls made.')
        return 0

    s = new_session()
    fetched, failed, consec = 0, {}, 0
    for i, t in enumerate(missing, 1):
        if i % REPRIME_EVERY == 0:
            s = new_session()
        rec, why = fetch_one(s, t)
        if rec is None and why.startswith('http 40'):
            # Cookie expiry is the usual cause — re-prime once and retry
            s = new_session()
            rec, why = fetch_one(s, t)
        if rec:
            have[t] = rec
            fetched += 1
            consec = 0
        else:
            failed[t] = why
            consec += 1
        if i % SAVE_EVERY == 0:
            save_map(have)
            print(f'   … {i}/{len(missing)} · fetched {fetched} · failed {len(failed)}')
        if consec >= MAX_CONSEC_FAILS:
            print(f'❌ {consec} consecutive failures (last: {why}) — NSE appears to be blocking. Stopping.')
            break
        time.sleep(SLEEP_S)

    save_map(have)
    print(f'\nFetched {fetched} new · total classified {len(have)}/{len(universe)}')
    if failed:
        print(f'⚠ {len(failed)} not classified this run (will retry next run):')
        for t, why in list(failed.items())[:60]:
            print(f'   {t:<14} {why}')
        if len(failed) > 60:
            print(f'   … and {len(failed) - 60} more')
    if fetched == 0:
        print('❌ No ticker could be classified — failing loudly.')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
