#!/usr/bin/env python
"""prepost_quote.py — one correct "today's move incl. pre/post-market" helper.

WHY (2026-07-20 bug): range=1d&interval=5m returns the LAST TRADING DAY's bars.
Pre-market Monday that's still Friday, and meta.chartPreviousClose points at
Thursday — so the scripts reported Friday-vs-Thursday moves (ISRG -13.75%) and
called them "today pre-market". Real pre-market was ISRG +0.41%.

Fix: pull range=2d, split the 5m bars by EXCHANGE-LOCAL date (meta.gmtoffset),
keep only bars belonging to the CURRENT session date
(meta.currentTradingPeriod.regular.start), and compare the last of those to the
previous regular-session close. No today bars -> return None (never fall back to
a daily-close diff and pass it off as today's move).
"""
import json, urllib.request, datetime
try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

UA = {'User-Agent': 'Mozilla/5.0'}


def _lt(ts, off, tz=None):
    # 2026-11-02 bug: meta.gmtoffset is a SINGLE offset for "now". On the first
    # session after a DST change (Mon 11/02 after Sun 11/01), Friday's bars were
    # still EDT, so a fixed EST offset shifted them +1h and the 9:30-16:00 filter
    # swallowed Friday's first after-hours hour -> prev close became the AH price
    # (INO read -18% instead of +242%). Convert each bar with the exchange's tz.
    if tz is not None:
        return datetime.datetime.fromtimestamp(ts, tz).replace(tzinfo=None)
    return datetime.datetime.utcfromtimestamp(ts + off)


def prepost_quote(sym, timeout=12):
    """-> (chg_pct, last, volume) for TODAY incl. pre/post, or None if no bars today."""
    u = (f'https://query1.finance.yahoo.com/v8/finance/chart/{sym}'
         f'?range=2d&interval=5m&includePrePost=true')
    try:
        r = json.load(urllib.request.urlopen(
            urllib.request.Request(u, headers=UA), timeout=timeout))['chart']['result'][0]
    except Exception:
        return None
    m = r.get('meta') or {}
    off = m.get('gmtoffset')
    tz = None
    if ZoneInfo and m.get('exchangeTimezoneName'):
        try:
            tz = ZoneInfo(m['exchangeTimezoneName'])
        except Exception:
            tz = None
    reg = ((m.get('currentTradingPeriod') or {}).get('regular') or {})
    start = reg.get('start')
    ts = r.get('timestamp') or []
    quote = ((r.get('indicators') or {}).get('quote') or [{}])[0]
    cl = quote.get('close') or []
    if off is None or not start or not ts:
        return None

    today = _lt(start, off, tz).date()
    bars = [(t, c) for t, c in zip(ts, cl) if c is not None]
    todays = [(t, c) for t, c in bars if _lt(t, off, tz).date() == today]
    if not todays:
        return None  # no-premarket-data: nothing traded today yet

    last = todays[-1][1]

    # Previous close. Yahoo's meta fields shift by one session at the open:
    # pre-market regularMarketPrice IS the prior official close while
    # previousClose is the day before that; after the open they swap
    # (regularMarketPrice goes live, previousClose becomes the prior close).
    # chartPreviousClose is unreliable in both states. So don't guess from the
    # clock — anchor on the previous session's own last regular-hours bar and
    # pick whichever meta field it matches.
    # NYSE half-days (7/3, 12/24, day after Thanksgiving) close 13:00 ET: later bars
    # are after-hours, so a fixed 16:00 cutoff anchored on them (2026-12-28: USAR
    # read +5.9% instead of +9.9%).
    def _close_min(d):
        half = (d.month, d.day) in ((7, 3), (12, 24)) or (
            d.month == 11 and d.weekday() == 4 and 23 <= d.day <= 29)
        return (13 if half else 16) * 60

    prev = []
    for t, c in bars:
        lt = _lt(t, off, tz)
        if lt.date() < today and 9 * 60 + 30 <= lt.hour * 60 + lt.minute < _close_min(lt.date()):
            prev.append(c)
    anchor = prev[-1] if prev else None
    cands = [c for c in (m.get('previousClose'), m.get('regularMarketPrice')) if c]
    if anchor and cands:
        pc = min(cands, key=lambda c: abs(c - anchor))
        if abs(pc - anchor) / anchor > 0.02:   # neither field is the prior close
            pc = anchor
    else:
        pc = anchor or (cands[0] if cands else None)
    if not pc:
        return None

    return round((last - pc) / pc * 100, 2), round(last, 2), m.get('regularMarketVolume')
