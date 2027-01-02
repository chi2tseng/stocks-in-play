"""Build the unified dashboard at .firecrawl/dashboard/.
  - data/<YYYY-MM-DD>.json : per-day archive
  - data.json              : symlink-equivalent copy of latest (backward compat)
  - dates.json             : array of available dates, newest first
  - index.html             : SPA with #/<date>/<route> hash routing
"""
import json, csv, os, re, argparse, datetime, shutil

# --- Session → target date routing helpers ---
# A row's "target date" = the dashboard data file it belongs in. The user wants
# each <DATE>.json to represent "the gap view heading into <DATE>'s trading day":
#   pre row,  SessionDate=X → X.json                       (today's pre-market into today's open)
#   post row, SessionDate=X → next_trading_day(X).json     (X's after-hours into NEXT open)
# Example: a Mon post-market row routes to Tue's file, Fri post routes to Mon.
# NYSE/Nasdaq full-day closures. Weekday-only skipping is not enough: on
# 2026-09-05 the Fri 9/4 post-market rows routed to Mon 2026-09-07, which is
# Labor Day (market closed) — the pack has to land on Tue 9/8 instead. Extend
# this set each year; every date below is verified to be a weekday.
_MARKET_HOLIDAYS = frozenset({
    '2026-01-01', '2026-01-19', '2026-02-16', '2026-04-03', '2026-05-25',
    '2026-06-19', '2026-07-03', '2026-09-07', '2026-11-26', '2026-12-25',
    '2027-01-01', '2027-01-18', '2027-02-15', '2027-03-26', '2027-05-31',
    '2027-06-18', '2027-07-05', '2027-09-06', '2027-11-25', '2027-12-24',
})

def _existing_trade_ideas(td):
    # 重 build 舊日包時 trade_ideas.json 已是別日的:保留包內既有 Ideas,別清空(2026-11-04 PLTR 事故)
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'dashboard', 'data', td + '.json'), encoding='utf-8') as f:
            return json.load(f).get('tradeIdeas') or []
    except Exception:
        return []

def _is_trading_day(d):
    return d.weekday() < 5 and d.isoformat() not in _MARKET_HOLIDAYS
def _next_trading_day(iso):
    d = datetime.date.fromisoformat(iso)
    while True:
        d += datetime.timedelta(days=1)
        if _is_trading_day(d):
            return d.isoformat()
def _normalize_to_trading_day(iso):
    # Second line of defence: upstream SessionDate should already be a weekday,
    # but if a Sat/Sun (or a holiday) leaks through, roll it back to the prior
    # trading day so rows never land in a non-existent data file.
    d = datetime.date.fromisoformat(iso)
    while not _is_trading_day(d):
        d -= datetime.timedelta(days=1)
    return d.isoformat()
def _session_target_date(session, session_date):
    # Only after-hours ('post') rows route to the NEXT trading day. 'pre' and
    # 'headline' (big-name news inclusions, §2.0b — no ±4% gap requirement) stay
    # in the same-day file so they surface on today's dashboard.
    session_date = _normalize_to_trading_day(session_date)
    return _next_trading_day(session_date) if session == 'post' else session_date

ap = argparse.ArgumentParser()
ap.add_argument('--date', default=None,
                help='YYYY-MM-DD; default = today (local, normalized to trading day)')
args = ap.parse_args()
_raw_date = args.date or datetime.date.today().isoformat()
DATE = _normalize_to_trading_day(_raw_date)

# Location-agnostic: DIR = the directory containing this script. Override with SIPS_DIR env var.
DIR = os.environ.get('SIPS_DIR') or os.path.dirname(os.path.abspath(__file__))
DASH_DIR = os.path.join(DIR, 'dashboard')
DATA_DIR = os.path.join(DASH_DIR, 'data')
os.makedirs(DATA_DIR, exist_ok=True)

# --- Load TV data ---
with open(os.path.join(DIR, 'tv-summary.json'), 'r', encoding='utf-8') as f:
    tv_list = json.load(f)
tv = {t['Ticker']: t for t in tv_list}

# --- Load candidates ---
cands_by_sym = {}
with open(os.path.join(DIR, 'candidates.csv'), 'r', encoding='utf-8-sig') as f:
    for r in csv.DictReader(f):
        sym = r['Symbol']
        session = r['Session']
        # SessionDate column (added by barchart-scrape.js commit 556adfe). Old
        # CSVs without it fall back to the scan date (DATE).
        sd = r.get('SessionDate') or DATE
        target = _session_target_date(session, sd)
        try:
            row = {
                'last': float(r['Last']), 'chgPct': float(r['ChgPct']),
                'volume': int(r['Volume']), 'session': session,
                'direction': r['Direction'], 'name': r['Name'],
                'sessionDate': sd,
                'targetDate': target,
            }
        except (ValueError, TypeError) as e:
            print(f'[WARN] skipping bad candidates.csv row {sym!r}: {e}')
            continue
        cands_by_sym.setdefault(sym, []).append(row)

# --- Load RAW barchart pages (every stock Barchart returned, before the ±4% / 100k filter) ---
# These are the per-page JSON dumps the Playwright scraper saves: barchart-{session}-{direction}-pN.json
# We consolidate them into a flat list of rows so the Gappers page can show the full Barchart universe.
CHG_MIN, VOL_MIN = 4.0, 100_000  # must match barchart-scrape.js
def _load_raw_barchart():
    import glob
    rows = []
    seen_syms = set()  # dedupe across pages (same symbol can appear in multiple pages of the same source)
    for fp in glob.glob(os.path.join(DIR, 'barchart-*-p*.json')):
        fn = os.path.basename(fp)
        # Freshness guard: a raw dump written on a different calendar day than the
        # build target is stale (leftover from a prior run) — skip it so yesterday's
        # gappers don't masquerade as today's universe.
        try:
            mtime_date = datetime.date.fromtimestamp(os.path.getmtime(fp)).isoformat()
        except OSError:
            mtime_date = None
        if mtime_date and _normalize_to_trading_day(mtime_date) != DATE:
            print(f'[WARN] skipping stale raw barchart file {fn} (mtime {mtime_date} != build {DATE})')
            continue
        # Filename shape: barchart-{session}-{direction}-pN.json
        parts = fn.replace('.json', '').split('-')
        if len(parts) < 4: continue
        session = parts[1]                              # 'pre' or 'post'
        direction_label = parts[2]                      # 'advances' or 'declines'
        direction = 'up' if direction_label == 'advances' else 'down'
        prefix = 'preMarket' if session == 'pre' else 'postMarket'
        try:
            with open(fp, 'r', encoding='utf-8') as f:
                blob = json.load(f)
        except Exception:
            continue
        for r in blob.get('data', []):
            sym = r.get('symbol')
            if not sym: continue
            key = (sym, session, direction)
            if key in seen_syms: continue
            seen_syms.add(key)
            raw = r.get('raw') or {}
            try:
                last = float(raw.get(f'{prefix}LastPrice') or r.get(f'{prefix}LastPrice', '0').replace(',', ''))
                chg  = float(raw.get(f'{prefix}PercentChange') or 0) * (100 if raw.get(f'{prefix}PercentChange') else 1)
                if not raw.get(f'{prefix}PercentChange'):
                    chg = float((r.get(f'{prefix}PercentChange', '+0%') or '+0').replace('%','').replace(',',''))
                vol  = int(raw.get(f'{prefix}Volume') or str(r.get(f'{prefix}Volume', '0')).replace(',', ''))
            except (ValueError, TypeError):
                continue
            # The advances list has positive %chg; declines list has negative — sign comes from direction tag.
            signed_chg = -abs(chg) if direction == 'down' else abs(chg)
            rows.append({
                'symbol': sym,
                'name': r.get('symbolName') or '',
                'last': last,
                'chgPct': round(signed_chg, 2),
                'volume': vol,
                'session': session,
                'direction': direction,
                'prevClose':  raw.get(f'{prefix}PreviousLast'),
                'prevHigh':   raw.get(f'{prefix}PreviousHighPrice'),
                'prevLow':    raw.get(f'{prefix}PreviousLowPrice'),
                'tradeTime':  r.get(f'{prefix}TradeTime'),
                'nextEarnings': r.get('nextEarningsDate'),
                'hasOptions': raw.get('hasOptions') if raw.get('hasOptions') is not None else (r.get('hasOptions') == 'Yes'),
                'passedFilter': abs(signed_chg) >= CHG_MIN and vol >= VOL_MIN,
            })
    # Sort by |chgPct| desc so the table comes out roughly ranked
    rows.sort(key=lambda r: -abs(r['chgPct']))
    return rows

raw_gappers = _load_raw_barchart()

# --- Load catalyst classification ---
catalyst = {}
fc_path = os.path.join(DIR, 'final-candidates.csv')
if os.path.exists(fc_path):
    with open(fc_path, 'r', encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            if r['Symbol'] not in catalyst:
                catalyst[r['Symbol']] = {'type': r['Type'], 'catalyst': r['Catalyst'], 'name': r['Name']}

# SCANX earnings buckets take only genuine reactions to just-released results/guidance
# (user 2026-07-21). catalysts_today.json may carry an explicit "EarningsReaction" bool;
# otherwise fall back to wording: pre-report entries (今晚盤後公布…) are NOT reactions.
_ct_flags = {}
_ct_path = os.path.join(DIR, 'catalysts_today.json')
if os.path.exists(_ct_path):
    try:
        with open(_ct_path, encoding='utf-8') as f:
            _ct_flags = {k: v.get('EarningsReaction') for k, v in json.load(f).items()
                         if isinstance(v, dict)}
    except Exception:
        _ct_flags = {}
_PRE_REPORT_RE = re.compile(r'今晚|盤後公布|盤後將|將公布|即將公布|明晨|明日盤前|報前|尚未公布')

def _earnings_reaction(sym, typ, cat_text):
    flag = _ct_flags.get(sym)
    if isinstance(flag, bool):
        return flag
    return typ in ('earnings', 'guidance') and not _PRE_REPORT_RE.search(cat_text or '')

# --- Load optional news detail file ---
news_detail_path = os.path.join(DIR, 'news_detail.json')
news_detail_raw = {}
if os.path.exists(news_detail_path):
    with open(news_detail_path, 'r', encoding='utf-8') as f:
        news_detail_raw = json.load(f)

# --- Load optional Sean-perspective analysis file — fully independent of news_detail.json.
# Schema: { "<TICKER>": { "analysis": "<markdown string>", "sourceDate": "YYYY-MM-DD" }, ... }
# Surfaces as stocks[sym]['seanAnalysis'] (dict or None) and renders as its own card on the
# stock-detail page, separate from the News Detail card. Missing file → empty dict, no crash.
sean_analysis_path = os.path.join(DIR, 'sean_analysis.json')
sean_analysis_raw = {}
if os.path.exists(sean_analysis_path):
    with open(sean_analysis_path, 'r', encoding='utf-8') as f:
        sean_analysis_raw = json.load(f)

# --- Load optional Milan-perspective analysis file — fully independent of news_detail.json.
# Schema: { "<TICKER>": { "analysis": "<markdown string>", "sourceDate": "YYYY-MM-DD" }, ... }
# Surfaces as stocks[sym]['milanAnalysis'] (dict or None) and renders as its own card on the
# stock-detail page, separate from the News Detail and Sean 視角 cards. Missing file → empty dict, no crash.
milan_analysis_path = os.path.join(DIR, 'milan_analysis.json')
milan_analysis_raw = {}
if os.path.exists(milan_analysis_path):
    with open(milan_analysis_path, 'r', encoding='utf-8') as f:
        milan_analysis_raw = json.load(f)

# --- Load optional Finviz shorts file (built by finviz-shorts.js) ---
# Schema: { "<TICKER>": { status, shortFloat, shortRatio, marketCap_M, floatShares_M,
#                         perf1M, perf3M, perf6M, perfYTD, perf12M, ... }, ... }
shorts_path = os.path.join(DIR, 'shorts.json')
shorts_raw = {}
if os.path.exists(shorts_path):
    with open(shorts_path, 'r', encoding='utf-8') as f:
        shorts_raw = json.load(f)

# --- Load optional prev-day OHLCV file (built by /SIPs after trading day) ---
# Schema: { "<TICKER>": { date, open, high, low, close, prev_close, volume } }
# Surfaces as DATA.stocks[sym].prevOhlcv so the Studies "Save to Studies" flow can auto-fill
# ohlcv when present (user doesn't have to re-key the numbers manually).
# `prev_close` (the close of the bar BEFORE `date`) drives the dashboard's day-%Chg derivation
# in renderStudyDetail: (close − prev_close) / prev_close · 100.
prev_ohlcv_path = os.path.join(DIR, 'prev_ohlcv.json')
prev_ohlcv_raw = {}
if os.path.exists(prev_ohlcv_path):
    with open(prev_ohlcv_path, 'r', encoding='utf-8') as f:
        prev_ohlcv_raw = json.load(f)

# --- Auto-backfill existing studies (dashboard/studies/studies.json) ---
# For every ticker the user has saved as a Study, if its ohlcv has never been filled
# (ohlcv.open is None), backfill from prev_ohlcv_raw. Manual data is sacred — anything
# the user typed in person stays exactly as they left it. This lets the day's %Chg auto-
# derive across the user's whole Studies library on every /SIPs run, without re-typing
# yesterday's bar for each ticker.
studies_json_path = os.path.join(DIR, 'dashboard', 'studies', 'studies.json')
# Studies live on the NAS (one shared copy, edited from every site); this folder mirrors it.
try:
    import nas_studies
    nas_studies.sync()
except Exception as e:
    nas_studies = None
    print(f'[studies-sync] skipped (non-fatal): {e}')
if prev_ohlcv_raw and os.path.exists(studies_json_path):
    try:
        with open(studies_json_path, 'r', encoding='utf-8') as f:
            studies_arr = json.load(f)
        if isinstance(studies_arr, list):
            changed = False
            for st in studies_arr:
                sym = (st or {}).get('symbol')
                if not sym:
                    continue
                cur_ohlcv = st.get('ohlcv') or {}
                if cur_ohlcv.get('open') is not None:
                    continue  # user-filled — never overwrite
                row = prev_ohlcv_raw.get(sym)
                if not row:
                    continue
                # Merge — keep any existing fields the user may have partially typed
                st['ohlcv'] = {**cur_ohlcv, **{
                    'date':       row.get('date', cur_ohlcv.get('date', '')),
                    'open':       row.get('open'),
                    'high':       row.get('high'),
                    'low':        row.get('low'),
                    'close':      row.get('close'),
                    'prev_close': row.get('prev_close'),
                    'volume':     row.get('volume'),
                }}
                changed = True
            if changed:
                tmp = studies_json_path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(studies_arr, f, ensure_ascii=False, indent=2)
                os.replace(tmp, studies_json_path)
                print(f'[prev_ohlcv] backfilled {sum(1 for s in studies_arr if (s.get("ohlcv") or {}).get("open") is not None)} studies in dashboard/studies/studies.json')
                if nas_studies:
                    nas_studies.sync()
    except Exception as e:
        print(f'[prev_ohlcv] backfill skipped (non-fatal): {e}')

# --- Load optional per-agent picks files ---
# Same schema for all three: { "picks": [ { "symbol": "X", "rank": 1, "rationale": "...", "intent": "long" }, ... ] }
# Each agent (Claude / ChatGPT-via-Codex / Gemini) runs its own SIPs variant and writes to
# its own picks file, so the three lists can coexist + drive separate subtabs on the
# dashboard without overwriting each other.
def _load_picks(path):
    if not os.path.exists(path): return []
    with open(path, 'r', encoding='utf-8') as f:
        _cp = json.load(f)
    if isinstance(_cp, dict):
        # Staleness guard (2026-08-16): a picks file carries the date it was written
        # for. Seed/backfill builds target a date the judges never picked for, and
        # without this check yesterday's picks silently reappear as that date's
        # picks.
        _pd = _cp.get('date')
        if _pd and _pd != DATE:
            print(f'[picks] skipping {os.path.basename(path)} — written for {_pd}, building {DATE}')
            return []
        # 2026-09-07: files with NO `date` key used to pass through unchecked, so
        # codex_picks.json (last written 2026-07-10, no date field) was still being
        # served as that day's ChatGPT picks two months later. Fall back to the
        # file's mtime and drop anything more than 5 calendar days from the build
        # date — 5 keeps the legitimate Fri-post -> Tue-open routing (4 days over a
        # holiday weekend) while killing genuinely abandoned files.
        if not _pd:
            _mt = datetime.date.fromtimestamp(os.path.getmtime(path))
            _age = abs((datetime.date.fromisoformat(DATE) - _mt).days)
            if _age > 5:
                print(f'[picks] skipping {os.path.basename(path)} — no `date` field and '
                      f'mtime {_mt.isoformat()} is {_age} days from build date {DATE}')
                return []
            print(f'[picks] WARN {os.path.basename(path)} has no `date` field — '
                  f'accepted on mtime {_mt.isoformat()}; the writer should stamp `date`')
        return _cp.get('picks', []) or []
    if isinstance(_cp, list): return _cp
    return []

_DC_PATH = os.path.join(DIR, 'daily_case.json')
_DC = (json.load(open(_DC_PATH, encoding='utf-8')) if os.path.exists(_DC_PATH) else {}).get('cases') or []
def _daily_case_for(td):
    return next((c for c in _DC if c.get('date') == td), None)

claude_picks_path = os.path.join(DIR, 'claude_picks.json')
claude_picks_list = _load_picks(claude_picks_path)
codex_picks_list  = _load_picks(os.path.join(DIR, 'codex_picks.json'))     # ChatGPT via Codex CLI
gemini_picks_list = _load_picks(os.path.join(DIR, 'gemini_picks.json'))    # Google Gemini
grok_picks_list   = _load_picks(os.path.join(DIR, 'grok_picks.json'))      # xAI Grok
ollama_picks_list   = _load_picks(os.path.join(DIR, 'ollama_picks.json'))      # local Ollama (ai-vm)

# --- Load optional day_resets.json — symbols whose day-count should reset to day1 today
# because a NEW MAJOR catalyst is the primary cause of the move (curated by Claude per scan). ---
day_resets_path = os.path.join(DIR, 'day_resets.json')
day_resets_map = {}
if os.path.exists(day_resets_path):
    with open(day_resets_path, 'r', encoding='utf-8') as f:
        _dr = json.load(f)
        day_resets_map = _dr.get('resets', {}) if isinstance(_dr, dict) else {}

def auto_news_links(sym):
    return [
        {'label': 'Finviz',           'url': f'https://finviz.com/quote.ashx?t={sym}'},
        {'label': 'Yahoo Finance',    'url': f'https://finance.yahoo.com/quote/{sym}'},
        {'label': 'TradingView News', 'url': f'https://www.tradingview.com/symbols/NASDAQ-{sym}/news/'},
    ]

def resolve_news(sym):
    """Returns (detail, links, publishedAt, publishedTimezone, sources).
    See NEWS_TIME_SPEC.md for the publishedAt format and how to source real news timestamps.
    `sources` is the new source-link array populated by /SIPs Phase 7 + /update-studies
    Phase 4 — each entry is { label, url, publishedAt? } and the dashboard renders them
    as clickable pills below the news-detail body.
    """
    entry = news_detail_raw.get(sym)
    if entry is None:
        return None, auto_news_links(sym), None, None, None
    if isinstance(entry, str):
        return entry, auto_news_links(sym), None, None, None
    detail = entry.get('detail')
    links = entry.get('links') or auto_news_links(sym)
    publishedAt = entry.get('publishedAt')                     # ISO 8601, e.g. "2026-05-13T06:30:00-04:00"
    publishedTz = entry.get('publishedTimezone') or 'ET'       # human-readable label
    sources = entry.get('sources')                             # [{ label, url, publishedAt? }, ...] or None
    return detail, links, publishedAt, publishedTz, sources

def build_tv_out(t):
    """tv-summary.json row -> the per-stock `tv` block. Factored out of the main loop so
    union-restored stocks (not in today's Barchart filter, e.g. a day-2 earnings carryover)
    can also be refreshed from the CURRENT tv-summary — otherwise they keep whatever TV
    snapshot the archived packet held, which on 2026-08-07 left IOVA carrying its
    pre-report quarter and kept the §6.1 TV-STALE gate firing after a correct re-scrape."""
    if not t:
        return None
    eps_lat = t.get('LatestEPS')
    eps_cons = t.get('LatestEPSConsensus')
    rev_lat = t.get('LatestRev_M')
    rev_cons = t.get('LatestRevConsensus_M')
    prior_rev = t.get('PriorYrRev_M')
    prior_eps = t.get('PriorYrEPS')
    # Universal YoY formula: (curr - prior) / abs(prior) * 100 — handles all sign combinations.
    # Both pos: growth %. Both neg: loss widening → negative %, narrowing → positive %.
    # Neg → pos: massive improvement (positive %, often >100%). Pos → neg: massive deterioration.
    # (Same formula parse_tv.py uses for the YoY block on the stock-detail page; the old
    #  `prior > 0 and curr > 0` guard hid the YoY % for every loss-related case.)
    yr_yr_rev = ((rev_lat - prior_rev) / abs(prior_rev) * 100) if (rev_lat is not None and prior_rev is not None and prior_rev != 0) else None
    eps_yoy   = ((eps_lat - prior_eps) / abs(prior_eps) * 100) if (eps_lat is not None and prior_eps is not None and prior_eps != 0) else None
    # Surprise % — use TV's parsed value when present, otherwise compute via universal formula.
    # parse_tv.py sometimes leaves Surprise_pct null when consensus is negative (e.g. ONDS:
    # actual EPS -$0.34, consensus -$0.71 → TV's % blanks out). We fill it in using
    # (actual - consensus) / |consensus| * 100 which handles negative-consensus correctly.
    eps_surp_pct = t.get('LatestEPSSurprise_pct')
    if eps_surp_pct is None and eps_lat is not None and eps_cons is not None and eps_cons != 0:
        eps_surp_pct = (eps_lat - eps_cons) / abs(eps_cons) * 100
    rev_surp_pct = t.get('LatestRevSurprise_pct')
    if rev_surp_pct is None and rev_lat is not None and rev_cons is not None and rev_cons != 0:
        rev_surp_pct = (rev_lat - rev_cons) / abs(rev_cons) * 100
    return {
        'latestEPS': eps_lat,
        'consensusEPS': eps_cons,
        'priorYrEPS': prior_eps,
        'surpriseEPS_pct': eps_surp_pct,
        'surpriseEPS_dollar': (eps_lat - eps_cons) if (eps_lat is not None and eps_cons is not None) else None,
        'latestRev_M': rev_lat,
        'consensusRev_M': rev_cons,
        'priorYrRev_M': prior_rev,
        'surpriseRev_pct': rev_surp_pct,
        'yrYrRev_pct': yr_yr_rev,
        'epsYoY_pct': eps_yoy,
        'epsEst_next4': t.get('EpsEst_Next4'),
        'revEst_next4': t.get('RevEst_Next4'),
        'yoyBlock': t.get('YoYBlock'),
        'chart': t.get('Chart'),
        'latestReportDate': t.get('LatestReportDate'),   # ISO YYYY-MM-DD parsed from TV markdown
        'nextReportDate': t.get('NextReportDate'),       # <= 包日期 ⇒ TV 是財報前刮的(§6.1 TV-STALE 閘門)
    }


# --- Build per-stock combined data ---
stocks = {}
all_syms = set(list(cands_by_sym.keys()) + list(tv.keys()) + list(catalyst.keys()))
for sym in all_syms:
    cands = cands_by_sym.get(sym, [])
    if not cands:
        continue  # skip if not in today's Barchart filter
    cat = catalyst.get(sym, {})
    tv_out = build_tv_out(tv.get(sym))
    # If a ticker appears in both pre and post, store both, but pick primary by larger |%chg|
    primary = max(cands, key=lambda c: abs(c['chgPct']))
    news_detail_val, news_links_val, news_publishedAt, news_publishedTz, news_sources = resolve_news(sym)
    # Pull Finviz shorts row for this ticker (or None if scraper didn't run / failed).
    sh = shorts_raw.get(sym) or {}
    if sh.get('status') != 'ok':
        sh = {}
    stocks[sym] = {
        'symbol': sym,
        'name': primary['name'] or cat.get('name', sym),
        'type': cat.get('type', '?'),
        'earningsReaction': _earnings_reaction(sym, cat.get('type'), cat.get('catalyst')),
        'catalyst': cat.get('catalyst', ''),
        'newsDetail': news_detail_val,
        'newsLinks': news_links_val,
        'publishedAt': news_publishedAt,
        'publishedTimezone': news_publishedTz,
        'sources': news_sources,
        # Sean 視角 — independent of newsDetail above; sourced from sean_analysis.json.
        'seanAnalysis': sean_analysis_raw.get(sym) if isinstance(sean_analysis_raw.get(sym), dict) else None,
        # Milan 視角 — independent of newsDetail above; sourced from milan_analysis.json.
        'milanAnalysis': milan_analysis_raw.get(sym) if isinstance(milan_analysis_raw.get(sym), dict) else None,
        'sessions': cands,
        'primarySession': primary['session'],
        'primaryDirection': primary['direction'],
        'last': primary['last'],
        'chgPct': primary['chgPct'],
        'volume': primary['volume'],
        'tv': tv_out,
        # Finviz-sourced fields (None when not available — dashboard handles gracefully)
        'shortFloat':    sh.get('shortFloat'),
        'shortRatio':    sh.get('shortRatio'),
        'marketCap_M':   sh.get('marketCap_M'),
        'floatShares_M': sh.get('floatShares_M'),
        'perf1M':        sh.get('perf1M'),
        'perf3M':        sh.get('perf3M'),
        'perf6M':        sh.get('perf6M'),
        'perfYTD':       sh.get('perfYTD'),
        'perf12M':       sh.get('perf12M'),
        # Prev-day OHLCV (optional, populated by /SIPs after the trading day).
        # Auto-fills Studies' ohlcv when user clicks "Save to Studies".
        'prevOhlcv':     prev_ohlcv_raw.get(sym) or None,
    }

# --- Build SCANX lists ---
gap_up_e, gap_up_g, gap_up_o, gap_dn_e, gap_dn_g, gap_dn_o = [], [], [], [], [], []
seen = set()
for sym, s in stocks.items():
    for sess in s['sessions']:
        key = (sym, sess['direction'])
        if key in seen: continue
        seen.add(key)
        entry = {'symbol': sym, 'chg': sess['chgPct'], 'catalyst': s['catalyst'], 'type': s['type']}
        # Reaction buckets = genuine in-reaction moves only; split earnings vs
        # guidance by Type (2026-07-21 user: separate sections). Pre-report
        # placeholders and stale post-earnings drift belong in "other".
        is_reaction = bool(s.get('earningsReaction'))
        is_guidance = is_reaction and s['type'] == 'guidance'
        is_earnings = is_reaction and not is_guidance
        if sess['direction'] == 'up':
            (gap_up_e if is_earnings else gap_up_g if is_guidance else gap_up_o).append(entry)
        else:
            (gap_dn_e if is_earnings else gap_dn_g if is_guidance else gap_dn_o).append(entry)

for lst in [gap_up_e, gap_up_g, gap_up_o, gap_dn_e, gap_dn_g, gap_dn_o]:
    lst.sort(key=lambda e: -abs(e['chg']))

# Filter per-agent picks to symbols that are actually in today's candidate set
# (so a stale picks file never points at delisted tickers). Each agent's picks are
# cleaned independently — Claude's neglected flag still propagates to the stock row
# for MAGNA N bit (since Claude is the canonical curator of that flag).
def _clean_picks(picks_list, propagate_neglected=False):
    out = []
    for p in picks_list:
        sym = p.get('symbol')
        if sym not in stocks:
            continue
        out.append({
            'symbol': sym,
            'rank': p.get('rank'),
            'intent': p.get('intent', 'long'),       # 'long' (default) | 'short'
            'rationale': p.get('rationale', ''),
            'neglected': p.get('neglected'),
        })
        if propagate_neglected and 'neglected' in p:
            stocks[sym]['neglected'] = p.get('neglected')
    return out

claude_picks_clean = _clean_picks(claude_picks_list, propagate_neglected=True)
codex_picks_clean  = _clean_picks(codex_picks_list)
gemini_picks_clean = _clean_picks(gemini_picks_list)
grok_picks_clean   = _clean_picks(grok_picks_list)
ollama_picks_clean   = _clean_picks(ollama_picks_list)

# Filter day_resets to symbols actually in today's candidate set (drop stale entries silently).
day_resets_clean = {sym: reason for sym, reason in day_resets_map.items() if sym in stocks}

# --- Backfill placeholder studies with today's data ---
# Studies created via the dashboard's "Add ticker → Create new <TICKER>" flow start with
# snapshot._placeholder = True and only show News Detail + Notes. If the same ticker turns up
# in today's scan, populate the snapshot now (so chart / sessions / TV / catalyst become
# available) and un-hide the data sections. Manual edits to `notes`, `ohlcv`, `customChart`,
# `price`, `chgPct` etc. are preserved (we only replace the snapshot subtree).
studies_json_path = os.path.join(DIR, 'dashboard', 'studies', 'studies.json')
if os.path.exists(studies_json_path):
    try:
        with open(studies_json_path, 'r', encoding='utf-8') as f:
            studies_arr2 = json.load(f)
        if isinstance(studies_arr2, list):
            placeholder_filled = 0
            for st in studies_arr2:
                snap = st.get('snapshot') or {}
                if not snap.get('_placeholder'):
                    continue
                sym = st.get('symbol')
                tdata = stocks.get(sym)
                if not tdata:
                    continue
                # Build a fresh snapshot — same field set as the JS addStudy() builds.
                st['snapshot'] = {
                    'name':                tdata.get('name', ''),
                    'type':                tdata.get('type'),
                    'chgPct':              tdata.get('chgPct'),
                    'last':                tdata.get('last'),
                    'catalyst':            tdata.get('catalyst'),
                    'catalyst_en':         tdata.get('catalyst_en'),
                    'tv':                  tdata.get('tv'),
                    'sessions':            tdata.get('sessions'),
                    'shortFloat':          tdata.get('shortFloat'),
                    'shortRatio':          tdata.get('shortRatio'),
                    'marketCap_M':         tdata.get('marketCap_M'),
                    'claudeRationale':     tdata.get('_claudeRationale'),
                    'claudeRationale_en':  tdata.get('_claudeRationale_en'),
                    'claudeIntent':        tdata.get('_claudeIntent'),
                    'newsDetail':          tdata.get('newsDetail'),
                    'sources':             tdata.get('sources'),
                    'scanDate':            DATE,
                }
                # Un-hide the chart/MS/YoY sections now that we have data to put in them.
                hidden = set(st.get('hiddenSections') or [])
                for h in ('eps_chart', 'rev_chart', 'ms_table', 'yoy_block'):
                    hidden.discard(h)
                st['hiddenSections'] = sorted(hidden)
                placeholder_filled += 1
            if placeholder_filled:
                tmp = studies_json_path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(studies_arr2, f, ensure_ascii=False, indent=2)
                os.replace(tmp, studies_json_path)
                print(f'[studies] filled {placeholder_filled} placeholder study/studies with today\'s scan data')
    except Exception as e:
        print(f'[studies] placeholder backfill skipped (non-fatal): {e}')

_now = datetime.datetime.now()

# ─────────────────────────────────────────────────────────────────────────────
# Multi-target-date write logic.
# Each session row knows its targetDate (= the dashboard file it belongs to per
# the routing rule above). We split the stocks dict by target date, write each
# date's file separately, and preserve picks/rawGappers in older files that
# the current scrape doesn't touch.
# ─────────────────────────────────────────────────────────────────────────────
target_dates_set = set()
for sym, s in stocks.items():
    for sess in s['sessions']:
        target_dates_set.add(sess.get('targetDate') or DATE)
target_dates_set.add(_normalize_to_trading_day(DATE))   # always write the scan-date file even if empty

def _build_data_for(td):
    """Build the data dict for a single target date. Filters stocks/sessions
    down to those that route to this date. Picks + dayResets + rawGappers
    belong to the SCAN-date file only (picks are made for the scan day's
    trading session — they don't apply retroactively to older target dates)."""
    is_scan = (td == DATE)
    filtered_stocks = {}
    for sym, s in stocks.items():
        td_sess = [sess for sess in s['sessions'] if (sess.get('targetDate') or DATE) == td]
        if not td_sess:
            continue
        primary = max(td_sess, key=lambda c: abs(c['chgPct']))
        filtered_stocks[sym] = {
            **s,
            'sessions': td_sess,
            'primarySession':   primary['session'],
            'primaryDirection': primary['direction'],
            'last':             primary['last'],
            'chgPct':           primary['chgPct'],
            'volume':           primary['volume'],
        }
    sess_syms = set(filtered_stocks.keys())   # stocks whose sessions route to this date (drives SCANX)
    # 同一檔可能同時有今日盤前與昨日盤後兩列,分屬不同日包 → SCANX 要連漲跌幅一起比對(2027-01-01)
    sess_keys = {(sym, x['chgPct']) for sym, v in filtered_stocks.items() for x in v['sessions']}
    if is_scan:
        # Picks made on the scan date may reference stocks whose session rows
        # routed to an older target date (e.g. a morning-after run: 7/1 pre rows
        # land in 7/1.json while the scan/picks date is 7/2). Carry those stocks
        # into the scan-date file so the picks tabs keep their full data.
        pick_syms = {p['symbol'] for p in (claude_picks_clean + codex_picks_clean + gemini_picks_clean + grok_picks_clean + ollama_picks_clean)}
        for psym in pick_syms:
            if psym in filtered_stocks or psym not in stocks:
                continue
            s = stocks[psym]
            if min((x.get('targetDate') or DATE) for x in s['sessions']) > td:
                continue    # 只剩下個交易日的列 → 沿用存檔,別把別日報價混進今日包(2027-01-02)
            p_primary = max(s['sessions'], key=lambda c: abs(c['chgPct']))
            filtered_stocks[psym] = {
                **s,
                'primarySession':   p_primary['session'],
                'primaryDirection': p_primary['direction'],
                'last':             p_primary['last'],
                'chgPct':           p_primary['chgPct'],
                'volume':           p_primary['volume'],
            }
    syms_set = set(filtered_stocks.keys())
    f_gap_up_e = [e for e in gap_up_e if (e['symbol'], e['chg']) in sess_keys]
    f_gap_up_g = [e for e in gap_up_g if (e['symbol'], e['chg']) in sess_keys]
    f_gap_up_o = [e for e in gap_up_o if (e['symbol'], e['chg']) in sess_keys]
    f_gap_dn_e = [e for e in gap_dn_e if (e['symbol'], e['chg']) in sess_keys]
    f_gap_dn_g = [e for e in gap_dn_g if (e['symbol'], e['chg']) in sess_keys]
    f_gap_dn_o = [e for e in gap_dn_o if (e['symbol'], e['chg']) in sess_keys]
    cp  = [p for p in claude_picks_clean if p['symbol'] in syms_set] if is_scan else []
    cdx = [p for p in codex_picks_clean  if p['symbol'] in syms_set] if is_scan else []
    gp  = [p for p in gemini_picks_clean if p['symbol'] in syms_set] if is_scan else []
    gkp = [p for p in grok_picks_clean   if p['symbol'] in syms_set] if is_scan else []
    qwp = [p for p in ollama_picks_clean   if p['symbol'] in syms_set] if is_scan else []
    drs = {s: r for s, r in day_resets_clean.items() if s in syms_set} if is_scan else {}
    return {
        'date': td,
        'scanTime': _now.strftime('%H:%M'),
        'scanTimestamp': _now.isoformat(timespec='minutes'),
        'stocks': filtered_stocks,
        'rawGappers': raw_gappers if is_scan else [],
        'rawGappersFilter': {'chgMin': CHG_MIN, 'volMin': VOL_MIN},
        'claudePicks': cp,
        'codexPicks':  cdx,
        'geminiPicks': gp,
        'grokPicks':   gkp,
        'ollamaPicks':   qwp,
        'dailyCase':   _daily_case_for(td),
        'tradeIdeas':  (lambda _ti: (_ti.get('ideas') if isinstance(_ti, dict) and _ti.get('date') == td else _existing_trade_ideas(td)))(
            json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'trade_ideas.json'), encoding='utf-8'))
            if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'trade_ideas.json')) else {}),
        'dayResets':   drs,
        'scanx': {
            'gapUpEarnings':   f_gap_up_e, 'gapUpGuidance': f_gap_up_g, 'gapUpOther':   f_gap_up_o,
            'gapDownGuidance': f_gap_dn_g,
            'gapDownEarnings': f_gap_dn_e, 'gapDownOther': f_gap_dn_o,
        },
    }

def _carry_scanx(new, old):
    """重建不得讓既有名字從 SCANX / dayResets 消失(2026-12-20:週末重掃後 Barchart 已不回
    週四盤後列,12/18 的 PRGS/NEXT/SER/BB 等 18 檔從 SCANX 掉光,stocks 卻還在)。
    只補「仍在 stocks、但本次各桶都沒有」的舊條目;本次有的以本次為準。"""
    syms = set(new['stocks'])
    have = {e['symbol'] for lst in new['scanx'].values() for e in lst}
    for bucket, lst in (old.get('scanx') or {}).items():
        add = [e for e in lst if e['symbol'] in syms and e['symbol'] not in have]
        if add:
            new['scanx'][bucket] = sorted(new['scanx'].get(bucket, []) + add, key=lambda e: -abs(e['chg']))
    for sym, why in (old.get('dayResets') or {}).items():
        if sym in syms:
            new['dayResets'].setdefault(sym, why)


def _keep_archived(new, old, td):
    """重建時別讓較差的催化劑/新聞蓋掉存檔(2026-12-27:Gemini 週末重建,12/28 的催化劑變空白、
    12/24 被換成 12/24 盤後的新聞)。news_detail.json 每檔只有一則、不分日期,所以:
    ①本次催化劑空白 → 沿用舊的;②本次新聞發布於 td 收盤後、舊的在收盤前 → 沿用舊的。"""
    close = f'{td}T16:00'
    for sym, o in (old.get('stocks') or {}).items():
        n = new['stocks'].get(sym)
        if not n:
            continue
        if o.get('archived') and td != _now.strftime('%Y-%m-%d'):
            # 人工補件(2027-01-01):同一檔在兩個日包各有不同新聞,非當日重建一律沿用存檔
            for k in ('catalyst', 'type', 'earningsReaction', 'newsDetail', 'newsLinks',
                      'publishedAt', 'publishedTimezone', 'sources', 'tv', 'archived',
                      'seanAnalysis', 'milanAnalysis'):
                n[k] = o.get(k)
            for lst in new['scanx'].values():
                for e in lst:
                    if e['symbol'] == sym:
                        e['catalyst'], e['type'] = o.get('catalyst'), o.get('type')
            continue
        if o.get('catalyst') and not n.get('catalyst'):
            for k in ('catalyst', 'type', 'earningsReaction'):
                n[k] = o.get(k)
        if o.get('newsDetail') and (o.get('publishedAt') or '')[:16] < close <= (n.get('publishedAt') or '')[:16]:
            for k in ('newsDetail', 'newsLinks', 'publishedAt', 'publishedTimezone', 'sources'):
                n[k] = o.get(k)


# Write each target-date file. For older target dates (not the scan date) that
# already exist, preserve any picks/rawGappers/scanx that were committed by a
# previous scan — today's scan only refreshes the stocks/sessions data.
written = {}
_scan_stocks = {}
for td in sorted(target_dates_set):
    new_data = _build_data_for(td)
    out_path = os.path.join(DATA_DIR, f'{td}.json')
    if os.path.exists(out_path):
        try:
            with open(out_path, encoding='utf-8') as f:
                _old_raw = f.read()
            old = json.loads(_old_raw)
            if td != DATE:
                # Older dates: preserve picks/rawGappers/scanx committed by a previous
                # scan — a later scan only refreshes stocks/sessions for those days.
                for key in ('claudePicks', 'codexPicks', 'geminiPicks', 'grokPicks', 'ollamaPicks',
                            'dayResets', 'rawGappers', 'rawGappersFilter', 'scanx'):
                    if not new_data.get(key) and old.get(key):
                        new_data[key] = old[key]
                # Preserve per-stock curated content too (2026-07-24 bug): news_detail.json
                # rotates each run, so rebuilding an old day from the CURRENT file degrades
                # its archived newsDetail to the catalyst fallback (7/23's 40 backfilled
                # details collapsed to one-liners). Old richer content always wins here;
                # same for Sean/Milan analyses and missing stocks.
                for sym, old_stock in (old.get('stocks') or {}).items():
                    new_stock = new_data['stocks'].get(sym)
                    if new_stock is None:
                        new_data['stocks'][sym] = old_stock
                        continue
                    if len(old_stock.get('newsDetail') or '') > len(new_stock.get('newsDetail') or ''):
                        for k in ('newsDetail', 'newsLinks', 'publishedAt',
                                  'publishedTimezone', 'sources'):
                            if old_stock.get(k) is not None:
                                new_stock[k] = old_stock[k]
                    for k in ('seanAnalysis', 'milanAnalysis'):
                        if old_stock.get(k) and not new_stock.get(k):
                            new_stock[k] = old_stock[k]
                    # modelPred (2026-08-07 bug): model_predict 只注入最新日,重建舊日會把
                    # 當天鎖定的預測洗掉 → verify 斷炊。舊檔已有的 modelPred 一律保留。
                    if old_stock.get('modelPred') and not new_stock.get('modelPred'):
                        new_stock['modelPred'] = old_stock['modelPred']
            else:
                # Scan date: a RE-SCAN is ADDITIVE. Union any previously-recorded stock
                # that the fresh scrape no longer returns (e.g. it faded below the ±4%
                # filter, or another agent added it earlier today) back into today's
                # universe so no already-analyzed / already-picked name is ever dropped.
                # Fresh scrape wins on overlap (setdefault only fills missing symbols).
                # To force a clean rebuild, delete data/<DATE>.json before building.
                for sym, sdata in (old.get('stocks') or {}).items():
                    new_data['stocks'].setdefault(sym, sdata)
                # 同日重掃:重疊股票以新 scrape 為準,但 modelPred 先沿用舊值 —
                # build 尾端的 model_predict 會對最新日重算覆蓋;非最新日或注入失敗時
                # 至少不會出現預測空窗(2026-08-07 洗掉事故的同型防護)。
                for sym, st in new_data['stocks'].items():
                    old_st = (old.get('stocks') or {}).get(sym)
                    if old_st and old_st.get('modelPred') and not st.get('modelPred'):
                        st['modelPred'] = old_st['modelPred']
                    # Cloud re-scan (2026-11-03): tv-summary.json / *-earnings-fq.md are
                    # gitignored, so a fresh clone rebuilds overlapping stocks with NO tv
                    # and silently wipes the TV the morning run published (28 names lost).
                    # Keep the packet's tv when this run has none; a fresh tv-summary row
                    # still overrides it in the loop below.
                    if old_st and old_st.get('tv') and not st.get('tv'):
                        st['tv'] = old_st['tv']
                # Union-restored stocks also carry their OLD `tv` block. A day-2 earnings
                # carryover (IOVA on 2026-08-07) is no longer in today's Barchart filter,
                # so the main loop never rebuilds its TV — re-scraping the post-report
                # quarter changed tv-summary.json but the packet kept the pre-report
                # snapshot and the §6.1 TV-STALE gate kept firing. Refresh from the
                # current tv-summary whenever it has a row for the symbol.
                for sym, st in new_data['stocks'].items():
                    fresh_tv = build_tv_out(tv.get(sym))
                    if fresh_tv:
                        st['tv'] = fresh_tv
                # Union-restored stocks carry their OLD snapshot — refresh news fields
                # from the current news_detail.json when it has richer content (the
                # HBAN case: entry existed in the file but the archived stock kept '').
                for sym, st in new_data['stocks'].items():
                    entry = news_detail_raw.get(sym)
                    if isinstance(entry, dict) and \
                       len(entry.get('detail') or '') > len(st.get('newsDetail') or ''):
                        st['newsDetail'] = entry.get('detail')
                        for src_k, dst_k in (('publishedAt', 'publishedAt'),
                                             ('publishedTimezone', 'publishedTimezone'),
                                             ('sources', 'sources')):
                            if entry.get(src_k) is not None:
                                st[dst_k] = entry[src_k]
                # Picks were cleaned against the PRE-union stock set, so a pick whose
                # ticker faded out of the fresh scrape (CDNA/COHU on the 8/1 rebuild of
                # 7/31) got silently dropped even though the union restored the stock.
                # Re-clean against the post-union universe.
                _union_syms = new_data['stocks']
                for _key, _raw in (('claudePicks', claude_picks_list),
                                   ('codexPicks',  codex_picks_list),
                                   ('geminiPicks', gemini_picks_list),
                                   ('grokPicks',   grok_picks_list),
                                   ('ollamaPicks',   ollama_picks_list)):
                    _re = [{'symbol': p['symbol'], 'rank': p.get('rank'),
                            'intent': p.get('intent', 'long'),
                            'rationale': p.get('rationale', ''),
                            'neglected': p.get('neglected')}
                           for p in _raw if p.get('symbol') in _union_syms]
                    if len(_re) > len(new_data.get(_key) or []):
                        new_data[_key] = _re
                # A rebuild run on a LATER calendar day skips the stale raw barchart
                # files (they hold the new day's rows), which would otherwise wipe the
                # scan day's recorded gapper universe. Keep the archived one.
                for _key in ('rawGappers', 'rawGappersFilter'):
                    if not new_data.get(_key) and old.get(_key):
                        new_data[_key] = old[_key]
            # union 會把 old 的 stock 物件直接放進 new_data,上面的新聞刷新等於連 old 一起改掉
            # → 保護規則要用未被動過的存檔副本(2027-01-02)
            _keep_archived(new_data, json.loads(_old_raw), td)
            _carry_scanx(new_data, old)
        except Exception as _e:
            print(f'[!! ARCHIVE-MERGE !!] {td}: {_e!r}')
    # Skip writing empty stock files unless they're the scan date.
    if not new_data['stocks'] and td != DATE:
        continue
    # surpStale: TV surprise is from a PAST quarter (stock isn't reacting to a report today —
    # e.g. SMCI 10/21 pre-announcement, full results 11/3). UI hides EPS/Rev Surp pills so
    # last quarter's surprise doesn't read as today's news (user 2026-10-21).
    for _st in new_data['stocks'].values():
        if isinstance(_st.get('tv'), dict):
            _st['tv']['surpStale'] = not (_st.get('type') == 'earnings' and bool(_st.get('earningsReaction')))
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(new_data, f, ensure_ascii=False, indent=2)
    written[td] = len(new_data['stocks'])
    if td == DATE:
        _scan_stocks = new_data['stocks']

# Backward-compat: dashboard/data.json mirrors the SCAN-date file.
day_path = os.path.join(DATA_DIR, f'{DATE}.json')
if os.path.exists(day_path):
    shutil.copyfile(day_path, os.path.join(DASH_DIR, 'data.json'))

# TV completeness (SIPs §6.1 gate, code-enforced): every big-name (Session=headline) +
# earnings stock must carry TV quarterly data. Warn loudly so the run scrapes the missing
# ones before push — this is the check that was silently skipped for BLK/MS on 2026-07-15.
_miss_tv = sorted(k for k, v in _scan_stocks.items()
                  if (v.get('type') == 'earnings'
                      or any((x or {}).get('session') == 'headline' for x in (v.get('sessions') or [])))
                  and not v.get('tv'))
if _miss_tv:
    print(f'[!! TV-MISSING !!] {len(_miss_tv)} big-name/earnings stocks lack TV — '
          f'run `node tv-scrape.js {" ".join(_miss_tv)}` + parse_tv + rebuild before push')

# TV freshness (SIPs §6.1 gate, 2026-08-06 user: TV 數據必須是最新季度符合財報):
# earnings-reaction 股的 TV 若 nextReportDate <= 包日期,代表那份 TV 是財報「前」刮的
# (AMD 8/5 事故:沿用 8/4 早上的財報前快照)。重刮同日資料後此閘門才會靜音。
_stale_tv = sorted(k for k, v in _scan_stocks.items()
                   if (v.get('earningsReaction') or v.get('type') == 'earnings')
                   and v.get('tv')
                   and (v['tv'].get('nextReportDate') or '9999') <= DATE)
if _stale_tv:
    print(f'[!! TV-STALE !!] {len(_stale_tv)} earnings stocks carry PRE-report TV data — '
          f'run `node tv-scrape.js {" ".join(_stale_tv)}` + parse_tv + rebuild before push')

# News-detail depth (SIPs §8.1 gate, code-enforced 2026-07-23): every >=$10B /
# headline name needs a REAL multi-paragraph news detail, not just the catalyst
# one-liner fallback (GOOG shipped with an empty detail on 7/23 — never again).
_thin_news = sorted(k for k, v in _scan_stocks.items()
                    if ((v.get('marketCap_M') or 0) >= 10000
                        or any((x or {}).get('session') == 'headline' for x in (v.get('sessions') or [])))
                    and len(v.get('newsDetail') or '') < 150)
if _thin_news:
    print(f'[!! NEWS-THIN !!] {len(_thin_news)} big-name stocks lack a full news detail '
          f'(<150 chars) — dispatch sonnet shard agents per SKILL §8.1 before push: {" ".join(_thin_news)}')

# Picks-tier depth (2026-07-24 user: Today's SIPs detail pages must be MUCH more
# detailed): every claude_picks symbol needs the deep treatment (>=500 chars —
# 財報詳解/分部/管理層/指引/分析師反應 sections per SKILL §8.1).
_pick_syms = [p.get('symbol') for p in claude_picks_list if p.get('symbol')]
_thin_picks = sorted(s for s in _pick_syms
                     if s in _scan_stocks
                     and len(_scan_stocks[s].get('newsDetail') or '') < 500)
if _thin_picks:
    print(f'[!! NEWS-THIN-PICKS !!] {len(_thin_picks)} Today\'s-SIPs picks lack the deep '
          f'news detail (<500 chars) — expand per SKILL §8.1 picks tier before push: {" ".join(_thin_picks)}')

# Hot-set depth (SIPs §8.1 gate, 2026-08-06 user: 大股票熱門股票都要有詳細分析,SNDK/WDC
# 事故):熱門集合 = mcap>=$100B ∪ 當日成交金額 top10 ∪ headline ∪ theme_watch.json,
# 詳析門檻 300 字(高於一般大名字的 150)。theme_watch 由 §2.0e 維護(主題族群領頭羊)。
_theme_watch = []
_tw_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'theme_watch.json')
if os.path.exists(_tw_path):
    try:
        _theme_watch = json.load(open(_tw_path, encoding='utf-8')).get('symbols') or []
    except Exception:
        pass
_dollar_top = sorted(_scan_stocks.values(),
                     key=lambda s: -((s.get('last') or 0) * (s.get('volume') or 0)))[:10]
_hot_syms = ({s.get('symbol') for s in _dollar_top}
             | {k for k, v in _scan_stocks.items() if (v.get('marketCap_M') or 0) >= 100000}
             | {k for k, v in _scan_stocks.items()
                if any((x or {}).get('session') == 'headline' for x in (v.get('sessions') or []))}
             | (set(_theme_watch) & set(_scan_stocks)))
_thin_hot = sorted(s for s in _hot_syms if s and len((_scan_stocks.get(s) or {}).get('newsDetail') or '') < 300)
if _thin_hot:
    print(f'[!! NEWS-THIN-HOT !!] {len(_thin_hot)} hot/mega stocks lack detailed analysis '
          f'(<300 chars) — expand per SKILL §8.1 hot tier before push: {" ".join(_thin_hot)}')
_missing_theme = sorted(set(_theme_watch) - set(_scan_stocks))
if _missing_theme:
    print(f'[theme-watch] not in packet today (check §2.0e whether they moved >=1.5%): {" ".join(_missing_theme)}')

# Candle completeness: big-names need a 股價走勢 chart (candles.json, from fetch_candles.py).
_cand_path = os.path.join(DASH_DIR, 'candles.json')
if os.path.exists(_cand_path):
    try:
        with open(_cand_path, encoding='utf-8') as f:
            _have_cand = set(json.load(f).keys())
    except Exception:
        _have_cand = set()
    _miss_cand = sorted(k for k, v in _scan_stocks.items()
                        if any((x or {}).get('session') == 'headline' for x in (v.get('sessions') or []))
                        and k not in _have_cand)
    if _miss_cand:
        print(f'[!! CANDLES-MISSING !!] {len(_miss_cand)} big-names lack price candles — '
              f'run `py fetch_candles.py {DATE}` then rebuild')

# Regenerate dates.json by scanning data/*.json
def _label(d):
    dt = datetime.date.fromisoformat(d)
    return f"{dt.month}/{dt.day} {dt.strftime('%a')}"   # "5/13 Wed"

dates_list = []
for fn in os.listdir(DATA_DIR):
    if fn.endswith('.json') and len(fn) == 15:
        d = fn[:-5]
        try:
            datetime.date.fromisoformat(d)
            dates_list.append({'date': d, 'label': _label(d)})
        except ValueError:
            pass
dates_list.sort(key=lambda x: x['date'], reverse=True)
with open(os.path.join(DASH_DIR, 'dates.json'), 'w', encoding='utf-8') as f:
    json.dump(dates_list, f, ensure_ascii=False, indent=2)

_per_date = ', '.join(f'{d}={n}' for d, n in sorted(written.items()))
print(f'[OK] {DATE}: {len(raw_gappers)} raw Barchart rows; wrote {len(written)} date file(s) [{_per_date}]; archive has {len(dates_list)} day(s)')

# --- Build index.html ---
INDEX_HTML = r'''<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stocks In Play</title>
<!-- Browser tab favicon — points to logo.png. Cache-bust query bumped to v=3 whenever the
     image actually changes, since browsers cache favicons aggressively (often across hard
     refreshes). No SVG fallback because Chrome was preferring it over the PNG even with
     the PNG listed first; one PNG link with no alternative forces the textured S to load. -->
<link rel="icon" type="image/png" href="logo.png?v=3">
<!-- Apple-touch + OG social-share preview use the same PNG (high-res). -->
<link rel="apple-touch-icon" href="logo.png?v=3">
<meta property="og:title" content="Stocks In Play">
<meta property="og:description" content="Daily NTRT/MTRT gap scanner — top gap candidates, MAGNA53 classification, TradingView quarterly forecasts.">
<meta property="og:image" content="logo.png?v=3">
<meta property="og:type" content="website">
<meta property="og:url" content="https://chi2tseng.github.io/stocks-in-play/">
<meta name="twitter:card" content="summary">
<meta name="twitter:image" content="logo.png?v=3">
<!-- Webfonts — Inter (variable, with `opsz` axis for display sizes) acts as the Aeonik Pro stand-in
     per DESIGN.md §388 ("Inter Display ... credible substitutes"). JetBrains Mono for tabular numbers. -->
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:opsz,wght@14..32,400;14..32,500;14..32,600;14..32,700&family=JetBrains+Mono:wght@500;600;700&display=swap">
<!-- Material Symbols — used by the "Sean 視角" / "Milan 視角" stock-detail card header icons
     (feature/UI icons use this set per design convention; short-form emoji stays confined to captions/chat). -->
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Material+Symbols+Outlined:opsz,wght,FILL,GRAD@20..24,400,0,0&display=swap">
<style>
:root {
  --primary: #494fdf;
  --primary-bright: #4f55f1;
  --primary-deep: #3a40c4;
  --on-primary: #ffffff;
  --ink: #191c1f;
  --body: #1f2226;
  --charcoal: #3a3d40;
  --mute: #505a63;
  --ash: #5c5e60;
  --stone: #8d969e;
  --faint: #c9c9cd;
  --canvas: #ffffff;
  --canvas-dark: #000000;
  --surface-soft: #f4f4f4;
  --surface-card: #ffffff;
  --surface-deep: #0a0a0a;
  --surface-elevated: #16181a;
  --hairline: #e2e2e7;
  --hairline-soft: #eef0f3;
  --hairline-dark: rgba(255, 255, 255, 0.12);
  --accent-teal: #00a87e;
  --accent-green-text: #006400;
  --accent-pink: #e61e49;
  --accent-danger: #e23b4a;
  --accent-deep-red: #8b0000;
  --accent-warning: #ec7e00;
  --accent-yellow: #b09000;
  --accent-light-blue: #007bc2;
  --accent-light-green: #428619;
  --accent-brown: #936d62;
  --link: #376cd5;
  --pos: var(--accent-teal);
  --neg: var(--accent-danger);
  --shadow-card: 0 12px 28px -16px rgba(5, 0, 56, 0.18);
  --r-sm: 8px;
  --r-md: 12px;
  --r-lg: 20px;
  --r-xl: 28px;
  --r-pill: 9999px;
  --s-xxs: 4px;
  --s-xs: 6px;
  --s-sm: 8px;
  --s-md: 14px;
  --s-lg: 16px;
  --s-xl: 24px;
  --s-xxl: 32px;
  --font-display: "Aeonik Pro", "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang TC", "Microsoft JhengHei", system-ui, sans-serif;
  --font-body:    "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang TC", "Microsoft JhengHei", system-ui, sans-serif;
  --font-mono:    "JetBrains Mono", "SF Mono", Menlo, "Courier New", monospace;
}
/* ── Dark mode overrides — toggle via body.dark class. Brand cobalt-violet primary stays
   the same; canvas/ink/surface tokens inverted with slightly elevated mid-tones so cards
   stand out. Pos/neg colors brightened for contrast on dark bg. ── */
body.dark {
  --ink: #f4f5f7;
  --body: #d6d9dd;
  --charcoal: #c9cdd2;
  --mute: #a3a8b0;
  --ash: #8d929a;
  --stone: #6f7480;
  --faint: #4a4f57;
  --canvas: #16181a;
  --surface-soft: #1f2226;
  --surface-card: #16181a;
  --surface-elevated: #2a2d31;
  --hairline: #2e3236;
  --hairline-soft: #25282c;
  --primary-deep: #6e74e8;
  --pos: #1ec887;
  --neg: #ff5466;
  --shadow-card: 0 12px 28px -16px rgba(0, 0, 0, 0.6);
}
/* Dark mode special-case rules — for elements that have hardcoded white/black colors. */
body.dark .stock-card,
body.dark .news-history-card,
body.dark .sip-card,
body.dark .scanx-section,
body.dark .panel,
body.dark .stock-header,
body.dark nav.topbar,
body.dark .cal-popup { background: var(--surface-card); }
body.dark th { background: var(--surface-card); color: var(--mute); }
body.dark td { color: var(--body); }
body.dark .sip-rank, body.dark .cal-btn { background: var(--surface-elevated); color: var(--ink); }
body.dark .copy-btn, body.dark .sip-copy-btn { background: var(--surface-elevated); color: var(--ink); }
body.dark .copy-btn:hover, body.dark .sip-copy-btn:hover { background: var(--primary); }
body.dark .subtab { background: var(--canvas); color: var(--mute); border-color: var(--hairline); }
body.dark .subtab.active { background: var(--primary); border-color: var(--primary); color: #fff; }
body.dark .chart .bar-reported { fill: #e8eaed; }
body.dark .chart .col-highlight { fill: #ffffff; opacity: 0; }
body.dark .chart .col-highlight.active { opacity: 0.08; }
body.dark #chart-tooltip .ct-inner { background: rgba(245, 246, 248, 0.96); color: var(--ink); }
body.dark #chart-tooltip .ct-dot.rep { background: var(--ink); }
body.dark #chart-tooltip .ct-lbl { color: rgba(25, 28, 31, 0.65); }
body.dark #chart-tooltip .ct-val { color: var(--ink); }
body.dark #chart-tooltip .ct-q { color: rgba(25, 28, 31, 0.45); }
body.dark #chart-tooltip .ct-unit { color: rgba(25, 28, 31, 0.5); }
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
body { font-family: var(--font-body); background: var(--canvas); color: var(--ink); font-size: 15px; line-height: 1.5; -webkit-font-smoothing: antialiased; font-optical-sizing: auto; }
/* Old <header> hero is hidden — using thin topbar instead */
header { display: none; }
/* ============================================================
   Topbar — single thin row: brand + nav links + date controls
   Figma-style — centered container, max 1440px
   ============================================================ */
nav.topbar {
  background: var(--canvas);
  border-bottom: 1px solid var(--hairline);
  height: 60px;
  display: flex;
  align-items: center;
  padding: 0 32px;
  position: sticky;
  top: 0;
  /* Topmost in-page layer (5000) — must exceed every page-level dropdown so the topbar's
     own content (nav links, calendar button, search box inside the topbar on the Studies
     page) doesn't get covered by studies-search-results (1000), filter-popup (1500), or
     the .save-study-btn (2). Cal-popup at 9999 + image lightbox at 99998+ still sit on
     top of the topbar — intentional, those are full-page overlays. */
  z-index: 5000;
}
nav.topbar .topbar-inner {
  display: flex;
  align-items: center;
  width: 100%;
  max-width: 1440px;
  margin: 0 auto;
  gap: 0;
}
nav.topbar .brand {
  font-family: var(--font-display);
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.6px;
  color: var(--ink);
  margin-right: 40px;
  cursor: pointer;
  text-decoration: none;
  user-select: none;
  display: inline-flex;
  align-items: center;
  gap: 10px;
}
/* Logo mark — source image is black square + white textured S. CSS-inverted at render
   time (filter: invert(1)) so it displays as white square + black textured S, which feels
   cleaner against the light-mode canvas (the white square edges fade into the topbar,
   leaving the black S as a standalone mark). In dark mode we drop the filter so the
   original black-bg renders, fading the square into the dark topbar instead. */
nav.topbar .brand-logo {
  width: 32px; height: 32px;
  border-radius: 7px;
  object-fit: cover;
  display: block;
  filter: invert(1);
}
body.dark nav.topbar .brand-logo {
  filter: none;
}
nav.topbar .nav-links {
  display: flex;
  align-items: center;
  gap: 2px;
  flex: 1 1 auto;
}
nav.topbar .nav-links a {
  font-family: var(--font-body);
  font-size: 15px;
  font-weight: 500;
  color: var(--charcoal);
  text-decoration: none;
  padding: 8px 14px;
  cursor: pointer;
  border-radius: var(--r-sm);
  border-bottom: none;
  margin-right: 0;
  letter-spacing: 0;
  line-height: 1.4;
  transition: background 0.12s, color 0.12s;
}
nav.topbar .nav-links a:hover { color: var(--ink); background: var(--surface-soft); }
nav.topbar .nav-links a.active { color: var(--ink); background: var(--surface-soft); font-weight: 600; }
nav.topbar .topbar-right { display: flex; align-items: center; gap: 8px; flex: 0 0 auto; }
@media (max-width: 900px) {
  nav.topbar { padding: 0 16px; height: 56px; }
  nav.topbar .brand { font-size: 18px; margin-right: 16px; gap: 8px; }
  nav.topbar .brand-logo { width: 28px; height: 28px; border-radius: 6px; }
  nav.topbar .nav-links a { padding: 6px 10px; font-size: 13px; }
}

/* ═══════════════════════════════════════════════════════════════════
   📱 MOBILE — single block covering ≤768px (covers phones + small tablets in portrait).
   Designed mobile-first principles from ui-ux-pro-max-skill:
     • 16px min body text so iOS doesn't auto-zoom on inputs
     • 44×44pt min touch targets on tap-critical buttons
     • Nav becomes horizontal-scrollable (no hamburger) — preserves all routes in one tap
     • Stock header stacks vertically, pills wrap, price moves below symbol
     • Tables wrapped in scroll containers (overflow-x: auto + max-width)
     • Bottom safe-area padding for iPhone bottom gesture bar
     • No horizontal page scroll under any condition (overflow-x: hidden on body)
   Breakpoint = 768px because that's the iPad portrait boundary; below that we're in
   true phone territory, above it desktop layouts hold up just fine.
═══════════════════════════════════════════════════════════════════ */
@media (max-width: 768px) {
  /* No horizontal page scroll — single most-common iOS layout bug */
  html, body { overflow-x: hidden; max-width: 100vw; }
  body { font-size: 15px; }

  /* ── Top navigation: scrollable horizontal strip ─────────────── */
  nav.topbar { height: auto; padding: 0; }
  nav.topbar .topbar-inner {
    flex-wrap: wrap; padding: 8px 14px; gap: 8px;
    align-items: center; row-gap: 8px;
  }
  nav.topbar .brand { font-size: 17px; margin-right: 4px; padding: 4px 0; }
  nav.topbar .nav-links {
    order: 3; flex: 1 0 100%; overflow-x: auto; gap: 4px;
    -webkit-overflow-scrolling: touch; scrollbar-width: none;
    padding-bottom: 4px; margin-bottom: 2px;
  }
  nav.topbar .nav-links::-webkit-scrollbar { display: none; }
  nav.topbar .nav-links a {
    flex: 0 0 auto; padding: 8px 12px; font-size: 13px;
    min-height: 36px; display: inline-flex; align-items: center;
  }
  nav.topbar .topbar-right { gap: 6px; margin-left: auto; }
  .topbar-iconbtn { width: 36px; height: 36px; }
  .topbar-iconbtn svg { width: 18px; height: 18px; }
  .cal-btn { min-height: 36px; padding: 6px 12px; font-size: 13px; }

  /* ── Main content padding ─────────────────────────────────────── */
  main { padding: 14px 12px 32px; }
  /* iOS safe area for the bottom gesture bar */
  main { padding-bottom: max(32px, env(safe-area-inset-bottom)); }

  /* ── Page title / breadcrumb ──────────────────────────────────── */
  .page-title { font-size: 22px; margin: 4px 0 12px; }
  .breadcrumb { font-size: 13px; }

  /* ── Stock detail header: stack columns, wrap pills ───────────── */
  .stock-header {
    padding: 18px 16px; gap: 12px;
    flex-direction: column; align-items: stretch;
  }
  .stock-header .sym-big { font-size: 32px; line-height: 1.1; }
  .stock-header > div:first-of-type ~ div:last-of-type {
    margin-left: 0 !important; text-align: left !important;
  }
  /* Move the price/chg block to the top-right of the symbol row using a sub-grid */
  .stock-header { display: grid; grid-template-columns: 1fr auto; gap: 8px 12px; }
  .stock-header > .sym-big { grid-row: 1; grid-column: 1; }
  .stock-header > div:nth-of-type(2) { grid-column: 1 / -1; }       /* pills + name take full width */
  .stock-header > div:last-of-type {
    grid-row: 1; grid-column: 2; text-align: right !important; margin-left: 0 !important;
  }
  .stock-header .price { font-size: 24px; }
  .stock-header .chg { font-size: 13px; }
  .stock-header-tags { gap: 4px; }
  .stock-header-tags .tag { font-size: 11px; padding: 4px 8px; }
  .study-delete, #study-delete { top: 12px !important; right: 12px !important; }

  /* ── Section cards (Notes, MS table, YoY, news detail) ────────── */
  .stock-card { padding: 16px 14px; margin: 10px 0; border-radius: 12px; }
  .stock-card h3 { font-size: 15px; }
  .section-x { top: 10px; right: 10px; }

  /* ── Studies list ─────────────────────────────────────────────── */
  .studies-toolbar { flex-wrap: wrap; gap: 6px; }
  .studies-search-wrap { flex: 1 0 100%; max-width: none; order: 1; }
  .studies-toolbar .readonly-badge { order: 0; }
  .studies-btn { padding: 8px 12px; font-size: 12px; min-height: 36px; }
  #studies-export { margin-left: 0 !important; }
  .studies-grid, .sip-grid { grid-template-columns: 1fr !important; gap: 10px; }
  .study-card, .sip-card { padding: 14px; }

  /* ── Tables (Short Squeeze, Earnings, etc.) ─────────────────────
     Wrap any standalone <table> in horizontal scroll. Cell padding tightens. */
  .table-wrap, .ms-table-wrap, .sx-wrap, .earnings-wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; }
  table { font-size: 12px; }
  table th, table td { padding: 6px 8px !important; white-space: nowrap; }
  .ms-table th, .ms-table td { padding: 4px 6px !important; }
  .ms-cell-input { width: 48px !important; min-width: 48px; font-size: 11px; padding: 2px 4px; }

  /* ── Forward YoY block + MS table editable cells ──────────────── */
  .yoy-block { font-size: 12px; padding: 12px 14px; }
  .copy-btn { padding: 4px 10px; font-size: 11px; min-height: 30px; }

  /* ── Bar charts (already collapsing at 900px; tighten labels) ──── */
  .chart-wrap { gap: 10px; margin: 8px 0; }
  .chart-wrap h3 { font-size: 14px; }

  /* ── OHLCV modal: shrink chrome, full-width grid ───────────────── */
  .ohlcv-modal { width: calc(100vw - 24px); max-width: 420px; margin: 12px; }
  .ohlcv-modal-body { grid-template-columns: 1fr 1fr; gap: 8px; }
  .ohlcv-modal input, .ohlcv-modal label { font-size: 13px; }

  /* ── Calendar picker dropdown ──────────────────────────────────── */
  .cal-dropdown { left: 12px; right: 12px; max-width: calc(100vw - 24px); }

  /* ── Save-to-Studies button + sip-card buttons ─────────────────── */
  .save-study-btn { padding: 6px 12px; font-size: 11px; min-height: 32px; }
  .trade-pill { min-height: 32px; }

  /* ── Notion-style notes area ───────────────────────────────────── */
  .study-notes-rich { font-size: 15px; padding: 14px; min-height: 140px; }
  .study-notes-rich img { max-width: 100% !important; height: auto; }

  /* ── Inputs: prevent iOS zoom by keeping font ≥ 16px ───────────── */
  input[type="text"], input[type="number"], input[type="date"], textarea, [contenteditable="true"] {
    font-size: 16px;
  }

  /* ── Snackbar bottom-anchored, full-width ──────────────────────── */
  .snackbar { left: 12px; right: 12px; bottom: max(20px, env(safe-area-inset-bottom)); min-width: 0; }
}

/* ═══════════════════════════════════════════════════════════════════
   📱 TINY MOBILE (≤375px — iPhone SE / older Androids)
   Extra-tight density for the smallest screens.
═══════════════════════════════════════════════════════════════════ */
@media (max-width: 375px) {
  .stock-header .sym-big { font-size: 28px; }
  .stock-header .price { font-size: 20px; }
  nav.topbar .brand { font-size: 16px; }
  nav.topbar .nav-links a { padding: 6px 10px; font-size: 12px; }
  .studies-btn { padding: 7px 10px; }
  .page-title { font-size: 20px; }
}

/* ═══════════════════════════════════════════════════════════════════
   📱 TABLET portrait (769–1024px) — keep desktop layout but ease pad.
═══════════════════════════════════════════════════════════════════ */
@media (min-width: 769px) and (max-width: 1024px) {
  main { padding: 22px 22px; }
  .stock-header { padding: 22px 22px; }
  .sip-grid { grid-template-columns: repeat(auto-fill, minmax(360px, 1fr)); }
}
/* legacy .date-strip / .date-pill kept as no-op (old templates may still reference them) */
.date-strip, .date-pills { display: none; }
.cal-btn {
  padding: 6px 14px 6px 12px;
  background: var(--ink);
  color: #ffffff;
  border: none;
  border-radius: var(--r-pill);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-family: var(--font-body);
  transition: background 0.12s;
}
.cal-btn:hover { background: var(--charcoal); }
/* Topbar icon buttons — used for language + dark-mode toggles. Same pill geometry as cal-btn
   but transparent surface so they read as secondary controls. */
.topbar-iconbtn {
  width: 32px; height: 32px; padding: 0;
  display: inline-flex; align-items: center; justify-content: center;
  border-radius: var(--r-pill); border: 1px solid var(--hairline);
  background: transparent; color: var(--ink); cursor: pointer;
  font-family: var(--font-mono); font-size: 11px; font-weight: 700;
  transition: background 0.12s, border-color 0.12s, color 0.12s, transform 100ms ease;
}
.topbar-iconbtn:hover { background: var(--surface-soft); border-color: var(--ink); }
.topbar-iconbtn:active { transform: scale(0.94); }
.topbar-iconbtn svg { width: 16px; height: 16px; }

/* ── Studies page (personal SIP library backed by localStorage) ── */
.studies-toolbar { display: flex; gap: 8px; align-items: center; margin: 0 0 16px; }
.studies-btn {
  padding: 7px 14px; border-radius: var(--r-pill); background: var(--canvas); border: 1px solid var(--hairline);
  font-size: 13px; font-weight: 600; color: var(--ink); cursor: pointer; font-family: var(--font-body);
  transition: background 0.12s, border-color 0.12s;
}
.studies-btn:hover { background: var(--surface-soft); border-color: var(--ink); }
.studies-btn-danger { color: var(--neg); }
.studies-btn-danger:hover { background: rgba(226,59,74,0.06); border-color: var(--neg); }

/* ── Studies search box (typeahead for past-scan tickers + "Create new" fallback) ── */
/* IMPORTANT: parent toolbar gets z-index: 200 so the absolute-positioned results
   dropdown wins over every .sip-card below it (cards have position:relative which can
   create stacking contexts under certain transforms / filters). */
.studies-toolbar { position: relative; z-index: 200; }
.studies-search-wrap { position: relative; flex: 1; max-width: 340px; z-index: 201; }
.studies-search {
  width: 100%; padding: 8px 12px 8px 32px; border-radius: var(--r-pill);
  border: 1px solid var(--hairline); background: var(--canvas); color: var(--ink);
  font-family: var(--font-body); font-size: 13px; outline: none;
  transition: border-color 0.12s, box-shadow 0.12s;
  background-image: url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='14' height='14' viewBox='0 0 24 24' fill='none' stroke='%23999' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'><circle cx='11' cy='11' r='7'/><line x1='21' y1='21' x2='16.65' y2='16.65'/></svg>");
  background-repeat: no-repeat; background-position: 11px center;
}
.studies-search:focus { border-color: var(--primary); box-shadow: 0 0 0 3px rgba(73,79,223,0.08); }
/* ─ Global topbar ticker search ─ */
.gs-wrap { position: relative; display: flex; align-items: center; margin-left: auto; margin-right: 10px; }
.gs-icon { position: absolute; left: 8px; font-size: 17px; color: var(--mute); pointer-events: none; }
.gs-input { width: 150px; padding: 6px 10px 6px 30px; font-size: 13px; font-family: var(--font-body);
  border: 1px solid var(--hairline); border-radius: var(--r-pill); background: var(--canvas); color: var(--ink);
  transition: width 0.15s, border-color 0.15s; }
.gs-input:focus { width: 230px; outline: none; border-color: var(--primary); box-shadow: 0 0 0 3px rgba(73,79,223,0.08); }
.gs-results { display: none; position: absolute; top: calc(100% + 6px); right: 0; width: 320px; max-height: 420px;
  overflow-y: auto; background: var(--surface-card); border: 1px solid var(--hairline); border-radius: 12px;
  box-shadow: 0 12px 32px rgba(0,0,0,0.18); z-index: 5001; }
.gs-results.show { display: block; }
.gs-item { display: flex; align-items: baseline; gap: 8px; padding: 9px 12px; cursor: pointer;
  border-bottom: 1px solid var(--hairline); font-size: 13px; }
.gs-item:last-child { border-bottom: none; }
.gs-item:hover, .gs-item.active { background: var(--surface-soft); }
.gs-item .gs-sym { font-weight: 700; min-width: 52px; }
.gs-item .gs-name { flex: 1; color: var(--mute); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.gs-item .gs-date { font-size: 11px; color: var(--stone, var(--mute)); }
.gs-item .gs-chg { font-weight: 600; }
.gs-item .gs-chg.pos { color: var(--pos); } .gs-item .gs-chg.neg { color: var(--neg); }
.gs-empty { padding: 12px; font-size: 13px; color: var(--mute); }
/* ── Daily Case card ── */
.dc-card { margin-bottom: 16px; display: block; }
.dc-head { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
.dc-tag { font-size: 10px; letter-spacing: 0.8px; font-weight: 700; color: var(--primary); }
.dc-dir { display: inline-flex; align-items: center; gap: 2px; font-size: 12px; font-weight: 700; }
.dc-dir .material-symbols-outlined { font-size: 16px; }
.dc-res { font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: var(--r-pill); border: 1px solid var(--hairline); color: var(--mute); }
.dc-res.hit { color: var(--pos); border-color: var(--pos); } .dc-res.miss { color: var(--neg); border-color: var(--neg); }
.dc-row { display: grid; grid-template-columns: 60px 1fr; gap: 8px; font-size: 13px; line-height: 1.55; margin-top: 6px; }
.dc-label { font-size: 10px; letter-spacing: 0.6px; text-transform: uppercase; color: var(--mute); padding-top: 3px; }
@media (max-width: 900px) { .gs-wrap { display: none; } }
.studies-search-results {
  position: absolute; top: calc(100% + 6px); left: 0; right: 0; z-index: 1000;
  background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-md);
  box-shadow: 0 12px 36px -8px rgba(15,15,25,0.14);
  max-height: 360px; overflow-y: auto; display: none;
  font-family: var(--font-body);
}
.studies-search-results.show { display: block; }
.studies-search-item {
  padding: 9px 14px; cursor: pointer; display: flex; align-items: center; gap: 10px;
  border-bottom: 1px solid var(--hairline-soft); transition: background 0.1s;
}
.studies-search-item:last-child { border-bottom: none; }
.studies-search-item:hover, .studies-search-item.active { background: var(--surface-soft); }
.studies-search-sym { font-family: var(--font-mono); font-weight: 700; color: var(--ink); font-size: 13px; min-width: 64px; }
.studies-search-meta { font-size: 11px; color: var(--mute); flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.studies-search-date { font-family: var(--font-mono); font-size: 10px; color: var(--stone); letter-spacing: 0.3px; }
.studies-search-create {
  padding: 9px 14px; cursor: pointer; background: rgba(73,79,223,0.04);
  color: var(--primary); font-weight: 600; font-size: 13px;
  border-top: 1px solid var(--hairline);
  display: flex; align-items: center; gap: 8px;
}
.studies-search-create:hover { background: rgba(73,79,223,0.10); }
.studies-search-empty { padding: 18px; text-align: center; color: var(--mute); font-size: 12px; }
/* Section dividers in the search dropdown — "已存在的研究" / "過去的掃描資料". */
.studies-search-section-header {
  padding: 8px 14px 4px; font-size: 10px; font-weight: 700; letter-spacing: 0.8px;
  text-transform: uppercase; color: var(--stone); background: var(--canvas);
  border-bottom: 1px solid var(--hairline);
}

/* Filter button (next to search) — funnel icon + active-count badge */
.studies-filter-btn {
  position: relative; display: inline-flex; align-items: center; gap: 6px;
  padding: 8px 12px; border-radius: var(--r-pill);
  background: var(--canvas); border: 1px solid var(--hairline);
  font-size: 13px; font-weight: 600; color: var(--ink); cursor: pointer;
  font-family: var(--font-body); transition: background 0.12s, border-color 0.12s;
}
.studies-filter-btn:hover { background: var(--surface-soft); border-color: var(--ink); }
.studies-filter-btn.active { background: rgba(73,79,223,0.08); border-color: var(--primary); color: var(--primary); }
.studies-filter-btn svg { width: 14px; height: 14px; }
.studies-filter-count {
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 18px; height: 18px; padding: 0 5px;
  background: var(--primary); color: #fff;
  border-radius: 9px; font-size: 11px; font-weight: 700; font-family: var(--font-mono);
}

/* Filter popup — same patterns as the catalyst-type-popup but wider.
   Includes a fade-in / fade-out transition. Initial state = invisible +
   small lift; the JS adds .show on the next frame to fade in, and adds
   .fading on close (then removes the DOM after 180ms). */
.studies-filter-popup {
  position: absolute; z-index: 1500;
  background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-md);
  box-shadow: 0 14px 40px -10px rgba(15,15,25,0.18);
  width: 280px; padding: 10px; font-family: var(--font-body);
  opacity: 0;
  transform: translateY(-4px);
  transition: opacity 160ms ease-out, transform 200ms cubic-bezier(0.16, 1, 0.3, 1);
  will-change: opacity, transform;
}
.studies-filter-popup.show {
  opacity: 1;
  transform: translateY(0);
}
.studies-filter-popup.fading {
  opacity: 0;
  transform: translateY(-4px);
  pointer-events: none;
}
.studies-filter-popup .sf-head {
  display: flex; align-items: center; justify-content: space-between;
  font-size: 12px; font-weight: 700; color: var(--mute);
  text-transform: uppercase; letter-spacing: 0.6px;
  padding: 2px 4px 8px; border-bottom: 1px solid var(--hairline-soft); margin-bottom: 6px;
}
.studies-filter-popup .sf-clear {
  background: transparent; border: none; cursor: pointer;
  color: var(--neg); font-size: 11px; font-weight: 600;
  padding: 2px 6px; border-radius: var(--r-sm);
}
.studies-filter-popup .sf-clear:hover { background: rgba(226,59,74,0.08); }
.studies-filter-popup .sf-clear:disabled { color: var(--stone); cursor: default; background: transparent; }
.studies-filter-popup .sf-option {
  display: flex; align-items: center; gap: 8px;
  padding: 6px 10px; cursor: pointer; border-radius: var(--r-sm);
  font-size: 13px; color: var(--ink);
}
.studies-filter-popup .sf-option:hover { background: var(--surface-soft); }
.studies-filter-popup .sf-option.checked { background: rgba(73,79,223,0.06); }
.studies-filter-popup .sf-option.checked::after { content: '✓'; margin-left: auto; color: var(--primary); font-weight: 700; }
.studies-filter-popup .sf-count { margin-left: auto; color: var(--stone); font-family: var(--font-mono); font-size: 11px; font-weight: 600; }
.studies-filter-popup .sf-option.checked .sf-count { display: none; }
.studies-filter-popup .sf-empty { padding: 18px; text-align: center; color: var(--mute); font-size: 12px; }
.studies-filter-popup .sf-section-label {
  padding: 8px 10px 4px; font-size: 10px; font-weight: 700;
  text-transform: uppercase; letter-spacing: 0.7px; color: var(--stone);
}
.studies-filter-popup .sf-section-label:first-child { padding-top: 2px; }

/* Sort popup rows — 3 grouped sort dimensions (Date / Added / Symbol). Each row toggles
   direction via the arrow on the right; active row gets a primary-tinted background +
   highlighted arrow. dir-desc shows down-chevron; dir-asc rotates it 180° for up-chevron. */
.studies-filter-popup.sort-popup .sort-row {
  display: flex; align-items: center; gap: 8px;
  padding: 8px 10px; cursor: pointer; border-radius: var(--r-sm);
  font-size: 13px; color: var(--ink);
  transition: background 0.10s;
}
.studies-filter-popup.sort-popup .sort-row:hover { background: var(--surface-soft); }
.studies-filter-popup.sort-popup .sort-row.active {
  background: rgba(73,79,223,0.10); color: var(--primary-deep);
}
.studies-filter-popup.sort-popup .sort-label { flex: 1 1 auto; font-weight: 600; }
.studies-filter-popup.sort-popup .sort-dir {
  display: inline-flex; align-items: center; gap: 5px;
  font-size: 11px; font-weight: 500; color: var(--mute);
  font-family: var(--font-body);
}
.studies-filter-popup.sort-popup .sort-row.active .sort-dir { color: var(--primary); font-weight: 600; }
.studies-filter-popup.sort-popup .sort-dir-icon {
  width: 13px; height: 13px;
  transition: transform 0.15s, opacity 0.12s;
  opacity: 0.45;
}
.studies-filter-popup.sort-popup .sort-row.active .sort-dir-icon { opacity: 1; }
.studies-filter-popup.sort-popup .sort-row:hover .sort-dir-icon { opacity: 0.85; }
.studies-filter-popup.sort-popup .sort-row.dir-asc .sort-dir-icon { transform: rotate(180deg); }

/* Placeholder badge shown on studies awaiting /SIPs data fill */
.placeholder-badge {
  display: inline-block; padding: 2px 8px; font-size: 10px; font-weight: 700; letter-spacing: 0.6px;
  color: #b97c00; background: rgba(255,178,30,0.14); border: 1px solid rgba(255,178,30,0.4);
  border-radius: var(--r-pill); margin-left: 8px; text-transform: uppercase;
  font-family: var(--font-body);
}
body.dark .placeholder-badge { color: #ffce6a; background: rgba(255,206,106,0.10); border-color: rgba(255,206,106,0.35); }

/* Editable price cell in study header — click anywhere on the price to edit */
.price.price-editable { cursor: pointer; position: relative; transition: background 0.12s; border-radius: var(--r-sm); padding: 2px 6px; margin: -2px -6px; }
.price.price-editable:hover { background: var(--surface-soft); }
.price-edit-input {
  font-family: var(--font-mono); font-weight: 700; font-size: 22px; color: var(--ink);
  background: var(--canvas); border: 1.5px solid var(--primary); border-radius: var(--r-sm);
  padding: 2px 6px; width: 120px; outline: none; text-align: right;
}
body.readonly-mode .price.price-editable { cursor: default; }
body.readonly-mode .price.price-editable:hover { background: transparent; }

/* ── Read-only mode (hosted GitHub Pages — no sidecar) ──
   Studies are a "personal backup viewable on phone/other devices" — view but don't edit.
   The .readonly-mode body class is toggled in detectSidecar() once on boot. */
body.readonly-mode .ro-hide { display: none !important; }
body.readonly-mode [contenteditable="true"] { background: var(--surface-soft); cursor: not-allowed; }
body.readonly-mode .studies-btn,
body.readonly-mode .study-remove,
body.readonly-mode .notes-img-del,
body.readonly-mode .section-x,
body.readonly-mode .copy-btn,
body.readonly-mode .trade-pill,
body.readonly-mode .ms-edit input { pointer-events: none; opacity: 0.55; }
body.readonly-mode .studies-btn-danger { display: none !important; }
.readonly-badge {
  display: none; align-items: center; gap: 6px; padding: 4px 10px; font-size: 11px; font-weight: 600;
  border-radius: var(--r-pill); background: rgba(255, 178, 30, 0.12); color: #b97c00;
  border: 1px solid rgba(255, 178, 30, 0.4); font-family: var(--font-body); letter-spacing: 0.2px;
}
body.dark .readonly-badge { color: #ffce6a; background: rgba(255, 206, 106, 0.10); border-color: rgba(255, 206, 106, 0.35); }
body.readonly-mode .readonly-badge { display: inline-flex; }
body.studies-locked .readonly-badge { cursor: pointer; }
.studies-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(440px, 1fr)); gap: 12px; }
.study-card {
  background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-lg);
  padding: 18px 20px; display: flex; flex-direction: column; gap: 10px;
}
.study-card-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.study-sym { font-family: var(--font-mono); font-size: 22px; font-weight: 700; color: var(--ink); text-decoration: none; letter-spacing: -0.5px; }
.study-sym:hover { color: var(--primary); }
.study-saved-on { font-size: 11px; color: var(--stone); margin-left: auto; font-family: var(--font-mono); }
.study-remove { background: transparent; border: none; color: var(--mute); cursor: pointer; font-size: 16px; padding: 4px 8px; border-radius: var(--r-sm); }
.study-remove:hover { color: var(--neg); background: rgba(226,59,74,0.08); }
.study-name { font-size: 13px; color: var(--mute); }
.study-catalyst { font-size: 13px; color: var(--body); line-height: 1.6; padding: 8px 10px; background: var(--surface-soft); border-radius: var(--r-sm); }
.study-rationale { font-size: 13px; color: var(--ink); line-height: 1.65; padding: 10px 12px; background: rgba(73,79,223,0.04); border-left: 3px solid var(--primary); border-radius: var(--r-sm); }
.study-fields { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
.study-field { display: flex; flex-direction: column; gap: 4px; font-size: 11px; color: var(--stone); font-weight: 600; text-transform: uppercase; letter-spacing: 0.4px; }
.study-field input { padding: 6px 10px; border: 1px solid var(--hairline); border-radius: var(--r-sm); background: var(--canvas); color: var(--ink); font-family: var(--font-mono); font-size: 13px; width: 100px; }
.study-field input[type="range"] { padding: 0; width: 110px; accent-color: var(--primary); }
.study-tags, .study-notes {
  padding: 8px 12px; border: 1px solid var(--hairline); border-radius: var(--r-sm);
  background: var(--canvas); color: var(--ink); font-family: var(--font-body); font-size: 13px;
  width: 100%; box-sizing: border-box; resize: vertical;
}
.study-tags:focus, .study-notes:focus { outline: none; border-color: var(--primary); }

/* "Save to Studies" button. Two layouts depending on parent:
   • SIP cards / study cards: absolute-positioned in the top-right corner of the card.
   • Stock-detail breadcrumb: normal flex item, sits next to the breadcrumb text,
     well clear of the price block in the .stock-header below. */
.save-study-btn {
  position: absolute; top: 14px; right: 16px; padding: 5px 12px;
  background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-pill);
  font-size: 11px; font-weight: 600; color: var(--mute); cursor: pointer;
  font-family: var(--font-body); transition: background 0.12s, color 0.12s, border-color 0.12s;
  z-index: 2; white-space: nowrap;
}
.save-study-btn:hover { background: var(--ink); color: #fff; border-color: var(--ink); }
.save-study-btn.saved { background: rgba(0,168,126,0.10); color: var(--pos); border-color: var(--pos); }
/* Breadcrumb-context overrides: drop absolute positioning so the flex layout in
   .study-detail-breadcrumb (justify-content: space-between) cleanly right-aligns it. */
.study-detail-breadcrumb .save-study-btn {
  position: static; top: auto; right: auto; flex-shrink: 0;
}
body.readonly-mode .save-study-btn { display: none !important; }

/* ── OHLCV row + intraday chip ── */
.study-section-label {
  font-size: 11px; color: var(--stone); font-weight: 700;
  text-transform: uppercase; letter-spacing: 0.6px; margin-top: 4px;
  display: flex; align-items: center; gap: 10px;
}
.study-intraday {
  font-family: var(--font-mono); font-size: 11px; font-weight: 700;
  padding: 2px 8px; border-radius: var(--r-pill); background: var(--surface-soft);
}
.study-intraday.pos { color: var(--pos); }
.study-intraday.neg { color: var(--neg); }
.study-ohlcv-row { display: grid; grid-template-columns: repeat(6, 1fr); gap: 6px; }
.study-ohlcv-field { display: flex; flex-direction: column; gap: 3px; font-size: 10px; color: var(--stone); font-weight: 600; text-transform: uppercase; letter-spacing: 0.4px; }
.study-ohlcv-field input {
  padding: 5px 8px; border: 1px solid var(--hairline); border-radius: var(--r-sm);
  background: var(--canvas); color: var(--ink); font-family: var(--font-mono); font-size: 12px;
}
.study-ohlcv-field input:focus { outline: none; border-color: var(--primary); }
@media (max-width: 700px) { .study-ohlcv-row { grid-template-columns: repeat(3, 1fr); } }

/* Lightbox overlay for click-to-enlarge any image in the notes block */
.shot-lightbox {
  position: fixed; inset: 0; background: rgba(0, 0, 0, 0.88);
  display: flex; align-items: center; justify-content: center; flex-direction: column;
  z-index: 99999; cursor: zoom-out; padding: 40px;
}
.shot-lightbox img { max-width: 95vw; max-height: 88vh; box-shadow: 0 24px 64px rgba(0,0,0,0.5); border-radius: var(--r-sm); }
.shot-lightbox .shot-caption { color: rgba(255,255,255,0.85); margin-top: 12px; font-family: var(--font-mono); font-size: 13px; }

/* ── Undo snackbar (bottom-center, 10s auto-dismiss) ── */
.undo-snackbar {
  position: fixed; left: 50%; bottom: 24px;
  transform: translate(-50%, 24px); opacity: 0;
  display: flex; align-items: center; gap: 16px;
  padding: 12px 18px 12px 20px;
  background: rgba(25, 28, 31, 0.96); color: #fff;
  border-radius: var(--r-pill); box-shadow: 0 20px 48px -8px rgba(0,0,0,0.4);
  font-family: var(--font-body); font-size: 14px; font-weight: 500;
  z-index: 99998; pointer-events: none;
  transition: opacity 200ms ease-out, transform 220ms cubic-bezier(0.16, 1, 0.3, 1);
}
.undo-snackbar.show { opacity: 1; transform: translate(-50%, 0); pointer-events: auto; }
.undo-snackbar .undo-btn {
  background: transparent; border: 1px solid rgba(255,255,255,0.30);
  color: #fff; padding: 5px 14px; border-radius: var(--r-pill);
  font-weight: 600; cursor: pointer; font-family: var(--font-body); font-size: 13px;
}
.undo-snackbar .undo-btn:hover { background: rgba(255,255,255,0.10); border-color: #fff; }
body.dark .undo-snackbar { background: rgba(245, 246, 248, 0.96); color: var(--ink); }
body.dark .undo-snackbar .undo-btn { border-color: rgba(25,28,31,0.30); color: var(--ink); }

/* ── Study list preview cards ──
   460px minimum keeps two columns on standard 1280px+ displays. The compact
   read-only MS table inside the card maxes out around 380-420px wide. */
.studies-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(460px, 1fr)); gap: 16px; }
.study-saved-on {
  font-family: var(--font-mono); font-size: 10px; color: var(--stone);
  text-transform: uppercase; letter-spacing: 0.4px; margin-left: 8px;
}
.study-preview-del {
  position: absolute; top: 12px; right: 14px;
  width: 24px; height: 24px; padding: 0;
  display: inline-flex; align-items: center; justify-content: center;
  background: transparent; border: 1px solid transparent; border-radius: 50%;
  color: var(--mute); font-size: 12px; cursor: pointer; opacity: 0;
  transition: opacity 0.12s, color 0.12s, background 0.12s, border-color 0.12s;
  z-index: 3;
}
.sip-card:hover .study-preview-del { opacity: 1; }
.study-preview-del:hover { color: var(--neg); background: rgba(226,59,74,0.10); border-color: rgba(226,59,74,0.30); }
.study-potential, .study-intraday {
  display: inline-flex; align-items: center; gap: 4px;
  font-family: var(--font-mono); font-size: 11px; font-weight: 700;
  padding: 3px 8px; border-radius: var(--r-pill); background: var(--surface-soft);
}
.study-potential.pos, .study-intraday.pos { color: var(--pos); background: rgba(0, 168, 126, 0.10); }
.study-potential.neg, .study-intraday.neg { color: var(--neg); background: rgba(226, 59, 74, 0.10); }

/* Mini MS table embedded inside preview cards — narrower than the detail-page one,
   uses the same .ms-table base styles but tightens cell padding + font for density. */
.sip-card .ms-table-wrap { margin: 10px 0 0; }
.sip-card .ms-table { font-size: 11px; }
.sip-card .ms-table th, .sip-card .ms-table td { padding: 3px 6px; }
.sip-card .ms-cell-input { width: 50px; font-size: 11px; padding: 2px 4px; }
.sip-card .ms-rowlabel { font-size: 10px; }
.sip-card .ms-est-tag { font-size: 8px; padding: 1px 3px; }
.sip-card .ms-pre-section-divider { padding: 4px 0 0; font-size: 10px; color: var(--mute); margin-top: 8px; border-top: 1px solid var(--hairline-soft); }

/* Editable Vol — same click-to-edit pattern as price */
.vol-editable {
  cursor: pointer; border-radius: var(--r-sm); padding: 1px 4px; margin: -1px -4px;
  transition: background 0.12s; display: inline-block;
}
.vol-editable:hover { background: var(--surface-soft); }
.vol-edit-input {
  font-family: var(--font-mono); font-size: 13px; font-weight: 600; color: var(--ink);
  background: var(--canvas); border: 1.5px solid var(--primary); border-radius: var(--r-sm);
  padding: 1px 4px; width: 80px; outline: none; text-align: right;
}
body.readonly-mode .vol-editable { cursor: default; }
body.readonly-mode .vol-editable:hover { background: transparent; }

/* Delete button on study detail — lives in the breadcrumb row (OUTSIDE the stock-header
   box), so it never overlaps the price column or any header content. Small icon-only with
   "Delete" label, hover turns red. */
.study-delete-outer {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 6px 12px; font-size: 12px; font-weight: 600;
  background: transparent; color: var(--mute); border: 1px solid var(--hairline);
  border-radius: var(--r-pill); cursor: pointer;
  font-family: var(--font-body);
  transition: background 0.12s, color 0.12s, border-color 0.12s;
}
.study-delete-outer:hover { color: var(--neg); background: rgba(226,59,74,0.08); border-color: rgba(226,59,74,0.40); }
.study-delete-outer svg { width: 14px; height: 14px; }
.study-detail-breadcrumb { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 8px; }
/* Prev/next nav strip — shown in the detail-page breadcrumb between the
   trail (left) and the action button (right). Buttons are compact circles
   with arrow glyphs; clicking navigates the hash route. */
.detail-nav {
  display: inline-flex; align-items: center; gap: 6px;
  margin-left: auto;
}
.detail-nav-btn {
  display: inline-flex; align-items: center; justify-content: center;
  width: 28px; height: 28px;
  border-radius: var(--r-sm);
  background: var(--surface-soft); border: 1px solid var(--hairline);
  color: var(--ink);
  font-family: var(--font-mono); font-size: 18px; font-weight: 600;
  text-decoration: none; line-height: 1;
  transition: background 120ms, border-color 120ms, transform 90ms;
  cursor: pointer; user-select: none;
}
.detail-nav-btn:hover { background: var(--canvas); border-color: var(--ink); }
.detail-nav-btn:active { transform: scale(0.94); }
.detail-nav-btn.disabled {
  opacity: 0.35; pointer-events: none; cursor: default;
}
.detail-nav-pos {
  font-family: var(--font-mono); font-size: 11px;
  color: var(--mute); font-weight: 600;
  letter-spacing: 0.4px; min-width: 52px; text-align: center;
}
/* Source badge — shows which list (Claude / ChatGPT / Gemini / MAGNA53 / All)
   the prev/next nav is walking. Click a SIP card on a specific tab → that
   tab's name appears here when you reach the detail page. */
.detail-nav-source {
  font-size: 10px; font-weight: 700; letter-spacing: 0.6px;
  text-transform: uppercase;
  padding: 4px 8px; border-radius: var(--r-sm);
  background: rgba(73,79,223,0.08); color: var(--primary);
  border: 1px solid rgba(73,79,223,0.2);
  margin-right: 4px;
}
.study-detail-date {
  font-family: var(--font-mono); font-size: 12px; color: var(--stone);
  font-weight: 500; letter-spacing: 0.3px;
}
/* Date pill in the Study-detail breadcrumb — fully custom calendar popup (no native
   <input type=date>). The native picker had two unsolvable problems: it briefly flashed
   the OS dark theme before our color-scheme applied, and the popup popup itself couldn't
   be fully styled to match our design system. The replacement is a button that opens our
   own .study-detail-cal-popup, which reuses the topbar calendar's .cal-day/.cal-grid
   styles for a cohesive look. */
.study-detail-date-btn {
  display: inline-flex; align-items: center; gap: 6px;
  font-family: var(--font-mono); font-size: 12px;
  font-weight: 500; letter-spacing: 0.3px;
  color: var(--stone);
  background: transparent; border: 1px solid transparent;
  border-radius: var(--r-sm);
  padding: 3px 8px; margin: -2px 0;
  cursor: pointer;
  transition: background 0.12s, border-color 0.12s, color 0.12s;
}
.study-detail-date-btn:hover { background: var(--canvas); border-color: var(--hairline); color: var(--ink); }
.study-detail-date-btn.open { background: var(--canvas); border-color: var(--primary); color: var(--ink); }
.study-detail-date-btn svg { width: 11px; height: 11px; opacity: 0.55; transition: opacity 0.12s; flex: 0 0 11px; }
.study-detail-date-btn:hover svg, .study-detail-date-btn.open svg { opacity: 1; }
body.readonly-mode .study-detail-date-btn { pointer-events: none; opacity: 0.6; }
/* Custom calendar popup — fixed position so it escapes any ancestor stacking context.
   Reuses the topbar calendar's .cal-header / .cal-grid / .cal-day rules (defined further
   down in this file) for a single source of truth on the calendar's visual language. */
.study-detail-cal-popup {
  position: fixed; z-index: 10000;
  background: var(--canvas); border: 1px solid var(--hairline);
  border-radius: var(--r-md); padding: 16px; width: 280px;
  box-shadow: 0 12px 32px -6px rgba(0,0,0,0.15);
  display: none;
  font-family: var(--font-body);
}
.study-detail-cal-popup.open { display: block; }
/* "Today" cell — subtle ring around today's date for orientation. Doesn't conflict with
   .active (currently-selected date gets the solid purple fill) or .has-data (researched
   dates get the soft purple tint background). */
.study-detail-cal-popup .cal-day.today:not(.active) {
  box-shadow: inset 0 0 0 1px var(--primary);
}
/* "Future" cells — slightly muted but still clickable (user might want to pre-create a
   study for an upcoming earnings event). */
.study-detail-cal-popup .cal-day.future { color: var(--stone); opacity: 0.55; }
.study-detail-cal-popup .cal-day.future:hover { opacity: 1; }

/* Research-dates chip — shows next to the date input when a study has 2+ dated snapshots.
   Clicking opens a small popup of all researched dates with a 1-line catalyst preview, so
   the user can jump between (e.g.) CRCL @ 5/15 ↔ CRCL @ 4/30 without manually typing dates. */
.research-dates-chip {
  display: inline-flex; align-items: center; gap: 4px;
  margin-left: 6px; padding: 3px 8px;
  background: var(--surface-soft); color: var(--mute);
  border: 1px solid var(--hairline); border-radius: var(--r-pill);
  font-family: var(--font-mono); font-size: 11px; font-weight: 600;
  cursor: pointer; transition: background 0.12s, color 0.12s, border-color 0.12s;
}
.research-dates-chip:hover { background: var(--ink); color: #fff; border-color: var(--ink); }
.research-dates-chip[aria-expanded="true"] { background: var(--primary); color: #fff; border-color: var(--primary); }
.research-dates-chip svg { opacity: 0.7; }
.research-dates-chip:hover svg, .research-dates-chip[aria-expanded="true"] svg { opacity: 1; }

/* position:fixed so the popup escapes every ancestor stacking context (the study-detail
   page sits inside #app which sits below nav.topbar at z-index 5000 — without fixed the
   popup got trapped under the topbar). z-index 10000 keeps it above the topbar AND below
   the image lightbox (99999). */
.research-dates-popup {
  position: fixed; z-index: 10000;
  background: var(--canvas); border: 1px solid var(--hairline);
  border-radius: var(--r-md); padding: 6px;
  min-width: 280px; max-width: 360px;
  box-shadow: 0 12px 32px -6px rgba(0,0,0,0.15);
  display: none;
  /* overflow: hidden trims any child that would extend past the rounded edge — the
     delete button at the right side of each row would otherwise poke past the popup
     when its hover/icon-padding stacked beyond the inner content width. */
  overflow: hidden; box-sizing: border-box;
}
.research-dates-popup.open { display: block; }
.research-date-item {
  display: flex; align-items: baseline; gap: 12px;
  width: 100%; padding: 8px 12px;
  background: transparent; border: none; border-radius: var(--r-sm);
  text-align: left; cursor: pointer; font-family: var(--font-body);
  color: var(--ink); transition: background 0.10s;
}
.research-date-item:hover { background: var(--surface-soft); }
.research-date-item.active { background: rgba(73, 79, 223, 0.10); color: var(--primary-deep); }
.research-date-item .rd-date {
  font-family: var(--font-mono); font-size: 12px; font-weight: 700;
  flex: 0 0 auto; letter-spacing: 0.3px;
}
.research-date-item .rd-preview {
  font-size: 11px; color: var(--stone); flex: 1 1 auto;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.research-date-item .rd-preview.rd-blank { color: var(--stone); opacity: 0.6; font-style: italic; }
/* Per-date row: wraps the selection button + the delete button. Hovering the row reveals
   the delete on the right; non-hover state hides it to keep the popup clean. */
.research-date-row {
  display: flex; align-items: stretch;
  border-radius: var(--r-sm);
  transition: background 0.10s;
  /* Row spans the popup's inner content (popup padding: 6px). min-width: 0 lets the
     flex children shrink past their min-content size if the catalyst preview is long. */
  min-width: 0;
}
.research-date-row .research-date-item {
  flex: 1 1 auto; border-radius: 0;
  /* Trim the right padding when the row has a delete button next to it so the catalyst
     text and the trash icon can comfortably share the row width without overflow. */
  padding-right: 4px; min-width: 0;
}
.research-date-row.active { background: rgba(73, 79, 223, 0.10); }
.research-date-row.active .research-date-item { background: transparent; color: var(--primary-deep); }
.research-date-del {
  flex: 0 0 26px;
  display: flex; align-items: center; justify-content: center;
  width: 26px; height: 26px; margin: auto 4px auto 0;   /* vertically center, hug right edge with small breather */
  padding: 0;
  background: transparent; border: none; cursor: pointer;
  color: var(--stone); opacity: 0; transition: opacity 0.12s, color 0.12s, background 0.12s;
  border-radius: var(--r-sm);
}
.research-date-row:hover .research-date-del { opacity: 1; }
.research-date-del:hover { color: var(--neg); background: rgba(226,59,74,0.10); }
body.readonly-mode .research-date-del { display: none !important; }
body.readonly-mode .research-dates-chip { pointer-events: none; opacity: 0.5; }
body.readonly-mode .study-delete-outer { display: none !important; }

/* Custom catalyst types — Notion-style multi-select pills */
.catalyst-types-row { display: inline-flex; gap: 4px; flex-wrap: wrap; align-items: center; }
/* Catalyst pills — match the SIP-page .tag-earnings aesthetic: bold body-font text on a
   solid tinted background, no border, low text-transform so the label reads naturally.
   Padding split: 4px 4px 4px 11px so the inline X stays balanced when present. */
.catalyst-type-pill {
  display: inline-flex; align-items: center; gap: 4px; padding: 4px 4px 4px 11px;
  font-size: 11px; font-weight: 700; border-radius: var(--r-pill);
  font-family: var(--font-body); letter-spacing: 0.2px;
  background: var(--surface-soft); color: var(--ink); border: none;
  transition: filter 0.12s;
}
.catalyst-type-pill[data-action="edit-cat-type"] { cursor: pointer; }
.catalyst-type-pill[data-action="edit-cat-type"]:hover { filter: brightness(0.95); }
body.dark .catalyst-type-pill[data-action="edit-cat-type"]:hover { filter: brightness(1.15); }
.catalyst-type-pill .pill-label { display: inline-block; }
.catalyst-type-pill .pill-x {
  background: rgba(0,0,0,0.06); border: none; cursor: pointer;
  width: 16px; height: 16px; padding: 0;
  display: inline-flex; align-items: center; justify-content: center;
  font-size: 14px; color: var(--mute); border-radius: 50%; line-height: 1;
  margin-left: 2px;
  transition: background 0.12s, color 0.12s;
}
.catalyst-type-pill .pill-x:hover { color: #fff; background: var(--neg); }
body.dark .catalyst-type-pill .pill-x { background: rgba(255,255,255,0.08); }
.catalyst-type-add {
  display: inline-flex; align-items: center; gap: 4px; padding: 3px 10px;
  font-size: 12px; font-weight: 600; cursor: pointer;
  border-radius: var(--r-pill); background: transparent; border: 1px dashed var(--hairline);
  color: var(--mute); font-family: var(--font-body);
}
.catalyst-type-add:hover { color: var(--primary); border-color: var(--primary); }

/* Catalyst-type palette — solid pastel tint + bold deep-tone text. Selectors are compound
   (.catalyst-type-pill.cat-type-*) to beat `.tag`'s base background/color rules, which are
   declared later in the file with equal single-class specificity. Without the compound
   selector .tag wins via cascade order and all the pills render grey. */
.catalyst-type-pill.cat-type-earnings      { background: rgba(73, 79, 223, 0.14);  color: var(--primary-deep); }
.catalyst-type-pill.cat-type-momentum      { background: rgba(255, 178, 30, 0.18); color: #8a5800; }
.catalyst-type-pill.cat-type-fda           { background: rgba(0, 168, 126, 0.16);  color: #008060; }
.catalyst-type-pill.cat-type-ma            { background: rgba(226, 59, 74, 0.14);  color: #b03040; }
.catalyst-type-pill.cat-type-contract      { background: rgba(94, 158, 214, 0.18); color: #1e5d8e; }
.catalyst-type-pill.cat-type-technical     { background: rgba(160, 100, 220, 0.16);color: #5928a3; }
.catalyst-type-pill.cat-type-fbo           { background: rgba(255, 105, 100, 0.16);color: #b53b3b; }
.catalyst-type-pill.cat-type-short-squeeze { background: rgba(255, 140, 0, 0.18);  color: #8a4500; }
.catalyst-type-pill.cat-type-sips          { background: rgba(38, 165, 198, 0.18); color: #0e6e89; }
.catalyst-type-pill.cat-type-ep            { background: rgba(228, 90, 170, 0.16); color: #a8336d; }
.catalyst-type-pill.cat-type-dep           { background: rgba(160, 130, 95, 0.18); color: #6b4e23; }
body.dark .catalyst-type-pill.cat-type-earnings      { color: #a5a9ff; }
body.dark .catalyst-type-pill.cat-type-momentum,
body.dark .catalyst-type-pill.cat-type-short-squeeze { color: #ffce6a; }
body.dark .catalyst-type-pill.cat-type-fda           { color: #56e4b3; }
body.dark .catalyst-type-pill.cat-type-ma,
body.dark .catalyst-type-pill.cat-type-fbo           { color: #ff9a96; }
body.dark .catalyst-type-pill.cat-type-contract      { color: #6dc0ff; }
body.dark .catalyst-type-pill.cat-type-technical     { color: #c7a4ff; }
body.dark .catalyst-type-pill.cat-type-sips          { color: #7ed3ec; }
body.dark .catalyst-type-pill.cat-type-ep            { color: #ff9bcd; }
body.dark .catalyst-type-pill.cat-type-dep           { color: #d9bf94; }

/* Multi-select popup (Notion-style) */
.catalyst-type-popup {
  position: absolute; top: calc(100% + 8px); left: 0; z-index: 1500;
  background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-md);
  box-shadow: 0 14px 40px -10px rgba(15,15,25,0.18);
  width: 240px; padding: 8px; font-family: var(--font-body);
}
.catalyst-type-popup input.cat-search {
  width: 100%; padding: 6px 10px; border-radius: var(--r-sm);
  border: 1px solid var(--hairline); background: var(--canvas); color: var(--ink);
  font-size: 13px; outline: none; margin-bottom: 6px;
}
.catalyst-type-popup input.cat-search:focus { border-color: var(--primary); }
.catalyst-type-popup .cat-option {
  display: flex; align-items: center; gap: 8px;
  padding: 6px 10px; cursor: pointer; border-radius: var(--r-sm);
  font-size: 13px; color: var(--ink);
}
.catalyst-type-popup .cat-option:hover { background: var(--surface-soft); }
.catalyst-type-popup .cat-option.selected::after { content: '✓'; margin-left: auto; color: var(--pos); padding-left: 4px; }
/* × on every option (preset or custom) — clicking forgets the type from the dropdown list.
   Always visible (not hover-only) so it's discoverable. */
.catalyst-type-popup .cat-option { padding-right: 6px; }
.catalyst-type-popup .cat-forget-x {
  margin-left: auto; width: 22px; height: 22px; padding: 0;
  display: inline-flex; align-items: center; justify-content: center;
  background: transparent; border: 1px solid transparent; cursor: pointer;
  color: var(--stone); font-size: 14px; line-height: 1;
  border-radius: 50%; opacity: 0.65;
  transition: opacity 0.12s, color 0.12s, background 0.12s, border-color 0.12s;
}
.catalyst-type-popup .cat-option:hover .cat-forget-x { opacity: 1; }
.catalyst-type-popup .cat-forget-x:hover {
  color: #fff; background: var(--neg); border-color: var(--neg); opacity: 1;
}
.catalyst-type-popup .cat-option.selected .cat-forget-x { display: none; }
.catalyst-type-popup .cat-create {
  padding: 6px 10px; cursor: pointer; border-radius: var(--r-sm);
  font-size: 12px; color: var(--primary); font-weight: 600;
  border-top: 1px solid var(--hairline-soft); margin-top: 4px; padding-top: 8px;
}
.catalyst-type-popup .cat-create:hover { background: rgba(73,79,223,0.06); }
.catalyst-type-popup .cat-popup-foot { border-top: 1px solid var(--hairline-soft); margin-top: 6px; padding-top: 6px; }
.catalyst-type-popup .cat-reset {
  width: 100%; padding: 6px 10px; cursor: pointer;
  background: transparent; border: 1px solid transparent; border-radius: var(--r-sm);
  color: var(--mute); font-size: 12px; font-weight: 600; font-family: var(--font-body);
  text-align: left;
}
.catalyst-type-popup .cat-reset:hover { color: var(--neg); background: rgba(226,59,74,0.06); border-color: rgba(226,59,74,0.30); }

/* Quarter switcher (on the study detail page, above the MS table) */
.quarter-switcher-row {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  margin-bottom: 8px; font-family: var(--font-body); font-size: 12px;
}
.quarter-switcher-row .qs-label { color: var(--mute); font-weight: 600; }
.quarter-switcher-row select.qs-select {
  padding: 4px 8px; border-radius: var(--r-sm);
  border: 1px solid var(--hairline); background: var(--canvas); color: var(--ink);
  font-family: var(--font-mono); font-size: 12px; font-weight: 600; cursor: pointer;
}
.quarter-switcher-row select.qs-select:focus { outline: none; border-color: var(--primary); }
.quarter-switcher-row .qs-hint { font-size: 11px; color: var(--stone); margin-left: auto; }

/* Study detail re-uses .stock-header from the original stock detail page. The only addition
   is the .stock-header-trade pill row (defined above) and per-section X (below). */

/* Trade pills — small inline pills in the stock-header row (Gain / Stop). Clickable to open OHLCV popup. */
.stock-header-trade { margin-top: 4px; }
.trade-pill { cursor: pointer; }
.trade-pill:hover { box-shadow: 0 0 0 2px rgba(73, 79, 223, 0.12); }
.trade-pill span { font-family: var(--font-mono); margin-left: 6px; font-weight: 700; }

/* Section X — appears top-right of each .study-section card on hover */
.study-section { position: relative; }
.section-x {
  position: absolute; top: 14px; right: 16px;
  width: 24px; height: 24px; padding: 0;
  display: inline-flex; align-items: center; justify-content: center;
  background: transparent; border: 1px solid transparent; border-radius: 50%;
  color: var(--mute); font-size: 14px; cursor: pointer; opacity: 0;
  transition: opacity 0.12s, color 0.12s, background 0.12s, border-color 0.12s;
  z-index: 3;
}
.study-section:hover .section-x { opacity: 1; }
.section-x:hover { color: var(--neg); background: rgba(226,59,74,0.10); border-color: rgba(226,59,74,0.30); }

/* Right-click context menu for restoring hidden sections */
.study-ctx-menu {
  position: fixed; min-width: 200px;
  background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-md);
  box-shadow: 0 24px 48px -8px rgba(0, 0, 0, 0.18);
  padding: 6px; z-index: 9999;
  font-family: var(--font-body); font-size: 13px;
}
.study-ctx-menu-title { padding: 8px 12px 6px; font-size: 11px; color: var(--stone); text-transform: uppercase; letter-spacing: 0.4px; font-weight: 700; }
.study-ctx-menu-item {
  display: block; width: 100%; padding: 8px 12px;
  background: transparent; border: none; text-align: left;
  color: var(--ink); cursor: pointer; border-radius: var(--r-sm);
}
.study-ctx-menu-item:hover { background: var(--surface-soft); color: var(--primary); }

/* OHLCV popup modal — opens on metric chip click. Centered, click-outside dismisses. */
.ohlcv-modal-overlay {
  position: fixed; inset: 0; background: rgba(0, 0, 0, 0.40);
  display: flex; align-items: center; justify-content: center;
  z-index: 9999; opacity: 0; transition: opacity 160ms ease-out;
  cursor: pointer;
}
.ohlcv-modal-overlay.show { opacity: 1; }
.ohlcv-modal {
  background: var(--canvas); border-radius: var(--r-lg);
  padding: 0; min-width: 360px; max-width: 92vw;
  box-shadow: 0 32px 80px -16px rgba(0,0,0,0.30);
  cursor: default;
  transform: scale(0.96); transition: transform 180ms cubic-bezier(0.16, 1, 0.3, 1);
}
.ohlcv-modal-overlay.show .ohlcv-modal { transform: scale(1); }
.ohlcv-modal-head {
  display: flex; justify-content: space-between; align-items: center;
  padding: 18px 22px; border-bottom: 1px solid var(--hairline);
}
.ohlcv-modal-head h3 { margin: 0; font-family: var(--font-display); font-size: 16px; }
.ohlcv-modal-close {
  width: 30px; height: 30px; padding: 0;
  display: inline-flex; align-items: center; justify-content: center;
  background: transparent; border: none; color: var(--mute);
  font-size: 22px; cursor: pointer; border-radius: 50%;
}
.ohlcv-modal-close:hover { background: var(--surface-soft); color: var(--ink); }
.ohlcv-modal-body {
  display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px;
  padding: 22px;
}
.ohlcv-modal-body .study-ohlcv-field input {
  padding: 8px 12px; font-size: 14px;
}
.ohlcv-modal-foot {
  padding: 14px 22px; border-top: 1px solid var(--hairline);
  display: flex; justify-content: flex-end;
}
/* Long/Short direction toggle at top of OHLCV modal — drives Gain/Stop column anchors. */
.ohlcv-direction-row {
  display: flex; align-items: center; gap: 12px;
  padding: 16px 22px 4px;
}
.ohlcv-direction-label {
  font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.6px;
  color: var(--mute);
}
.ohlcv-direction-toggle {
  display: inline-flex; gap: 4px; padding: 3px;
  background: var(--surface-soft); border-radius: var(--r-pill);
}
.ohlcv-direction-toggle .dir-btn {
  padding: 5px 14px; border: none; cursor: pointer;
  background: transparent; color: var(--mute);
  font-size: 12px; font-weight: 700; font-family: var(--font-body); letter-spacing: 0.3px;
  border-radius: var(--r-pill);
  transition: background 0.12s, color 0.12s, box-shadow 0.12s;
}
.ohlcv-direction-toggle .dir-btn:hover { color: var(--ink); }
.ohlcv-direction-toggle .dir-btn.active { background: var(--canvas); color: var(--ink); box-shadow: 0 1px 4px rgba(15,15,25,0.06); }
.ohlcv-direction-toggle .dir-btn[data-direction="long"].active  { color: var(--pos); }
.ohlcv-direction-toggle .dir-btn[data-direction="short"].active { color: var(--neg); }

/* Header chg readout — gap + move stacked vertically (one line each), vol on its own line.
   Label stays muted/grey; the % value picks up green/red from the row's pos/neg class.
   !important on the value-colour rules so .chg or .stock-header text-color overrides can't
   beat them (this trapped the colour before — gap stayed grey when it should have been red). */
.chg-readout { display: flex; flex-direction: column; gap: 4px; align-items: flex-end; font-family: var(--font-mono); margin: 4px 0 2px; }
.chg-cell {
  font-size: 13px; font-weight: 600; letter-spacing: 0.2px;
  display: inline-flex; align-items: baseline; gap: 6px;
}
.chg-cell .chg-label {
  color: var(--mute) !important; font-weight: 500; font-size: 10px;
  text-transform: uppercase; letter-spacing: 0.6px;
}
.chg-cell .gap-pct, .chg-cell .move-pct, .chg-cell .day-pct {
  font-family: var(--font-mono); font-weight: 700; font-size: 14px;
  color: var(--mute);   /* fallback when value is null / no pos/neg class */
}
.chg-cell.pos .gap-pct, .chg-cell.pos .move-pct, .chg-cell.pos .day-pct { color: var(--pos) !important; }
.chg-cell.neg .gap-pct, .chg-cell.neg .move-pct, .chg-cell.neg .day-pct { color: var(--neg) !important; }
/* Vol readout — matches gap/move/day visual hierarchy (uppercase muted label + bold ink value).
   !important on label/value colours so nothing in the surrounding .stock-header / .vol-editable
   inheritance chain can override them. */
.vol-readout {
  font-family: var(--font-mono); margin-top: 2px;
  display: inline-flex; align-items: baseline; gap: 6px; justify-content: flex-end;
  color: var(--ink);
}
.vol-readout .vol-label, .vol-readout .chg-label {
  color: var(--mute) !important; font-weight: 500; font-size: 10px;
  text-transform: uppercase; letter-spacing: 0.6px;
}
.vol-readout .vol-editable { color: var(--ink); }
.vol-readout .vol-editable .vol-text {
  font-weight: 700 !important; font-size: 14px !important; color: var(--ink) !important;
}

/* Trade pills (LONG/SHORT, Gain, Stop) — buttons that need to LOOK identical to the
   surrounding span-based .stat-tag pills. Kill the UA <button> defaults: border, native
   font, focus outline, etc. Match .stock-header-tags .stat-tag's 11px / mono / 4×10 / 600. */
button.trade-pill {
  border: none !important;           /* nukes the ~2px UA default border */
  outline: none;
  font-family: var(--font-mono) !important;
  font-size: 11px !important;
  padding: 4px 10px !important;
  font-weight: 600;
  letter-spacing: 0.1px;
  text-transform: none;
  cursor: pointer;
  line-height: 1.4;
  border-radius: var(--r-pill);
}
button.trade-pill:focus-visible { box-shadow: 0 0 0 2px rgba(73,79,223,0.30); }
/* Gain / Stop pos/neg tints inherit from .stat-tag.pos / .stat-tag.neg via the markup —
   nothing more to add for them, they already match Short Float / EPS Surp etc. */
/* Direction pill (LONG / SHORT) — solid green/red tint backgrounds (stronger than other pills)
   so the trade direction reads at a glance. Bold uppercase. */
.trade-pill.direction-pill { font-weight: 700; letter-spacing: 0.6px; }
.trade-pill.direction-pill.pos { background: rgba(0, 168, 126, 0.22) !important; color: var(--pos) !important; }
.trade-pill.direction-pill.neg { background: rgba(226, 59, 74, 0.22) !important; color: var(--neg) !important; }
body.dark .trade-pill.direction-pill.pos { background: rgba(30, 200, 135, 0.20) !important; color: #56e4b3 !important; }
body.dark .trade-pill.direction-pill.neg { background: rgba(255, 84, 102, 0.22) !important; color: #ff9a96 !important; }

/* gap + move stack on preview cards — same vertical layout as detail-page header. */
.sip-card .sip-chg-row { display: flex; flex-direction: column; gap: 2px; align-items: flex-start; margin: 4px 0 10px; font-family: var(--font-mono); }
.sip-card .chg-cell { font-size: 12px; font-weight: 600; display: inline-flex; gap: 6px; align-items: baseline; }
.sip-card .chg-cell .chg-label { color: var(--mute) !important; font-weight: 500; font-size: 9px; text-transform: uppercase; letter-spacing: 0.6px; }
.sip-card .chg-cell .gap-pct, .sip-card .chg-cell .move-pct, .sip-card .chg-cell .day-pct { font-weight: 700; font-size: 13px; }
.sip-card .chg-cell.pos .gap-pct, .sip-card .chg-cell.pos .move-pct, .sip-card .chg-cell.pos .day-pct { color: var(--pos) !important; }
.sip-card .chg-cell.neg .gap-pct, .sip-card .chg-cell.neg .move-pct, .sip-card .chg-cell.neg .day-pct { color: var(--neg) !important; }

/* Editable MS table — cells become flat-styled inputs that look like cells until focused.
   text-align: right + tabular-nums right-aligns numbers cleanly across cells.
   We hide the browser-default number-input spinner buttons (-webkit-spin / -moz appearance)
   so the right edge is flush — without this, the spinner eats ~12px on the right and
   shorter numbers like "1.53" look indented vs longer ones like "10270". */
.ms-table-editable .ms-cell-input {
  width: 100%; min-width: 0;
  padding: 2px 6px; font-family: var(--font-mono); font-variant-numeric: tabular-nums;
  font-size: 12px; text-align: right;
  background: transparent; color: inherit;
  border: 1px solid transparent; border-radius: var(--r-sm);
  outline: none;
  -moz-appearance: textfield;
  appearance: textfield;
}
.ms-table-editable .ms-cell-input::-webkit-outer-spin-button,
.ms-table-editable .ms-cell-input::-webkit-inner-spin-button {
  -webkit-appearance: none; margin: 0;
}
.ms-table-editable .ms-cell-input:hover { background: var(--canvas); border-color: var(--hairline); }
.ms-table-editable .ms-cell-input:focus { background: var(--canvas); border-color: var(--primary); }
.ms-table-editable .ms-estimate .ms-cell-input { color: var(--mute); }
/* Computed YoY/Surprise cells (td[data-computed]) inherit .ms-table td's text-align:right
   but the inner <span class="pos/neg"> has its own background pill — keep that flush right
   too by setting a small right padding on the span itself. */
.ms-table-editable td[data-computed] { text-align: right; padding-right: 8px !important; }
.ms-table-editable td[data-computed] > span { display: inline-block; min-width: 3.5em; text-align: right; }

/* Notion-style rich notes — contenteditable with inline image embeds */
.study-notes-rich {
  min-height: 200px; padding: 16px 18px;
  border: 1px solid var(--hairline); border-radius: var(--r-sm);
  background: var(--canvas); color: var(--ink); font-family: var(--font-body);
  font-size: 14px; line-height: 1.7;
  transition: border-color 0.12s;
}
.study-notes-rich:focus { outline: none; border-color: var(--primary); }
.study-notes-rich.drag-over { border-color: var(--primary); border-style: dashed; background: rgba(73, 79, 223, 0.04); }
.study-notes-rich:empty:before { content: attr(data-placeholder); color: var(--stone); pointer-events: none; }
.study-notes-rich img {
  max-width: 100%; height: auto;
  border-radius: var(--r-sm); display: block;
  background: var(--surface-soft);
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.06);
  transition: transform 0.15s;
}
.study-notes-rich img:hover { transform: scale(1.005); }
.study-notes-rich p { margin: 0 0 12px; }
.study-notes-rich p:last-child { margin-bottom: 0; }
/* Inline image wrap — positions the delete X in the top-right corner on hover */
.notes-img-wrap {
  display: inline-block; position: relative; margin: 12px 0;
  max-width: 100%;
}
.notes-img-wrap img { margin: 0; }
.notes-img-del {
  position: absolute; top: 6px; right: 6px;
  width: 24px; height: 24px; padding: 0;
  display: inline-flex; align-items: center; justify-content: center;
  background: rgba(25, 28, 31, 0.85); color: #fff;
  border: none; border-radius: 50%; font-size: 16px; line-height: 1;
  cursor: pointer; opacity: 0;
  transition: opacity 0.12s, background 0.12s;
}
.notes-img-wrap:hover .notes-img-del { opacity: 1; }
.notes-img-del:hover { background: var(--neg); }
.cal-btn svg { width: 13px; height: 13px; }
.cal-popup { position: fixed; top: 0; left: 0; background: var(--canvas); border-radius: var(--r-md); padding: 16px; width: 280px; z-index: 9999; box-shadow: 0 24px 64px -12px rgba(0,0,0,0.25); border: 1px solid var(--hairline); display: none; }
.cal-popup.open { display: block; }
.cal-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
.cal-header .month-label { font-family: var(--font-display); font-weight: 600; font-size: 16px; }
.cal-nav-btn { width: 28px; height: 28px; border: none; background: var(--surface-soft); border-radius: var(--r-pill); cursor: pointer; font-size: 14px; }
.cal-nav-btn:hover { background: var(--hairline); }
.cal-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 2px; }
.cal-grid .cal-dow { font-size: 10px; color: var(--stone); text-transform: uppercase; font-weight: 600; text-align: center; padding: 6px 0; }
.cal-day { text-align: center; padding: 8px 0; font-size: 13px; border-radius: var(--r-sm); cursor: pointer; color: var(--ink); font-family: var(--font-body); border: none; background: transparent; }
.cal-day.outside { color: var(--faint); }
.cal-day.has-data { background: rgba(73,79,223,0.08); color: var(--primary); font-weight: 600; }
.cal-day.has-data:hover { background: rgba(73,79,223,0.18); }
.cal-day.active { background: var(--primary); color: #ffffff; font-weight: 600; }
.cal-day.no-data { color: var(--stone); cursor: not-allowed; }
/* Weekends — markets closed, render grayed-out and disable interaction. Applied
   to both the topbar calendar (date pill in nav) and the study-detail calendar. */
.cal-day.weekend { color: var(--stone); cursor: not-allowed; opacity: 0.35; }
.cal-day.weekend:hover { background: transparent; transform: none; }
/* Sa/Su column headers also grayed for visual consistency. */
.cal-dow.weekend { color: var(--stone); opacity: 0.55; }
main { padding: 32px; max-width: 1280px; margin: 0 auto; background: var(--surface-soft); min-height: calc(100vh - 60px); }
@media (max-width: 900px) { main { padding: 20px 16px; } }
body { background: var(--surface-soft); }
nav.topbar, header { background: var(--canvas); }
.warning-banner { max-width: 1280px; margin: 16px auto 0; }
.page-title { font-family: var(--font-display); font-size: 28px; font-weight: 600; margin: 0 0 6px; letter-spacing: -0.5px; color: var(--ink); }
.page-sub { font-size: 14px; color: var(--mute); margin-bottom: 20px; }
.subtabs { display: flex; gap: var(--s-sm); margin: 16px 0 20px; align-items: center; }
.subtab { padding: 10px 20px; cursor: pointer; background: var(--canvas); border: 1px solid var(--hairline); font-weight: 600; color: var(--mute); font-size: 14px; border-radius: var(--r-pill); user-select: none; font-family: var(--font-body); transition: all 0.12s; }
.subtab:hover { color: var(--ink); border-color: var(--ink); }
.subtab.active { background: var(--ink); color: #ffffff; border-color: var(--ink); }
.subtab-hint { font-size: 13px; color: var(--mute); margin-left: 4px; }
/* Mismatch-filter toggle (Claude tab toolbar) — pill button. ON state = filled. */
.mismatch-toggle {
  margin-left: auto; padding: 6px 14px; border-radius: var(--r-pill);
  background: var(--canvas); border: 1px solid var(--hairline); color: var(--mute);
  font-size: 12px; font-weight: 600; cursor: pointer; font-family: var(--font-body);
  transition: background 0.12s, color 0.12s, border-color 0.12s;
}
.mismatch-toggle:hover { color: var(--ink); border-color: var(--ink); }
.mismatch-toggle.on { background: var(--ink); color: #ffffff; border-color: var(--ink); }
/* Direction-mismatch banner on a Claude pick card */
.dir-mismatch-banner {
  margin: 8px 0 10px; padding: 8px 12px;
  background: rgba(226, 59, 74, 0.08); color: var(--neg);
  border-left: 3px solid var(--neg); border-radius: var(--r-sm);
  font-size: 12px; font-weight: 500;
}
.sip-card.dir-mismatch { border-color: rgba(226, 59, 74, 0.30); }
.panel { background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-lg); padding: 0; overflow: hidden; }
.panel + .panel { margin-top: 16px; }
.panel-header { padding: 14px 20px; font-family: var(--font-display); font-size: 14px; font-weight: 600; color: var(--ink); background: var(--surface-soft); border-bottom: 1px solid var(--hairline); }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th { background: var(--canvas); padding: 14px 14px; text-align: left; border-bottom: 1px solid var(--hairline); cursor: pointer; user-select: none; font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: 0.6px; color: var(--stone); font-family: var(--font-body); }
th:hover { color: var(--ink); }
th.sorted-asc::after { content: " \25B2"; color: var(--primary); }
th.sorted-desc::after { content: " \25BC"; color: var(--primary); }
td { padding: 12px 14px; border-bottom: 1px solid var(--hairline-soft); vertical-align: middle; color: var(--body); }
tr:hover { background: var(--surface-soft); }
td.sym { font-weight: 600; }
td.sym a { color: var(--ink); text-decoration: none; font-family: var(--font-mono); padding: 3px 8px; border-radius: var(--r-sm); font-weight: 700; font-size: 13px; }
td.sym a:hover { background: var(--primary); color: #ffffff; }
td.num { text-align: right; font-family: var(--font-mono); font-variant-numeric: tabular-nums; font-size: 13px; }
.pos { color: var(--pos); font-weight: 600; }
.neg { color: var(--neg); font-weight: 600; }
.dot { display: inline-block; width: 8px; height: 8px; border-radius: var(--r-pill); vertical-align: middle; }
.dot-up { background: var(--pos); }
.dot-down { background: var(--neg); }
.tag { display: inline-block; padding: 4px 12px; border-radius: var(--r-pill); font-size: 11px; font-weight: 700; background: var(--surface-soft); color: var(--mute); letter-spacing: 0.2px; text-transform: lowercase; font-family: var(--font-body); }
.tag-earnings  { background: rgba(73, 79, 223, 0.10); color: var(--primary-deep); }
.tag-analyst   { background: var(--primary); color: #ffffff; }
.tag-news      { background: rgba(0, 168, 126, 0.12); color: var(--accent-teal); }
.tag-ma        { background: rgba(236, 126, 0, 0.12); color: var(--accent-warning); }
.tag-fda       { background: rgba(66, 134, 25, 0.12); color: var(--accent-light-green); }
.tag-contract  { background: rgba(0, 123, 194, 0.12); color: var(--accent-light-blue); }
.tag-momentum  { background: var(--surface-soft); color: var(--stone); }
.scanx-section { background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-lg); padding: 24px 28px; margin-bottom: 16px; }
.scanx-section h2 { font-family: var(--font-display); font-size: 20px; font-weight: 600; margin: 0 0 16px; padding-bottom: 12px; border-bottom: 1px solid var(--hairline); display: flex; align-items: center; gap: 12px; letter-spacing: -0.2px; }
.scanx-section h3 { font-family: var(--font-body); font-size: 11px; margin: 20px 0 10px; font-weight: 700; color: var(--stone); text-transform: uppercase; letter-spacing: 0.8px; }
.scanx-inline { line-height: 2.2; font-size: 15px; color: var(--body); }
.scanx-list { list-style: none; padding: 0; margin: 0; line-height: 1.9; }
.scanx-list li { padding: 4px 0; border-bottom: 1px dotted var(--hairline); font-size: 14px; color: var(--body); }
.scanx-list li:last-child { border-bottom: none; }
.scanx-entry {
  display: inline-flex; align-items: baseline; gap: 6px;
  padding: 3px 8px; border-radius: var(--r-sm);
  text-decoration: none; cursor: pointer;
  transition: background 0.12s;
}
.scanx-list .scanx-entry { display: inline; padding: 4px 6px; }
.scanx-entry:hover { background: var(--surface-soft); }
.scanx-entry .scanx-sym { font-family: var(--font-mono); font-weight: 700; color: var(--ink); }
.scanx-entry .scanx-pct { font-family: var(--font-mono); font-weight: 600; }
.scanx-entry .scanx-pct.pos { color: var(--pos); }
.scanx-entry .scanx-pct.neg { color: var(--neg); }
.scanx-entry .scanx-cat { color: var(--mute); font-weight: 400; }
.scanx-entry .scanx-yoy { font-family: var(--font-mono); font-size: 12px; font-weight: 600; margin-left: 2px; }
.scanx-entry .scanx-yoy.pos { color: var(--pos); }
.scanx-entry .scanx-yoy.neg { color: var(--neg); }
/* Earnings-reaction enriched rows — one card per ticker showing YoY + Surprise metrics inline. */
.scanx-earnings-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 8px; margin: 4px 0 8px;
}
.scanx-earnings-row {
  display: flex; flex-direction: column; gap: 6px;
  padding: 10px 14px; border-radius: var(--r-md);
  background: var(--surface-soft); border: 1px solid var(--hairline-soft);
  text-decoration: none; color: inherit; transition: background 140ms ease, border-color 140ms ease;
}
.scanx-earnings-row:hover { background: var(--canvas); border-color: var(--primary); }
.scanx-earnings-head { display: flex; align-items: baseline; gap: 8px; }
.scanx-earnings-head .scanx-sym { font-size: 15px; }
.scanx-earnings-head .scanx-pct { font-size: 13px; }
.scanx-earnings-metrics { display: flex; flex-wrap: wrap; gap: 4px; }
.scanx-metric {
  display: inline-flex; flex-direction: column; align-items: flex-start;
  padding: 3px 8px; border-radius: var(--r-sm); background: var(--canvas);
  border: 1px solid var(--hairline-soft); min-width: 64px;
}
.scanx-metric-lbl { font-size: 9px; color: var(--stone); font-weight: 600; text-transform: uppercase; letter-spacing: 0.4px; }
.scanx-metric-val { font-family: var(--font-mono); font-size: 12px; font-weight: 700; }
.scanx-metric.pos .scanx-metric-val { color: var(--pos); }
.scanx-metric.neg .scanx-metric-val { color: var(--neg); }
.scanx-earnings-empty { color: var(--stone); font-size: 12px; font-style: italic; }
/* 財報日曆 — Earnings Calendar page. One card per day, mirrors .scanx-section. */
.page-title .material-symbols-outlined { font-size: 24px; vertical-align: -4px; margin-right: 8px; color: var(--primary); }
.earncal-list { display: flex; flex-direction: column; }
.earncal-day { background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-lg); padding: 20px 24px; margin-bottom: 14px; }
.earncal-day.today { border-color: var(--primary); box-shadow: 0 0 0 1px var(--primary) inset; }
.earncal-day-head { display: flex; align-items: center; gap: 10px; margin: 0 0 4px; padding-bottom: 10px; border-bottom: 1px solid var(--hairline); }
.earncal-date { font-family: var(--font-display); font-size: 16px; font-weight: 600; color: var(--ink); letter-spacing: -0.2px; }
.earncal-today-pill { background: var(--primary); color: #fff; }
.earncal-day h3 { font-family: var(--font-body); font-size: 11px; margin: 16px 0 8px; font-weight: 700; color: var(--stone); text-transform: uppercase; letter-spacing: 0.8px; }
.earncal-chips { display: flex; flex-wrap: wrap; gap: 8px; }
.earncal-chip {
  display: inline-flex; align-items: baseline; gap: 6px;
  padding: 6px 12px; border-radius: var(--r-md);
  background: var(--surface-soft); border: 1px solid var(--hairline-soft);
  text-decoration: none; color: inherit; font-size: 13px;
  transition: background 140ms ease, border-color 140ms ease;
}
.earncal-chip.clickable { cursor: pointer; }
.earncal-chip.clickable:hover { background: var(--canvas); border-color: var(--primary); }
.earncal-sym { font-family: var(--font-mono); font-weight: 700; color: var(--ink); }
.earncal-name { color: var(--mute); }
.earncal-mcap { font-family: var(--font-mono); color: var(--stone); font-size: 12px; }
.earncal-eps { color: var(--stone); font-size: 11px; }
/* Company logo <img> — used by earncal-chip, stock-header, sip-header (see logoImg() in JS).
   White backing + hairline so dark-background logos don't smear into the card; align-self
   covers the flex containers (baseline-aligned rows) it drops into so it doesn't sit low. */
.co-logo {
  display: inline-block; vertical-align: middle; align-self: center; flex-shrink: 0;
  border-radius: 5px; border: 1px solid var(--hairline-soft);
  background: #fff; padding: 2px; object-fit: contain;
}
.breadcrumb { font-size: 13px; margin-bottom: 14px; color: var(--mute); }
.breadcrumb a { color: var(--ink); text-decoration: none; font-weight: 500; }
.breadcrumb a:hover { color: var(--primary); }
.stock-header { background: var(--canvas); padding: 24px 28px; border: 1px solid var(--hairline); border-radius: var(--r-lg); margin-bottom: 16px; display: flex; align-items: center; gap: 20px; flex-wrap: wrap; }
.stock-header .sym-big { font-size: 40px; font-weight: 700; color: var(--ink); font-family: var(--font-mono); letter-spacing: -1px; }
.stock-header .name { font-size: 15px; color: var(--mute); font-weight: 500; }
.stock-header .price { font-size: 26px; font-weight: 700; font-family: var(--font-mono); }
.stock-header .chg { font-size: 14px; font-weight: 600; margin-top: 4px; }
.stock-header .chg.pos { color: var(--pos); }
.stock-header .chg.neg { color: var(--neg); }
.stock-card { background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-lg); padding: 24px 28px; margin-bottom: 16px; position: relative; }
.stock-card h3 { font-family: var(--font-display); font-size: 14px; margin: 0 0 14px; font-weight: 600; color: var(--ink); letter-spacing: -0.1px; }
.stock-card h3 .label-en { font-size: 12px; color: var(--stone); font-weight: 500; margin-left: 6px; }
.news-detail p { margin: 0 0 14px; line-height: 1.75; font-size: 15px; color: var(--body); }
.news-detail p:last-child { margin-bottom: 0; }
/* Editable variant inside Studies — same look as read-only but with focus state + placeholder */
/* News-detail source links — small pill row at the bottom of the news-detail card listing
   the original headline URLs that the /SIPs or /update-studies research consulted. Each pill
   opens in a new tab. Persisted to study.snapshot.sources (and news_detail.json) so the
   research's source-of-truth is always one click away. */
.news-detail-sources {
  display: flex; flex-wrap: wrap; gap: 6px;
  margin-top: 14px; padding-top: 12px;
  border-top: 1px dashed var(--hairline);
}
.news-detail-sources-label {
  font-size: 10px; font-weight: 700; color: var(--stone);
  text-transform: uppercase; letter-spacing: 0.8px;
  align-self: center; margin-right: 6px;
}
.news-source-link {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 3px 8px; font-size: 11px; font-weight: 500;
  background: var(--surface-soft); color: var(--mute);
  border-radius: var(--r-pill); text-decoration: none;
  font-family: var(--font-body); letter-spacing: 0.1px;
  transition: background 0.12s, color 0.12s;
}
.news-source-link:hover { background: var(--primary); color: #fff; }
.news-source-link .ext-icon {
  width: 9px; height: 9px; opacity: 0.6;
}
.news-source-link:hover .ext-icon { opacity: 1; }
.news-source-pub {
  font-family: var(--font-mono); font-size: 10px;
  color: var(--stone); margin-left: 4px;
}

.news-detail-edit {
  min-height: 60px; padding: 4px 0;
  outline: none; font-family: var(--font-body); font-size: 15px; line-height: 1.75; color: var(--body);
}
.news-detail-edit:focus { background: rgba(73,79,223,0.03); border-radius: var(--r-sm); padding: 8px 12px; margin: -8px -12px; }
.news-detail-edit:empty:before { content: attr(data-placeholder); color: var(--stone); pointer-events: none; font-style: italic; }
.news-detail-edit p { margin: 0 0 14px; line-height: 1.75; font-size: 15px; color: var(--body); }
.news-detail-edit p:last-child { margin-bottom: 0; }
/* Bold text inside the news body — used for emphasized facts the /update-studies skill
   writes via **markdown**. Both contexts (.news-detail in the /stock/ page and
   .news-detail-edit in study-detail) get the same treatment. */
.news-detail strong, .news-detail-edit strong { font-weight: 700; color: var(--ink); }
.news-detail b, .news-detail-edit b { font-weight: 700; color: var(--ink); }
/* Markdown blockquote — used by /update-studies for warnings like the rewind disclaimer
   (`> ⚠️ 表格中的 forward 4 季 estimates ...`). Subtle left-border + indent so it reads
   as a callout but doesn't compete with the body text. */
.news-detail .news-blockquote, .news-detail-edit .news-blockquote {
  margin: 0 0 14px; padding: 10px 14px;
  border-left: 3px solid var(--primary);
  background: rgba(73,79,223,0.05);
  border-radius: 0 var(--r-sm) var(--r-sm) 0;
  font-size: 13px; line-height: 1.65; color: var(--mute);
}
.news-detail .news-blockquote:last-child, .news-detail-edit .news-blockquote:last-child { margin-bottom: 0; }
.news-detail .news-blockquote strong, .news-detail-edit .news-blockquote strong { color: var(--ink); }
.news-detail-placeholder { color: var(--stone); font-style: italic; padding: 12px 0 0; font-size: 13px; }
.news-detail-meta {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 4px 10px; border-radius: var(--r-pill);
  background: var(--surface-soft); color: var(--mute);
  font-size: 12px; font-weight: 500; margin-bottom: 14px;
  font-family: var(--font-mono);
}
.news-detail-meta svg { width: 12px; height: 12px; }

/* 模型預測 card — s.modelPred injected post-build by model_predict.py */
.model-pred-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px; margin: 6px 0 10px;
}
.model-pred-grid > div {
  background: var(--surface-soft); border-radius: var(--r-card, 10px); padding: 10px 14px;
  display: flex; flex-direction: column; gap: 2px;
}
.mp-label { font-size: 11px; color: var(--mute); }
.mp-val { font-size: 18px; font-weight: 600; font-family: var(--font-mono); }
.model-pred-flag {
  display: flex; align-items: center; gap: 6px;
  font-size: 12.5px; color: var(--down, #e5484d); margin: 4px 0 6px; font-weight: 500;
}
.model-pred-flag .material-symbols-outlined { font-size: 16px; }
.model-pred-flag.flag-good { color: var(--up, #30a46c); }
.model-pred-qual {
  display: flex; align-items: flex-start; gap: 6px;
  font-size: 12.5px; color: var(--mute); margin-top: 6px; line-height: 1.5;
}
.model-pred-qual .material-symbols-outlined { font-size: 16px; margin-top: 1px; }
.model-pred-qual b { color: var(--text, inherit); font-weight: 600; }
.model-pred-note { font-size: 11px; color: var(--mute); }

/* 判讀 rows folded into News Detail (Sean verdict + Milan score) */
.nd-verdicts { margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--hairline); display: grid; gap: 8px; }
.nd-verdict { display: grid; grid-template-columns: 44px auto 1fr; align-items: baseline; gap: 10px; font-size: 13px; line-height: 1.5; }
.nd-who { font-size: 10px; letter-spacing: 0.8px; text-transform: uppercase; font-weight: 700; color: var(--mute); }
.nd-tag { font-size: 11px; font-weight: 700; color: var(--primary); border: 1px solid var(--primary); border-radius: var(--r-pill); padding: 1px 8px; white-space: nowrap; }
.nd-verdict .nd-tag:empty { display: none; }
.nd-txt { color: var(--ink); }
/* Sean 視角 card — independent of .news-detail's data source but reuses its markdown body
   styling (p/strong/blockquote) via the shared class. Only the header icon is card-specific. */
.material-symbols-outlined {
  font-family: 'Material Symbols Outlined'; font-weight: normal; font-style: normal;
  line-height: 1; letter-spacing: normal; text-transform: none; display: inline-block;
  white-space: nowrap; word-wrap: normal; direction: ltr;
  font-variation-settings: 'FILL' 0, 'wght' 400, 'GRAD' 0, 'opsz' 24;
}
.sean-analysis h3 .material-symbols-outlined { font-size: 17px; vertical-align: -3px; margin-right: 6px; color: var(--primary); }
.milan-analysis h3 .material-symbols-outlined { font-size: 17px; vertical-align: -3px; margin-right: 6px; color: var(--primary); }

/* Company News history (thefly-style) */
.news-history-card { background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-lg); margin-bottom: 16px; }
.news-history-header {
  display: flex; align-items: center; justify-content: space-between;
  padding: 18px 24px;
  border-bottom: 1px solid var(--hairline);
}
.news-history-header .title {
  display: flex; align-items: center; gap: 10px;
  font-family: var(--font-display);
  font-size: 16px; font-weight: 600; color: var(--ink);
}
.news-history-header .title .icon-box {
  width: 32px; height: 32px; border-radius: var(--r-sm);
  background: var(--yellow-light, #fff4c4); color: var(--accent-yellow);
  display: inline-flex; align-items: center; justify-content: center;
}
.news-history-header .expand-btn {
  padding: 6px 14px; background: var(--canvas);
  border: 1px dashed var(--hairline-strong); border-radius: var(--r-sm);
  font-size: 12px; font-weight: 500; cursor: pointer; color: var(--ink);
  display: inline-flex; align-items: center; gap: 6px;
}
.news-history-header .expand-btn:hover { background: var(--surface-soft); }
.news-history-list { max-height: 480px; overflow-y: auto; }
.news-history-group-label {
  padding: 14px 24px 8px; font-size: 13px;
  color: var(--mute); font-weight: 500;
  border-bottom: 1px solid var(--hairline-soft);
  background: var(--surface-soft);
}
.news-item {
  display: flex; gap: 12px; padding: 16px 24px;
  border-bottom: 1px solid var(--hairline-soft);
  cursor: pointer;
}
.news-item:last-child { border-bottom: none; }
.news-item:hover { background: var(--surface-soft); }
.news-item .news-icon {
  flex: 0 0 24px; width: 24px; height: 24px; border-radius: var(--r-sm);
  background: var(--primary); color: #fff;
  display: inline-flex; align-items: center; justify-content: center;
  margin-top: 1px;
}
.news-item .news-icon svg { width: 12px; height: 12px; }
.news-item .news-body { flex: 1 1 auto; }
.news-item .news-title {
  font-size: 15px; font-weight: 600; color: var(--ink);
  line-height: 1.4; margin-bottom: 6px;
}
.news-item .news-meta {
  display: flex; align-items: center; gap: 8px;
  font-size: 13px; color: var(--mute);
}
.news-item .news-meta .sym { color: var(--primary); font-weight: 600; }
.news-item .news-meta .sep { color: var(--faint); }
.news-item .news-meta .time { display: inline-flex; align-items: center; gap: 4px; }
.news-item .news-meta .time svg { width: 11px; height: 11px; opacity: 0.7; }
.news-item .news-expand { display: none; }   /* expand chevron retired — news-full always visible */
.news-item .news-full {
  margin-top: 10px; font-size: 14px; color: var(--body);
  line-height: 1.65; display: block;
}
.news-history-empty {
  padding: 40px 24px; text-align: center; color: var(--stone);
  font-size: 14px;
}
.yoy-block { background: var(--canvas); color: var(--ink); padding: 18px 22px; font-family: var(--font-mono); font-size: 14px; white-space: pre; line-height: 1.85; border-radius: var(--r-md); border: 1px solid var(--hairline); font-weight: 500; }
.yoy-hint { font-size: 12px; color: var(--mute); margin-top: 10px; }
.copy-btn { position: absolute; top: 24px; right: 28px; padding: 8px 18px; background: var(--ink); color: #ffffff; border: none; border-radius: var(--r-pill); font-size: 13px; font-weight: 600; font-family: var(--font-body); cursor: pointer; transition: background 0.12s; }
.copy-btn:hover { background: var(--primary); }
.copy-btn.copied { background: var(--accent-teal); }
/* Forward YoY Copy button — nested INSIDE the .yoy-block (the box with the numbers) at its
   top-right corner. This lets the section-x (delete) keep its outer top-right slot without
   overlapping. The .yoy-block gains position:relative + right padding to make room. */
.yoy-block { position: relative; padding-right: 84px !important; }
.yoy-block .copy-btn.yoy-copy-inside {
  position: absolute; top: 12px; right: 12px;
  padding: 5px 12px; font-size: 11px; min-height: 26px;
  border-radius: 6px;
}
.ms-table-wrap { overflow-x: auto; margin: -4px; padding: 4px; }
/* Compact, no-slider-needed table. Dropped min-width entirely + tightened padding so the
   11-column view fits in a regular detail-page card width (~960px container) without forcing
   horizontal scroll. The original 14px/14px-padding spec was tuned for the standalone Earnings
   page where wide whitespace looked premium — but inside Studies the table sits in a smaller
   card and the slider was awful UX. Preview cards (.sip-card .ms-table) keep their tighter
   font-size/padding overrides below. */
.ms-table { border-collapse: separate; border-spacing: 0; font-size: 12px; width: 100%; table-layout: fixed; }
.ms-table th, .ms-table td { padding: 7px 6px; text-align: right; border-bottom: 1px solid var(--hairline); font-family: var(--font-mono); font-variant-numeric: tabular-nums; white-space: nowrap; font-size: 12px; }
.ms-table th { font-size: 11px; font-weight: 700; color: var(--ink); background: var(--canvas); border-bottom: 2px solid var(--ink); padding: 8px 6px 6px; font-family: var(--font-display); letter-spacing: 0; text-transform: none; text-align: right; }
.ms-table th.est-col { color: var(--primary); }
.ms-table .ms-rowlabel { text-align: left; font-family: var(--font-display); font-weight: 700; color: var(--ink); background: var(--surface-soft); font-size: 14px; padding: 14px 16px; border-left: 1px solid var(--hairline); letter-spacing: -0.1px; min-width: 110px; width: 140px; }
/* With table-layout: fixed (set above), giving the label column an explicit width forces all
   8 data columns to split the remaining space EQUALLY — previously estimate columns (which
   include the "est" tag) were wider than reported columns under table-layout: auto, which
   pushed the reported/estimate divider visually left of the data midpoint. */
.ms-table .ms-reported { background: var(--canvas); color: var(--ink); }
.ms-table .ms-estimate { background: rgba(73, 79, 223, 0.04); color: var(--mute); }
/* Surprise % rows — grey band overlay so they read as a distinct "beat/miss" stripe between
   the value + YoY rows of EPS and the value + YoY rows of Sales. Number content is dimmed to
   60% opacity so it doesn't compete with the bolder YoY % Chg row above.
   No pos/neg background tint here — text color alone signals beat vs miss (looks cleaner). */
.ms-table .ms-surprise       { background: var(--surface-soft); color: var(--ink); }
.ms-table .ms-surprise > *   { opacity: 0.75; }
.ms-table .ms-surprise .pos,
.ms-table .ms-surprise .neg  { background: transparent; }
.ms-table .ms-surprise-label { background: var(--surface-soft); color: var(--charcoal); font-weight: 600; }
/* Reported→Estimate divider. Drawn as a pseudo-element offset INTO the first estimate cell
   rather than as a flush border-left on that cell. Reason: cell content is right-aligned, so
   the last reported value sits right against the column boundary while the first estimate
   value sits FAR from it. Pushing the line into the est cell places it closer to the optical
   midpoint between the two adjacent values.

   Offset is exposed as a CSS custom property so the line and the background-tint split can
   move together — tweak --ms-divider-offset to retune both at once. */
.ms-table { --ms-divider-offset: 10%; }
.ms-table .ms-divider,
.ms-table th.ms-divider { position: relative; }
.ms-table .ms-divider::before {
  content: ''; position: absolute;
  left: var(--ms-divider-offset);
  /* Extend 2px above & below the cell's padding box so the line bridges over each row's
     border-bottom hairline — without this the line reads as 6 disconnected segments. */
  top: -2px; bottom: -2px;
  width: 3px; background: var(--primary);
  pointer-events: none;
  /* Sit above the cell's own borders + adjacent cells' content so the line reads as a
     single continuous mark on top of the table. */
  z-index: 2;
}
/* Split-background on est-with-divider cells: left of the line matches reported (canvas),
   right of the line keeps the est tint. The background gradient transition sits exactly at
   --ms-divider-offset so moving the line moves the fill along with it. */
.ms-table .ms-estimate.ms-divider {
  background: linear-gradient(
    to right,
    var(--canvas) var(--ms-divider-offset),
    rgba(73, 79, 223, 0.04) var(--ms-divider-offset)
  );
}
/* Compact readonly preview (Studies cards only) — keep numbers right-aligned to each
   other so decimals + minus signs line up vertically across rows, with symmetric padding
   on both sides of each cell so the per-cell breathing room isn't asymmetric. */
.ms-table.ms-table-readonly th,
.ms-table.ms-table-readonly td { padding-left: 14px; padding-right: 14px; }
.ms-table.ms-table-readonly th:first-child,
.ms-table.ms-table-readonly td:first-child { text-align: right; padding-left: 22px; padding-right: 22px; }
.ms-table .pos { color: var(--pos); font-weight: 600; background: rgba(0, 168, 126, 0.06); }
.ms-table .neg { color: var(--neg); font-weight: 600; background: rgba(226, 59, 74, 0.06); }
.ms-table .nm { color: var(--stone); }
.ms-est-tag { color: var(--primary); font-weight: 700; font-size: 11px; margin-left: 4px; letter-spacing: 0.3px; }
/* Earnings publication date — small grey caption above the latest reported
   quarter column header (e.g. "5/6" sitting on top of Q1 '26). Source:
   TV markdown's "Latest report date" → tv.latestReportDate. NOT a news date. */
.ms-pub-row th { padding: 2px 6px 0; background: transparent; border: none; font-weight: 400; text-align: right; }
.ms-pub-date {
  font-size: 10px; font-weight: 400;
  color: var(--stone);
  letter-spacing: 0.2px;
  font-family: var(--font-mono);
  white-space: nowrap;
}
/* Responsive collapse — when the viewport gets narrow enough that the 8-col MS table
   would squish the Q-labels into each other, hide:
     1. the older reported columns (only latest + 4 forward estimates remain)
     2. the "Q1 25 / Q2 25..." header row (the pub-date row stays as the column anchor)
     3. the right-hand row-label column ("EPS ($)", "YoY % Chg", "Surprise %",
        "Sales ($M)", ...) — which is the widest single column in the table
   The pub-date row stays so the user still sees which column is the latest reported,
   and the per-cell "est" tag communicates which columns are forward estimates without
   needing the column header row. */
@media (max-width: 720px) {
  .ms-table thead tr:not(.ms-pub-row) { display: none; }
  .ms-table .ms-col-old-1,
  .ms-table .ms-col-old-2,
  .ms-table .ms-col-old-3,
  .ms-table .ms-col-old-many { display: none; }
  .ms-table .ms-rowlabel { display: none; }
}
.chart-wrap { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
@media (max-width: 900px) { .chart-wrap { grid-template-columns: 1fr; } }
.chart { width: 100%; height: 240px; }
.chart .bar-reported { fill: var(--ink); }
.chart .bar-estimate { fill: var(--primary); }
.chart .bar-hit { cursor: default; }
/* Column hover highlight — sits behind the bars. Sublty toned so it reads as a "selected" hint
   without competing with the bars themselves. Lit via .active class set by the tooltip handler. */
.chart .col-highlight {
  fill: var(--ink);
  opacity: 0;
  pointer-events: none;
  transition: opacity 140ms ease-out;
}
.chart .col-highlight.active { opacity: 0.06; }

/* Global custom tooltip for the EPS / Revenue bar charts.
   Architecture (for natural-feeling motion):
   • Outer #chart-tooltip handles POSITION via transform: translate3d(--tx, --ty, 0).
     A 120ms `cubic-bezier(0.4, 0, 0.2, 1)` transition makes adjacent-quarter pans GLIDE.
   • Inner .ct-inner handles SCALE (0.96 → 1) anchored at bottom-center so the tooltip
     appears to grow from the bar, not slide down from above.
   • A one-frame `.snap` class disables the transform transition during the entrance so the
     tooltip doesn't streak from (0,0) to the cursor on first show. */
#chart-tooltip {
  position: fixed; top: 0; left: 0;
  --tx: 0px;
  --ty: 0px;
  transform: translate3d(var(--tx), var(--ty), 0);
  transition: opacity 140ms ease-out, transform 120ms cubic-bezier(0.4, 0, 0.2, 1);
  opacity: 0;
  pointer-events: none;
  z-index: 9999;
  will-change: transform, opacity;
}
#chart-tooltip.visible { opacity: 1; }
#chart-tooltip.snap    { transition: opacity 140ms ease-out, transform 0ms; }

#chart-tooltip .ct-inner {
  padding: 10px 14px;
  background: rgba(25, 28, 31, 0.96);
  color: #ffffff;
  border-radius: var(--r-md);
  font-family: var(--font-body); font-size: 13px;
  box-shadow: 0 12px 32px rgba(0, 0, 0, 0.28);
  white-space: nowrap;
  transform: scale(0.96);
  transform-origin: 50% 100%;  /* scale anchored at bottom-center — feels rooted at the bar */
  transition: transform 160ms cubic-bezier(0.16, 1, 0.3, 1);
}
#chart-tooltip.visible .ct-inner { transform: scale(1); }

/* ══════════ Candlestick chart — TradingView-style ══════════
   MINI (SIP-card preview): 3-month, pure SVG, no events.
   FULL (stock-detail page): main + volume panes, OHLCV display, watermark,
   crosshair, news markers, wheel-zoom X, drag-zoom Y, drag-measure tool. */

/* Body colors (shared by both modes) */
.candle-chart { width: 100%; display: block; user-select: none; }
.candle-up   { fill: var(--pos); stroke: var(--pos); stroke-width: 1; }
.candle-down { fill: var(--neg); stroke: var(--neg); stroke-width: 1; }
body.dark .candle-up   { fill: #4cd2a0; stroke: #4cd2a0; }
body.dark .candle-down { fill: #ff5a6e; stroke: #ff5a6e; }
/* Mini preview chart — height 130px (was 100px). The viewBox is 280x56 with
   preserveAspectRatio="none" so candles stretch vertically to fill, giving
   a much taller thumbnail that doesn't look squished. */
.candle-chart-mini { height: 130px; margin-top: 8px; }
.candle-chart-full { height: auto; cursor: crosshair; }

/* Axes (full mode) */
.candle-axis-text { font-size: 10px; fill: var(--mute); font-family: var(--font-mono); }
.candle-grid { stroke: var(--hairline-soft); stroke-width: 1; stroke-dasharray: 2,3; opacity: 0.45; }

/* Watermark (semi-transparent ticker in center of main pane) */
.candle-watermark-sym { fill: var(--ink); opacity: 0.07; font-size: 64px; font-weight: 700; font-family: var(--font-display, inherit); letter-spacing: 1px; }
.candle-watermark-tf  { fill: var(--ink); opacity: 0.05; font-size: 20px; font-weight: 500; font-family: var(--font-body, inherit); }

/* Crosshair lines + axis labels under cursor */
.candle-crosshair { stroke: var(--ink); stroke-width: 1; stroke-dasharray: 3,3; opacity: 0.5; pointer-events: none; }
.candle-crosshair-label { fill: var(--ink); opacity: 0.92; rx: 2; ry: 2; }
.candle-crosshair-label-text { fill: var(--canvas); font-size: 10px; font-family: var(--font-mono); font-weight: 600; pointer-events: none; }
body.dark .candle-crosshair-label-text { fill: var(--surface); }

/* Right-axis hot zones — drag down = shrink, drag up = enlarge (matches TC2000).
   Separate zones for the price pane and the volume pane below it. */
.candle-y-axis-zone:hover,
.candle-vol-y-axis-zone:hover { fill: rgba(73,79,223,0.04); }

/* News markers (clickable circles below volume pane) */
.news-marker-circle { fill: var(--primary); stroke: var(--surface); stroke-width: 2; transition: r 120ms; }
.news-marker-group:hover .news-marker-circle { fill: #6e74e3; }
.news-marker-label { fill: #fff; font-size: 10px; font-weight: 700; font-family: var(--font-body); pointer-events: none; }

/* Measure-tool overlay (drag on chart) */
.candle-measure-band { fill: var(--primary); opacity: 0.06; pointer-events: none; }
.candle-measure-line { stroke: var(--primary); stroke-width: 2; stroke-dasharray: 4,3; pointer-events: none; }
.candle-measure-dot  { fill: var(--primary); stroke: var(--surface); stroke-width: 1.5; pointer-events: none; }
.candle-measure-snap { fill: var(--primary); font-size: 9px; font-weight: 700; font-family: var(--font-mono); pointer-events: none; }

/* DOM overlays inside the chart wrapper */
.candle-chart-host { position: relative; width: 100%; }
.candle-chart-wrap { position: relative; width: 100%; max-width: 940px; margin: 0 auto; }

/* Top-left OHLCV display (always visible; updates on crosshair move) */
.candle-ohlcv-display {
  position: absolute; top: 6px; left: 8px;
  font-family: var(--font-mono); font-size: 11px; line-height: 1.4;
  pointer-events: none; z-index: 2;
}
.candle-ohlcv-display .ohlcv-row1 { font-weight: 700; font-size: 12px; margin-bottom: 1px; }
.candle-ohlcv-display .ohlcv-sym  { color: var(--ink); margin-right: 6px; }
.candle-ohlcv-display .ohlcv-date { color: var(--mute); font-weight: 500; font-size: 10px; }
.candle-ohlcv-display .ohlcv-row2 { color: var(--mute); }
.candle-ohlcv-display .ohlcv-row2 span { margin-right: 8px; }
.candle-ohlcv-display .ohlcv-row2 b { color: var(--ink); font-weight: 600; }
.candle-ohlcv-display .ohlcv-row2 .pos { color: var(--pos); }
.candle-ohlcv-display .ohlcv-row2 .neg { color: var(--neg); }
.candle-ohlcv-display .ohlcv-row2 .pos b { color: var(--pos); }
.candle-ohlcv-display .ohlcv-row2 .neg b { color: var(--neg); }

/* Measure popup (TC2000-style) — theme-aware. Same design tokens as the news
   popup, so light mode = white card + dark text; dark mode = dark card +
   light text. The colors come from CSS vars that auto-switch with the theme,
   so NO body.dark override is needed.
   ⚠ Do NOT use var(--surface-elevated) here — that token is intentionally
   dark in BOTH themes (it's the EPS chart's tooltip background).
   Use var(--canvas) for the body, var(--ink)/--mute/--stone for text. */
.candle-measure-popup {
  position: absolute; top: 6px;
  background: var(--canvas);
  color: var(--ink);
  border: 1px solid var(--hairline);
  border-radius: var(--r-md);
  padding: 10px 13px;
  font-family: var(--font-mono); font-size: 11px; line-height: 1.5;
  pointer-events: none; z-index: 3;
  box-shadow: 0 8px 24px rgba(0,0,0,0.10);
  min-width: 170px;
}
body.dark .candle-measure-popup { box-shadow: 0 8px 24px rgba(0,0,0,0.36); }
/* Top offset 52px keeps the popup BELOW the OHLCV display (top:6px, ~36px tall). */
.candle-measure-popup.mp-left  { left: 8px;  right: auto; top: 52px; }
.candle-measure-popup.mp-right { right: 70px; left: auto; top: 52px; }
.candle-measure-popup .mp-row1      { font-size: 10px; color: var(--mute);  font-weight: 600; }
.candle-measure-popup .mp-row2      { font-size: 10px; color: var(--stone); }
.candle-measure-popup .mp-row-price { font-size: 10px; color: var(--body);  font-weight: 600; margin-top: 1px; }
.candle-measure-popup .mp-row3      { font-size: 15px; font-weight: 700; margin-top: 3px; color: var(--ink); }
.candle-measure-popup .mp-row3.pos { color: var(--pos); }
.candle-measure-popup .mp-row3.neg { color: var(--neg); }

/* ─────────── News-marker popup ───────────────────────────────────────
   Design rules per user spec:
   • position: FIXED so the popup escapes the chart-container and always
     pops UP above the marker (the previous absolute-positioning was
     constrained by the parent's height → forced fallback to below).
   • Light mode = white card + dark text. Dark mode = dark card + light text.
     Backgrounds come from var(--canvas) (page bg = WHITE in light) NOT
     var(--surface-elevated) (which is the dark tooltip background, even
     in light mode — that's why the popup was previously rendering black
     on a white page).
   • Border-radius var(--r-md) (12px) with overflow: hidden so the inner
     header/footer panes get the rounded corners.
   • z-index 99999 so the popup floats above all chart overlays.
*/
.candle-news-popup {
  /* position: absolute → popup is anchored to the DOCUMENT (page coords),
     not the viewport. So when the user scrolls, the popup tracks the
     news marker on the chart instead of staying glued to the screen. */
  position: absolute;
  z-index: 99999;
  width: 400px; max-width: 92vw;
  background: var(--canvas);
  color: var(--ink);
  border: 1px solid var(--hairline);
  border-radius: var(--r-md);
  overflow: hidden;
  box-shadow: 0 16px 40px rgba(0,0,0,0.14);
  font-size: 13px;
  text-align: left;
  pointer-events: auto;
}
body.dark .candle-news-popup {
  box-shadow: 0 16px 40px rgba(0,0,0,0.42);
}
.candle-news-popup .news-popup-header {
  display: flex; align-items: center; justify-content: space-between;
  padding: 11px 14px; border-bottom: 1px solid var(--hairline-soft);
  background: var(--surface-soft);
}
.candle-news-popup .news-popup-date {
  font-weight: 700; font-family: var(--font-mono); font-size: 13px;
  color: var(--ink);
}
.candle-news-popup .news-popup-close {
  background: none; border: none; cursor: pointer; font-size: 22px;
  color: var(--mute); line-height: 1; padding: 0 4px;
}
.candle-news-popup .news-popup-close:hover { color: var(--ink); }
.candle-news-popup .news-popup-body {
  padding: 14px 16px; max-height: 260px; overflow-y: auto;
  background: var(--canvas);
  text-align: left !important;
}
.candle-news-popup .news-popup-body p {
  display: block !important;
  margin: 0 0 12px !important;
  text-align: left !important;
  font-size: 13.5px;
  line-height: 1.72;
  color: var(--ink) !important;          /* full-contrast text in both modes */
  font-weight: 400;
  word-break: break-word;
  float: none !important;
}
.candle-news-popup .news-popup-body p:last-child { margin-bottom: 0 !important; }
.candle-news-popup .news-popup-body strong {
  display: inline !important;
  float: none !important;
  color: var(--primary) !important;       /* bold = primary accent */
  font-weight: 700 !important;
  text-align: inherit !important;
}
.candle-news-popup .news-popup-body blockquote {
  display: block !important;
  margin: 0 0 12px !important;
  padding: 8px 12px;
  background: var(--surface-soft);
  border-left: 3px solid var(--mute);
  color: var(--mute);
  font-size: 12.5px;
  font-style: normal;
  text-align: left !important;
}
.candle-news-popup .news-popup-footer {
  padding: 12px 14px; border-top: 1px solid var(--hairline-soft);
  background: var(--surface-soft);
  display: flex;
  justify-content: center;
}
.candle-news-popup .news-popup-link {
  display: inline-block; font-size: 12px; font-weight: 600;
  color: var(--primary); text-decoration: none;
  padding: 8px 18px; border-radius: var(--r-sm);
  background: rgba(73,79,223,0.08); border: 1px solid rgba(73,79,223,0.2);
  transition: background 120ms;
}
.candle-news-popup .news-popup-link:hover { background: rgba(73,79,223,0.18); }
/* Triangle arrow — popup is always ABOVE the marker, so arrow points DOWN.
   Color matches the footer background (since the bottom of the popup is the
   footer area). */
.candle-news-popup .news-popup-arrow {
  position: absolute; width: 0; height: 0;
  left: 50%; transform: translateX(-50%);
  border-left: 9px solid transparent; border-right: 9px solid transparent;
  bottom: -9px;
  border-top: 9px solid var(--surface-soft);
  filter: drop-shadow(0 2px 2px rgba(0,0,0,0.08));
}

/* (help hint removed per user request) */

#chart-tooltip .ct-q { font-size: 11px; color: rgba(255,255,255,0.55); text-transform: uppercase; letter-spacing: 0.6px; font-weight: 700; margin-bottom: 6px; }
#chart-tooltip .ct-row { display: flex; align-items: center; gap: 10px; margin-top: 4px; }
#chart-tooltip .ct-row:first-child { margin-top: 0; }
#chart-tooltip .ct-dot { width: 8px; height: 8px; border-radius: 50%; flex: 0 0 8px; }
#chart-tooltip .ct-dot.rep { background: #ffffff; }
#chart-tooltip .ct-dot.est { background: var(--primary); }
#chart-tooltip .ct-lbl { font-weight: 600; min-width: 56px; color: rgba(255,255,255,0.78); }
#chart-tooltip .ct-val { font-family: var(--font-mono); font-weight: 700; color: #ffffff; }
#chart-tooltip .ct-unit { color: rgba(255,255,255,0.5); font-weight: 500; margin-left: 4px; }

@media (prefers-reduced-motion: reduce) {
  #chart-tooltip,
  #chart-tooltip .ct-inner { transition: opacity 0.001ms !important; }
  #chart-tooltip .ct-inner { transform: none !important; }
}
.empty { padding: 80px 20px; text-align: center; color: var(--stone); font-size: 15px; }
.warning-banner { background: rgba(236, 126, 0, 0.10); color: var(--accent-warning); padding: 12px 18px; border-radius: var(--r-md); font-size: 14px; margin: 16px 32px 0; border: 1px solid rgba(236, 126, 0, 0.3); font-weight: 500; }
/* SIPs page cards */
.sip-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 16px; }
@media (max-width: 960px) { .sip-grid { grid-template-columns: 1fr; } }
.sip-card { background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-lg); padding: 22px 24px; cursor: pointer; min-width: 0; overflow: hidden; }
/* Note: .sip-card transition + hover lift are defined in the Motion section below to keep all easing tokens consistent. */
.sip-card .sip-rank { display: inline-block; padding: 2px 10px; background: var(--ink); color: #ffffff; border-radius: var(--r-pill); font-size: 11px; font-weight: 700; font-family: var(--font-mono); }
.sip-card.featured .sip-rank { background: var(--primary); }
.sip-card .sip-rank-row { display: inline-flex; gap: 6px; align-items: center; margin-bottom: 12px; }
.sip-card .sip-rank-row .day-badge { margin-left: 0; }   /* override the default left-margin from generic .day-badge */
.sip-card .sip-header { display: flex; align-items: baseline; gap: 12px; margin-bottom: 4px; }
.sip-card .sip-sym { font-size: 32px; font-weight: 700; color: var(--ink); font-family: var(--font-mono); letter-spacing: -1px; }
.sip-card .sip-chg { font-size: 16px; font-weight: 600; font-family: var(--font-mono); }
.sip-card .sip-price { font-size: 18px; font-weight: 700; font-family: var(--font-mono); color: var(--ink); margin-right: auto; }
.sip-card .sip-name { font-size: 14px; color: var(--mute); margin-bottom: 16px; }
.sip-card .sip-meta { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; }
.sip-card .magna-bits { display: flex; gap: 4px; margin-bottom: 14px; font-family: var(--font-mono); font-size: 12px; }
.sip-card .magna-bit { padding: 3px 8px; border-radius: var(--r-sm); background: var(--surface-soft); color: var(--stone); font-weight: 600; letter-spacing: 0.5px; }
.sip-card .magna-bit.hit { background: var(--ink); color: #ffffff; }
.sip-card .magna-bit.maybe { background: rgba(73,79,223,0.10); color: var(--primary); }
.sip-card .sip-thesis { font-size: 13px; color: var(--body); line-height: 1.6; }
.sip-card .sip-catalyst { font-size: 13px; color: var(--body); line-height: 1.65; margin: 4px 0 14px; min-height: 60px; }
.sip-card .sip-yoy-label { font-size: 10px; color: var(--stone); text-transform: uppercase; letter-spacing: 0.8px; font-weight: 700; margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--hairline-soft); display: flex; align-items: center; justify-content: space-between; }
.sip-card .sip-yoy-label .lbl-sub { color: var(--mute); font-weight: 500; letter-spacing: 0.3px; }
.sip-card .sip-yoy-block { background: var(--surface-soft); border-radius: var(--r-sm); padding: 10px 12px; margin-top: 6px; font-family: var(--font-mono); font-size: 12px; white-space: pre; line-height: 1.7; color: var(--ink); border: 1px solid var(--hairline-soft); }
.sip-card .sip-copy-btn {
  padding: 4px 10px;
  background: var(--ink);
  color: #ffffff;
  border: none;
  border-radius: var(--r-pill);
  font-size: 10px;
  font-weight: 600;
  font-family: var(--font-body);
  letter-spacing: 0.3px;
  cursor: pointer;
  text-transform: none;
}
.sip-card .sip-copy-btn:hover { background: var(--charcoal); }
.sip-card .sip-copy-btn.copied { background: var(--accent-teal); }
.sip-empty { padding: 60px 20px; text-align: center; color: var(--stone); font-size: 15px; background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-lg); }
/* day1 / day2 / day3 — based on first-seen date in dashboard archives */
.day-badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: var(--r-pill);
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.5px;
  vertical-align: middle;
  margin-left: 6px;
  text-transform: lowercase;
  font-family: var(--font-mono);
}
.day-badge.day1 { background: var(--primary); color: #ffffff; }
.day-badge.day2 { background: rgba(73,79,223,0.10); color: var(--primary-deep); }
.day-badge.day3 { background: var(--surface-soft); color: var(--stone); }

/* ── Stat pills (short interest + perf history on SIP cards) ── */
.sip-shortperf { display: flex; flex-wrap: wrap; gap: 6px; margin: 10px 0 6px; }
.sip-shortperf-surp { margin-top: 4px; margin-bottom: 6px; }   /* second row: EPS Surp / Rev Surp — tighter gap above */
.stat-pill {
  font-family: var(--font-mono); font-size: 11px; font-weight: 600; letter-spacing: 0.2px;
  padding: 3px 9px; border-radius: var(--r-pill);
  background: var(--surface-soft); color: var(--mute);
  border: 1px solid var(--hairline-soft);
}
.stat-pill.pos { color: var(--pos); }
.stat-pill.neg { color: var(--neg); }
.stat-divider { display: inline-block; width: 1px; height: 14px; background: var(--hairline); margin: 0 2px; vertical-align: middle; }
/* Stock-header inline tag rows.
   • Row 1 (.stock-header-tags): session pills + type tag.
   • Row 2 (.stock-header-short): Short Float + DTC, slightly tighter top-margin so it reads as
     a sub-line under row 1. */
.stock-header-tags { margin-top: 6px; display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.stock-header-short { margin-top: 4px; }
.stock-header-surp  { margin-top: 4px; }   /* third row: EPS Surp / Rev Surp */
.stock-header-tags .stat-tag {
  background: var(--surface-soft); color: var(--charcoal);
  font-family: var(--font-mono); letter-spacing: 0.1px;
  text-transform: none; font-weight: 600; padding: 4px 10px;
}
.stock-header-tags .stat-tag.pos { color: var(--pos); }
.stock-header-tags .stat-tag.neg { color: var(--neg); }

/* ── Pick-card variants — three agents (Claude / ChatGPT / Gemini) share Claude's
   cobalt color scheme. Different class names (.claude-pick / .codex-pick /
   .gemini-pick) are retained so we can fork the palette later if desired, but
   they currently render identically. */
.sip-card.claude-pick,
.sip-card.codex-pick,
.sip-card.gemini-pick,
.sip-card.grok-pick,
.sip-card.ollama-pick { border-color: rgba(73,79,223,0.20); }
.sip-rank.claude-rank,
.sip-rank.codex-rank,
.sip-rank.gemini-rank,
.sip-rank.grok-rank,
.sip-rank.ollama-rank { background: var(--primary); }

.claude-rationale-label {
  font-size: 10px; color: var(--primary); text-transform: uppercase; letter-spacing: 0.8px;
  font-weight: 700; margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--hairline-soft);
}
.claude-rationale {
  font-size: 14px; color: var(--ink); line-height: 1.7; margin-top: 8px;
  background: rgba(73,79,223,0.04); border-left: 3px solid var(--primary);
  border-radius: var(--r-sm); padding: 12px 14px;
}
.claude-rationale-empty {
  background: var(--surface-soft); border-left-color: var(--hairline);
  color: var(--mute); font-style: italic; font-size: 13px;
}
.claude-rationale code {
  font-family: var(--font-mono); font-size: 12px;
  background: var(--canvas); padding: 1px 5px; border-radius: var(--r-sm);
  color: var(--charcoal);
}

/* ── Ideas subtab (trade ideas) — entry/target/stop rows inside sip-card ── */
.idea-levels {
  display: flex; flex-direction: column; gap: 6px;
  margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--hairline-soft);
}
.idea-levels > div { display: flex; gap: 10px; align-items: baseline; }
.idea-levels .mp-label { flex: 0 0 30px; text-transform: uppercase; letter-spacing: 0.4px; font-weight: 600; }
.idea-levels > div > span:last-child { font-size: 13px; color: var(--ink); line-height: 1.5; }
.idea-note { font-size: 11.5px; color: var(--mute); line-height: 1.6; margin-top: 10px; }

/* (Setup 手冊 CSS 已移除 — 2026-08-07 手冊下架) */
/* IDEA 卡數字紅綠(逐數字按正負) */
.model-pred .pos { color: var(--pos); }
.model-pred .neg { color: var(--neg); }

/* ── Short Squeeze toolbar (period-pill switcher above the table) ── */
.squeeze-toolbar { display: flex; align-items: center; gap: 12px; margin: 0 0 12px; flex-wrap: wrap; }
.squeeze-toolbar .toolbar-label { font-size: 12px; color: var(--mute); font-weight: 600; text-transform: uppercase; letter-spacing: 0.4px; }
.squeeze-toolbar .toolbar-hint { font-size: 12px; color: var(--stone); font-style: italic; margin-left: auto; }
.period-pills { display: inline-flex; background: var(--surface-soft); border: 1px solid var(--hairline); border-radius: var(--r-pill); padding: 3px; gap: 2px; }
.period-pill {
  font-family: var(--font-mono); font-size: 12px; font-weight: 600;
  padding: 5px 14px; border-radius: var(--r-pill);
  background: transparent; border: none; cursor: pointer; color: var(--mute);
  transition: background 140ms ease, color 140ms ease;
}
.period-pill:hover { color: var(--ink); }
.period-pill.active { background: var(--ink); color: #ffffff; }

/* ── Short Squeeze page ── */
.squeeze-grid { display: grid; grid-template-columns: 1fr; gap: 12px; }
.squeeze-row {
  display: grid; grid-template-columns: 60px minmax(120px, 1.4fr) repeat(5, minmax(70px, 1fr)) 1.6fr;
  gap: 12px; align-items: center;
  background: var(--canvas); border: 1px solid var(--hairline); border-radius: var(--r-lg);
  padding: 14px 18px; cursor: pointer; text-decoration: none; color: inherit;
}
.squeeze-row:hover { border-color: var(--primary); }
.squeeze-row .sq-rank {
  width: 36px; height: 36px; border-radius: var(--r-pill); background: var(--ink); color: #fff;
  display: inline-flex; align-items: center; justify-content: center;
  font-family: var(--font-mono); font-size: 13px; font-weight: 700;
}
.squeeze-row .sq-sym { font-family: var(--font-mono); font-size: 18px; font-weight: 700; color: var(--ink); }
.squeeze-row .sq-name { font-size: 11px; color: var(--mute); font-weight: 500; margin-top: 2px; }
.squeeze-row .sq-metric { font-family: var(--font-mono); font-size: 14px; font-weight: 600; text-align: right; color: var(--ink); }
.squeeze-row .sq-metric .sq-lbl { display: block; font-size: 9px; color: var(--stone); font-family: var(--font-body); font-weight: 600; text-transform: uppercase; letter-spacing: 0.6px; margin-bottom: 2px; }
.squeeze-row .sq-metric .sq-val { font-variant-numeric: tabular-nums; }
.squeeze-row .sq-metric.pos .sq-val { color: var(--pos); }
.squeeze-row .sq-metric.neg .sq-val { color: var(--neg); }
.squeeze-row .sq-cat { font-size: 12px; color: var(--mute); line-height: 1.5; }
.squeeze-header {
  display: grid; grid-template-columns: 60px minmax(120px, 1.4fr) repeat(5, minmax(70px, 1fr)) 1.6fr;
  gap: 12px; padding: 8px 18px; font-size: 10px; text-transform: uppercase; letter-spacing: 0.6px;
  color: var(--stone); font-weight: 700;
}
.squeeze-header > div { text-align: right; }
.squeeze-header > div:nth-child(1), .squeeze-header > div:nth-child(2), .squeeze-header > div:last-child { text-align: left; }
@media (max-width: 900px) {
  .squeeze-row, .squeeze-header { grid-template-columns: 50px 1.5fr repeat(2, 1fr); }
  .squeeze-row .sq-metric:nth-of-type(n+3), .squeeze-row .sq-cat,
  .squeeze-header > div:nth-of-type(n+5):not(:last-child) { display: none; }
}

/* ───────── Motion (Linear/Stripe-style, tasteful) ───────── */
/* All entrance motion: ease-out, 180-240ms, transform+opacity only (GPU-friendly).
   Stagger via --i custom property on each child (capped in JS to first ~12).
   prefers-reduced-motion at the bottom disables every keyframe + heavy transition. */

@keyframes fadeRise {
  from { opacity: 0; transform: translate3d(0, 8px, 0); }
  to   { opacity: 1; transform: translate3d(0, 0, 0); }
}
@keyframes popIn {
  from { opacity: 0; transform: scale(0.96) translateY(-4px); }
  to   { opacity: 1; transform: scale(1) translateY(0); }
}

/* Route transition — replays each time #app gets the .page-anim class. */
main#app.page-anim > * {
  animation: fadeRise 220ms cubic-bezier(0.16, 1, 0.3, 1) both;
}

/* SIP card stagger. --i is set inline; cap ~12 in JS so total stays under ~600ms. */
.sip-card, .squeeze-row {
  animation: fadeRise 240ms cubic-bezier(0.16, 1, 0.3, 1) both;
  animation-delay: calc(var(--i, 0) * 35ms);
  transition: border-color 180ms ease, transform 180ms cubic-bezier(0.16, 1, 0.3, 1), box-shadow 180ms ease;
  will-change: transform;
}
.sip-card:hover, .squeeze-row:hover {
  border-color: var(--primary);
  transform: translateY(-3px);
  box-shadow: 0 12px 28px -16px rgba(5, 0, 56, 0.18);
}

/* Stock-detail cards get the same soft entrance (no stagger needed). */
.stock-card, .news-history-card, .ms-table-wrap, .stock-header {
  animation: fadeRise 220ms cubic-bezier(0.16, 1, 0.3, 1) both;
}

/* Table row stagger — capped in JS to first 12 rows so long lists don't crawl. */
tbody tr.row-anim {
  animation: fadeRise 200ms cubic-bezier(0.16, 1, 0.3, 1) both;
  animation-delay: calc(var(--i, 0) * 22ms);
}
tr { transition: background 140ms ease; }

/* SCANX entries — consistent hover feel. */
.scanx-section, .scanx-entry { transition: background 140ms ease; }

/* Calendar popup — scale + fade from the button (top-right anchor).
   We use display:none/block (from the base rule near top) + a one-shot keyframe on .open
   so the open animation fires reliably when the popup is shown. Close is instant
   (acceptable for a calendar — close-animation isn't worth the visibility-transition jank). */
@keyframes calPopIn {
  from { opacity: 0; transform: scale(0.96) translateY(-4px); }
  to   { opacity: 1; transform: scale(1) translateY(0); }
}
.cal-popup { transform-origin: top right; }
.cal-popup.open {
  animation: calPopIn 160ms cubic-bezier(0.16, 1, 0.3, 1) both;
}

/* Cal day cells — tiny press feel + smoother hover. */
.cal-day { transition: background 120ms ease, color 120ms ease, transform 120ms ease; }
.cal-day:not(.no-data):hover { transform: scale(1.04); }
.cal-day:not(.no-data):active { transform: scale(0.94); }

/* Buttons — universal tap feedback (Linear-style 0.97 squish). */
.cal-btn:active, .copy-btn:active, .sip-copy-btn:active,
.subtab:active, .cal-nav-btn:active, .expand-btn:active {
  transform: scale(0.97);
}
.cal-btn, .copy-btn, .sip-copy-btn, .subtab, .cal-nav-btn {
  transition: background 150ms ease, color 150ms ease, transform 100ms ease, border-color 150ms ease;
  will-change: transform;
}
.copy-btn.copied, .sip-copy-btn.copied {
  animation: popIn 240ms cubic-bezier(0.16, 1, 0.3, 1);
}

/* Nav-link active indicator — fade smoothly. */
nav.topbar .nav-links a { transition: background 160ms ease, color 160ms ease; }

/* td.sym pill hover — slightly more polish on the inline ticker chips. */
td.sym a { transition: background 140ms ease, color 140ms ease; }

/* Warning banner slide-down. */
.warning-banner { animation: fadeRise 240ms cubic-bezier(0.16, 1, 0.3, 1) both; }

/* ── Respect prefers-reduced-motion ── */
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.001ms !important;
    animation-delay: 0ms !important;
    transition-duration: 0.001ms !important;
  }
  .sip-card:hover { transform: none; box-shadow: none; }
  .cal-day:hover, .cal-day:active { transform: none; }
}
</style>
</head>
<body>
<nav class="topbar" id="nav">
  <div class="topbar-inner">
    <a class="brand" href="#/sips"><img class="brand-logo" src="logo.png" alt="" onerror="this.style.display='none'">SIPs</a>
    <div class="nav-links">
      <a data-route="sips">Today's SIPs</a>
      <a data-route="squeeze">Short Squeeze</a>
      <a data-route="earnings">Earnings Results</a>
      <a data-route="earncal">Earnings Calendar</a>
      <a data-route="catalyst">Catalyst Deep Dive</a>
      <a data-route="scanx">SCANX</a>
      <a data-route="gappers">Gappers</a>
      <a data-route="studies">Studies</a>
    </div>
    <div class="gs-wrap" id="gs-wrap">
      <span class="material-symbols-outlined gs-icon">search</span>
      <input id="gs-input" class="gs-input" type="text" placeholder="" autocomplete="off" spellcheck="false">
      <div id="gs-results" class="gs-results"></div>
    </div>
    <div class="topbar-right" id="topbar-right">
      <span class="readonly-badge" title="View only. Click to enter the edit password.">&#128274; View only</span>
      <button class="topbar-iconbtn" id="theme-toggle" aria-label="Toggle dark mode" title="Toggle dark mode">
        <svg id="theme-icon-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"></circle><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"></path></svg>
        <svg id="theme-icon-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="display:none"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"></path></svg>
      </button>
      <button class="cal-btn" id="cal-btn" aria-label="Select date">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2"></rect><line x1="16" y1="2" x2="16" y2="6"></line><line x1="8" y1="2" x2="8" y2="6"></line><line x1="3" y1="10" x2="21" y2="10"></line></svg>
        <span id="cal-btn-label">Select date</span>
      </button>
    </div>
  </div>
</nav>
<!-- Calendar popup lives OUTSIDE nav.topbar so its z-index escapes the topbar's stacking
     context (nav has position: sticky + z-index: 20, which would otherwise trap the popup
     beneath any page-level dropdown with z-index > 20, e.g. studies-search-results at 1000). -->
<div class="cal-popup" id="cal-popup"></div>
<div id="banner-holder"></div>
<main id="app"></main>
<div id="chart-tooltip" role="tooltip" aria-hidden="true"></div>
<script>
const STATE = { date: null, dates: [], data: null,
  // 6-month daily candle bars keyed by symbol — fetched once at boot from
  // `candles.json` (built by fetch_candles.py). Used by SIP card mini-chart +
  // stock-detail 股價走勢 section. {} when not loaded / no data.
  candles: {},
  // Sidecar mode = the local Python sidecar at 127.0.0.1:5510 is running.
  //   true  → Studies edits write through to disk (dashboard/studies/*).
  //   false → hosted GitHub Pages: read-only, all edit affordances disabled.
  // Detected once on boot via GET /api/health.
  sidecar: { available: false, checked: false, info: null, base: '', locked: false },
  // Image-path index built by sidecar: { imgKey: 'imgKey.png' }. Used in read-only
  // mode to render <img src="studies/images/<filename>"> without probing extensions.
  imgIndex: null,
  // Earnings calendar (dashboard/earnings_calendar.json, built by a separate fetch
  // script — this file only reads it). null when missing/unfetched/404; the render
  // function treats that identically to an empty days[] (empty-state message).
  earningsCalendar: null,
};
let DATA = null;

const fmtPct = v => v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;
const fmtPctShort = v => v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(1)}%`;
const fmtEps = v => v == null ? '—' : v.toFixed(2);
const fmtRev = v => {
  if (v == null) return '—';
  if (Math.abs(v) >= 1000) return (v/1000).toFixed(2) + 'B';
  return v.toFixed(1) + 'M';
};
const fmtVol = v => {
  if (v == null) return '—';
  if (v >= 1e9) return (v/1e9).toFixed(2) + 'B';
  if (v >= 1e6) return (v/1e6).toFixed(2) + 'M';
  return (v/1000).toFixed(0) + 'K';
};
// Parse a volume string with optional suffix (K / M / B) and optional commas.
// "1,500,000" → 1500000 · "1.5M" → 1500000 · "2.3 b" → 2.3e9 · "" → null.
// Returns null on unparseable input.
function parseVolumeStr(raw) {
  if (raw == null) return null;
  const s = String(raw).replace(/[,\s]/g, '').trim();
  if (!s) return null;
  const m = s.match(/^(-?\d+(?:\.\d+)?)([kmb])?$/i);
  if (!m) return null;
  const n = parseFloat(m[1]);
  if (!isFinite(n)) return null;
  const suffix = (m[2] || '').toLowerCase();
  const mult = suffix === 'b' ? 1e9 : suffix === 'm' ? 1e6 : suffix === 'k' ? 1e3 : 1;
  return n * mult;
}
// Format a number with thousand-separators ("1500000" → "1,500,000"). Used in the OHLCV
// volume INPUT (where the user wants to see the raw value with commas while editing).
function fmtVolFull(v) {
  if (v == null || v === '') return '';
  const n = (typeof v === 'number') ? v : parseFloat(String(v).replace(/,/g, ''));
  if (!isFinite(n)) return '';
  return Math.round(n).toLocaleString('en-US');
}
const fmtPrice = v => v == null ? '—' : '$' + v.toFixed(2);
const cls = v => v == null ? '' : (v > 0 ? 'pos' : v < 0 ? 'neg' : '');
function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
// Parse the lightweight markdown subset our news-detail bodies use:
//   - paragraphs separated by blank lines (\n\n)
//   - **bold** → <strong>
//   - blockquote lines starting with `>` → <blockquote>
//   - single \n inside paragraph → <br>
// Used by both renderStock (stock detail from /sips/) and renderStudyDetail when no
// user-edited HTML override is present. We escape HTML FIRST so user-typed angle brackets
// can't inject markup, then run inline markdown rules on the already-escaped text — the
// markdown markers (* and >) survive escapeHtml since they're not in the escape list.
function mdNewsToHtml(raw) {
  if (raw == null || raw === '') return '';
  const paragraphs = String(raw).split(/\n\n+/).filter(Boolean);
  return paragraphs.map(p => {
    const isQuote = /^>\s*/.test(p);
    // Strip the > prefix (and any > on continuation lines) when it's a blockquote
    const body = isQuote ? p.replace(/^>\s*/, '').replace(/\n>\s*/g, '\n') : p;
    let html = escapeHtml(body);
    // **bold** — non-greedy match. Asterisks aren't escaped by escapeHtml so this is safe.
    html = html.replace(/\*\*([^*\n]+?)\*\*/g, '<strong>$1</strong>');
    // Single newlines inside the paragraph become <br>
    html = html.replace(/\n/g, '<br>');
    return isQuote ? `<blockquote class="news-blockquote">${html}</blockquote>` : `<p>${html}</p>`;
  }).join('');
}
// Colorize a Forward YoY block (multiline text) — wraps each numeric value in a span.
// Positive numbers → green (.pos), negative → red (.neg), N/M and N/A → muted (.nm).
function colorizeYoyBlock(text) {
  if (!text) return '';
  return escapeHtml(text).replace(/([+\-]\d+\.\d+%|N\/[MA])/g, m => {
    if (m === 'N/M' || m === 'N/A') return `<span class="nm">${m}</span>`;
    const v = parseFloat(m);
    const cls = v > 0 ? 'pos' : v < 0 ? 'neg' : '';
    return `<span class="${cls}">${m}</span>`;
  });
}
function formatLabelHint(isoDate) {
  const d = new Date(isoDate + 'T00:00:00');
  const next = new Date(d); next.setDate(next.getDate() + 1);
  const monShort = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  return `${monShort[d.getMonth()]} ${d.getDate()} 盤後 + ${monShort[next.getMonth()]} ${next.getDate()} 盤前`;
}

/* ═════ Sidecar detection + disk hydration for Studies ═════
   The local sidecar (D:/SIPs/sidecar.py) serves the same static files as
   `python -m http.server` PLUS write endpoints under /api/. We probe /api/health
   once on boot to decide:
     - sidecar.available = true  → Studies edits write through to disk; offer normal editing UX.
     - sidecar.available = false → we're on GitHub Pages (or sidecar isn't running); read-only mode.
   Either way, on boot we try to load `studies/studies.json` + `studies/images/index.json` so
   the user's most-recently-committed library shows up — that's what makes hosted Pages a
   "personal backup viewable on phone" rather than an empty shell. */
// The NAS holds the one shared Studies library: the NAS site, GitHub Pages and the local
// dashboard all read and write that copy (nas/server.mjs speaks the sidecar API, CORS open).
// NAS unreachable → a same-origin sidecar if there is one (local, offline) → else read-only.
// Editing the NAS copy needs the edit password, typed once per browser (kept in localStorage):
// without it the page is view-only and the "View only" badge asks for it when clicked.
const NAS_ORIGIN = 'https://sips.chi2tseng.synology.me:8443';
const NAS_KEY_LS = 'sips-nas-key';
function studiesHeaders(extra) {
  const k = localStorage.getItem(NAS_KEY_LS);
  return k ? {...(extra || {}), 'X-SIPS-Key': k} : (extra || {});
}
async function probeStudiesApi(base) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 3000);
  try {
    const r = await fetch(base + '/api/health', {cache: 'no-store', signal: ctl.signal, headers: studiesHeaders()});
    if (!r.ok) return null;
    const info = await r.json();
    return info.ok && info.writable ? info : null;
  } catch (_) { return null; } finally { clearTimeout(timer); }
}
// Studies files (studies.json, images) come from wherever the API lives.
function studiesUrl(rel) { return (STATE.sidecar.base ? STATE.sidecar.base + '/' : '') + rel; }
async function detectSidecar() {
  let base = location.origin === NAS_ORIGIN ? '' : NAS_ORIGIN;
  let info = await probeStudiesApi(base);
  if (!info && base) { base = ''; info = await probeStudiesApi(''); }
  STATE.sidecar.locked = !!(info && info.needsKey && !info.keyOk);
  STATE.sidecar.available = !!info && !STATE.sidecar.locked;
  STATE.sidecar.info = info;
  STATE.sidecar.base = info ? base : '';
  document.body.classList.toggle('studies-locked', STATE.sidecar.locked);
  STATE.sidecar.checked = true;
  document.body.classList.toggle('readonly-mode', !STATE.sidecar.available);
}

async function unlockStudies() {
  const k = (prompt('輸入 Studies 編輯密碼') || '').trim();
  if (!k) return;
  localStorage.setItem(NAS_KEY_LS, k);
  const info = await probeStudiesApi(STATE.sidecar.base);
  if (info && info.keyOk) { location.reload(); return; }
  localStorage.removeItem(NAS_KEY_LS);
  alert('密碼不對');
}
document.addEventListener('click', (e) => {
  if (STATE.sidecar.locked && e.target.closest && e.target.closest('.readonly-badge')) unlockStudies();
});

async function hydrateStudiesFromDisk() {
  // Pull the canonical studies file written by sidecar (or committed by /SIPs Phase 11).
  // Disk wins over localStorage: this is the "phone shows what my desktop saved last" path.
  try {
    const r = await fetch(studiesUrl('studies/studies.json'), {cache: 'no-store'});
    if (!r.ok) return;
    const arr = await r.json();
    if (Array.isArray(arr) && arr.length > 0) {
      // Replace localStorage so the rest of the app reads from a single source of truth.
      localStorage.setItem(STUDIES_KEY, JSON.stringify(arr));
    } else if (Array.isArray(arr) && arr.length === 0 && STATE.sidecar.available) {
      // Disk is empty but localStorage might have a pre-sidecar library — migrate it up.
      const local = JSON.parse(localStorage.getItem(STUDIES_KEY) || '[]');
      if (Array.isArray(local) && local.length > 0) {
        await postStudiesToDisk(local);
      }
    }
  } catch (_) { /* file may not exist yet — fine */ }
  // Image index (key → filename) so we can render <img> in read-only mode without probing.
  try {
    const r = await fetch(studiesUrl('studies/images/index.json'), {cache: 'no-store'});
    if (r.ok) STATE.imgIndex = await r.json();
  } catch (_) { /* no index yet */ }
}

// ─ Global topbar ticker search — symbol or company name, across every scan date ─
function installGlobalSearch() {
  const inp = document.getElementById('gs-input');
  const res = document.getElementById('gs-results');
  if (!inp || !res) return;
  let act = -1, rows = [];
  const close = () => { res.classList.remove('show'); res.innerHTML = ''; act = -1; rows = []; };
  const go = (r) => {
    close(); inp.value = ''; inp.blur();
    const isLatest = r.scanDate === STATE.dates[0]?.date;
    location.hash = '#/' + (isLatest ? '' : r.scanDate + '/') + 'stock/' + r.sym;
  };
  const todayRows = () => Object.entries(DATA?.stocks || {})
    .map(([sym, s]) => ({ sym, snapshot: s, scanDate: STATE.date }))
    .sort((a, b) => Math.abs(b.snapshot?.chgPct || 0) - Math.abs(a.snapshot?.chgPct || 0)).slice(0, 12);
  const render = async (q) => {
    q = q.toUpperCase().trim();
    if (!q) {   // empty box: show today's biggest movers immediately
      rows = todayRows(); act = rows.length ? 0 : -1;
      if (!rows.length) return close();
      paint(); return;
    }
    res.innerHTML = '<div class="gs-empty">索引中…（首次約 2-5 秒）</div>'; res.classList.add('show');
    const idx = await buildSymbolIndex();
    if (inp.value.toUpperCase().trim() !== q) return;   // stale keystroke
    const all = Array.from(idx.entries()).map(([sym, info]) => ({ sym, ...info }));
    const pre = all.filter(r => r.sym.startsWith(q));
    const sub = all.filter(r => !r.sym.startsWith(q) && r.sym.includes(q));
    const name = all.filter(r => !r.sym.includes(q) && ((r.snapshot?.name || '').toUpperCase().includes(q)));
    rows = [...pre, ...sub, ...name].slice(0, 12);
    act = rows.length ? 0 : -1;
    if (rows.length) { paint(); return; }
    if (!rows.length) { res.innerHTML = '<div class="gs-empty">找不到 ' + escapeHtml(q) + ' — 只搜得到掃描檔案庫出現過的股票</div>'; return; }
  };
  const paint = () => {
    res.classList.add('show');
    res.innerHTML = rows.map((r, i) => {
      const chg = r.snapshot?.chgPct;
      const cls = chg >= 0 ? 'pos' : 'neg';
      return '<div class="gs-item' + (i === act ? ' active' : '') + '" data-i="' + i + '">' +
        '<span class="gs-sym">' + escapeHtml(r.sym) + '</span>' +
        '<span class="gs-name">' + escapeHtml(r.snapshot?.name || '') + '</span>' +
        (chg != null ? '<span class="gs-chg ' + cls + '">' + (chg >= 0 ? '+' : '') + chg.toFixed(1) + '%</span>' : '') +
        '<span class="gs-date">' + escapeHtml(r.scanDate) + '</span></div>';
    }).join('');
    res.querySelectorAll('.gs-item').forEach(el => {
      el.onmousedown = (e) => { e.preventDefault(); go(rows[+el.dataset.i]); };
    });
  };
  let deb = null;
  inp.addEventListener('input', () => { clearTimeout(deb); deb = setTimeout(() => render(inp.value), 120); });
  inp.addEventListener('focus', () => { buildSymbolIndex(); render(inp.value); });
  inp.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { close(); inp.blur(); }
    else if (e.key === 'Enter' && act >= 0 && rows[act]) go(rows[act]);
    else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (!rows.length) return;
      act = (act + (e.key === 'ArrowDown' ? 1 : rows.length - 1)) % rows.length;
      res.querySelectorAll('.gs-item').forEach((el, i) => el.classList.toggle('active', i === act));
      res.querySelectorAll('.gs-item')[act]?.scrollIntoView({ block: 'nearest' });
    }
  });
  document.addEventListener('mousedown', (e) => { if (!document.getElementById('gs-wrap').contains(e.target)) close(); });
  document.addEventListener('keydown', (e) => {
    if (e.key === '/' && document.activeElement !== inp
        && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)
        && !document.activeElement.isContentEditable) { e.preventDefault(); inp.focus(); }
  });
}
async function boot() {
  try {
    const r = await fetch('dates.json', {cache: 'no-store'});
    STATE.dates = await r.json();
  } catch (e) { STATE.dates = []; }
  if (STATE.dates.length === 0) {
    const r = await fetch('data.json', {cache: 'no-store'});
    STATE.data = await r.json();
    STATE.date = STATE.data.date;
    STATE.dates = [{date: STATE.date, label: STATE.date}];
  }
  // Load 6-month daily candles (one file, all symbols). Non-fatal if missing.
  try {
    const r = await fetch('candles.json', {cache: 'no-store'});
    if (r.ok) STATE.candles = await r.json();
  } catch (_) { STATE.candles = {}; }
  // Earnings calendar (built by a separate fetch script, not this dashboard). Missing
  // file / 404 / network error all resolve to null — no console error, empty-state page.
  try {
    const r = await fetch('earnings_calendar.json', {cache: 'no-store'});
    STATE.earningsCalendar = r.ok ? await r.json() : null;
  } catch (_) { STATE.earningsCalendar = null; }
  // Sidecar probe + studies hydration happen in parallel with route render.
  await detectSidecar();
  await hydrateStudiesFromDisk();
  installOutsideClickHandler();
  installChartTooltip();
  installThemeToggle();
  installGlobalSearch();
  renderDateStrip();
  route();
}

/* Cross-date helpers */
async function loadDateData(d) {
  try {
    const r = await fetch(`data/${d}.json`, {cache: 'no-store'});
    if (!r.ok) return null;
    return await r.json();
  } catch (e) { return null; }
}
// Walk many day files: fetch 16 at a time, then call fn(data, dateEntry) in the given order.
// One-by-one fetching costs a network round trip per day (140 days = 25s blank page on a remote host).
async function eachDateData(dates, fn) {
  for (let i = 0; i < dates.length; i += 16) {
    const chunk = dates.slice(i, i + 16);
    const datas = await Promise.all(chunk.map(d => loadDateData(d.date)));
    datas.forEach((data, j) => fn(data, chunk[j]));
  }
}
// Cache previous-day data to flag "new today" vs "repeated" stocks
const __prevCache = {};
async function getPrevDateData() {
  // Find the most recent date BEFORE STATE.date
  const idx = STATE.dates.findIndex(d => d.date === STATE.date);
  if (idx < 0 || idx + 1 >= STATE.dates.length) return null;
  const prevDate = STATE.dates[idx + 1].date;
  if (__prevCache[prevDate]) return __prevCache[prevDate];
  const d = await loadDateData(prevDate);
  __prevCache[prevDate] = d;
  return d;
}
// Cross-date symbol → snapshot index, built lazily for the Studies "Add ticker" search.
// Maps every ticker that has appeared in ANY past scan to its most recent snapshot
// (newest date wins). The Studies search box uses this to offer instant "add from past
// scan" when the user types a ticker that's already in our history.
let __symbolIndex = null;
async function buildSymbolIndex() {
  if (__symbolIndex) return __symbolIndex;
  const m = new Map();
  // Walk newest → oldest so the first match per symbol is the freshest snapshot.
  const sortedDates = [...STATE.dates].sort((a, b) => b.date.localeCompare(a.date));
  await eachDateData(sortedDates, (data, d) => {
    if (!data || !data.stocks) return;
    for (const [sym, snap] of Object.entries(data.stocks)) {
      if (!m.has(sym)) m.set(sym, { snapshot: snap, scanDate: d.date });
    }
  });
  __symbolIndex = m;
  return m;
}

// Return Set of symbols that appeared in any earlier date (cross-date dedup helper)
let __prevSymbolsSet = null;
async function getEarlierSymbolsSet() {
  if (__prevSymbolsSet) return __prevSymbolsSet;
  const idx = STATE.dates.findIndex(d => d.date === STATE.date);
  const earlier = STATE.dates.slice(idx + 1);
  const s = new Set();
  await eachDateData(earlier, (data) => {
    if (data && data.stocks) Object.keys(data.stocks).forEach(k => s.add(k));
  });
  __prevSymbolsSet = s;
  return s;
}

// Per-symbol first-seen date map; powers day1/day2/day3 labels.
// day1 = first seen TODAY (current STATE.date)
// day2 = first seen on the date immediately before STATE.date
// day3 = first seen 2+ days before STATE.date
let __firstSeenMap = null;
async function getSymbolFirstSeenMap() {
  if (__firstSeenMap) return __firstSeenMap;
  const m = new Map();
  // Walk ALL dates (oldest → newest) so the first hit wins
  const sortedDates = [...STATE.dates].sort((a, b) => a.date.localeCompare(b.date));
  await eachDateData(sortedDates, (data, d) => {
    if (!data || !data.stocks) return;
    Object.keys(data.stocks).forEach(sym => {
      if (!m.has(sym)) m.set(sym, d.date);
    });
  });
  __firstSeenMap = m;
  return m;
}
function dayLabel(firstSeenIso, currentIso) {
  if (!firstSeenIso || !currentIso) return null;
  const a = new Date(firstSeenIso + 'T00:00:00');
  const b = new Date(currentIso + 'T00:00:00');
  const diff = Math.round((b.getTime() - a.getTime()) / 86400000);
  if (diff <= 0) return 'day1';
  if (diff === 1) return 'day2';
  return 'day3';
}

// Day-label with reset override.
// If the current date's data file has `dayResets[symbol]` set, treat that symbol as day1
// for THIS date only (used when the ticker has a NEW major catalyst — vs being pure
// momentum continuation of an old catalyst). Otherwise fall back to the historical walk.
function dayLabelWithReset(sym, firstSeenMap, currentIso) {
  if (DATA?.dayResets && Object.prototype.hasOwnProperty.call(DATA.dayResets, sym)) return 'day1';
  return dayLabel(firstSeenMap.get(sym), currentIso);
}

function parseHash() {
  // Default landing route is Today's SIPs (Claude 精選 subtab kicks in via renderSips's own default).
  const h = location.hash.slice(1) || '/sips';
  const parts = h.split('/').filter(Boolean);
  let date = null, routeVal = 'sips', arg = null;
  if (parts.length && /^\d{4}-\d{2}-\d{2}$/.test(parts[0])) date = parts.shift();
  if (parts.length) routeVal = parts.shift();
  if (parts.length) arg = parts.shift();
  return { date, route: routeVal, arg };
}

// Build a hash URL that preserves the currently-viewed date. When the user is on a
// historical date (e.g. browsing 5/14's SIPs), clicking into a stock should keep them
// in 5/14's context — otherwise the stock detail jumps to today's data and triggers the
// "Symbol XXX 不在今日掃描中" message for symbols that weren't in today's scan. The latest
// date never needs to be in the URL (default behavior), so we omit it there.
function buildRouteHash(routePath) {
  const isLatest = STATE.date === STATE.dates[0]?.date;
  return '#/' + (isLatest ? '' : STATE.date + '/') + routePath;
}

// Build the prev/next navigation strip for a detail page. Inserted into the
// breadcrumb row of both renderStock and renderStudyDetail.
//   basePath    — 'stock' or 'study' (used in buildRouteHash)
//   list        — ordered array of { id, label } (id is the slug, label shown in tooltip)
//   currentId   — id of the current page
//   sourceLabel — optional badge label (e.g. "Claude", "MAGNA53")
// Returns HTML. Empty string when list has <2 items or current isn't found.
function detailNavHtml(basePath, list, currentId, sourceLabel) {
  if (!Array.isArray(list) || list.length < 2) return '';
  const idx = list.findIndex(it => it.id === currentId);
  if (idx < 0) return '';
  const prev = idx > 0 ? list[idx - 1] : null;
  const next = idx < list.length - 1 ? list[idx + 1] : null;
  const mkHref = item => buildRouteHash(basePath + '/' + item.id);
  const prevBtn = prev
    ? `<a class="detail-nav-btn" href="${mkHref(prev)}" title="Previous: ${escapeHtml(prev.label)}" aria-label="Previous">‹</a>`
    : `<span class="detail-nav-btn disabled" title="At the start" aria-disabled="true">‹</span>`;
  const nextBtn = next
    ? `<a class="detail-nav-btn" href="${mkHref(next)}" title="Next: ${escapeHtml(next.label)}" aria-label="Next">›</a>`
    : `<span class="detail-nav-btn disabled" title="At the end" aria-disabled="true">›</span>`;
  const srcBadge = sourceLabel ? `<span class="detail-nav-source" title="Walking through the ${escapeHtml(sourceLabel)} list">${escapeHtml(sourceLabel)}</span>` : '';
  return `<div class="detail-nav">${srcBadge}${prevBtn}<span class="detail-nav-pos">${idx + 1} / ${list.length}</span>${nextBtn}</div>`;
}

// Tracks which list the user was viewing when they clicked into a stock detail.
// Set by event delegation below: any click on an element with [data-nav-source]
// captures the source. The renderStock page reads this to build the correct
// prev/next list. Persists across hash navigations (in-memory) but resets on
// full page reload (sessionStorage would survive reload — not needed for now).
let __detailNavSource = null;   // 'claude' | 'codex' | 'gemini' | 'magna' |
                                 // 'scanx' | 'gappers' | 'earnings' | 'catalyst' | null (=all)
document.addEventListener('click', (e) => {
  const el = e.target.closest('[data-nav-source]');
  if (el) __detailNavSource = el.dataset.navSource || null;
}, true);   // capture phase so we run BEFORE the <a> default navigation

// Build the prev/next nav list for the Stock detail page given the source the
// user came from. Returns { list: [{id, label}], label: 'CLAUDE' | ... }.
function buildStockNavList(source) {
  // 1. Agent picks tabs (claude/codex/gemini/grok) → that agent's list, rank-sorted
  if (source === 'claude' || source === 'codex' || source === 'gemini' || source === 'grok' || source === 'ollama') {
    const picksKey = { claude: 'claudePicks', codex: 'codexPicks', gemini: 'geminiPicks', grok: 'grokPicks', ollama: 'ollamaPicks' }[source];
    const picks = (DATA[picksKey] || []).slice().sort((a, b) => (a.rank ?? 999) - (b.rank ?? 999));
    return {
      list:  picks.filter(p => DATA.stocks[p.symbol]).map(p => ({ id: p.symbol, label: p.symbol })),
      label: { claude: 'Claude', codex: 'ChatGPT', gemini: 'Gemini', grok: 'Grok', ollama: 'Ollama' }[source],
    };
  }
  // 2. MAGNA53 top-12 by score desc
  if (source === 'magna') {
    const ranked = Object.values(DATA.stocks).map(st => ({ ...st, _m53: magna53(st) }));
    ranked.sort((a, b) => b._m53.score - a._m53.score);
    return {
      list:  ranked.filter(r => r._m53.score >= 4).slice(0, 12).map(r => ({ id: r.symbol, label: r.symbol })),
      label: 'MAGNA53',
    };
  }
  // 3. SCANX — concat all sections in display order
  if (source === 'scanx') {
    const sx = DATA.scanx || {};
    const all = [
      ...(sx.gapUpEarnings   || []),
      ...(sx.gapUpGuidance   || []),
      ...(sx.gapUpOther      || []),
      ...(sx.gapDownEarnings || []),
      ...(sx.gapDownGuidance || []),
      ...(sx.gapDownOther    || []),
    ];
    return {
      list:  all.filter(e => DATA.stocks[e.symbol]).map(e => ({ id: e.symbol, label: e.symbol })),
      label: 'SCANX',
    };
  }
  // 4. Gappers — full rawGappers sorted by |chgPct| desc, dedup'd by symbol.
  //    (No DATA.stocks filter — gappers can include rows that didn't pass the
  //    ±4% / 100k threshold; clicking those still goes to renderStock which
  //    shows a slim "no scan data" page. Better to keep them in the nav list
  //    so the user can walk past them.)
  if (source === 'gappers') {
    if (window.__currentGappersNavList) {
      return { list: window.__currentGappersNavList, label: 'GAPPERS' };
    }
    const gappers = (DATA.rawGappers || []).slice()
      .sort((a, b) => Math.abs(b.chgPct || 0) - Math.abs(a.chgPct || 0));
    const seen = new Set();
    const deduped = [];
    for (const g of gappers) {
      if (!g.symbol || seen.has(g.symbol)) continue;
      seen.add(g.symbol);
      deduped.push({ id: g.symbol, label: g.symbol });
    }
    return { list: deduped, label: 'GAPPERS' };
  }
  // 5. Short Squeeze — stocks with shortRatio present, sorted by DTC desc (matches default table sort)
  if (source === 'squeeze') {
    const arr = Object.values(DATA.stocks)
      .filter(s => s.shortRatio != null)
      .sort((a, b) => b.shortRatio - a.shortRatio)
      .map(s => ({ id: s.symbol, label: s.symbol }));
    return { list: arr, label: 'Short Squeeze' };
  }
  // 6. Earnings page — DATA.stocks where type in (earnings, guidance)
  if (source === 'earnings') {
    const arr = Object.entries(DATA.stocks)
      .filter(([_, st]) => st.type === 'earnings' || st.type === 'guidance')
      .sort((a, b) => Math.abs(b[1].chgPct || 0) - Math.abs(a[1].chgPct || 0))
      .map(([k]) => ({ id: k, label: k }));
    return { list: arr, label: 'Earnings' };
  }
  // 6. Catalyst page — all stocks, |chgPct| desc
  if (source === 'catalyst') {
    const arr = Object.entries(DATA.stocks)
      .sort((a, b) => Math.abs(b[1].chgPct || 0) - Math.abs(a[1].chgPct || 0))
      .map(([k]) => ({ id: k, label: k }));
    return { list: arr, label: 'Catalyst' };
  }
  // Default fallback: all DATA.stocks by |chgPct| desc
  return {
    list: Object.entries(DATA.stocks)
      .map(([k, st]) => ({ id: k, label: k, _chg: Math.abs(st.chgPct || 0) }))
      .sort((a, b) => b._chg - a._chg),
    label: 'All',
  };
}

async function route() {
  // Always dismiss the chart-tooltip when navigating — otherwise it stays floating on the
  // new page (anchored to a bar that no longer exists). Going back from a stock detail
  // page after hovering a quarterly bar used to leave the tooltip stuck on the list view.
  if (typeof window.__hideChartTooltip === 'function') window.__hideChartTooltip();
  const { date, route: r, arg } = parseHash();
  const targetDate = date || STATE.dates[0]?.date;
  if (targetDate && targetDate !== STATE.date) {
    const url = `data/${targetDate}.json`;
    try {
      const resp = await fetch(url, {cache: 'no-store'});
      if (!resp.ok) throw new Error('404');
      STATE.data = await resp.json();
      STATE.date = targetDate;
      clearBanner();
    } catch (e) {
      const latest = STATE.dates[0]?.date;
      if (latest) {
        const resp = await fetch(`data/${latest}.json`, {cache: 'no-store'});
        STATE.data = await resp.json();
        STATE.date = latest;
        showBanner(`所選日期 ${targetDate} 無資料；顯示最新日期 (${latest})。`);
      }
    }
  }
  if (!STATE.data) return;
  DATA = STATE.data;
  document.querySelectorAll('nav .nav-links a').forEach(a => a.classList.toggle('active', a.dataset.route === r));
  renderDateStrip();
  // Invalidate previous-symbols cache when date changes
  __prevSymbolsSet = null;
  // Route transition: strip + re-add .page-anim so the entrance keyframe replays.
  // Force a reflow between removal and re-add or the browser coalesces the class flip and skips the animation.
  const _appEl = document.getElementById('app');
  if (_appEl) {
    _appEl.classList.remove('page-anim');
    void _appEl.offsetWidth;  // reflow flush
    _appEl.classList.add('page-anim');
  }
  if (r === 'sips')     return renderSips(arg);
  if (r === 'ideas')    return renderSips('ideas');  // legacy URL — Ideas is now a Today's SIPs subtab
  if (r === 'squeeze')  return renderSqueeze();
  if (r === 'earnings') return renderEarnings();
  if (r === 'earncal')  return renderEarningsCalendar();
  if (r === 'catalyst') return renderCatalyst();
  if (r === 'scanx')    return renderScanx();
  if (r === 'gappers')  return renderGappers();
  if (r === 'studies')  return renderStudies();
  if (r === 'study' && arg) return renderStudyDetail(arg);
  if (r === 'stock' && arg) return renderStock(arg);
  renderSips();
}

// Stagger helper: set --i on the first `cap` matching elements. Anything beyond gets --i: cap so
// it still fades in but doesn't extend total runtime past ~cap * step.
function staggerChildren(selector, cap = 12) {
  const els = document.querySelectorAll(selector);
  els.forEach((el, i) => el.style.setProperty('--i', String(Math.min(i, cap))));
}

window.addEventListener('hashchange', route);
// Any route change → auto-dismiss the news-popup singleton (it lives in <body>
// outside the #app render container, so route() doesn't unmount it). Belt-and-
// suspenders alongside the link's own onclick handler.
window.addEventListener('hashchange', () => {
  const p = document.getElementById('candle-news-popup-singleton');
  if (p) p.style.display = 'none';
});
document.querySelectorAll('nav .nav-links a').forEach(a => {
  a.addEventListener('click', e => {
    e.preventDefault();
    const isLatest = STATE.date === STATE.dates[0]?.date;
    location.hash = '#/' + (isLatest ? '' : STATE.date + '/') + a.dataset.route;
  });
});

function showBanner(msg) {
  document.getElementById('banner-holder').innerHTML = `<div class="warning-banner">${escapeHtml(msg)}</div>`;
}
function clearBanner() { document.getElementById('banner-holder').innerHTML = ''; }

function renderDateStrip() {
  // cal-btn shows the active date directly (e.g. "5/15 Fri") — no separate pill strip.
  const label = document.getElementById('cal-btn-label');
  if (label) {
    const active = STATE.dates.find(d => d.date === STATE.date);
    label.textContent = active ? active.label : 'Select date';
  }
  // cal-btn is rendered once in HTML body — wire its click here (idempotent)
  const calBtn = document.getElementById('cal-btn');
  if (calBtn) calBtn.onclick = e => { e.stopPropagation(); toggleCalendar(); };
}

// Attach the outside-click listener ONCE at boot (not per render)
let __outsideClickInstalled = false;
function installOutsideClickHandler() {
  if (__outsideClickInstalled) return;
  __outsideClickInstalled = true;
  document.addEventListener('click', e => {
    const popup = document.getElementById('cal-popup');
    const btn = document.getElementById('cal-btn');
    if (popup && popup.classList.contains('open') && !popup.contains(e.target) && btn && e.target !== btn && !btn.contains(e.target)) {
      popup.classList.remove('open');
    }
  });
}

function navigateDate(d) {
  const { route: r, arg } = parseHash();
  const isLatest = d === STATE.dates[0].date;
  let h = '#/';
  if (!isLatest) h += d + '/';
  h += r;
  if (arg) h += '/' + arg;
  if (location.hash === h) route();
  else location.hash = h;
}

let calMonth = null;
function toggleCalendar() {
  const popup = document.getElementById('cal-popup');
  if (popup.classList.contains('open')) { popup.classList.remove('open'); return; }
  const cur = new Date(STATE.date + 'T00:00:00');
  calMonth = { year: cur.getFullYear(), month: cur.getMonth() };
  renderCalendar();
  popup.classList.add('open');
  // Position popup near the cal-btn using fixed coords
  const btn = document.getElementById('cal-btn');
  if (btn) {
    const r = btn.getBoundingClientRect();
    popup.style.left = (r.right - 280) + 'px';
    popup.style.top  = (r.bottom + 8) + 'px';
  }
}

function renderCalendar() {
  const popup = document.getElementById('cal-popup');
  const { year, month } = calMonth;
  const monthNames = ['January','February','March','April','May','June','July','August','September','October','November','December'];
  const dowNames = ['Su','Mo','Tu','We','Th','Fr','Sa'];
  const firstDay = new Date(year, month, 1);
  const lastDay = new Date(year, month + 1, 0);
  const startWeekday = firstDay.getDay();
  const daysInMonth = lastDay.getDate();
  const dateSet = new Set(STATE.dates.map(d => d.date));
  let html = `<div class="cal-header"><button class="cal-nav-btn" id="cal-prev">‹</button><div class="month-label">${monthNames[month]} ${year}</div><button class="cal-nav-btn" id="cal-next">›</button></div><div class="cal-grid">`;
  // Sa (idx 6) + Su (idx 0) headers get the .weekend class so they render grayed.
  dowNames.forEach((d, i) => html += `<div class="cal-dow${(i === 0 || i === 6) ? ' weekend' : ''}">${d}</div>`);
  for (let i = 0; i < startWeekday; i++) {
    const prevDate = new Date(year, month, -startWeekday + i + 1);
    html += `<button class="cal-day outside" disabled>${prevDate.getDate()}</button>`;
  }
  for (let day = 1; day <= daysInMonth; day++) {
    const iso = `${year}-${String(month + 1).padStart(2,'0')}-${String(day).padStart(2,'0')}`;
    const hasData = dateSet.has(iso);
    const isActive = iso === STATE.date;
    const dow = new Date(year, month, day).getDay();
    const isWeekend = (dow === 0 || dow === 6);
    const classes = ['cal-day'];
    if (isActive) classes.push('active');
    else if (isWeekend) classes.push('weekend');
    else if (hasData) classes.push('has-data');
    else classes.push('no-data');
    // Weekends are always disabled (US market closed). Mismatched data + weekday cells use the existing no-data rule.
    const disabled = isWeekend || !hasData;
    html += `<button class="${classes.join(' ')}" data-iso="${iso}" ${disabled ? 'disabled' : ''}>${day}</button>`;
  }
  html += '</div>';
  popup.innerHTML = html;
  document.getElementById('cal-prev').onclick = e => { e.stopPropagation(); calMonth.month--; if (calMonth.month < 0) { calMonth.month = 11; calMonth.year--; } renderCalendar(); };
  document.getElementById('cal-next').onclick = e => { e.stopPropagation(); calMonth.month++; if (calMonth.month > 11) { calMonth.month = 0; calMonth.year++; } renderCalendar(); };
  popup.querySelectorAll('.cal-day:not(.outside):not(.no-data):not([disabled])').forEach(btn => {
    btn.onclick = e => { e.stopPropagation(); popup.classList.remove('open'); navigateDate(btn.dataset.iso); };
  });
}

// Generic sortable table renderer. Pass a `sortKey` string to persist the user's
// chosen sort column+direction across page navigation (e.g. clicking into a stock
// detail then coming back). The state is stored in localStorage under
// `sips-table-sort-<sortKey>`. Without sortKey, behaves exactly like before.
function makeTable(container, rows, columns, defaultSortIdx, defaultDesc, sortKey) {
  let sortIdx = defaultSortIdx, sortDir = (defaultDesc === true) ? -1 : 1;
  // Restore prior sort if a key was supplied.
  if (sortKey) {
    try {
      const saved = localStorage.getItem('sips-table-sort-' + sortKey);
      if (saved) {
        const [savedIdx, savedDir] = saved.split(',').map(Number);
        if (Number.isInteger(savedIdx) && savedIdx >= 0 && savedIdx < columns.length) {
          sortIdx = savedIdx;
          sortDir = savedDir === 1 ? 1 : -1;
        }
      }
    } catch (_) { /* localStorage may be unavailable; fall back to defaults */ }
  }
  const _persist = () => {
    if (!sortKey) return;
    try { localStorage.setItem('sips-table-sort-' + sortKey, `${sortIdx},${sortDir}`); } catch (_) {}
  };
  let isFirstRender = true;
  function render() {
    const sorted = [...rows].sort((a, b) => {
      const av = columns[sortIdx].sortVal(a);
      const bv = columns[sortIdx].sortVal(b);
      if (av == null && bv == null) return 0;
      if (av == null) return 1;
      if (bv == null) return -1;
      if (typeof av === 'number' && typeof bv === 'number') return (av - bv) * sortDir;
      return String(av).localeCompare(String(bv)) * sortDir;
    });
    let html = '<table><thead><tr>';
    columns.forEach((c, i) => {
      const sc = i === sortIdx ? (sortDir === -1 ? 'sorted-desc' : 'sorted-asc') : '';
      html += `<th class="${sc}" data-i="${i}">${c.label}</th>`;
    });
    html += '</tr></thead><tbody>';
    sorted.forEach((r, idx) => {
      // FIRST render: every row fades in. Stagger ramps up over first 12 rows then plateaus —
      // rows 12+ all share --i=12 so the total entrance never exceeds ~12 × 22ms = 264ms,
      // but no row appears instantly (fixes the "後面好像沒動畫" issue on long lists).
      // Sort clicks (isFirstRender = false) drop the class entirely so re-renders feel instant.
      const animAttr = isFirstRender ? ` class="row-anim" style="--i:${Math.min(idx, 12)}"` : '';
      html += `<tr${animAttr}>` + columns.map(c => c.render(r)).join('') + '</tr>';
    });
    html += '</tbody></table>';
    container.innerHTML = html;
    isFirstRender = false;
    container.querySelectorAll('th').forEach(th => {
      th.onclick = () => {
        const i = +th.dataset.i;
        if (i === sortIdx) sortDir = -sortDir;
        else { sortIdx = i; sortDir = -1; }
        _persist();
        render();
      };
    });
  }
  render();
}

function typeTagClass(t) {
  return ({
    'earnings':'tag-earnings','guidance':'tag-earnings',
    'analyst':'tag-analyst','news':'tag-news',
    'M&A':'tag-ma','ma':'tag-ma',
    'FDA':'tag-fda','clinical':'tag-fda','fda':'tag-fda',
    'contract':'tag-contract','momentum':'tag-momentum',
  }[t] || 'tag-momentum');
}

/* ============================================================
   MAGNA53 scoring + SIPs page
   M assive — EPS growth ≥100%, Sales ≥100%, EPS surprise ≥100%, OR Rev YoY ≥100%
   G ap up — ≥4% gap on earnings day
   N eglect — stock was quiet/under-bid before today: 3M perf ≤ 0% AND 12M perf ≤ +15% (hit)
              or 3M perf between 0–+10% (maybe). Higher than that = not neglected.
   A cceleration — Sales accel ≥25%
   5 — Short interest >5 days to cover (from Finviz shortRatio field)
   3 — ≥3 analyst price target raises (not available from our data → 'maybe')
   ============================================================ */
function magna53(s) {
  const tv = s.tv;
  const bits = { M: false, G: false, N: 'maybe', A: false, _5: 'maybe', _3: 'maybe' };
  // Gap (G)
  bits.G = Math.abs(s.chgPct) >= 4.0;
  if (tv) {
    const epsSurp = tv.surpriseEPS_pct;
    const revSurp = tv.surpriseRev_pct;
    const revYoY  = tv.yrYrRev_pct;
    const epsYoY  = tv.epsYoY_pct;
    if ((epsSurp != null && epsSurp >= 100) ||
        (revSurp != null && revSurp >= 100) ||
        (revYoY  != null && revYoY  >= 100) ||
        (epsYoY  != null && epsYoY  >= 100))  {
      bits.M = true;
    }
    if (revYoY != null && revYoY >= 25) bits.A = true;
  }
  // Neglect (N) — decided manually by Claude (via claude_picks.json `neglected: true|false`).
  // Algorithm doesn't auto-flag any more; the perf 1M/3M/6M/12M pills on the card show
  // the raw history so Claude/you can judge whether the stock was truly under-bid.
  if (s.neglected === true)       bits.N = true;
  else if (s.neglected === false) bits.N = false;
  // else: bits.N stays 'maybe' (default)
  // 5 — days-to-cover (Finviz shortRatio)
  if (s.shortRatio != null) bits._5 = s.shortRatio >= 5 ? true : false;
  // Score
  let score = 0;
  if (bits.M) score += 5;
  if (bits.G) score += 2;
  if (bits.A) score += 3;
  if (bits.N === true) score += 2;
  if (bits._5 === true) score += 1;
  const heavyCatalyst = { 'earnings': 4, 'guidance': 3, 'contract': 3, 'M&A': 3, 'ma': 3, 'FDA': 3, 'fda': 3, 'clinical': 3, 'analyst': 2 };
  score += (heavyCatalyst[s.type] || 0);
  if (s.type === 'momentum') score -= 6;
  if (s.type === 'news' && !bits.M) score -= 2;
  if (Math.abs(s.chgPct) >= 15) score += 1;
  if (s.sessions && s.sessions.length >= 2) score += 1;
  return { bits, score };
}

// Render a single MAGNA-bit chip with three states: hit / maybe / off.
function magnaChip(label, state) {
  const cls = state === true ? 'hit' : (state === 'maybe' ? 'maybe' : '');
  return `<span class="magna-bit ${cls}">${label}</span>`;
}

// Card stats line — Short Float + DTC only. Perf history is hidden per user spec; Claude makes
// the neglect call manually (set `neglected: true` on a pick in claude_picks.json to light N up).
function shortPerfLine(s) {
  // Row 1: Short Float + DTC (Finviz-sourced shorts metrics).
  const shortBits = [];
  if (s.shortFloat != null) shortBits.push(`<span class="stat-pill" title="Short Float — % of float currently shorted">Short Float ${s.shortFloat.toFixed(1)}%</span>`);
  if (s.shortRatio != null) shortBits.push(`<span class="stat-pill" title="Days to cover (short ratio)">DTC ${s.shortRatio.toFixed(1)}d</span>`);
  // Row 2: EPS / Rev Surprise % (TradingView FQ-sourced earnings surprise metrics). Pos/neg tinted.
  const surpBits = [];
  const tv = s.tv;
  if (tv && !tv.surpStale && tv.surpriseEPS_pct != null) {
    const v = tv.surpriseEPS_pct, cn = v >= 0 ? 'pos' : 'neg';
    surpBits.push(`<span class="stat-pill ${cn}" title="EPS surprise vs consensus (TradingView FQ)">EPS Surp ${(v >= 0 ? '+' : '') + v.toFixed(1)}%</span>`);
  }
  if (tv && !tv.surpStale && tv.surpriseRev_pct != null) {
    const v = tv.surpriseRev_pct, cn = v >= 0 ? 'pos' : 'neg';
    surpBits.push(`<span class="stat-pill ${cn}" title="Revenue surprise vs consensus (TradingView FQ)">Rev Surp ${(v >= 0 ? '+' : '') + v.toFixed(1)}%</span>`);
  }
  if (!shortBits.length && !surpBits.length) return '';
  return [
    shortBits.length ? `<div class="sip-shortperf">${shortBits.join('')}</div>` : '',
    surpBits.length  ? `<div class="sip-shortperf sip-shortperf-surp">${surpBits.join('')}</div>` : '',
  ].join('');
}

// Build the Forward-YoY copy block (used by both MAGNA + Claude's Pick tabs).
function forwardYoyBlock(s) {
  if (!(s.tv && s.tv.yoyBlock)) return '';
  return `<div class="sip-yoy-label"><span>Forward YoY <span class="lbl-sub">EPS / Rev</span></span><button class="sip-copy-btn" data-copy-target="sip-yoy-${s.symbol}">Copy</button></div><div class="sip-yoy-block" id="sip-yoy-${s.symbol}" data-raw="${escapeHtml(s.tv.yoyBlock)}">${colorizeYoyBlock(s.tv.yoyBlock)}</div>`;
}

// Helper: render a day-1/2/3 badge (or empty string if firstSeen unknown).
function dayBadgeHtml(s) {
  const d = s._dayLabel;
  return d ? `<span class="day-badge ${d}">${d}</span>` : '';
}

// Company logo <img> — shared by the earnings-calendar chips, the stock-detail header,
// and the Today's SIPs / picks cards. Logo files are optional (dashboard/logos/<SYM>.png,
// populated by a separate fetch job) — missing files are the common case for micro-caps,
// so onerror hides the element instead of showing a broken-image icon. Decorative only
// (alt=""), lazy-loaded since a page can render dozens of these at once.
function logoImg(sym, size) {
  if (!sym) return '';
  return `<img class="co-logo" src="logos/${encodeURIComponent(sym)}.png" style="width:${size}px;height:${size}px" onerror="this.style.display='none'" loading="lazy" alt="">`;
}

function sipCardHtml(s, idx) {
  const isFeatured = idx < 3;
  const m = s._m53;
  const chgCls = s.chgPct >= 0 ? 'pos' : 'neg';
  const sessTags = s.sessions.map(x => `<span class="tag">${x.session.toUpperCase()} <span class="dot dot-${x.direction}"></span> ${fmtPctShort(x.chgPct)}</span>`).join(' ');
  const magnaHtml = magnaChip('M', m.bits.M) + magnaChip('G', m.bits.G) + magnaChip('N', m.bits.N) + magnaChip('A', m.bits.A) + magnaChip('5', m.bits._5) + magnaChip('3', m.bits._3);
  const catalystText = s.catalyst || '(無催化劑資料)';
  return `<a class="sip-card ${isFeatured ? 'featured' : ''}" data-nav-source="magna" href="${buildRouteHash('stock/' + s.symbol)}" style="text-decoration:none;color:inherit;display:block;position:relative">
    ${saveStudyBtnHtml(s.symbol)}
    <span class="sip-rank-row"><span class="sip-rank">#${idx + 1}</span>${dayBadgeHtml(s)}</span>
    <div class="sip-header">${logoImg(s.symbol, 20)}<div class="sip-sym">${s.symbol}</div><div class="sip-chg ${chgCls}">${fmtPct(s.chgPct)}</div></div>
    <div class="sip-name">${escapeHtml(s.name)}</div>
    <div class="sip-meta">${sessTags} <span class="tag ${typeTagClass(s.type)}">${s.type}</span></div>
    <div class="magna-bits">${magnaHtml}</div>
    ${shortPerfLine(s)}
    <div class="sip-catalyst">${escapeHtml(catalystText)}</div>
    ${forwardYoyBlock(s)}
  </a>`;
}

// Per-agent labels + picks-file paths. Used by pickCardHtml() to render the correct
// empty-state message and by renderSips() to drive subtab rendering.
const PICK_SOURCES = {
  claude: { label: 'Claude',  picksFile: 'claude_picks.json', cssClass: 'claude-pick', rankClass: 'claude-rank' },
  codex:  { label: 'ChatGPT', picksFile: 'codex_picks.json',  cssClass: 'codex-pick',  rankClass: 'codex-rank'  },
  gemini: { label: 'Gemini',  picksFile: 'gemini_picks.json', cssClass: 'gemini-pick', rankClass: 'gemini-rank' },
  grok:   { label: 'Grok',    picksFile: 'grok_picks.json',   cssClass: 'grok-pick',   rankClass: 'grok-rank'   },
  ollama:   { label: 'Ollama',    picksFile: 'ollama_picks.json',   cssClass: 'ollama-pick',   rankClass: 'ollama-rank'   },
};

// Generic Pick card — renders any of the 3 agents (claude / codex / gemini) with the
// right colors + empty-state message. Card uses generic _pickRationale / _pickIntent /
// _pickDirMismatch fields on the stock object; legacy _claudeRationale / _claudeIntent
// fields are still populated for the Claude tab so saveStudyBtnHtml + any older callers
// keep working without modification.
function pickCardHtml(s, idx, sourceKey = 'claude') {
  const src = PICK_SOURCES[sourceKey] || PICK_SOURCES.claude;
  const isFeatured = idx < 3;
  const chgCls = s.chgPct >= 0 ? 'pos' : 'neg';
  const sessTags = s.sessions.map(x => `<span class="tag">${x.session.toUpperCase()} <span class="dot dot-${x.direction}"></span> ${fmtPctShort(x.chgPct)}</span>`).join(' ');
  const rationale = s._pickRationale || s._claudeRationale || '';
  // Render the agent's rationale with the same lightweight markdown subset as
  // news-detail bodies: **bold** → <strong>, single \n → <br>. Without this
  // the literal "**...**" asterisks leak through into the card (a recurring
  // user complaint — see memory feedback_verify_render_after_data_changes).
  const rationaleHtml = rationale
    ? `<div class="claude-rationale">${escapeHtml(rationale).replace(/\*\*([^*\n]+?)\*\*/g, '<strong>$1</strong>').replace(/\n/g, '<br>')}</div>`
    : `<div class="claude-rationale claude-rationale-empty">（${src.label} 尚未提供分析——在 <code>D:\\SIPs\\${src.picksFile}</code> 寫入 <code>{"symbol":"${s.symbol}","rationale":"..."}</code> 後 rebuild 即可。）</div>`;
  const intent = s._pickIntent || s._claudeIntent;
  const mismatchBanner = s._pickDirMismatch
    ? `<div class="dir-mismatch-banner">⚠️ 方向不符：intent=<b>${intent}</b> 但 chgPct=${fmtPctShort(s.chgPct)}</div>`
    : '';
  // (Mini preview candle chart removed per user request — too much vertical
  // real estate for a thumbnail. Full chart still shown on the stock-detail page.)
  const miniCandle = '';
  return `<a class="sip-card ${src.cssClass} ${isFeatured ? 'featured' : ''} ${s._pickDirMismatch ? 'dir-mismatch' : ''}" data-nav-source="${sourceKey}" href="${buildRouteHash('stock/' + s.symbol)}" style="text-decoration:none;color:inherit;display:block;position:relative">
    ${saveStudyBtnHtml(s.symbol, rationale, intent)}
    <span class="sip-rank-row"><span class="sip-rank ${src.rankClass}">#${idx + 1}</span>${dayBadgeHtml(s)}</span>
    ${mismatchBanner}
    <div class="sip-header">${logoImg(s.symbol, 20)}<div class="sip-sym">${s.symbol}</div><div class="sip-chg ${chgCls}">${fmtPct(s.chgPct)}</div></div>
    <div class="sip-name">${escapeHtml(s.name)}</div>
    <div class="sip-meta">${sessTags} <span class="tag ${typeTagClass(s.type)}">${s.type}</span></div>
    ${shortPerfLine(s)}
    ${miniCandle}
    <div class="claude-rationale-label">${src.label} 分析</div>
    ${rationaleHtml}
    ${forwardYoyBlock(s)}
  </a>`;
}

// Backwards-compat alias for any older callers that reference the previous name.
const claudePickCardHtml = (s, idx) => pickCardHtml(s, idx, 'claude');

// Today's SIPs filter — same shape as STUDIES_FILTER (Set of keys).
// Sentinel keys (start with `__`) act as section filters; tag labels are
// regular strings AND'd with the section filters:
//   __long  / __short          — direction (intent for picks tabs, chgPct sign for MAGNA)
//   __day1 / __day2 / __day3   — day classification (per dayLabelWithReset)
//   <tag>                      — catalyst type (earnings / M&A / FDA / contract / …)
// Empty set = no filter, show everything (replaces the old SHOW_MISMATCHED_PICKS).
const SIPS_FILTER = new Set();

// Returns true if a stock row matches the active filter. `isPicksTab` flips the
// direction-detection rule between intent-based (picks tabs) and chgPct-based (MAGNA).
function sipsMatchesFilter(s, isPicksTab) {
  if (SIPS_FILTER.size === 0) return true;
  const dirOptions = ['__long', '__short'].filter(k => SIPS_FILTER.has(k));
  if (dirOptions.length > 0) {
    const dir = isPicksTab
      ? (s._pickIntent || (s.chgPct > 0 ? 'long' : 'short'))
      : (s.chgPct > 0 ? 'long' : 'short');
    if (!dirOptions.includes('__' + dir)) return false;
  }
  const dayOptions = ['__day1', '__day2', '__day3'].filter(k => SIPS_FILTER.has(k));
  if (dayOptions.length > 0) {
    const dl = '__' + (s._dayLabel || 'day1');
    if (!dayOptions.includes(dl)) return false;
  }
  const tagOptions = [...SIPS_FILTER].filter(k => !k.startsWith('__'));
  if (tagOptions.length > 0) {
    const t = (s.type || '').toLowerCase();
    if (!tagOptions.some(tag => (tag || '').toLowerCase() === t)) return false;
  }
  return true;
}

// Cached symbol→first-seen map for the SIPs filter popup. Populated by renderSips()
// immediately before each paint so the Day count section can show numbers
// without an extra async fetch.
let __sipsFirstSeenCache = null;

// ── Filter / sort popup show + dismiss helpers (with fade in/out) ──
// Shared by the SIPs filter popup, Studies filter popup, Studies sort popup.
// CSS handles the actual transition; JS toggles .show/.fading classes and
// schedules removeChild after the transition window so DOM stays clean.
function showFilterPopup(pop) {
  // Double rAF: the first frame paints with opacity:0; the next frame
  // toggles .show so the transition actually animates the change. A single
  // rAF often skips the transition because the styles get coalesced.
  requestAnimationFrame(() => {
    requestAnimationFrame(() => pop.classList.add('show'));
  });
}
function dismissFilterPopup(pop) {
  if (!pop || !pop.parentNode || pop.classList.contains('fading')) return;
  pop.classList.add('fading');
  pop.classList.remove('show');
  setTimeout(() => { try { pop.remove(); } catch (_) {} }, 200);
}

// Opens the Today's-SIPs filter popup. Three sections:
//   • Direction (LONG / SHORT)
//   • Day (day1 / day2 / day3)
//   • Catalyst tag (earnings / M&A / FDA / contract / news / …)
// Selecting within a section = OR. Across sections = AND. Mirrors the My
// Studies filter popup so the UX is consistent.
function openSipsFilterPopup(btn, subtab) {
  // Close other popup variants first (only one open at a time). Fade them out
  // so the swap between popup types feels smooth.
  document.querySelectorAll('.sips-filter-popup, .studies-filter-popup').forEach(p => dismissFilterPopup(p));
  const rect = btn.getBoundingClientRect();
  const pop = document.createElement('div');
  pop.className = 'studies-filter-popup sips-filter-popup';
  // position: ABSOLUTE so the popup tracks the button as the user scrolls.
  // Coords are in DOCUMENT space (viewport + scrollX/scrollY).
  pop.style.position = 'absolute';
  pop.style.top  = `${rect.bottom + window.pageYOffset + 6}px`;
  pop.style.left = `${Math.min(rect.left + window.pageXOffset, document.documentElement.clientWidth + window.pageXOffset - 312)}px`;
  pop.style.zIndex = '1500';
  // Count rows from THE CURRENT TAB's visible row-set, not all DATA.stocks.
  //   • magna tab   → MAGNA53 top-12 (score >= 4)
  //   • picks tabs  → that agent's picks (intersected with DATA.stocks)
  // This matches the counts the user sees in the rendered grid.
  const bySym = DATA.stocks || {};
  let rowsForCount = [];
  const isPicksTab = (subtab === 'claude' || subtab === 'codex' || subtab === 'gemini' || subtab === 'grok' || subtab === 'ollama');
  if (subtab === 'magna') {
    const all = Object.values(bySym).map(s => ({ ...s, _m53: magna53(s) }));
    all.sort((a, b) => b._m53.score - a._m53.score);
    rowsForCount = all.filter(r => r._m53.score >= 4).slice(0, 12);
  } else if (isPicksTab) {
    const pickArrayField = { claude: 'claudePicks', codex: 'codexPicks', gemini: 'geminiPicks', grok: 'grokPicks', ollama: 'ollamaPicks' }[subtab];
    const picks = Array.isArray(DATA[pickArrayField]) ? DATA[pickArrayField] : [];
    rowsForCount = picks
      .map(p => bySym[p.symbol] ? { ...bySym[p.symbol], _pickIntent: p.intent || 'long' } : null)
      .filter(Boolean);
  } else {
    rowsForCount = Object.values(bySym);
  }
  // Apply day labels (cached firstSeen map populated by renderSips).
  if (__sipsFirstSeenCache) {
    for (const r of rowsForCount) r._dayLabel = dayLabelWithReset(r.symbol, __sipsFirstSeenCache, DATA.date);
  } else {
    for (const r of rowsForCount) r._dayLabel = 'day1';
  }
  const dirOf = r => isPicksTab
    ? (r._pickIntent || (r.chgPct > 0 ? 'long' : 'short'))
    : (r.chgPct > 0 ? 'long' : 'short');
  const longCount  = rowsForCount.filter(r => dirOf(r) === 'long').length;
  const shortCount = rowsForCount.filter(r => dirOf(r) === 'short').length;
  const day1Count  = rowsForCount.filter(r => (r._dayLabel || 'day1') === 'day1').length;
  const day2Count  = rowsForCount.filter(r => r._dayLabel === 'day2').length;
  const day3Count  = rowsForCount.filter(r => r._dayLabel === 'day3').length;
  const tagCounts = new Map();
  rowsForCount.forEach(r => {
    const t = (r.type || '').trim();
    if (!t) return;
    tagCounts.set(t, (tagCounts.get(t) || 0) + 1);
  });
  const renderOptions = () => {
    const longChecked  = SIPS_FILTER.has('__long');
    const shortChecked = SIPS_FILTER.has('__short');
    const day1Checked  = SIPS_FILTER.has('__day1');
    const day2Checked  = SIPS_FILTER.has('__day2');
    const day3Checked  = SIPS_FILTER.has('__day3');
    const dirHtml = `
      <div class="sf-section-label">Direction</div>
      <div class="sf-option ${longChecked ? 'checked' : ''}" data-key="__long">
        <span class="tag direction-pill pos" style="font-weight:700;letter-spacing:0.6px;padding:1px 8px;font-size:11px;pointer-events:none;background:rgba(0,168,126,0.10);color:var(--pos)">LONG</span>
        <span class="sf-count">${longCount}</span>
      </div>
      <div class="sf-option ${shortChecked ? 'checked' : ''}" data-key="__short">
        <span class="tag direction-pill neg" style="font-weight:700;letter-spacing:0.6px;padding:1px 8px;font-size:11px;pointer-events:none;background:rgba(226,59,74,0.10);color:var(--neg)">SHORT</span>
        <span class="sf-count">${shortCount}</span>
      </div>
    `;
    const dayHtml = `
      <div class="sf-section-label" style="margin-top:8px">Day</div>
      <div class="sf-option ${day1Checked ? 'checked' : ''}" data-key="__day1">
        <span class="day-badge day1" style="pointer-events:none">day1</span>
        <span class="sf-count">${day1Count}</span>
      </div>
      <div class="sf-option ${day2Checked ? 'checked' : ''}" data-key="__day2">
        <span class="day-badge" style="pointer-events:none;background:rgba(73,79,223,0.10);color:var(--primary);padding:1px 8px;border-radius:var(--r-pill);font-size:11px;font-weight:700">day2</span>
        <span class="sf-count">${day2Count}</span>
      </div>
      <div class="sf-option ${day3Checked ? 'checked' : ''}" data-key="__day3">
        <span class="day-badge" style="pointer-events:none;background:rgba(160,164,170,0.18);color:var(--mute);padding:1px 8px;border-radius:var(--r-pill);font-size:11px;font-weight:700">day3</span>
        <span class="sf-count">${day3Count}</span>
      </div>
    `;
    let tagHtml = '<div class="sf-section-label" style="margin-top:8px">Catalyst tag</div>';
    if (tagCounts.size === 0) {
      tagHtml += '<div class="sf-empty" style="padding:8px 14px 4px">No catalyst tags in this scan.</div>';
    } else {
      const sortedTags = [...tagCounts.entries()].sort((a, b) => b[1] - a[1]);
      tagHtml += sortedTags.map(([tag, n]) => {
        const isChecked = SIPS_FILTER.has(tag);
        return `<div class="sf-option ${isChecked ? 'checked' : ''}" data-key="${escapeHtml(tag)}">
          <span class="tag ${typeTagClass(tag)}" style="padding:1px 8px;font-size:11px;pointer-events:none">${escapeHtml(tag)}</span>
          <span class="sf-count">${n}</span>
        </div>`;
      }).join('');
    }
    return dirHtml + dayHtml + tagHtml;
  };
  pop.innerHTML = `
    <div class="sf-head">
      <span>Filter</span>
      <button class="sf-clear" type="button" ${SIPS_FILTER.size ? '' : 'disabled'}>Clear all</button>
    </div>
    <div class="sf-options-host">${renderOptions()}</div>
  `;
  document.body.appendChild(pop);
  showFilterPopup(pop);
  const rerenderPopupAndSips = () => {
    pop.querySelector('.sf-options-host').innerHTML = renderOptions();
    pop.querySelector('.sf-clear').disabled = SIPS_FILTER.size === 0;
    renderSips(subtab);
    // After renderSips rebuilds the toolbar, re-anchor the popup (document coords).
    const newBtn = document.getElementById('sips-filter-btn');
    if (newBtn) {
      const r = newBtn.getBoundingClientRect();
      pop.style.top  = `${r.bottom + window.pageYOffset + 6}px`;
      pop.style.left = `${Math.min(r.left + window.pageXOffset, document.documentElement.clientWidth + window.pageXOffset - 312)}px`;
    }
  };
  pop.querySelector('.sf-options-host').addEventListener('click', ev => {
    const opt = ev.target.closest('.sf-option');
    if (!opt) return;
    ev.preventDefault(); ev.stopPropagation();
    const key = opt.dataset.key;
    if (SIPS_FILTER.has(key)) SIPS_FILTER.delete(key);
    else SIPS_FILTER.add(key);
    rerenderPopupAndSips();
  });
  pop.querySelector('.sf-clear').addEventListener('click', ev => {
    ev.preventDefault(); ev.stopPropagation();
    SIPS_FILTER.clear();
    rerenderPopupAndSips();
  });
  // Auto-close on mouseleave (200ms grace period so the cursor can briefly
  // dip out without dismissing the popup). Click-outside fallback below.
  let __leaveTimer = null;
  const __scheduleClose = () => {
    if (__leaveTimer) clearTimeout(__leaveTimer);
    __leaveTimer = setTimeout(() => { dismissFilterPopup(pop); }, 200);
  };
  const __cancelClose = () => {
    if (__leaveTimer) { clearTimeout(__leaveTimer); __leaveTimer = null; }
  };
  pop.addEventListener('mouseleave', __scheduleClose);
  pop.addEventListener('mouseenter', __cancelClose);
  btn.addEventListener('mouseenter', __cancelClose);
  setTimeout(() => {
    const onDocClick = ev => {
      const btnNow = document.getElementById('sips-filter-btn');
      if (!pop.contains(ev.target) && !(btnNow && btnNow.contains(ev.target))) {
        dismissFilterPopup(pop);
        document.removeEventListener('click', onDocClick);
      }
    };
    document.addEventListener('click', onDocClick);
  }, 0);
}

// Daily Case — one liquid stock per day: ex-ante call → actual → cause (daily_case.py)
function dailyCaseHtml(c) {
  if (!c) return '';
  const f = v => (v == null ? '–' : (v >= 0 ? '+' : '') + Number(v).toFixed(1) + '%');
  const fs_ = v => `<span class="${v >= 0 ? 'pos' : 'neg'}">${f(v)}</span>`;
  const a = c.actual || {};
  const res = c.result ? `<span class="dc-res ${c.result === 'HIT' ? 'hit' : 'miss'}">${c.result}${c.intraday_result ? ' · intraday ' + c.intraday_result : ''}</span>` : '<span class="dc-res open">open</span>';
  const dir = `<span class="dc-dir ${c.direction === 'up' ? 'pos' : 'neg'}"><span class="material-symbols-outlined">${c.direction === 'up' ? 'trending_up' : 'trending_down'}</span>${c.direction === 'up' ? 'UP' : 'DOWN'}</span>`;
  return `<div class="sip-card dc-card">
    <div class="dc-head"><span class="dc-tag">DAILY CASE</span><a class="sip-sym" href="#/${c.date}/stock/${c.symbol}">${escapeHtml(c.symbol)}</a>${dir}${res}</div>
    <div class="dc-row"><span class="dc-label">Thesis</span><span>${escapeHtml(c.thesis || '')}</span></div>
    ${c.actual ? `<div class="dc-row"><span class="dc-label">Actual</span><span>gap ${fs_(a.gap_pct)} · open→close ${fs_(a.intra_pct)} · day ${fs_(a.day_pct)} · high ${fs_(a.hi_pct)} · low ${fs_(a.lo_pct)}</span></div>` : ''}
    ${c.cause ? `<div class="dc-row"><span class="dc-label">Cause</span><span>${escapeHtml(c.cause)}</span></div>` : ''}
    ${c.lesson ? `<div class="dc-row"><span class="dc-label">Lesson</span><span>${escapeHtml(c.lesson)}</span></div>` : ''}
  </div>`;
}
async function renderSips(subtab) {
  // Subtabs (4 total):
  //   'claude' (default) — Claude-curated picks  → reads DATA.claudePicks
  //   'codex'            — ChatGPT (via Codex CLI) picks → reads DATA.codexPicks
  //   'gemini'           — Google Gemini picks            → reads DATA.geminiPicks
  //   'magna'            — MAGNA53 algorithmic ranking
  // The three picks tabs share pickCardHtml() — colors / labels from PICK_SOURCES.
  // URL routing: '/sips' (default Claude), '/sips/codex', '/sips/gemini', '/sips/grok', '/sips/magna'.
  const validTabs = ['claude', 'codex', 'gemini', 'grok', 'ollama', 'magna', 'ideas'];
  const tab = validTabs.includes(subtab) ? subtab : 'claude';
  const isPicksTab = (tab === 'claude' || tab === 'codex' || tab === 'gemini' || tab === 'grok' || tab === 'ollama');
  const app = document.getElementById('app');
  app.innerHTML = `
    <h2 class="page-title">Today's SIPs</h2>
    <div class="subtabs" id="sips-subtabs">
      <div class="subtab ${tab === 'claude' ? 'active' : ''}" data-sub="claude">Claude</div>
      <div class="subtab ${tab === 'codex'  ? 'active' : ''}" data-sub="codex">ChatGPT</div>
      <div class="subtab ${tab === 'gemini' ? 'active' : ''}" data-sub="gemini">Gemini</div>
      <div class="subtab ${tab === 'grok'   ? 'active' : ''}" data-sub="grok">Grok</div>
      <div class="subtab ${tab === 'ollama'   ? 'active' : ''}" data-sub="ollama">Ollama</div>
      <div class="subtab ${tab === 'magna'  ? 'active' : ''}" data-sub="magna">MAGNA53</div>
      <div class="subtab ${tab === 'ideas'  ? 'active' : ''}" data-sub="ideas">Ideas</div>
      <span class="subtab-hint" id="sips-hint"></span>
      ${tab === 'ideas' ? '' : `<button class="studies-filter-btn ${SIPS_FILTER.size > 0 ? 'active' : ''}" id="sips-filter-btn" type="button" title="Filter by direction / day / catalyst tag" style="margin-left:auto">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3"></polygon>
        </svg>
        <span>Filter</span>
        ${SIPS_FILTER.size > 0 ? `<span class="studies-filter-count">${SIPS_FILTER.size}</span>` : ''}
      </button>`}
    </div>
    <div id="sips-stack"></div>`;
  // Wire subtab clicks → re-route via hash. Claude is the default (no suffix), others get
  // a /<tab> suffix.
  document.querySelectorAll('#sips-subtabs .subtab').forEach(t => {
    t.onclick = () => {
      const sub = t.dataset.sub;
      const isLatest = STATE.date === STATE.dates[0]?.date;
      location.hash = '#/' + (isLatest ? '' : STATE.date + '/') + 'sips' + (sub === 'claude' ? '' : '/' + sub);
    };
  });
  // Wire SIPs filter button — opens a popup with Direction / Day / Catalyst sections.
  // Pass the RESOLVED `tab` (always 'claude'/'codex'/'gemini'/'magna') not the raw
  // `subtab` parameter — which is `undefined` when the user lands on the default
  // Claude route. Passing undefined caused the popup to fall through to the
  // "all DATA.stocks" branch, giving wrong counts (e.g. 28 long + 6 short = 34
  // even when the Claude tab only had 10 picks).
  document.getElementById('sips-filter-btn')?.addEventListener('click', e => {
    e.preventDefault(); e.stopPropagation();
    const ownPopup = document.querySelector('.sips-filter-popup:not(.fading)');
    if (ownPopup) { dismissFilterPopup(ownPopup); return; }
    openSipsFilterPopup(e.currentTarget, tab);
  });
  // Day1/2/3 label: walk previous date snapshots so a ticker that already showed up earlier in the
  // week gets tagged day2 / day3 instead of day1. The map is cached across calls within a session.
  const firstSeen = await getSymbolFirstSeenMap();
  __sipsFirstSeenCache = firstSeen;   // expose for the filter popup's day-count section
  const rows = Object.values(DATA.stocks).map(s => ({
    ...s,
    _m53: magna53(s),
    _dayLabel: dayLabelWithReset(s.symbol, firstSeen, DATA.date),
  }));
  const stack = document.getElementById('sips-stack');
  const hint = document.getElementById('sips-hint');
  hint.textContent = '';
  if (tab === 'ideas') {
    const ideas = (DATA.tradeIdeas || []).slice().sort((a, b) => (a.rank ?? 99) - (b.rank ?? 99));
    let html = ideas.length
      ? '<div class="sip-grid">' + ideas.map((i, idx) => ideaCardHtml(i, idx)).join('') + '</div>'
      : `<div class="sip-empty">本日尚未產出交易機會 — /SIPs 盤前寫入 <code>trade_ideas.json</code> 後顯示。</div>`;
    if (ideas.length) hint.textContent = `${ideas.length} ideas · 盤前撰寫 · 非投資建議`;
    html = dailyCaseHtml(DATA.dailyCase) + html;
    stack.innerHTML = html;
    staggerChildren('.sip-grid > .sip-card', 12);
    return;
  }
  if (tab === 'magna') {
    rows.sort((a, b) => b._m53.score - a._m53.score);
    const topAll = rows.filter(r => r._m53.score >= 4).slice(0, 12);
    const top = topAll.filter(s => sipsMatchesFilter(s, false));
    const droppedCount = topAll.length - top.length;
    if (top.length === 0) {
      stack.innerHTML = topAll.length === 0
        ? `<div class="sip-empty">No SIPs for ${STATE.date}. Use the date selector to view another day's scan.</div>`
        : `<div class="sip-empty">All ${topAll.length} MAGNA53 candidates filtered out. Adjust the Filter to see them.</div>`;
      return;
    }
    if (droppedCount > 0) hint.textContent = `${top.length} shown · ${droppedCount} filtered`;
    stack.innerHTML = '<div class="sip-grid">' + top.map((s, idx) => sipCardHtml(s, idx)).join('') + '</div>';
  } else {
    // Picks tabs (claude / codex / gemini) — same render logic, different source array.
    // Each agent's picks come from DATA.<source>Picks. Direction-match rule: long pick
    // must be gap-up (chgPct > 0), short pick must be gap-down. SHOW_MISMATCHED_PICKS
    // toggles dropping mismatches vs. showing them with a warning banner.
    const srcMeta = PICK_SOURCES[tab];
    const pickArrayField = { claude: 'claudePicks', codex: 'codexPicks', gemini: 'geminiPicks', grok: 'grokPicks', ollama: 'ollamaPicks' }[tab];
    const picks = Array.isArray(DATA[pickArrayField]) ? DATA[pickArrayField].slice() : [];
    picks.sort((a, b) => (a.rank ?? 999) - (b.rank ?? 999));
    const bySym = Object.fromEntries(rows.map(r => [r.symbol, r]));
    const isMismatch = s => {
      if (s._pickIntent === 'long')  return !(s.chgPct > 0);
      if (s._pickIntent === 'short') return !(s.chgPct < 0);
      return false;
    };
    const all = picks
      .map(p => bySym[p.symbol]
        ? {
            ...bySym[p.symbol],
            _pickRationale:   p.rationale,
            _pickIntent:      p.intent || 'long',
            _claudeRationale: tab === 'claude' ? p.rationale : undefined,
            _claudeIntent:    tab === 'claude' ? (p.intent || 'long') : undefined,
          }
        : null)
      .filter(Boolean)
      .map(s => ({ ...s, _pickDirMismatch: isMismatch(s) }));
    // Picks are no longer hidden by direction mismatch automatically. Mismatched
    // picks still get the warning banner + red border (see pickCardHtml + CSS).
    // To hide them, user filters by direction in the Filter popup.
    const enriched = all.filter(s => sipsMatchesFilter(s, true));
    const droppedCount = all.length - enriched.length;
    if (enriched.length === 0) {
      const hiddenNote = droppedCount > 0 ? `（${droppedCount} 筆被 Filter 隱藏，按上方 Filter 調整）` : '';
      const cmdHint = tab === 'claude'
        ? '在 Claude Code 跑 <code>/SIPs</code>。'
        : tab === 'ollama'
        ? '本機跑 <code>D:\SIPs\ollama-sips.cmd</code>（或請 Claude 跑 <code>/SIPs-ollama-picks</code>）。'
        : `在 ${({codex:'Codex',gemini:'Gemini',grok:'Grok'})[tab]} CLI 跑 <code>/SIPs</code>(統一版,預設從頭跑完整一輪)。`;
      stack.innerHTML = `<div class="sip-empty">尚無 ${srcMeta.label} 的清單${hiddenNote}。<br><br>${cmdHint}<br><br>或在 <code>D:\\SIPs\\${srcMeta.picksFile}</code> 手動加入 <code>{"picks":[{"symbol":"X","rank":1,"rationale":"...","intent":"long"}]}</code> 後 rebuild dashboard 即可看到。</div>`;
      return;
    }
    if (droppedCount > 0) {
      hint.textContent = `${enriched.length} shown · ${droppedCount} filtered`;
    }
    stack.innerHTML = '<div class="sip-grid">' + enriched.map((s, idx) => pickCardHtml(s, idx, tab)).join('') + '</div>';
  }
  staggerChildren('.sip-grid > .sip-card', 12);
  // Wire up Copy buttons (don't navigate when clicking copy)
  stack.querySelectorAll('.sip-copy-btn').forEach(btn => {
    btn.addEventListener('click', async (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      const tgt = document.getElementById(btn.dataset.copyTarget);
      if (!tgt) return;
      const text = tgt.dataset.raw || tgt.textContent;
      try { await navigator.clipboard.writeText(text); }
      catch (e) { const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove(); }
      btn.textContent = 'Copied!'; btn.classList.add('copied');
      setTimeout(() => { btn.textContent = 'Copy'; btn.classList.remove('copied'); }, 1200);
    });
  });
}

function renderEarnings() {
  const app = document.getElementById('app');
  const pre = [], post = [];
  Object.values(DATA.stocks).filter(s => s.type === 'earnings' && s.tv).forEach(s => {
    s.sessions.forEach(sess => {
      const row = {...s, _sess: sess};
      (sess.session === 'pre' ? pre : post).push(row);
    });
  });
  // Default = combined view (both pre + post visible from the start)
  const active = new Set(['pre', 'post']);
  app.innerHTML = `
    <h2 class="page-title">Earnings Results</h2>
    <div class="subtabs">
      <div class="subtab active" data-sess="pre">Pre-Market (${pre.length})</div>
      <div class="subtab active" data-sess="post">Post-Market (${post.length})</div>
      <span class="subtab-hint" id="ear-hint"></span>
    </div>
    <div id="ear-stack"></div>
  `;
  // Standard columns (single-session view)
  const baseCols = [
    { label: 'Symbol',    sortVal: r => r.symbol,                  render: r => `<td class="sym">${r.symbol}</td>` },
    { label: 'EPS Surp $', sortVal: r => r.tv.surpriseEPS_dollar,  render: r => `<td class="num ${cls(r.tv.surpriseEPS_dollar)}">${fmtEps(r.tv.surpriseEPS_dollar)}</td>` },
    { label: 'EPS Surp %', sortVal: r => r.tv.surpriseEPS_pct,     render: r => `<td class="num ${cls(r.tv.surpriseEPS_pct)}">${fmtPct(r.tv.surpriseEPS_pct)}</td>` },
    { label: 'EPS YoY',   sortVal: r => r.tv.epsYoY_pct,           render: r => `<td class="num ${cls(r.tv.epsYoY_pct)}">${fmtPct(r.tv.epsYoY_pct)}</td>` },
    { label: 'Actual',    sortVal: r => r.tv.latestEPS,            render: r => `<td class="num">${fmtEps(r.tv.latestEPS)}</td>` },
    { label: 'Consensus', sortVal: r => r.tv.consensusEPS,         render: r => `<td class="num">${fmtEps(r.tv.consensusEPS)}</td>` },
    { label: '1 Yr Ago',  sortVal: r => r.tv.priorYrEPS,           render: r => `<td class="num">${fmtEps(r.tv.priorYrEPS)}</td>` },
    { label: 'Actual Rev',sortVal: r => r.tv.latestRev_M,          render: r => `<td class="num">${fmtRev(r.tv.latestRev_M)}</td>` },
    { label: 'Cons Rev',  sortVal: r => r.tv.consensusRev_M,       render: r => `<td class="num">${fmtRev(r.tv.consensusRev_M)}</td>` },
    { label: 'Rev Surp %',sortVal: r => r.tv.surpriseRev_pct,      render: r => `<td class="num ${cls(r.tv.surpriseRev_pct)}">${fmtPct(r.tv.surpriseRev_pct)}</td>` },
    { label: 'YoY Rev',   sortVal: r => r.tv.yrYrRev_pct,          render: r => `<td class="num ${cls(r.tv.yrYrRev_pct)}">${fmtPct(r.tv.yrYrRev_pct)}</td>` },
    { label: 'Today %Chg',sortVal: r => r._sess.chgPct,            render: r => `<td class="num ${cls(r._sess.chgPct)}">${fmtPct(r._sess.chgPct)}</td>` },
  ];
  // Combined columns: insert Session as second column when both sessions are active.
  // Session label reads _sessLabel ("PRE", "POST", or "BOTH") set during dedupe below.
  const combinedCols = [
    baseCols[0],
    { label: 'Session', sortVal: r => r._sessLabel || r._sess.session, render: r => `<td><span class="tag" style="padding:2px 8px;font-size:10px">${r._sessLabel || r._sess.session.toUpperCase()}</span></td>` },
    ...baseCols.slice(1),
  ];
  // Dedupe pre + post rows by symbol. If a ticker appears in BOTH sessions, keep the row
  // with the larger |chgPct| and tag _sessLabel = "BOTH" so the table shows one row per ticker.
  function dedupeCombined(pre, post) {
    const bySym = new Map();
    for (const r of [...pre, ...post]) {
      const existing = bySym.get(r.symbol);
      if (!existing) {
        bySym.set(r.symbol, { ...r, _sessLabel: r._sess.session.toUpperCase() });
      } else {
        const better = Math.abs(r._sess.chgPct) > Math.abs(existing._sess.chgPct) ? r : existing;
        bySym.set(r.symbol, { ...existing, _sess: better._sess, _sessLabel: 'BOTH' });
      }
    }
    return Array.from(bySym.values());
  }
  // After Session insertion, default-sort index shifts: YoY Rev is now at idx 8 (was 7)
  function bindEarningsRowClicks(container) {
    container.querySelectorAll('tbody tr').forEach(tr => {
      tr.style.cursor = 'pointer';
      tr.dataset.navSource = 'earnings';   // captured by document click handler
      tr.onclick = () => {
        const sym = tr.querySelector('td.sym')?.textContent?.trim();
        if (sym) location.hash = buildRouteHash('stock/' + sym);
      };
    });
  }
  function rerender() {
    const stack = document.getElementById('ear-stack');
    const hint = document.getElementById('ear-hint');
    document.querySelectorAll('.subtab[data-sess]').forEach(t => t.classList.toggle('active', active.has(t.dataset.sess)));
    hint.textContent = '';
    stack.innerHTML = '';
    let body;
    if (active.size === 2) {
      const combined = dedupeCombined(pre, post);
      const wrap = document.createElement('div');
      wrap.className = 'panel';
      wrap.innerHTML = `<div class="panel-header">Pre-Market / Post-Market</div><div class="panel-body"></div>`;
      stack.appendChild(wrap);
      body = wrap.querySelector('.panel-body');
      makeTable(body, combined, combinedCols, 11, true, 'earnings-combined');   // default sort: YoY Rev desc
    } else {
      const sess = active.has('pre') ? 'pre' : 'post';
      const data = sess === 'pre' ? pre : post;
      const wrap = document.createElement('div');
      wrap.className = 'panel';
      wrap.innerHTML = `<div class="panel-body"></div>`;
      stack.appendChild(wrap);
      body = wrap.querySelector('.panel-body');
      makeTable(body, data, baseCols, 10, true, 'earnings-base');   // default sort: YoY Rev desc
    }
    bindEarningsRowClicks(body);
    new MutationObserver(() => bindEarningsRowClicks(body)).observe(body, { childList: true, subtree: true });
  }
  document.querySelectorAll('.subtab[data-sess]').forEach(t => {
    t.onclick = (ev) => {
      const s = t.dataset.sess;
      if (ev.shiftKey) {
        if (active.has(s)) { if (active.size > 1) active.delete(s); }
        else active.add(s);
      } else { active.clear(); active.add(s); }
      rerender();
    };
  });
  rerender();
}

async function renderCatalyst() {
  const app = document.getElementById('app');
  app.innerHTML = `
    <h2 class="page-title">Catalyst Deep Dive</h2>
    <div class="panel" id="cat-panel"></div>
  `;
  const firstSeen = await getSymbolFirstSeenMap();
  // Inverted ranks so default-desc sort (down-arrow) puts day1 at the top, day3 at the bottom —
  // that's what "newest gappers first" should feel like, since day1 is the freshest sighting.
  const dayRank = { day1: 3, day2: 2, day3: 1, null: 0 };
  const rows = Object.values(DATA.stocks).map(s => {
    const d = dayLabelWithReset(s.symbol, firstSeen, DATA.date);
    return { ...s, _day: d, _scanDate: DATA.date };
  });
  const cols = [
    { label: 'Symbol', sortVal: r => r.symbol, render: r => `<td class="sym">${r.symbol}${r._day ? `<span class="day-badge ${r._day}">${r._day}</span>` : ''}</td>` },
    { label: 'Price', sortVal: r => r.last, render: r => `<td class="num">${fmtPrice(r.last)}</td>` },
    { label: '%Chg', sortVal: r => r.chgPct, render: r => `<td class="num ${cls(r.chgPct)}">${fmtPct(r.chgPct)}</td>` },
    { label: 'Volume', sortVal: r => r.volume, render: r => `<td class="num">${fmtVol(r.volume)}</td>` },
    { label: 'Session', sortVal: r => r.primarySession, render: r => `<td>${r.primarySession}</td>` },
    { label: 'Scan Date', sortVal: r => r._scanDate, render: r => `<td style="font-family:var(--font-mono);font-size:11px;color:var(--mute)">${r._scanDate}</td>` },
    { label: 'Day', sortVal: r => dayRank[r._day] ?? 0, render: r => `<td>${r._day ? `<span class="day-badge ${r._day}">${r._day}</span>` : ''}</td>` },
    { label: 'Dir', sortVal: r => r.primaryDirection, render: r => `<td><span class="dot dot-${r.primaryDirection}"></span></td>` },
    { label: 'Type', sortVal: r => r.type, render: r => `<td><span class="tag ${typeTagClass(r.type)}">${r.type}</span></td>` },
    { label: 'Catalyst', sortVal: r => r.catalyst, render: r => `<td style="font-size:13px;line-height:1.5;max-width:600px;color:var(--body)">${escapeHtml(r.catalyst)}</td>` },
  ];
  makeTable(document.getElementById('cat-panel'), rows, cols, 2, true, 'catalyst');
  // Make the whole row clickable as a button → stock detail page
  const panel = document.getElementById('cat-panel');
  function bindRowClicks() {
    panel.querySelectorAll('tbody tr').forEach((tr, i) => {
      tr.style.cursor = 'pointer';
      tr.dataset.navSource = 'catalyst';   // captured by document click handler
      tr.onclick = (e) => {
        const raw = tr.querySelector('td.sym')?.textContent || '';
        const sym = raw.match(/^[A-Z][A-Z0-9.\-]*/)?.[0];
        if (sym) location.hash = buildRouteHash('stock/' + sym);
      };
    });
  }
  bindRowClicks();
  // Re-bind after any sort (makeTable re-renders the tbody)
  const observer = new MutationObserver(bindRowClicks);
  observer.observe(panel, { childList: true, subtree: true });
}

/* ============================================================
   Page: Gappers — raw Barchart candidates (all stocks, both directions)
   Sortable by every column. Click a row to open the stock detail.
   Default sort: |%Chg| desc.
   ============================================================ */
/* ============================================================
   Short Squeeze page — sortable table.
   Columns: Symbol, DTC, 1M, 3M, 6M, 12M, Cap, Catalyst.
   Default sort: DTC descending (highest days-to-cover first). Click any header to re-sort.
   Tickers without shortRatio are skipped (no DTC = can't rank).
   ============================================================ */
function fmtMcap(m) {
  if (m == null) return '—';
  if (m >= 1000) return (m/1000).toFixed(1) + 'B';
  return m.toFixed(0) + 'M';
}

// 交易機會 Trade Ideas(2026-08-06 使用者需求):主模型每日從當日包挑「最可執行」的
// 交易寫進 trade_ideas.json(rank/setup/thesis/entry/target/stop),build 注入 DATA.tradeIdeas。
// Ideas card — same shell as pickCardHtml (sip-card in the sip-grid) so the Ideas
// subtab is visually indistinguishable from the picks tabs. Idea-specific parts:
// setup tag + direction tag, thesis in the rationale slot, entry/target/stop rows.
function ideaCardHtml(i, idx) {
  const isFeatured = idx < 3;
  const s = DATA.stocks[i.symbol];
  const chg = s ? s.chgPct : null;
  const dirTag = i.direction === 'long'
    ? '<span class="tag tag-earnings">做多</span>'
    : '<span class="tag" style="background:var(--down-soft,#fee);color:var(--down,#e5484d)">放空</span>';
  return `<a class="sip-card ${isFeatured ? 'featured' : ''}" data-nav-source="ideas" href="${buildRouteHash('stock/' + i.symbol)}" style="text-decoration:none;color:inherit;display:block;position:relative">
    <span class="sip-rank-row"><span class="sip-rank">#${i.rank ?? idx + 1}</span>${s ? dayBadgeHtml(s) : ''}</span>
    <div class="sip-header">${logoImg(i.symbol, 20)}<div class="sip-sym">${i.symbol}</div>${chg != null ? `<div class="sip-chg ${chg >= 0 ? 'pos' : 'neg'}">${fmtPct(chg)}</div>` : ''}</div>
    ${s ? `<div class="sip-name">${escapeHtml(s.name)}</div>` : ''}
    <div class="sip-meta"><span class="tag" style="text-transform:none">${escapeHtml(i.setup || '')}</span> ${dirTag}</div>
    <div class="claude-rationale-label">交易論點</div>
    <div class="claude-rationale">${escapeHtml(i.thesis || '')}</div>
    <div class="idea-levels">
      <div><span class="mp-label">進場</span><span>${escapeHtml(i.entry || '—')}</span></div>
      <div><span class="mp-label">目標</span><span>${escapeHtml(i.target || '—')}</span></div>
      <div><span class="mp-label">停損</span><span>${escapeHtml(i.stop || '—')}</span></div>
    </div>
    ${i.backtest_note ? `<div class="idea-note">依據:${escapeHtml(i.backtest_note)}</div>` : ''}
  </a>`;
}

// Setup 手冊已下架(2026-08-07 使用者指示:網站只留推薦股票)。
// trade_setups.json 保留為內部 playbook 正本,/SIPs Step 0b 每日重新審視 — 不再渲染。

function renderSqueeze() {
  const app = document.getElementById('app');
  const rows = Object.values(DATA.stocks).filter(s => s.shortRatio != null);
  app.innerHTML = `
    <h2 class="page-title">Short Squeeze</h2>
    ${rows.length === 0
      ? `<div class="sip-empty">尚無 Finviz 嘎空資料。<br><br>跑 <code>node D:\\SIPs\\finviz-shorts.js</code> 抓今日候選的 short float / short ratio / market cap，再 rebuild dashboard。</div>`
      : `<div class="panel"><div class="panel-body" id="squeeze-table"></div></div>`}
  `;
  if (rows.length === 0) return;

  const body = document.getElementById('squeeze-table');

  // Pre/Post-market % come from the row's session-specific entries. A ticker may have just one
  // (only pre or only post moved) or both — auto-fills as each scan adds data. null → "—".
  const prePct  = r => r.sessions?.find(x => x.session === 'pre')?.chgPct;
  const postPct = r => r.sessions?.find(x => x.session === 'post')?.chgPct;
  const numPct = v => v == null
    ? '<td class="num">—</td>'
    : `<td class="num ${cls(v)}">${fmtPct(v)}</td>`;
  const cols = [
    { label: 'Symbol',       sortVal: r => r.symbol,
      render: r => `<td class="sym">${r.symbol}</td>` },
    { label: 'Short Float',  sortVal: r => r.shortFloat ?? -Infinity,
      render: r => r.shortFloat == null ? '<td class="num">—</td>' : `<td class="num">${r.shortFloat.toFixed(1)}%</td>` },
    { label: 'DTC',          sortVal: r => r.shortRatio,
      render: r => `<td class="num">${r.shortRatio.toFixed(1)}d</td>` },
    { label: 'Pre %',        sortVal: r => prePct(r)  ?? -Infinity,
      render: r => numPct(prePct(r)) },
    { label: 'Post %',       sortVal: r => postPct(r) ?? -Infinity,
      render: r => numPct(postPct(r)) },
    { label: 'YoY Rev',      sortVal: r => r.tv?.yrYrRev_pct ?? -Infinity,
      render: r => numPct(r.tv?.yrYrRev_pct) },
    { label: 'YoY EPS',      sortVal: r => r.tv?.epsYoY_pct ?? -Infinity,
      render: r => numPct(r.tv?.epsYoY_pct) },
    { label: 'Cap',          sortVal: r => r.marketCap_M ?? Infinity,
      render: r => `<td class="num">${fmtMcap(r.marketCap_M)}</td>` },
    { label: 'Catalyst',     sortVal: r => r.catalyst || '',
      render: r => `<td>${escapeHtml(r.catalyst || '—')}</td>` },
  ];

  // Default sort: DTC desc (col index 2).
  makeTable(body, rows, cols, 2, true, 'squeeze');

  function bindClicks() {
    body.querySelectorAll('tbody tr').forEach(tr => {
      tr.style.cursor = 'pointer';
      tr.dataset.navSource = 'squeeze';   // captured by document click handler
      tr.onclick = () => {
        const raw = tr.querySelector('td.sym')?.textContent || '';
        const sym = raw.match(/^[A-Z][A-Z0-9.\-]*/)?.[0];
        if (sym) location.hash = buildRouteHash('stock/' + sym);
      };
    });
  }
  bindClicks();
  new MutationObserver(bindClicks).observe(body, { childList: true, subtree: true });
}

function renderGappers() {
  const app = document.getElementById('app');
  // Data source priority:
  //   1. DATA.rawGappers — every row from today's Barchart scrape, unfiltered (pre/post advances/declines).
  //   2. fallback for older snapshots without rawGappers: synthesize from DATA.stocks.
  let rows;
  const isRaw = Array.isArray(DATA.rawGappers) && DATA.rawGappers.length > 0;
  if (isRaw) {
    rows = DATA.rawGappers.map(r => ({
      symbol: r.symbol, name: r.name,
      last: r.last, chgPct: r.chgPct, absChg: Math.abs(r.chgPct),
      volume: r.volume, session: r.session, direction: r.direction,
      prevClose: r.prevClose, nextEarnings: r.nextEarnings,
      passedFilter: r.passedFilter,
      type: (DATA.stocks[r.symbol] || {}).type || '',
    }));
  } else {
    rows = [];
    Object.values(DATA.stocks).forEach(s => {
      (s.sessions || []).forEach(sess => {
        rows.push({
          symbol: s.symbol, name: s.name,
          last: sess.last ?? s.last, chgPct: sess.chgPct, absChg: Math.abs(sess.chgPct),
          volume: sess.volume ?? s.volume,
          session: sess.session, direction: sess.direction,
          type: s.type, passedFilter: true,
        });
      });
    });
  }
  const upCount   = rows.filter(r => r.direction === 'up').length;
  const downCount = rows.filter(r => r.direction === 'down').length;
  const passedCt  = rows.filter(r => r.passedFilter).length;
  const filt = DATA.rawGappersFilter || { chgMin: 4, volMin: 100000 };
  let dirFilter = 'all';
  let passFilter = 'all';   // 'all' / 'passed' / 'failed'
  app.innerHTML = `
    <h2 class="page-title">Gappers</h2>
    <p class="page-sub">${isRaw
      ? `Raw Barchart universe — ${rows.length} rows from pre + post-market advances/declines. <span style="color:var(--stone)">Filter cutoff: |%Chg| ≥ ${filt.chgMin}%, Volume ≥ ${(filt.volMin/1000).toFixed(0)}k</span>`
      : `Filtered candidates only (no rawGappers in this snapshot).`}</p>
    <div class="subtabs">
      <div class="subtab active" data-dir="all">All (${rows.length})</div>
      <div class="subtab" data-dir="up"><span class="dot dot-up"></span>&nbsp; Up (${upCount})</div>
      <div class="subtab" data-dir="down"><span class="dot dot-down"></span>&nbsp; Down (${downCount})</div>
      ${isRaw ? `
        <span style="width:1px;height:24px;background:var(--hairline);margin:0 8px"></span>
        <div class="subtab active" data-pass="all">All filter</div>
        <div class="subtab" data-pass="passed">Passed (${passedCt})</div>
        <div class="subtab" data-pass="failed">Below cutoff (${rows.length - passedCt})</div>
      ` : ''}
    </div>
    <div class="panel" id="gap-panel"></div>
  `;
  const baseCols = [
    { label: 'Symbol', sortVal: r => r.symbol, render: r => `<td class="sym">${r.symbol}</td>` },
    { label: 'Name',   sortVal: r => r.name,   render: r => `<td style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--mute);font-size:12px">${escapeHtml(r.name || '')}</td>` },
    { label: 'Price',  sortVal: r => r.last,   render: r => `<td class="num">${fmtPrice(r.last)}</td>` },
    { label: '%Chg',   sortVal: r => r.chgPct, render: r => `<td class="num ${cls(r.chgPct)}">${fmtPct(r.chgPct)}</td>` },
    // |%Chg| column retired — it was an absolute-value sort key but rendered positive numbers in red,
    // which looked like a bug (down -25% showing as red "25.60%"). %Chg above has the proper -X% sign.
    { label: 'Volume', sortVal: r => r.volume, render: r => `<td class="num">${fmtVol(r.volume)}</td>` },
    { label: 'Session',sortVal: r => r.session,render: r => `<td><span class="tag" style="padding:2px 8px;font-size:10px">${r.session.toUpperCase()}</span></td>` },
    { label: 'Dir',    sortVal: r => r.direction, render: r => `<td><span class="dot dot-${r.direction}"></span></td>` },
  ];
  const rawExtraCols = [
    { label: 'Prev Close', sortVal: r => r.prevClose, render: r => `<td class="num" style="color:var(--mute);font-size:12px">${r.prevClose != null ? '$' + Number(r.prevClose).toFixed(2) : '—'}</td>` },
    { label: 'Next ER',    sortVal: r => r.nextEarnings || '', render: r => `<td style="font-size:12px;color:var(--mute);font-family:var(--font-mono)">${r.nextEarnings || '—'}</td>` },
    { label: 'Filter',     sortVal: r => r.passedFilter ? 1 : 0, render: r => r.passedFilter
        ? `<td><span class="tag" style="background:rgba(0,168,126,0.12);color:var(--accent-teal);padding:2px 8px;font-size:10px">PASSED</span></td>`
        : `<td><span class="tag" style="padding:2px 8px;font-size:10px">below</span></td>` },
  ];
  const legacyTypeCol = { label: 'Type', sortVal: r => r.type, render: r => `<td><span class="tag ${typeTagClass(r.type)}">${r.type}</span></td>` };
  const cols = isRaw ? [...baseCols, ...rawExtraCols] : [...baseCols, legacyTypeCol];
  const panel = document.getElementById('gap-panel');
  function bindRows() {
    panel.querySelectorAll('tbody tr').forEach(tr => {
      tr.style.cursor = 'pointer';
      tr.dataset.navSource = 'gappers';   // captured by document click handler
      tr.onclick = () => {
        const sym = tr.querySelector('td.sym')?.textContent?.trim();
        if (sym) location.hash = buildRouteHash('stock/' + sym);
      };
    });
  }
  function rerender() {
    let data = rows;
    if (dirFilter !== 'all')      data = data.filter(r => r.direction === dirFilter);
    if (passFilter === 'passed')  data = data.filter(r => r.passedFilter);
    else if (passFilter === 'failed') data = data.filter(r => !r.passedFilter);
    document.querySelectorAll('.subtab[data-dir]').forEach(t => t.classList.toggle('active', t.dataset.dir === dirFilter));
    document.querySelectorAll('.subtab[data-pass]').forEach(t => t.classList.toggle('active', t.dataset.pass === passFilter));
    makeTable(panel, data, cols, 4, true, 'gappers');   // default sort: |%Chg| desc (col idx 4)
    bindRows();
    const sortedData = data.slice().sort((a, b) => Math.abs(b.chgPct || 0) - Math.abs(a.chgPct || 0));
    const seen = new Set();
    const deduped = [];
    for (const r of sortedData) {
      if (!r.symbol || seen.has(r.symbol)) continue;
      seen.add(r.symbol);
      deduped.push({ id: r.symbol, label: r.symbol });
    }
    window.__currentGappersNavList = deduped;
  }
  document.querySelectorAll('.subtab[data-dir]').forEach(t => { t.onclick = () => { dirFilter = t.dataset.dir; rerender(); }; });
  document.querySelectorAll('.subtab[data-pass]').forEach(t => { t.onclick = () => { passFilter = t.dataset.pass; rerender(); }; });
  rerender();
  new MutationObserver(bindRows).observe(panel, { childList: true, subtree: true });
}

function renderScanx() {
  const app = document.getElementById('app');
  const sx = DATA.scanx;
  // Generic inline: ticker + colored %chg.
  const inlineFmt = lst => lst.map(e => {
    const pctCls = e.chg >= 0 ? 'pos' : 'neg';
    return `<a class="scanx-entry" data-nav-source="scanx" href="${buildRouteHash('stock/' + e.symbol)}"><span class="scanx-sym">${e.symbol}</span> <span class="scanx-pct ${pctCls}">${fmtPctShort(e.chg)}</span></a>`;
  }).join(', ');
  // Earnings-reaction inline: same as above + (Rev YoY ±N%) appended after the % when TV data exists.
  const earningsInlineFmt = lst => lst.map(e => {
    const pctCls = e.chg >= 0 ? 'pos' : 'neg';
    const tv = (DATA.stocks[e.symbol] || {}).tv;
    let revYoY = '';
    if (tv && tv.yrYrRev_pct != null) {
      const v = Math.round(tv.yrYrRev_pct);
      const cn = v >= 0 ? 'pos' : 'neg';
      revYoY = ` <span class="scanx-yoy ${cn}">(Rev ${v >= 0 ? '+' : ''}${v}%)</span>`;
    }
    return `<a class="scanx-entry" data-nav-source="scanx" href="${buildRouteHash('stock/' + e.symbol)}"><span class="scanx-sym">${e.symbol}</span> <span class="scanx-pct ${pctCls}">${fmtPctShort(e.chg)}</span>${revYoY}</a>`;
  }).join(', ');
  const listFmt = lst => lst.map(e => {
    const pctCls = e.chg >= 0 ? 'pos' : 'neg';
    return `<li><a class="scanx-entry" data-nav-source="scanx" href="${buildRouteHash('stock/' + e.symbol)}"><span class="scanx-sym">${e.symbol}</span> <span class="scanx-pct ${pctCls}">${fmtPctShort(e.chg)}</span> <span class="scanx-cat">（${escapeHtml(e.catalyst)}）</span></a></li>`;
  }).join('');
  app.innerHTML = `
    <h2 class="page-title">SCANX</h2>
    <div class="scanx-section">
      <h2><span class="dot dot-up"></span> Gapping up</h2>
      <h3>In reaction to earnings</h3>
      <div class="scanx-inline">${earningsInlineFmt(sx.gapUpEarnings)}</div>
      ${(sx.gapUpGuidance || []).length ? `<h3>In reaction to guidance</h3>
      <div class="scanx-inline">${earningsInlineFmt(sx.gapUpGuidance)}</div>` : ''}
      <h3>Other news</h3>
      <ul class="scanx-list">${listFmt(sx.gapUpOther)}</ul>
    </div>
    <div class="scanx-section">
      <h2><span class="dot dot-down"></span> Gapping down</h2>
      <h3>In reaction to earnings</h3>
      <div class="scanx-inline">${earningsInlineFmt(sx.gapDownEarnings)}</div>
      ${(sx.gapDownGuidance || []).length ? `<h3>In reaction to guidance</h3>
      <div class="scanx-inline">${earningsInlineFmt(sx.gapDownGuidance)}</div>` : ''}
      <h3>Other news</h3>
      <ul class="scanx-list">${listFmt(sx.gapDownOther)}</ul>
    </div>
  `;
}

/* ============================================================
   Page: 財報日曆 — Earnings Calendar. Reads dashboard/earnings_calendar.json
   (fetched at boot into STATE.earningsCalendar by a separate script; this file
   never fetches/writes it). One card per day; today's card (ET) is highlighted.
   Symbols present in today's scan package (DATA.stocks) are clickable through
   to the stock detail page — others render as plain text chips.
   ============================================================ */
function todayET() {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York' }).format(new Date());
}
function earncalChipHtml(c) {
  const sym = c.symbol || '';
  const inPackage = !!(DATA && DATA.stocks && DATA.stocks[sym]);
  const name = c.name || '';
  const nameTrunc = name.length > 20 ? name.slice(0, 20) + '…' : name;
  const mcap = (c.mcap_B != null) ? `$${Math.round(c.mcap_B)}B` : '';
  const eps = c.epsForecast ? `<span class="earncal-eps">Est. EPS ${escapeHtml(String(c.epsForecast))}</span>` : '';
  const inner = `${logoImg(sym, 22)}<span class="earncal-sym">${escapeHtml(sym)}</span>` +
    (nameTrunc ? ` <span class="earncal-name">${escapeHtml(nameTrunc)}</span>` : '') +
    (mcap ? ` <span class="earncal-mcap">${mcap}</span>` : '') +
    (eps ? ` ${eps}` : '');
  if (inPackage) {
    return `<a class="earncal-chip clickable" data-nav-source="earncal" href="${buildRouteHash('stock/' + sym)}">${inner}</a>`;
  }
  return `<span class="earncal-chip">${inner}</span>`;
}
function earncalSectionHtml(title, list) {
  if (!Array.isArray(list) || list.length === 0) return '';
  return `<h3>${escapeHtml(title)}</h3><div class="earncal-chips">${list.map(earncalChipHtml).join('')}</div>`;
}
function renderEarningsCalendar() {
  const app = document.getElementById('app');
  const cal = STATE.earningsCalendar;
  const days = (cal && Array.isArray(cal.days)) ? cal.days : [];
  const titleHtml = `<h2 class="page-title"><span class="material-symbols-outlined">calendar_month</span>Earnings Calendar</h2>`;
  if (days.length === 0) {
    app.innerHTML = `${titleHtml}<div class="sip-empty">No earnings calendar data yet — run /SIPs to refresh</div>`;
    return;
  }
  const today = todayET();
  const dayHtml = day => {
    const isToday = day.date === today;
    return `
    <div class="earncal-day${isToday ? ' today' : ''}">
      <div class="earncal-day-head">
        <span class="earncal-date">${escapeHtml(day.label || day.date || '')}</span>
        ${isToday ? '<span class="tag earncal-today-pill">Today</span>' : ''}
      </div>
      ${earncalSectionHtml('Pre-Market (BMO)', day.bmo)}
      ${earncalSectionHtml('After-Hours (AMC)', day.amc)}
      ${earncalSectionHtml('Time TBD', day.unspecified)}
    </div>`;
  };
  app.innerHTML = `${titleHtml}<div class="earncal-list">${days.map(dayHtml).join('')}</div>`;
}

function yoyPct(curr, prior, isEps) {
  if (curr == null || prior == null) return { txt: 'N/A', val: null };
  if (prior === 0) return { txt: 'N/M', val: null };
  // Universal "improvement = positive, deterioration = negative" formula.
  // Works for all sign combinations:
  //   both positive (5 → 8):       (8-5)/|5|  = +60%
  //   both negative (-0.41→-0.77): (-0.77+0.41)/0.41 = -88%   (loss widened)
  //   loss → profit (-0.40→0.50):  (0.50+0.40)/0.40  = +225%  (big improvement)
  //   profit → loss (0.50→-0.40):  (-0.40-0.50)/0.50 = -180%  (big deterioration)
  const pct = (curr - prior) / Math.abs(prior) * 100;
  const r = Math.round(pct);
  return { txt: (r >= 0 ? '+' : '') + r + '%', val: r };
}

// Helpers for the earnings-report date caption on the MS table.
function _fmtPubDate(iso) {
  if (!iso) return null;
  const m = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (!m) return null;
  return `${parseInt(m[2], 10)}/${parseInt(m[3], 10)}`;
}
// Position class per column — used by responsive CSS to hide the 3 oldest
// reported quarters at narrow widths (leaving latest reported + 4 estimates).
//   ms-col-latest         — the latest reported column (always shown)
//   ms-col-old-{1,2,3}    — older reported columns (hidden at narrow widths)
//   ms-col-old-many       — anything older (also hidden)
//   ms-col-est-{1,2,3,4}  — the 4 forward estimate columns (always shown)
function _msPosClass(i, firstEstIdx, cellsLen) {
  if (firstEstIdx === -1) {
    // All cells reported — latest is at the end.
    const offset = (cellsLen - 1) - i;
    return ['ms-col-latest','ms-col-old-1','ms-col-old-2','ms-col-old-3'][offset] || 'ms-col-old-many';
  }
  if (i >= firstEstIdx) {
    const k = i - firstEstIdx + 1;
    return k <= 4 ? `ms-col-est-${k}` : 'ms-col-est-many';
  }
  const offset = (firstEstIdx - 1) - i;
  return ['ms-col-latest','ms-col-old-1','ms-col-old-2','ms-col-old-3'][offset] || 'ms-col-old-many';
}
function _msPubRowHtml(cells, firstEstIdx, latestReportDate, includeRowLabel) {
  if (!latestReportDate || !cells.length) return '';
  const pubStr = _fmtPubDate(latestReportDate);
  if (!pubStr) return '';
  let latestReportedIdx;
  if (firstEstIdx === -1)      latestReportedIdx = cells.length - 1;
  else if (firstEstIdx === 0)  return '';
  else                          latestReportedIdx = firstEstIdx - 1;
  let row = '<tr class="ms-pub-row">';
  cells.forEach((_c, i) => {
    const div = (i === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
    const pos = _msPosClass(i, firstEstIdx, cells.length);
    const content = (i === latestReportedIdx) ? `<span class="ms-pub-date">${pubStr}</span>` : '';
    row += `<th class="ms-pub-cell ${div} ${pos}">${content}</th>`;
  });
  if (includeRowLabel) row += '<th class="ms-pub-cell ms-rowlabel"></th>';
  row += '</tr>';
  return row;
}

function renderMarketSurgeTable(chart, opts) {
  if (!chart || !chart.quarters || !chart.quarters.length) return '<div style="color:var(--stone);padding:20px">No quarterly data</div>';
  const q = chart.quarters, er = chart.eps_reported, ee = chart.eps_estimate, rr = chart.rev_reported_M, re = chart.rev_estimate_M, li = chart.latest_idx;
  // 8-col window: 4 reported (ending at li) + 4 forward estimates — same shape the
  // Studies detail-page editable table uses, so the two views feel consistent.
  const N = Math.min(8, q.length);
  let start = Math.max(0, li - 3);
  let end   = Math.min(q.length, li + 5);
  if (end - start < N) {
    if (start === 0)         end   = Math.min(q.length, N);
    else if (end === q.length) start = Math.max(0, q.length - N);
  }
  const cells = [];
  // Surprise %: reported beat/missed estimate for the SAME quarter, computed via universal formula
  // (curr - prior) / |prior| * 100 so negative-consensus (e.g. ONDS) doesn't blank out.
  // Future quarters with only an estimate have no reported, so surprise = N/A.
  const surpPct = (rep, est) => {
    if (rep == null || est == null || est === 0) return { txt: 'N/A', val: null };
    const pct = (rep - est) / Math.abs(est) * 100;
    const r = Math.round(pct);
    return { txt: (r >= 0 ? '+' : '') + r + '%', val: r };
  };
  for (let i = start; i < end; i++) {
    const isReported = er[i] != null;
    const eps = isReported ? er[i] : ee[i];
    const rev = (rr[i] != null) ? rr[i] : re[i];
    const epsPrior = er[i-4] != null ? er[i-4] : null;
    const revPrior = rr[i-4] != null ? rr[i-4] : null;
    cells.push({
      q: q[i], eps, rev, isReported,
      epsYoY:  yoyPct(eps, epsPrior, true),
      revYoY:  yoyPct(rev, revPrior, false),
      epsSurp: surpPct(er[i], ee[i]),
      revSurp: surpPct(rr[i], re[i]),
    });
  }
  const firstEstIdx = cells.findIndex(c => !c.isReported);
  // Auto-scale Sales units row-wide: if ANY visible cell crosses $1B, show all cells in
  // the row in $B (the row label says "Sales ($B)"); otherwise stay in $M. This keeps
  // YoY/Surprise math consistent within the row (all in same unit) and the divider lines
  // up cleanly. Decided per render based on the actual window data.
  const revMaxAbs = cells.reduce((m, c) => Math.max(m, c.rev != null ? Math.abs(c.rev) : 0), 0);
  const useBillions = revMaxAbs >= 1000;
  const revUnit = useBillions ? 'B' : 'M';
  const fmtSales = v => {
    if (v == null) return '';
    if (useBillions) return (v / 1000).toFixed(2);
    return v.toFixed(1);
  };
  const fmtEpsCell = v => v == null ? '' : v.toFixed(2);
  const fmtYoY = (txt, val) => {
    if (txt === 'N/M' || txt === 'N/A') return `<span class="nm">${txt}</span>`;
    const c = val > 0 ? 'pos' : val < 0 ? 'neg' : '';
    return `<span class="${c}">${txt}</span>`;
  };
  let head = '<tr>';
  cells.forEach((c, i) => {
    const div = (i === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
    const estCls = c.isReported ? '' : 'est-col';
    const pos = _msPosClass(i, firstEstIdx, cells.length);
    const tag = c.isReported ? '' : ' <span class="ms-est-tag">est</span>';
    head += `<th class="${div} ${estCls} ${pos}">${c.q}${tag}</th>`;
  });
  head += '<th class="ms-rowlabel"></th></tr>';
  function row(label, key, fmt) {
    let html = '<tr>';
    cells.forEach((c, i) => {
      const div = (i === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
      const klass = c.isReported ? 'ms-reported' : 'ms-estimate';
      const pos = _msPosClass(i, firstEstIdx, cells.length);
      html += `<td class="${klass} ${div} ${pos}">${fmt(c[key])}</td>`;
    });
    html += `<td class="ms-rowlabel">${label}</td></tr>`;
    return html;
  }
  function yoyRow(label, key) {
    let html = '<tr class="ms-yoy-row">';
    cells.forEach((c, i) => {
      const div = (i === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
      const klass = c.isReported ? 'ms-reported' : 'ms-estimate';
      const pos = _msPosClass(i, firstEstIdx, cells.length);
      html += `<td class="${klass} ${div} ${pos}">${fmtYoY(c[key].txt, c[key].val)}</td>`;
    });
    html += `<td class="ms-rowlabel">${label}</td></tr>`;
    return html;
  }
  // Surprise % row — only reported quarters have a value (estimate-only future quarters render
  // blank, since "surprise vs estimate" is meaningless when there's no reported number yet).
  // Rendered with `ms-surprise` class for the grey separator-band background.
  function surpRow(label, key) {
    let html = '<tr class="ms-surprise-row">';
    cells.forEach((c, i) => {
      const div = (i === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
      const pos = _msPosClass(i, firstEstIdx, cells.length);
      // Blank cell for non-reported quarters or when surprise is N/A.
      const content = c.isReported && c[key].val != null
        ? fmtYoY(c[key].txt, c[key].val)
        : '';
      html += `<td class="ms-surprise ${div} ${pos}">${content}</td>`;
    });
    html += `<td class="ms-rowlabel ms-surprise-label">${label}</td></tr>`;
    return html;
  }
  const pubRow = _msPubRowHtml(cells, firstEstIdx, (opts || {}).latestReportDate, true);
  return `<div class="ms-table-wrap"><table class="ms-table"><thead>${pubRow}${head}</thead><tbody>${row('EPS ($)','eps',fmtEpsCell)}${yoyRow('YoY % Chg','epsYoY')}${surpRow('Surprise %','epsSurp')}${row(`Sales ($${revUnit})`,'rev',fmtSales)}${yoyRow('YoY % Chg','revYoY')}${surpRow('Surprise %','revSurp')}</tbody></table></div>`;
}

/* Editable MS table for Studies — cells in EPS ($) / Sales ($M) rows are <input>; YoY % Chg
   and Surprise % rows are computed-only labels that update live as user types.
   Returns HTML; the renderStudyDetail bindMsTableEditors() wires input listeners that:
     1. parse the input value
     2. write it back into study.customChart[arrayName][quarterIdx]
     3. re-render the bar charts + recompute the YoY/Surprise cells in place. */
// Compact READ-ONLY MS table for Studies preview cards.
// Shows the latest reported quarter + up to 4 forward estimates (5 quarters max). Hides
// itself entirely (returns empty string) if there's no chart data or fewer than 1 reported
// quarter. The detail page uses the editable version (with full 11-quarter window).
function renderCompactReadonlyMsTable(chart, opts) {
  if (!chart || !chart.quarters || !chart.quarters.length) return '';
  const q = chart.quarters, er = chart.eps_reported || [], ee = chart.eps_estimate || [],
        rr = chart.rev_reported_M || [], re = chart.rev_estimate_M || [];
  // Find latest reported index. If none, bail (placeholder studies have no data).
  let latest = -1;
  for (let k = er.length - 1; k >= 0; k--) { if (er[k] != null) { latest = k; break; } }
  if (latest < 0) return '';
  // Window: latest reported + 4 forward (cap at array end). Min 1, max 5 quarters.
  const start = latest;
  const end = Math.min(q.length, latest + 5);
  const surpPct = (rep, est) => {
    if (rep == null || est == null || est === 0) return { txt: '', val: null };
    const r = Math.round((rep - est) / Math.abs(est) * 100);
    return { txt: (r >= 0 ? '+' : '') + r + '%', val: r };
  };
  const yoyPct = (cur, prior) => {
    if (cur == null || prior == null) return { txt: 'N/A', val: null };
    if (prior === 0) return { txt: 'N/M', val: null };
    const r = Math.round((cur - prior) / Math.abs(prior) * 100);
    return { txt: (r >= 0 ? '+' : '') + r + '%', val: r };
  };
  const cells = [];
  for (let i = start; i < end; i++) {
    const isReported = er[i] != null;
    const eps = isReported ? er[i] : ee[i];
    const rev = (rr[i] != null) ? rr[i] : re[i];
    cells.push({
      q: q[i], eps, rev, isReported,
      epsYoY: yoyPct(eps, er[i-4] != null ? er[i-4] : null),
      revYoY: yoyPct(rev, rr[i-4] != null ? rr[i-4] : null),
      epsSurp: surpPct(er[i], ee[i]),
      revSurp: surpPct(rr[i], re[i]),
    });
  }
  const firstEstIdx = cells.findIndex(c => !c.isReported);
  // Auto-scale Sales units: $B for values ≥ $1B (= 1000 M), $M otherwise. The unit suffix
  // lives on each cell so the preview is self-describing — there's no label column on the
  // compact table to communicate units. AMD $10,270M → "10.3B", ONDS $30.1M → "30.1M".
  const fmtSales = v => {
    if (v == null) return '';
    const abs = Math.abs(v);
    if (abs >= 1000) return (v / 1000).toFixed(abs >= 100000 ? 1 : 2) + 'B';
    return v.toFixed(1) + 'M';
  };
  const fmtEpsCell = v => v == null ? '' : v.toFixed(2);
  const fmtYoY = (txt, val) => {
    if (txt === 'N/M' || txt === 'N/A') return `<span class="nm">${txt}</span>`;
    const c = val > 0 ? 'pos' : val < 0 ? 'neg' : '';
    return `<span class="${c}">${txt}</span>`;
  };
  let head = '<tr>';
  cells.forEach((c, i) => {
    const div = (i === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
    const estCls = c.isReported ? '' : 'est-col';
    const pos = _msPosClass(i, firstEstIdx, cells.length);
    const tag = c.isReported ? '' : ' <span class="ms-est-tag">est</span>';
    head += `<th class="${div} ${estCls} ${pos}">${c.q}${tag}</th>`;
  });
  head += '</tr>';
  const valueRow = (key, fmt) => '<tr>' + cells.map((c, i) => {
    const div = (i === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
    const klass = c.isReported ? 'ms-reported' : 'ms-estimate';
    const pos = _msPosClass(i, firstEstIdx, cells.length);
    return `<td class="${klass} ${div} ${pos}">${fmt(c[key])}</td>`;
  }).join('') + '</tr>';
  const yoyRow = (key) => '<tr class="ms-yoy-row">' + cells.map((c, i) => {
    const div = (i === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
    const klass = c.isReported ? 'ms-reported' : 'ms-estimate';
    const pos = _msPosClass(i, firstEstIdx, cells.length);
    return `<td class="${klass} ${div} ${pos}">${fmtYoY(c[key].txt, c[key].val)}</td>`;
  }).join('') + '</tr>';
  const surpRow = (key) => '<tr class="ms-surprise-row">' + cells.map((c, i) => {
    const div = (i === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
    const pos = _msPosClass(i, firstEstIdx, cells.length);
    const content = c.isReported && c[key].val != null ? fmtYoY(c[key].txt, c[key].val) : '';
    return `<td class="ms-surprise ${div} ${pos}">${content}</td>`;
  }).join('') + '</tr>';
  const pubRow = _msPubRowHtml(cells, firstEstIdx, (opts || {}).latestReportDate, false);
  return `<div class="ms-table-wrap"><table class="ms-table ms-table-readonly"><thead>${pubRow}${head}</thead><tbody>${valueRow('eps', fmtEpsCell)}${yoyRow('epsYoY')}${surpRow('epsSurp')}${valueRow('rev', fmtSales)}${yoyRow('revYoY')}${surpRow('revSurp')}</tbody></table></div>`;
}

function renderEditableMsTable(chart, sym, focusIdx, opts) {
  if (!chart || !chart.quarters || !chart.quarters.length) return '<div style="color:var(--stone);padding:20px">No quarterly data</div>';
  const q = chart.quarters, er = chart.eps_reported || [], ee = chart.eps_estimate || [], rr = chart.rev_reported_M || [], re = chart.rev_estimate_M || [], li = (focusIdx != null) ? focusIdx : chart.latest_idx;
  // Window: at most 8 columns — 4 reported (latest 4 ending at focus) + 4 forward estimates.
  // Standard layout the user asked for; gives a clean "past growth → forward consensus" read.
  const N = Math.min(8, q.length);
  let start = Math.max(0, li - 3);          // 4 reported including li
  let end   = Math.min(q.length, li + 5);   // 4 forward estimates after li
  // Edge handling: if we'd render fewer than N cols at the array boundary, slide the window.
  if (end - start < N) {
    if (start === 0)         end   = Math.min(q.length, N);
    else if (end === q.length) start = Math.max(0, q.length - N);
  }
  const cells = [];
  for (let i = start; i < end; i++) {
    const isReported = er[i] != null;
    cells.push({ q: q[i], i, isReported });
  }
  const firstEstIdx = cells.findIndex(c => !c.isReported);
  // Header row
  let head = '<tr>';
  cells.forEach((c, idx) => {
    const div = (idx === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
    const estCls = c.isReported ? '' : 'est-col';
    const pos = _msPosClass(idx, firstEstIdx, cells.length);
    const tag = c.isReported ? '' : ' <span class="ms-est-tag">est</span>';
    head += `<th class="${div} ${estCls} ${pos}">${c.q}${tag}</th>`;
  });
  head += '<th class="ms-rowlabel"></th></tr>';
  // Editable value row generator.
  // `unitScale` = the storage→display multiplier inverse: storage = display × unitScale.
  // For EPS this is always 1 (stored in $/share, displayed in $/share).
  // For Sales this is 1 when displayed in $M (same as storage) or 1000 when displayed in $B
  // (one B = 1000 M, so to recover storage from a "10.27" we multiply by 1000).
  function inputRow(label, repArr, estArr, fmtVal, stepVal, dataKey, unitScale) {
    const us = unitScale || 1;
    let html = '<tr>';
    cells.forEach((c, idx) => {
      const div = (idx === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
      const klass = c.isReported ? 'ms-reported' : 'ms-estimate';
      const pos = _msPosClass(idx, firstEstIdx, cells.length);
      const v = c.isReported ? repArr[c.i] : estArr[c.i];
      const valStr = (v != null) ? fmtVal(v / us) : '';
      html += `<td class="${klass} ${div} ${pos}"><input class="ms-cell-input" type="number" step="${stepVal}" data-sym="${sym}" data-row="${dataKey}" data-qi="${c.i}" data-isrep="${c.isReported ? 1 : 0}" data-scale="${us}" value="${valStr}" placeholder="—"></td>`;
    });
    html += `<td class="ms-rowlabel">${label}</td></tr>`;
    return html;
  }
  // Computed-only row generator (YoY % Chg + Surprise %)
  function computedRow(label, kind, isEps, isSurp) {
    const rowClass = isSurp ? 'ms-surprise-row' : 'ms-yoy-row';
    let html = `<tr class="${rowClass}">`;
    cells.forEach((c, idx) => {
      const div = (idx === firstEstIdx && firstEstIdx > 0) ? 'ms-divider' : '';
      const klass = isSurp ? 'ms-surprise' : (c.isReported ? 'ms-reported' : 'ms-estimate');
      const pos = _msPosClass(idx, firstEstIdx, cells.length);
      html += `<td class="${klass} ${div} ${pos}" data-computed="${kind}-${c.i}"></td>`;
    });
    html += `<td class="ms-rowlabel ${isSurp ? 'ms-surprise-label' : ''}">${label}</td></tr>`;
    return html;
  }
  // Decide Sales display unit: if any visible cell carries ≥ $1000M (= $1B), show the whole
  // row in $B for readability (large-cap names like AMD: $10,270M → "10.27"). Smaller names
  // (ONDS: $30.1M) stay in $M. The unit is per-row, not per-cell, so YoY/Surprise math
  // remains internally in millions (storage unit) — only the display + input scale changes.
  let revUnitScale = 1, revUnitLabel = 'M', revStep = '0.1', fmtRev = v => v.toFixed(1);
  const revMax = cells.reduce((m, c) => {
    const v = c.isReported ? rr[c.i] : re[c.i];
    return (v != null && Math.abs(v) > m) ? Math.abs(v) : m;
  }, 0);
  if (revMax >= 1000) {
    revUnitScale = 1000; revUnitLabel = 'B'; revStep = '0.01';
    fmtRev = v => v.toFixed(2);
  }
  const fmtEps  = v => v.toFixed(2);
  const pubRow = _msPubRowHtml(cells, firstEstIdx, (opts || {}).latestReportDate, true);
  return `<div class="ms-table-wrap"><table class="ms-table ms-table-editable"><thead>${pubRow}${head}</thead><tbody>` +
    inputRow('EPS ($)',                er, ee, fmtEps, '0.01',  'eps', 1) +
    computedRow('YoY % Chg', 'epsYoY', true, false) +
    computedRow('Surprise %','epsSurp', true, true) +
    inputRow(`Sales ($${revUnitLabel})`, rr, re, fmtRev, revStep, 'rev', revUnitScale) +
    computedRow('YoY % Chg', 'revYoY', false, false) +
    computedRow('Surprise %','revSurp', false, true) +
  `</tbody></table></div>`;
}

// JS twin of parse_tv.py's yoy() — universal formula `(curr - prior) / abs(prior) * 100`.
// Returns the same string the Python builder produces, e.g. '+34.12%' / '-87.80%' / 'N/M'.
function yoyText(curr, prior) {
  if (curr == null || prior == null) return 'N/M';
  if (prior === 0) return 'N/M';
  const pct = (curr - prior) / Math.abs(prior) * 100.0;
  const sign = pct >= 0 ? '+' : '';
  return `${sign}${pct.toFixed(2)}%`;
}

// Build the multiline Forward YoY text from a chart object (eps_reported / eps_estimate /
// rev_reported_M / rev_estimate_M arrays). Mirrors the Python `parse_tv.py` builder so the
// Studies page can recompute YoY whenever the user edits an MS-table cell.
//   line 0:  "<eps_yoy> / <rev_yoy>"      ← latest reported quarter vs same Q a year ago
//   line 1:  "--------------------"        ← separator
//   line 2+: "<eps_fwd_yoy> / <rev_fwd_yoy>"  ← one line per estimated forward quarter (up to 4)
function buildYoyBlockText(chart, focusIdx) {
  if (!chart) return '';
  const er = chart.eps_reported || [], ee = chart.eps_estimate || [];
  const rr = chart.rev_reported_M || [], re = chart.rev_estimate_M || [];
  // Find the anchor quarter: explicit focusIdx wins; else walk back to the latest reported.
  let latest = -1;
  if (focusIdx != null && focusIdx >= 0 && focusIdx < er.length) {
    latest = focusIdx;
  } else {
    for (let k = er.length - 1; k >= 0; k--) {
      if (er[k] != null) { latest = k; break; }
    }
  }
  if (latest < 0) return '';
  const priorEps = (latest >= 4) ? er[latest - 4] : null;
  const priorRev = (latest >= 4) ? rr[latest - 4] : null;
  const lines = [
    `${yoyText(er[latest], priorEps)} / ${yoyText(rr[latest], priorRev)}`,
    '-'.repeat(20),
  ];
  for (let fwd = 1; fwd <= 4; fwd++) {
    const fi = latest + fwd;
    if (fi < ee.length && ee[fi] != null) {
      const pe = (fi >= 4 && (fi - 4) < er.length) ? er[fi - 4] : null;
      const pr = (fi >= 4 && (fi - 4) < rr.length) ? rr[fi - 4] : null;
      const reVal = (fi < re.length) ? re[fi] : null;
      lines.push(`${yoyText(ee[fi], pe)} / ${yoyText(reVal, pr)}`);
    }
  }
  return lines.join('\n');
}

// Recompute the YoY / Surprise cells based on current customChart arrays.
// `rootEl` (optional) scopes the recompute to a single MS-table — needed when multiple
// MS-tables are on screen (Studies list shows one per card), otherwise the cells of every
// table get overwritten with the last-edited chart's data.
function recomputeMsComputedCells(chart, rootEl) {
  if (!chart) return;
  const er = chart.eps_reported || [], ee = chart.eps_estimate || [], rr = chart.rev_reported_M || [], re = chart.rev_estimate_M || [];
  const surp = (rep, est) => (rep == null || est == null || est === 0) ? { txt: '', val: null } : (() => { const r = Math.round((rep - est) / Math.abs(est) * 100); return { txt: (r >= 0 ? '+' : '') + r + '%', val: r }; })();
  const yoy  = (cur, prior) => (cur == null || prior == null) ? { txt: 'N/A', val: null } : (prior === 0 ? { txt: 'N/M', val: null } : (() => { const r = Math.round((cur - prior) / Math.abs(prior) * 100); return { txt: (r >= 0 ? '+' : '') + r + '%', val: r }; })());
  (rootEl || document).querySelectorAll('td[data-computed]').forEach(td => {
    const [kind, i] = td.dataset.computed.split('-');
    const idx = parseInt(i, 10);
    let v = { txt: '', val: null };
    if (kind === 'epsYoY') { const cur = (er[idx] != null) ? er[idx] : ee[idx]; v = yoy(cur, er[idx-4]); }
    else if (kind === 'revYoY') { const cur = (rr[idx] != null) ? rr[idx] : re[idx]; v = yoy(cur, rr[idx-4]); }
    else if (kind === 'epsSurp') { v = (er[idx] != null) ? surp(er[idx], ee[idx]) : { txt: '', val: null }; }
    else if (kind === 'revSurp') { v = (rr[idx] != null) ? surp(rr[idx], re[idx]) : { txt: '', val: null }; }
    if (!v.txt) { td.innerHTML = ''; return; }
    if (v.txt === 'N/M' || v.txt === 'N/A') { td.innerHTML = `<span class="nm">${v.txt}</span>`; return; }
    const c = v.val > 0 ? 'pos' : v.val < 0 ? 'neg' : '';
    td.innerHTML = `<span class="${c}">${v.txt}</span>`;
  });
}

/* ============================================================
   Company News history (thefly.com-style)
   Walks STATE.dates, loads each day's data, and collects every
   appearance of this symbol as a news item.
   ============================================================ */
function relativeDateGroup(isoDate, todayIso) {
  const d = new Date(isoDate + 'T00:00:00');
  const t = new Date(todayIso + 'T00:00:00');
  const diff = Math.round((t.getTime() - d.getTime()) / 86400000);
  if (diff === 0) return 'Today';
  if (diff === 1) return 'Yesterday';
  if (diff <= 7) return d.toLocaleDateString('en-US', { weekday: 'long' });
  return 'Over a week ago';
}
function fmtNewsTime(isoDate, scanTime) {
  // "May 13, 8:30 AM ET" style — fallback used when no publishedAt is available
  const d = new Date(isoDate + 'T00:00:00');
  const mo = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][d.getMonth()];
  const day = d.getDate();
  let timePart = '';
  if (scanTime) {
    const [hh, mm] = scanTime.split(':').map(Number);
    if (!isNaN(hh) && !isNaN(mm)) {
      const ampm = hh >= 12 ? 'PM' : 'AM';
      const h12 = hh % 12 || 12;
      timePart = `, ${h12}:${String(mm).padStart(2,'0')} ${ampm}`;
    }
  }
  return `${mo} ${day}${timePart}`;
}
// Format an ISO 8601 timestamp (e.g. "2026-05-13T06:30:00-04:00") as "May 13, 6:30 AM ET".
// Uses the timezone offset embedded in the ISO string for the displayed clock time.
function fmtPublishedAt(isoTs, tzLabel) {
  try {
    const d = new Date(isoTs);
    if (isNaN(d.getTime())) return null;
    // Display using the offset present in the ISO string (Date.toLocaleString in 'en-US' with the offset's notation)
    // Extract from ISO directly to avoid local-tz coercion
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(isoTs);
    if (!m) return null;
    const [, yy, mo, dd, hh, mm] = m;
    const monthName = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][parseInt(mo)-1];
    const H = parseInt(hh), M = parseInt(mm);
    const ampm = H >= 12 ? 'PM' : 'AM';
    const h12 = H % 12 || 12;
    const tz = tzLabel ? ' ' + tzLabel : '';
    return `${monthName} ${parseInt(dd)}, ${h12}:${String(M).padStart(2,'0')} ${ampm}${tz}`;
  } catch (e) { return null; }
}

async function buildNewsHistory(sym) {
  const out = [];
  await eachDateData(STATE.dates, (data, dEntry) => {
    if (!data) return;
    const s = data.stocks && data.stocks[sym];
    if (!s) return;
    if (!s.catalyst && !s.newsDetail) return;
    out.push({
      date: dEntry.date,
      scanTime: data.scanTime,
      scanTimestamp: data.scanTimestamp,
      publishedAt: s.publishedAt,                  // real news time (ISO 8601), if available
      publishedTimezone: s.publishedTimezone,
      title: s.catalyst || (s.newsDetail || '').slice(0, 200),
      detail: s.newsDetail || '',
      type: s.type,
      chgPct: s.chgPct,
    });
  });
  return out.sort((a, b) => b.date.localeCompare(a.date));
}

function clockSvg() {
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>`;
}
function extLinkSvg() {
  return `<svg class="ext-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h6v6"/><path d="M10 14L21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></svg>`;
}
// Render the "source links" footer for news-detail cards. `sources` is the array stored at
// study.snapshot.sources (or stocks[sym].sources from news_detail.json's per-symbol entry).
// Each entry: { label: "Reuters", url: "https://...", publishedAt?: "2026-05-14T08:30:00-04:00" }.
// Returns empty string if no valid sources — caller doesn't need to guard.
function renderNewsSources(sources) {
  if (!Array.isArray(sources) || sources.length === 0) return '';
  const items = sources
    .filter(s => s && typeof s.url === 'string' && s.url.length > 0)
    .map(s => {
      // Derive a readable label: explicit `label` wins, else parse hostname from URL.
      let label = s.label;
      if (!label) {
        try { label = new URL(s.url).hostname.replace(/^www\./, ''); }
        catch { label = s.url.slice(0, 40); }
      }
      const pub = s.publishedAt ? `<span class="news-source-pub">${escapeHtml(String(s.publishedAt).slice(0, 10))}</span>` : '';
      return `<a class="news-source-link" href="${escapeHtml(s.url)}" target="_blank" rel="noopener noreferrer">${extLinkSvg()}<span>${escapeHtml(label)}</span>${pub}</a>`;
    });
  if (items.length === 0) return '';
  return `<div class="news-detail-sources"><span class="news-detail-sources-label">新聞來源 · Sources</span>${items.join('')}</div>`;
}
function fileSvg() {
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>`;
}
function chevronDownSvg() {
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>`;
}
function expandIconSvg() {
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>`;
}

function renderNewsHistory(sym, history, container) {
  if (!history.length) {
    container.innerHTML = `<div class="news-history-header">
      <div class="title"><span class="icon-box">${fileSvg()}</span>Company News</div>
    </div><div class="news-history-empty">尚無新聞記錄。 下次掃描 (/SIPs) 後會出現。</div>`;
    return;
  }
  // Group by relative date label
  const groups = {};
  const groupOrder = [];
  history.forEach(item => {
    const label = relativeDateGroup(item.date, STATE.date);
    if (!groups[label]) { groups[label] = []; groupOrder.push(label); }
    groups[label].push(item);
  });
  // Standard ordering: Today, Yesterday, day names (recent first), Over a week ago
  const stdOrder = ['Today', 'Yesterday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday', 'Over a week ago'];
  groupOrder.sort((a, b) => stdOrder.indexOf(a) - stdOrder.indexOf(b));

  // Expand button retired — every item's full text is now shown by default.
  let html = `<div class="news-history-header">
    <div class="title"><span class="icon-box">${fileSvg()}</span>Company News</div>
  </div><div class="news-history-list">`;
  groupOrder.forEach(label => {
    html += `<div class="news-history-group-label">${label}</div>`;
    groups[label].forEach((item, i) => {
      // Prefer real publication time (publishedAt) over scan time
      const realPub = item.publishedAt ? fmtPublishedAt(item.publishedAt, item.publishedTimezone) : null;
      const timeStr = realPub || fmtNewsTime(item.date, item.scanTime);
      const fullText = (item.detail && item.detail.length > item.title.length)
        ? item.detail : '';
      html += `<div class="news-item" data-idx="${i}-${label}">
        <div class="news-icon">${fileSvg()}</div>
        <div class="news-body">
          <div class="news-title">${escapeHtml(item.title)}</div>
          <div class="news-meta">
            <span class="sym">${sym}</span><span class="sep">|</span>
            <span class="time">${clockSvg()}${timeStr}</span>
          </div>
          ${fullText ? `<div class="news-full">${escapeHtml(fullText).split(/\n\n+/).map(p => `<p style="margin:0 0 8px">${p.replace(/\n/g,'<br>')}</p>`).join('')}</div>` : ''}
        </div>
        <div class="news-expand">${chevronDownSvg()}</div>
      </div>`;
    });
  });
  html += `</div>`;
  container.innerHTML = html;
  // News items are non-interactive now (always expanded); no click handler needed.
}

async function renderStock(sym) {
  const s = DATA.stocks[sym];
  const app = document.getElementById('app');
  // The viewed date (Studies-style label "May 14, Wed"). When the user navigates from
  // the date-strip into a stock, we preserve the date in the URL via buildRouteHash —
  // so DATA always reflects the date they were viewing. We still show the label here so
  // there is no ambiguity about "which day am I looking at".
  const _viewedDate = STATE.dates.find(d => d.date === STATE.date)?.label || STATE.date || '';
  const dateBadge = _viewedDate ? `<span class="study-detail-date" title="Viewing scan from ${STATE.date}">&nbsp;·&nbsp;${escapeHtml(_viewedDate)}</span>` : '';

  const { list: _stockNavList, label: _stockNavLabel } = buildStockNavList(__detailNavSource);
  const _stockNavHtml = detailNavHtml('stock', _stockNavList, sym, _stockNavLabel);

  if (!s) {
    // Symbol genuinely absent from this date's data set. Don't shout — the user is
    // viewing a stock detail page that just happens to not have a scan entry for this
    // date. Render a slim header with the date so they can still pivot via navigation.
    app.innerHTML = `
      <div class="breadcrumb study-detail-breadcrumb">
        <span><a href="${buildRouteHash('earnings')}">Earnings</a> · <a href="${buildRouteHash('catalyst')}">Catalyst</a> · <a href="${buildRouteHash('scanx')}">SCANX</a> &nbsp;»&nbsp; <b>${escapeHtml(sym)}</b>${dateBadge}</span>
        <div style="display:flex;align-items:center;gap:16px;">
          ${_stockNavHtml}
          ${saveStudyBtnHtml(sym)}
        </div>
      </div>
      <div class="empty" style="margin-top:24px">No scan data for <b>${escapeHtml(sym)}</b> on ${escapeHtml(STATE.date || 'this date')}. Try a different date from the calendar.</div>`;
    return;
  }
  // Compute day-label for header (only show "day1" — skip day2 / day3 per spec)
  const firstSeen = await getSymbolFirstSeenMap();
  const dLabel = dayLabelWithReset(s.symbol, firstSeen, DATA.date);
  const dayChip = dLabel === 'day1' ? `<span class="day-badge day1">day1</span>` : '';
  const sessTags = s.sessions.map(x => `<span class="tag">${x.session.toUpperCase()} <span class="dot dot-${x.direction}"></span> ${fmtPctShort(x.chgPct)}</span>`).join(' ');
  let chartHtml = { eps: '', rev: '' };
  let msHtml = '<div style="color:var(--stone);padding:20px">無 TradingView 季度估計資料</div>';
  let yoyHtml = '';
  if (s.tv) {
    chartHtml = renderChart(s.tv.chart);
    const t = s.tv;
    msHtml = renderMarketSurgeTable(t.chart, { latestReportDate: t.latestReportDate });
    yoyHtml = `<button class="copy-btn" data-copy-target="yoy-${s.symbol}">Copy</button><div class="yoy-block" id="yoy-${s.symbol}" data-raw="${escapeHtml(t.yoyBlock || '')}">${colorizeYoyBlock(t.yoyBlock || '')}</div>`;
  }
  const detail = s.newsDetail || '';
  const fallbackCatalyst = s.catalyst || '';
  // Date/time meta — prefer s.publishedAt (real news publication time), fall back to DATA.scanTime
  const realPub = s.publishedAt ? fmtPublishedAt(s.publishedAt, s.publishedTimezone) : null;
  const pubTime = realPub || (fmtNewsTime(DATA.date, DATA.scanTime) + (DATA.scanTime ? ' ET' : '') + ' (scan time)');
  const metaPill = `<div class="news-detail-meta">${clockSvg()}<span>Published ${pubTime}</span></div>`;
  let newsDetailHtml = '';
  const sourcesHtml = renderNewsSources(s.sources);
  if (detail) {
    const paragraphs = mdNewsToHtml(detail);
    newsDetailHtml = `<div class="stock-card news-detail"><h3>新聞詳情 <span class="label-en">News Detail</span></h3>${metaPill}${paragraphs}${sourcesHtml}</div>`;
  } else if (fallbackCatalyst) {
    newsDetailHtml = `<div class="stock-card news-detail"><h3>新聞詳情 <span class="label-en">News Detail</span></h3>${metaPill}<p>${escapeHtml(fallbackCatalyst)}</p>${sourcesHtml}</div>`;
  }
  // 判讀 rows inside News Detail (2026-09-16 user: fold Sean/Milan into 新聞詳情, concise).
  // Prefers the concise schema (verdict/score + summary); falls back to extracting the bold
  // 結論 / 催化劑評分 line from the legacy long-form `analysis` markdown.
  const _clip = (t, n) => { t = String(t || '').replace(/\*\*/g, '').replace(/\s+/g, ' ').trim(); return t.length > n ? t.slice(0, n - 1) + '…' : t; };
  const _seanRow = (() => {
    const a = s.seanAnalysis; if (!a) return '';
    let verdict = a.verdict || '', summary = a.summary || '';
    if (!summary && a.analysis) {
      const m = a.analysis.match(/\*\*結論[:：]?\s*([^*]+)\*\*/);
      const line = m ? m[1] : (a.analysis.split(/\n+/).filter(Boolean).pop() || '');
      const v = line.match(/(?:^|[^A-Z])(MAIN WATCH|WATCH|PASS|AVOID|SHORT|LONG)(?![A-Z])/i);   // anywhere in the 結論 line (no \b: Python would eat it as backspace)
      verdict = verdict || (v ? v[1].toUpperCase() : ''); summary = line.replace(/^\(?(MAIN WATCH|WATCH|PASS|AVOID|SHORT|LONG)[,，、)\s]*/i, '');
    }
    if (!verdict && !summary) return '';
    return `<div class="nd-verdict"><span class="nd-who">Sean</span>${verdict ? `<span class="nd-tag">${escapeHtml(verdict)}</span>` : ''}<span class="nd-txt">${escapeHtml(_clip(summary, 110))}</span></div>`;
  })();
  const _milanRow = (() => {
    const a = s.milanAnalysis; if (!a) return '';
    let score = a.score, summary = a.summary || '';
    if ((score == null || !summary) && a.analysis) {
      const m = a.analysis.match(/催化劑評分[:：]?\s*\*{0,2}\s*(\d+(?:\.\d)?)\s*\/\s*10\*{0,2}\s*(?:[—–-]+\s*)?([^\n]*)/);
      if (m) { if (score == null) score = m[1]; if (!summary) summary = m[2]; }
    }
    if (score == null && !summary) return '';
    return `<div class="nd-verdict"><span class="nd-who">Milan</span>${score != null ? `<span class="nd-tag">${escapeHtml(String(score))}/10</span>` : ''}<span class="nd-txt">${escapeHtml(_clip(summary, 110))}</span></div>`;
  })();
  const verdictHtml = (_seanRow || _milanRow) ? `<div class="nd-verdicts">${_seanRow}${_milanRow}</div>` : '';
  // Sean 視角 · Stocks in Play — wholly independent card, own data source (s.seanAnalysis /
  // sean_analysis.json, keyed by symbol, unrelated to newsDetail above). Only renders when
  // present; markdown body reuses mdNewsToHtml, same as the News Detail card.
  let seanAnalysisHtml = '';
  if (s.seanAnalysis && s.seanAnalysis.analysis) {
    const seanBody = mdNewsToHtml(s.seanAnalysis.analysis);
    const seanMeta = s.seanAnalysis.sourceDate
      ? `<div class="news-detail-meta">${clockSvg()}<span>分析基準日 ${escapeHtml(s.seanAnalysis.sourceDate)}</span></div>`
      : '';
    seanAnalysisHtml = `<div class="stock-card news-detail sean-analysis"><h3><span class="material-symbols-outlined">insights</span>Sean 視角 <span class="label-en">Stocks in Play</span></h3>${seanMeta}${seanBody}</div>`;
  }
  // 模型預測 · Model Forecast — rendered from s.modelPred (injected by model_predict.py after
  // each build; params in model_params.json, fitted on the full SIPs event history).
  let modelPredHtml = '';
  if (s.modelPred && s.modelPred.predDay !== undefined && s.modelPred.predDay !== null) {
    const mp = s.modelPred;
    const f = v => (v >= 0 ? '+' : '') + Number(v).toFixed(1) + '%';
    const bandTxt = (mp.band && mp.band.length === 2) ? `${f(mp.predDay + mp.band[0])} ~ ${f(mp.predDay + mp.band[1])}` : '';
    const FLAG_DEFS = {
      contract_fade: ['', 'warning', '大合約 fade 形態:歷史上此類跳空開盤後系統性回吐(勝率 7 成的放空樣態),開盤追多請三思'],
      dtc_squeeze: ['', 'warning', '高 DTC gap-up(days to cover &gt;5):全庫回測顯示多數為「假軋空」— 盤中報酬 0/4 個月為正,10:30 後 fade 傾向明顯(空方 +0.17R/筆、4/4 月正)。追多請三思'],
    };
    const flagList = mp.flags || (mp.flag ? [mp.flag] : []);
    const flagTxt = flagList.map(fl => {
      const d = FLAG_DEFS[fl];
      return d ? `<div class="model-pred-flag ${d[0]}"><span class="material-symbols-outlined">${d[1]}</span>${d[2]}</div>` : '';
    }).join('');
    // IDEA 卡(2026-08-07 使用者定版):三行極簡 — Gap at scan / Intraday high range /
    // Close range,全英文、逐數字紅綠。中位/再衝/慣性基準等欄位依指示移除;
    // 到價率與帶內率仍由 model_lab verify 每日追蹤(不上卡)。
    const fs_ = v => `<span class="${v >= 0 ? 'pos' : 'neg'}">${f(v)}</span>`;
    const rng = (lo, hi) => `${fs_(lo)} ~ ${fs_(hi)}`;
    modelPredHtml = `<div class="stock-card news-detail model-pred"><h3><span class="material-symbols-outlined">query_stats</span>IDEA</h3>
      <div class="model-pred-grid">
        <div><span class="mp-label">Gap at scan</span><span class="mp-val">${fs_(mp.gap)}</span></div>
        ${mp.lottery ? `<div><span class="mp-label">Intraday high range</span><span class="mp-val" style="color:var(--mute)">unpredictable · nano-cap, premarket quote unreliable</span></div>` : mp.predHiBand ? `<div><span class="mp-label">Intraday high range</span><span class="mp-val">${rng(mp.predHiBand[0], mp.predHiBand[1])}</span></div>` : ''}
        ${(mp.band && mp.band.length === 2) ? `<div><span class="mp-label">Close range</span><span class="mp-val">${rng(mp.predDay + mp.band[0], mp.predDay + mp.band[1])}</span></div>` : ''}
      </div>${flagTxt}${mp.qual && mp.qual.reasoning ? `<div class="model-pred-qual"><span class="material-symbols-outlined">psychology</span><span><b>質化判讀</b>(${mp.qual.adj >= 0 ? '+' : ''}${mp.qual.adj} 調整):${escapeHtml(mp.qual.reasoning)}</span></div>` : ''}
    </div>`;
  }
  // Milan 視角 · Catalyst Rating — wholly independent card, own data source (s.milanAnalysis /
  // milan_analysis.json, keyed by symbol, unrelated to newsDetail above). Only renders when
  // present; markdown body reuses mdNewsToHtml, same as the News Detail card.
  let milanAnalysisHtml = '';
  if (s.milanAnalysis && s.milanAnalysis.analysis) {
    const milanBody = mdNewsToHtml(s.milanAnalysis.analysis);
    const milanMeta = s.milanAnalysis.sourceDate
      ? `<div class="news-detail-meta">${clockSvg()}<span>分析基準日 ${escapeHtml(s.milanAnalysis.sourceDate)}</span></div>`
      : '';
    milanAnalysisHtml = `<div class="stock-card news-detail milan-analysis"><h3><span class="material-symbols-outlined">grading</span>Milan 視角 · Catalyst Rating</h3>${milanMeta}${milanBody}</div>`;
  }
  // Stock-detail header pills — split into TWO rows:
  //   • headerShortPills:  Short Float + DTC (Finviz-sourced shorts metrics)
  //   • headerSurpPills:   EPS Surp + Rev Surp (TradingView FQ earnings surprise, pos/neg tinted)
  const _tv = s.tv;
  const _surpPill = (lbl, v, title) => v == null
    ? ''
    : `<span class="tag stat-tag ${v >= 0 ? 'pos' : 'neg'}" title="${title}">${lbl} ${(v >= 0 ? '+' : '') + v.toFixed(1)}%</span>`;
  const headerShortPills = [
    s.shortFloat != null ? `<span class="tag stat-tag" title="Short Float — % of float currently shorted">Short Float ${s.shortFloat.toFixed(1)}%</span>` : '',
    s.shortRatio != null ? `<span class="tag stat-tag" title="Days to cover (short ratio)">DTC ${s.shortRatio.toFixed(1)}d</span>` : '',
  ].filter(Boolean).join(' ');
  const headerSurpPills = [
    (_tv && !_tv.surpStale) ? _surpPill('EPS Surp', _tv.surpriseEPS_pct, 'EPS surprise vs consensus (TradingView FQ)') : '',
    (_tv && !_tv.surpStale) ? _surpPill('Rev Surp', _tv.surpriseRev_pct, 'Revenue surprise vs consensus (TradingView FQ)') : '',
  ].filter(Boolean).join(' ');
  app.innerHTML = `
    <div class="breadcrumb study-detail-breadcrumb">
      <span><a href="${buildRouteHash('earnings')}">Earnings</a> · <a href="${buildRouteHash('catalyst')}">Catalyst</a> · <a href="${buildRouteHash('scanx')}">SCANX</a> &nbsp;»&nbsp; <b>${s.symbol}</b>${dateBadge}</span>
      <div style="display:flex;align-items:center;gap:16px;">
        ${_stockNavHtml}
        ${saveStudyBtnHtml(s.symbol)}
      </div>
    </div>
    <div class="stock-header">
      ${logoImg(s.symbol, 36)}
      <div class="sym-big">${s.symbol}${dayChip}</div>
      <div>
        <div class="name">${escapeHtml(s.name)}</div>
        <div class="stock-header-tags">${sessTags} <span class="tag ${typeTagClass(s.type)}">${s.type}</span></div>
        ${headerShortPills ? `<div class="stock-header-tags stock-header-short">${headerShortPills}</div>` : ''}
        ${headerSurpPills  ? `<div class="stock-header-tags stock-header-surp">${headerSurpPills}</div>`   : ''}
      </div>
      <div style="margin-left:auto;text-align:right">
        <div class="price">${fmtPrice(s.last)}</div>
        <div class="chg ${cls(s.chgPct)}">${fmtPct(s.chgPct)} · Vol ${fmtVol(s.volume)}</div>
      </div>
    </div>
    ${newsDetailHtml ? newsDetailHtml.replace(/<\/div>\s*$/, verdictHtml + '</div>') : (verdictHtml ? `<div class="stock-card news-detail"><h3>新聞詳情 <span class="label-en">News Detail</span></h3>${verdictHtml}</div>` : '')}
    <div class="chart-wrap">
      <div class="stock-card"><h3>EPS Quarterly <span class="label-en">Reported vs Estimate</span></h3>${chartHtml.eps || ''}</div>
      <div class="stock-card"><h3>Revenue Quarterly <span class="label-en">Reported vs Estimate</span></h3>${chartHtml.rev || ''}</div>
    </div>
    <div class="stock-card">
      <h3>季度 EPS / Sales <span class="label-en">Reported + Estimate</span></h3>
      ${msHtml}
    </div>
    <div class="stock-card">
      <h3>Forward YoY <span class="label-en">TradingView FQ — EPS YoY / Rev YoY</span></h3>
      ${yoyHtml}
    </div>
    ${modelPredHtml}
    ${(STATE.candles?.[s.symbol]) ? `<div class="stock-card">
      <h3>股價走勢 <span class="label-en">Price · 6M Daily</span></h3>
      <div id="candle-chart-container-${s.symbol}" class="candle-chart-host"></div>
    </div>` : ''}
    <div class="news-history-card" id="news-history-${s.symbol}"></div>
  `;
  // Render interactive TradingView-style candle chart in the 股價走勢 section.
  // News markers are added in a second pass once buildNewsHistory resolves.
  const chartHost = document.getElementById(`candle-chart-container-${s.symbol}`);
  const symBars = STATE.candles?.[s.symbol];
  if (chartHost && symBars) {
    // anchorDate = scan date for Today's SIPs (chart centered on scan day, with
    // 6-month default view = -4mo to +2mo from anchor, 1 year of scrollback data).
    renderCandleChartFull(chartHost, symBars, { sym: s.symbol, anchorDate: DATA.date, newsHistory: {} });
  }
  // Async-load news history → re-render chart with markers + build news-history card.
  // newsMap accumulates from TWO sources:
  //   1. Scan archive (buildNewsHistory) — dashboard/data/<date>.json files
  //   2. My Studies datedSnapshots — per-date research the user saved
  // Each entry stores its sourceLink so the popup's "open detail page" button
  // navigates correctly (scan → /<date>/stock/sym, study → /studies/<id>).
  buildNewsHistory(s.symbol).then(hist => {
    const container = document.getElementById(`news-history-${s.symbol}`);
    if (container) renderNewsHistory(s.symbol, hist, container);
    if (!chartHost || !symBars) return;
    const newsMap = {};
    // 1. Scan archive
    (hist || []).forEach(h => {
      if (h.detail || h.title) {
        newsMap[h.date] = {
          detail: h.detail || h.title,
          title: h.title,
          sourceType: 'scan',
          sourceLink: '#/' + h.date + '/stock/' + s.symbol,
        };
      }
    });
    // 2. My Studies — any saved study for this symbol contributes its datedSnapshots.
    //    A study-only date (no scan archive coverage) gets a link to the study page.
    try {
      const myStudies = (typeof loadStudies === 'function' ? loadStudies() : []) || [];
      myStudies.filter(st => st.symbol === s.symbol).forEach(st => {
        const ds = st.datedSnapshots || {};
        Object.entries(ds).forEach(([date, slot]) => {
          const sn = slot && slot.snapshot;
          const news = sn && (sn.newsDetail || sn.catalyst);
          if (!news) return;
          if (newsMap[date]) return;   // scan-archive version wins
          newsMap[date] = {
            detail: news,
            title: sn.catalyst || '',
            sourceType: 'study',
            sourceLink: '#/study/' + st.id,    // singular `study` route (renderStudyDetail)
          };
        });
      });
    } catch (_) {}
    renderCandleChartFull(chartHost, symBars, { sym: s.symbol, anchorDate: DATA.date, newsHistory: newsMap });
  });
  app.querySelectorAll('.copy-btn').forEach(btn => {
    btn.onclick = async () => {
      const tgt = document.getElementById(btn.dataset.copyTarget);
      if (!tgt) return;
      const text = tgt.dataset.raw || tgt.textContent;
      try { await navigator.clipboard.writeText(text); }
      catch (e) { const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove(); }
      btn.textContent = 'Copied!'; btn.classList.add('copied');
      setTimeout(() => { btn.textContent = 'Copy'; btn.classList.remove('copied'); }, 1200);
    };
  });
}

// ============================================================================
// Candlestick chart — mini (SIP-card preview) + full (stock-detail page)
// ============================================================================
//
// MINI: pure SVG, 3-month slice (~60 bars), no interactivity. Just a glance.
// FULL: TradingView-style — OHLCV display, watermark, crosshair, volume sub-
//       pane, news-event markers, wheel-zoom (X), drag-zoom (Y on right axis),
//       drag-measure tool (TC2000 style).
//
// Bars schema: [ {date, open, high, low, close, volume}, ... ] sorted oldest→newest

// --- MINI: 1-month preview SVG (no events) ---
// Last ~22 trading days. Includes a rightInset (8 svg-px) so the latest
// candle has visual breathing room before the right edge (matches the
// detail page's much larger right margin).
function candleChartMiniHtml(bars, opts = {}) {
  if (!Array.isArray(bars) || bars.length < 2) return '';
  if (opts.endDate) bars = bars.filter(b => b.date <= opts.endDate);
  if (bars.length > 22) bars = bars.slice(-22);
  if (bars.length < 2) return '';
  const W = 280, H = 56, padL = 2, padR = 2, padT = 4, padB = 4;
  const rightInset = 8;
  const plotW = W - padL - padR;
  const effectivePlotW = plotW - rightInset;
  const plotH = H - padT - padB;
  let minP = Infinity, maxP = -Infinity;
  for (const b of bars) { if (b.high > maxP) maxP = b.high; if (b.low < minP) minP = b.low; }
  const pad = Math.max(0.01, (maxP - minP) * 0.04);
  minP -= pad; maxP += pad;
  const xScale = i => padL + (i / (bars.length - 1 || 1)) * effectivePlotW;
  const candleW = Math.max(1, (effectivePlotW / bars.length) * 0.7);
  const yScale = p => padT + (1 - (p - minP) / (maxP - minP || 1)) * plotH;
  let body = '';
  for (let i = 0; i < bars.length; i++) {
    const b = bars[i];
    const x = xScale(i);
    const cls = (b.close >= b.open) ? 'candle-up' : 'candle-down';
    const yH = yScale(b.high), yL = yScale(b.low);
    const yO = yScale(b.open), yC = yScale(b.close);
    const bodyTop = Math.min(yO, yC);
    const bodyH = Math.max(1, Math.abs(yO - yC));
    body += `<line class="${cls}" x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${yH.toFixed(1)}" y2="${yL.toFixed(1)}"/>`;
    body += `<rect class="${cls}" x="${(x - candleW/2).toFixed(1)}" y="${bodyTop.toFixed(1)}" width="${candleW.toFixed(1)}" height="${bodyH.toFixed(1)}"/>`;
  }
  return `<svg class="candle-chart candle-chart-mini" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">${body}</svg>`;
}

// --- FULL: TradingView-style interactive chart ---
// Registry for cleanup — re-rendering a chart in the same container disposes the
// previous instance's document-level event listeners.
const __candleChartRegistry = new WeakMap();
function renderCandleChartFull(container, allBars, opts = {}) {
  if (!container) return;
  if (!Array.isArray(allBars) || allBars.length < 2) {
    container.innerHTML = '<div style="padding:20px;color:var(--mute);text-align:center;font-size:13px">沒有歷史 K 線資料</div>';
    return;
  }
  // ── Window logic ──
  // opts.anchorDate (preferred) → chart is anchored on this date:
  //   • default visible window = [anchor - 4 months, min(today, anchor + 2 months)]  (~6 months wide)
  //   • bar data extends to [anchor - 10 months, min(today, anchor + 2 months)] (~1 year wide)
  //   • user can wheel-zoom OUT to see the extra backward data
  // opts.endDate (legacy) → bars are simply sliced to date <= endDate, no anchoring.
  const todayIso = new Date().toISOString().slice(0, 10);
  function addMonths(iso, months) {
    const d = new Date(iso + 'T00:00:00Z');
    d.setUTCMonth(d.getUTCMonth() + months);
    return d.toISOString().slice(0, 10);
  }
  let dataFrom = null, dataTo = null;       // bounds for the data slice we'll work with
  let viewFrom = null, viewTo = null;       // default-visible window inside that slice
  if (opts.anchorDate) {
    dataFrom = addMonths(opts.anchorDate, -10);
    dataTo   = addMonths(opts.anchorDate, 2);
    if (dataTo > todayIso) dataTo = todayIso;
    viewFrom = addMonths(opts.anchorDate, -4);
    viewTo   = addMonths(opts.anchorDate, 2);
    if (viewTo > todayIso) viewTo = todayIso;
  }
  let bars;
  if (opts.anchorDate) {
    bars = allBars.filter(b => b.date >= dataFrom && b.date <= dataTo);
  } else if (opts.endDate) {
    bars = allBars.filter(b => b.date <= opts.endDate);
  } else {
    bars = allBars.slice();
  }
  if (bars.length < 2) {
    container.innerHTML = '<div style="padding:20px;color:var(--mute);text-align:center;font-size:13px">沒有此日期區間的 K 線資料</div>';
    return;
  }

  // Dispose any previous chart bound to this container.
  const prev = __candleChartRegistry.get(container);
  if (prev && typeof prev.dispose === 'function') prev.dispose();

  // Unique id suffix so multiple charts on same page don't collide on clipPath ids.
  const uid = 'c' + Math.random().toString(36).slice(2, 8);

  // ============ STATE ============
  // Initial visible window = the 6-month "view" range when anchored; otherwise all bars.
  let initStart = 0, initEnd = bars.length - 1;
  if (viewFrom && viewTo) {
    initStart = bars.findIndex(b => b.date >= viewFrom);
    if (initStart < 0) initStart = 0;
    // findLast in browsers that support it; otherwise reverse-scan
    let lastIdx = -1;
    for (let i = bars.length - 1; i >= 0; i--) { if (bars[i].date <= viewTo) { lastIdx = i; break; } }
    initEnd = (lastIdx >= 0) ? lastIdx : bars.length - 1;
    if (initEnd < initStart) initEnd = initStart;
  }
  const state = {
    visibleStart: initStart,
    visibleEnd: initEnd,
    yManualScale: 1.0,
    volManualScale: 1.0,
    crosshair: null,
    isDraggingY: false,
    isDraggingVolY: false,
    yDragStartClientY: 0,
    yDragStartScale: 1,
    isMeasuring: false,
    measure: null,
    // Middle-button drag = pan time axis (TradingView-style horizontal scroll).
    isPanning: false,
    panStartClientX: 0,
    panStartVisibleStart: 0,
    panStartVisibleEnd: 0,
  };

  // ============ LAYOUT (SVG viewBox units) ============
  // Layout fixes vs previous version:
  //   • separatorMargin 6 → 18 (avoids price/vol label crowding on right axis)
  //   • rightInset 28 — bars stop ~28px from the price axis so the latest
  //     candle has visual breathing room (matches TC2000 / TradingView).
  const W = 940, H = 520;
  const padL = 4, padR = 64, padT = 28, padB = 28;
  const volH = 88, newsRowH = 22;
  const rightInset = 56;
  // News markers now live BETWEEN the price pane and the volume pane (was
  // below the volume) — TradingView pattern: catalyst icons sit just under
  // the candles so it's obvious which day they belong to.
  const mainTop = padT;
  const volBottom = H - padB;                 // anchor volume to the bottom (above date labels)
  const volTop    = volBottom - volH;
  const newsRowY  = volTop - newsRowH - 2;    // markers row above volume, 2px gap
  const mainBottom = newsRowY - 2;            // tiny 2px gap between candles and markers
  const mainH = mainBottom - mainTop;
  const plotW = W - padL - padR;
  const effectivePlotW = plotW - rightInset;

  // Helpers updated on each render — keep them in closure scope so event handlers
  // can convert client coords → SVG coords → prices / bar indices consistently.
  let _yPriceOf = null;        // fn(price) → svgY
  let _priceAtY = null;        // fn(svgY) → price
  let _adjMin = 0, _adjMax = 0;

  // Build DOM scaffold once; mutated on each render.
  // Notes:
  //   • help-hint removed per user request
  //   • news popup is NOT in the container — see getNewsPopupSingleton below.
  //     Putting position:fixed elements inside a container whose ancestors may
  //     have transform / filter creates a new "containing block" for fixed
  //     descendants, which broke the popup positioning (popup ended up far
  //     from the marker). Lifting the popup to <body> avoids that entirely.
  container.innerHTML = `
    <div class="candle-chart-wrap">
      <svg class="candle-chart candle-chart-full" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet"></svg>
      <div class="candle-ohlcv-display"></div>
      <div class="candle-measure-popup" style="display:none"></div>
    </div>
  `;
  const svg = container.querySelector('svg');
  const ohlcvBox = container.querySelector('.candle-ohlcv-display');
  const measurePopup = container.querySelector('.candle-measure-popup');
  // Singleton popup at <body> level so position:fixed coords map directly to
  // viewport. Lazy-created and reused across all chart instances.
  const newsPopup = (function getNewsPopupSingleton() {
    let p = document.getElementById('candle-news-popup-singleton');
    if (!p) {
      p = document.createElement('div');
      p.id = 'candle-news-popup-singleton';
      p.className = 'candle-news-popup';
      p.style.display = 'none';
      document.body.appendChild(p);
    }
    return p;
  })();

  // ============ RENDER ============
  function render() {
    const vStart = state.visibleStart, vEnd = state.visibleEnd;
    const vis = bars.slice(vStart, vEnd + 1);
    const N = vis.length;
    if (N < 1) return;

    // Price range (with manual Y zoom)
    let yMin = Infinity, yMax = -Infinity;
    for (const b of vis) { if (b.high > yMax) yMax = b.high; if (b.low < yMin) yMin = b.low; }
    const rawRange = (yMax - yMin) || 1;
    const basePad = rawRange * 0.06;
    const yMid = (yMax + yMin) / 2;
    const halfRange = (rawRange / 2 + basePad) * state.yManualScale;
    const adjMin = yMid - halfRange;
    const adjMax = yMid + halfRange;
    _adjMin = adjMin; _adjMax = adjMax;

    // Volume range — volManualScale lets the user expand/compress the volume
    // sub-pane independently of price (matches TradingView behavior).
    let vMax = 0;
    for (const b of vis) if ((b.volume || 0) > vMax) vMax = b.volume;
    if (vMax === 0) vMax = 1;
    vMax *= state.volManualScale;   // scale > 1 = bigger ceiling = smaller bars

    const candleW = Math.max(1, (effectivePlotW / N) * 0.72);
    // X bars use effectivePlotW so the rightmost candle is rightInset px before the axis.
    const xScale = i => padL + ((N === 1) ? effectivePlotW / 2 : (i / (N - 1)) * effectivePlotW);
    const yPrice = p => mainTop + (1 - (p - adjMin) / (adjMax - adjMin || 1)) * mainH;
    const yVol   = v => volTop + (1 - v / vMax) * volH;
    _yPriceOf = yPrice;
    _priceAtY = y => adjMax - (y - mainTop) / mainH * (adjMax - adjMin);

    let parts = [];

    // ── Clip paths so candles + volume bars never overflow their panes
    // (matters during Y-axis zoom — without this, expanded candles would spill
    // onto the volume sub-pane / above the OHLCV display).
    parts.push(`<defs>`);
    parts.push(`  <clipPath id="${uid}-mainClip"><rect x="${padL}" y="${mainTop}" width="${plotW}" height="${mainH}"/></clipPath>`);
    parts.push(`  <clipPath id="${uid}-volClip"><rect x="${padL}" y="${volTop}" width="${plotW}" height="${volH}"/></clipPath>`);
    parts.push(`</defs>`);

    // 1. Watermark — large semi-transparent ticker in center of main pane (inside clip)
    const wmX = padL + effectivePlotW / 2;
    const wmY = mainTop + mainH / 2;
    parts.push(`<g clip-path="url(#${uid}-mainClip)">`);
    parts.push(`  <text x="${wmX}" y="${wmY - 8}" text-anchor="middle" class="candle-watermark-sym">${(opts.sym || '').toUpperCase()}</text>`);
    parts.push(`  <text x="${wmX}" y="${wmY + 28}" text-anchor="middle" class="candle-watermark-tf">1D</text>`);
    parts.push(`</g>`);

    // 2. Horizontal grid + price labels (right axis) — grid lines clipped to main pane width
    const priceTicks = 7;
    for (let t = 0; t <= priceTicks; t++) {
      const p = adjMin + (adjMax - adjMin) * (t / priceTicks);
      const y = yPrice(p);
      parts.push(`<line class="candle-grid" x1="${padL}" x2="${W - padR}" y1="${y.toFixed(1)}" y2="${y.toFixed(1)}"/>`);
      parts.push(`<text class="candle-axis-text" x="${W - padR + 5}" y="${(y + 3).toFixed(1)}">${p.toFixed(2)}</text>`);
    }

    // 3. Date labels (bottom)
    const dateTicks = 7;
    for (let t = 0; t <= dateTicks; t++) {
      const idx = Math.floor((t / dateTicks) * (N - 1));
      const x = xScale(idx);
      parts.push(`<text class="candle-axis-text" x="${x.toFixed(1)}" y="${(H - 14).toFixed(1)}" text-anchor="middle">${vis[idx].date.slice(5)}</text>`);
    }

    // 4. Volume labels — only show max (inside volume pane top, with a slight inset
    // so the label doesn't visually crowd the lowest price label above).
    const volLblY = volTop + 11;
    const volLblTxt = vMax >= 1e6 ? (vMax / 1e6).toFixed(1) + 'M' : (vMax / 1e3).toFixed(0) + 'K';
    parts.push(`<text class="candle-axis-text" x="${W - padR + 5}" y="${volLblY.toFixed(1)}">${volLblTxt}</text>`);

    // 5. Volume bars (inside vol clip)
    parts.push(`<g clip-path="url(#${uid}-volClip)">`);
    vis.forEach((b, i) => {
      const x = xScale(i);
      const up = b.close >= b.open;
      const y = yVol(b.volume || 0);
      const h = volBottom - y;
      parts.push(`<rect class="${up ? 'candle-up' : 'candle-down'}" x="${(x - candleW/2).toFixed(1)}" y="${y.toFixed(1)}" width="${candleW.toFixed(1)}" height="${h.toFixed(1)}" opacity="0.55"/>`);
    });
    parts.push(`</g>`);

    // 6. Pane separator — implicit (the news-marker row + small gaps already
    // visually separates the price pane from the volume pane). No explicit line.

    // 7. Candles (main pane, inside clip)
    parts.push(`<g clip-path="url(#${uid}-mainClip)">`);
    vis.forEach((b, i) => {
      const x = xScale(i);
      const up = b.close >= b.open;
      const cls = up ? 'candle-up' : 'candle-down';
      const yH = yPrice(b.high), yL = yPrice(b.low);
      const yO = yPrice(b.open), yC = yPrice(b.close);
      const bodyTop = Math.min(yO, yC);
      const bodyH = Math.max(1, Math.abs(yO - yC));
      parts.push(`<line class="${cls}" x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${yH.toFixed(1)}" y2="${yL.toFixed(1)}"/>`);
      parts.push(`<rect class="${cls}" x="${(x - candleW/2).toFixed(1)}" y="${bodyTop.toFixed(1)}" width="${candleW.toFixed(1)}" height="${bodyH.toFixed(1)}"/>`);
    });
    parts.push(`</g>`);

    // 8. News markers (below volume pane) — drawn OUTSIDE clip so they're fully visible
    if (opts.newsHistory) {
      vis.forEach((b, i) => {
        if (opts.newsHistory[b.date]) {
          const x = xScale(i);
          parts.push(`<g class="news-marker-group" data-date="${b.date}" style="cursor:pointer">`);
          parts.push(`  <circle cx="${x.toFixed(1)}" cy="${(newsRowY + 11).toFixed(1)}" r="9" class="news-marker-circle"/>`);
          parts.push(`  <text x="${x.toFixed(1)}" y="${(newsRowY + 15).toFixed(1)}" text-anchor="middle" class="news-marker-label">N</text>`);
          parts.push(`</g>`);
        }
      });
    }

    // 9. Measure overlay — uses absolute prices (snapped or free) from state.measure
    if (state.measure && state.measure.start && state.measure.end) {
      const sV = state.measure.start.idx - vStart;
      const eV = state.measure.end.idx - vStart;
      if (sV >= 0 && eV >= 0 && sV < N && eV < N) {
        const x1 = xScale(sV), x2 = xScale(eV);
        const y1 = yPrice(state.measure.start.price);
        const y2 = yPrice(state.measure.end.price);
        const minX = Math.min(x1, x2), wid = Math.abs(x2 - x1);
        parts.push(`<g clip-path="url(#${uid}-mainClip)">`);
        parts.push(`  <rect class="candle-measure-band" x="${minX.toFixed(1)}" y="${mainTop}" width="${wid.toFixed(1)}" height="${mainH.toFixed(1)}"/>`);
        parts.push(`  <line class="candle-measure-line" x1="${x1.toFixed(1)}" x2="${x2.toFixed(1)}" y1="${y1.toFixed(1)}" y2="${y2.toFixed(1)}"/>`);
        parts.push(`  <circle class="candle-measure-dot" cx="${x1.toFixed(1)}" cy="${y1.toFixed(1)}" r="${state.measure.start.snap ? 4 : 3}"/>`);
        parts.push(`  <circle class="candle-measure-dot" cx="${x2.toFixed(1)}" cy="${y2.toFixed(1)}" r="${state.measure.end.snap ? 4 : 3}"/>`);
        // Snap-label badges (small text above each dot when snapped)
        if (state.measure.start.snap) {
          parts.push(`  <text class="candle-measure-snap" x="${x1.toFixed(1)}" y="${(y1 - 8).toFixed(1)}" text-anchor="middle">${state.measure.start.snapLabel}</text>`);
        }
        if (state.measure.end.snap) {
          parts.push(`  <text class="candle-measure-snap" x="${x2.toFixed(1)}" y="${(y2 - 8).toFixed(1)}" text-anchor="middle">${state.measure.end.snapLabel}</text>`);
        }
        parts.push(`</g>`);
      }
    }

    // 10. Crosshair (outside clips so it spans full chart)
    if (state.crosshair) {
      const { px, py, barIdx } = state.crosshair;
      const x = xScale(barIdx);
      parts.push(`<line class="candle-crosshair" x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${mainTop}" y2="${volBottom}"/>`);
      if (py >= mainTop && py <= mainBottom) {
        parts.push(`<line class="candle-crosshair" x1="${padL}" x2="${W - padR}" y1="${py.toFixed(1)}" y2="${py.toFixed(1)}"/>`);
        const priceAtCursor = _priceAtY(py);
        parts.push(`<rect class="candle-crosshair-label" x="${W - padR + 1}" y="${(py - 9).toFixed(1)}" width="${padR - 4}" height="18"/>`);
        parts.push(`<text class="candle-crosshair-label-text" x="${W - padR + 4 + (padR - 8) / 2}" y="${(py + 3).toFixed(1)}" text-anchor="middle">${priceAtCursor.toFixed(2)}</text>`);
      }
      const bar = vis[barIdx];
      if (bar) {
        parts.push(`<rect class="candle-crosshair-label" x="${(x - 40).toFixed(1)}" y="${(H - 25).toFixed(1)}" width="80" height="16"/>`);
        parts.push(`<text class="candle-crosshair-label-text" x="${x.toFixed(1)}" y="${(H - 13).toFixed(1)}" text-anchor="middle">${bar.date}</text>`);
      }
    }

    // 11. Right-axis hot zones (Y drag-zoom) — extended ABOVE / BELOW the
    // pane bounds so the hover highlight covers the topmost & bottommost
    // labels' full glyph extents (a label centered on y=mainTop renders
    // its ascender above mainTop; without extension, the highlight would
    // clip the top of the "15.45" / volume "39.8M" / bottom labels).
    parts.push(`<rect class="candle-y-axis-zone" x="${W - padR}" y="${mainTop - 14}" width="${padR}" height="${mainH + 24}" fill="transparent" style="cursor:ns-resize"/>`);
    parts.push(`<rect class="candle-vol-y-axis-zone" x="${W - padR}" y="${volTop - 10}" width="${padR}" height="${volH + 20}" fill="transparent" style="cursor:ns-resize"/>`);

    svg.innerHTML = parts.join('');
    updateOHLCV();
    updateMeasurePopup();
  }

  function updateOHLCV() {
    let absIdx;
    if (state.crosshair) {
      absIdx = state.visibleStart + state.crosshair.barIdx;
    } else {
      absIdx = state.visibleEnd;   // default = last visible
    }
    const bar = bars[absIdx];
    if (!bar) { ohlcvBox.innerHTML = ''; return; }
    // Day's change = (today's close − YESTERDAY's close) / yesterday's close * 100.
    // This is the standard "daily %" trading quote (overnight gap + intraday).
    // Fall back to (close - open) only for the very first bar in the series
    // where no previous day is available.
    const prevBar = (absIdx > 0) ? bars[absIdx - 1] : null;
    const prevClose = prevBar ? prevBar.close : null;
    const refPrice = (prevClose != null) ? prevClose : bar.open;
    const chgAbs = bar.close - refPrice;
    const chgPct = refPrice ? (chgAbs / refPrice * 100) : 0;
    const cls = chgPct >= 0 ? 'pos' : 'neg';
    const fmtVol = v => v ? (v >= 1e6 ? (v / 1e6).toFixed(1) + 'M' : (v / 1e3).toFixed(0) + 'K') : '—';
    ohlcvBox.innerHTML = `
      <div class="ohlcv-row1"><span class="ohlcv-sym">${opts.sym}</span><span class="ohlcv-date">${bar.date}</span></div>
      <div class="ohlcv-row2">
        <span>O <b>${bar.open.toFixed(2)}</b></span>
        <span>H <b>${bar.high.toFixed(2)}</b></span>
        <span>L <b>${bar.low.toFixed(2)}</b></span>
        <span>C <b>${bar.close.toFixed(2)}</b></span>
        <span class="${cls}"><b>${chgAbs >= 0 ? '+' : ''}${chgAbs.toFixed(2)} (${chgPct >= 0 ? '+' : ''}${chgPct.toFixed(2)}%)</b></span>
        <span>Vol <b>${fmtVol(bar.volume)}</b></span>
      </div>
    `;
  }

  function updateMeasurePopup() {
    if (!state.measure || !state.measure.start || !state.measure.end) {
      measurePopup.style.display = 'none';
      measurePopup.classList.remove('mp-left', 'mp-right');
      return;
    }
    const m = state.measure;
    const sameBar   = m.start.idx === m.end.idx;
    const samePrice = Math.abs(m.start.price - m.end.price) < 1e-6;
    // Hide ONLY when truly no movement (a real click, not a drag).
    // Same-bar with Y-axis movement = intraday measurement (open→close range,
    // etc.) — that's a valid measure and the popup should show.
    if (sameBar && samePrice) {
      measurePopup.style.display = 'none';
      measurePopup.classList.remove('mp-left', 'mp-right');
      return;
    }
    const a = bars[m.start.idx];
    const b = bars[m.end.idx];
    if (!a || !b) { measurePopup.style.display = 'none'; return; }
    const startP = m.start.price;
    const endP   = m.end.price;
    const chgAbs = endP - startP;
    const chgPct = startP ? (chgAbs / startP) * 100 : 0;
    const cls = chgPct >= 0 ? 'pos' : 'neg';
    // Header label: single date for intraday, range for cross-day.
    const fromTo = sameBar
      ? `${a.date} 盤中`
      : (m.start.idx <= m.end.idx ? `${a.date} → ${b.date}` : `${b.date} → ${a.date}`);
    // Span label: "intraday" for same-bar, "X 日 / Y bars" for cross-day.
    let spanLine;
    if (sameBar) {
      spanLine = 'Intraday (盤中)';
    } else {
      const barsSpan = Math.abs(m.end.idx - m.start.idx);
      const days = Math.abs((new Date(b.date) - new Date(a.date)) / 86400000);
      spanLine = `${days.toFixed(0)} 日 · ${barsSpan} bars`;
    }
    const fromTxt = `${startP.toFixed(2)}${m.start.snap ? ' ('+m.start.snapLabel+')' : ''}`;
    const toTxt   = `${endP.toFixed(2)}${m.end.snap ? ' ('+m.end.snapLabel+')' : ''}`;
    measurePopup.innerHTML = `
      <div class="mp-row1">${fromTo}</div>
      <div class="mp-row2">${spanLine}</div>
      <div class="mp-row-price">$${fromTxt} → $${toTxt}</div>
      <div class="mp-row3 ${cls}">${chgAbs >= 0 ? '+' : ''}${chgAbs.toFixed(2)} (${chgAbs >= 0 ? '+' : ''}${chgPct.toFixed(2)}%)</div>
    `;
    // Position: end on right half → popup top-LEFT; end on left half → popup top-RIGHT.
    // For intraday (same-bar) measurement use start.idx for the side decision.
    const vStart = state.visibleStart;
    const N = state.visibleEnd - vStart + 1;
    const endVis = m.end.idx - vStart;
    const endX = padL + ((N === 1) ? effectivePlotW / 2 : (endVis / (N - 1)) * effectivePlotW);
    const onRightHalf = endX > (padL + effectivePlotW / 2);
    measurePopup.classList.remove('mp-left', 'mp-right');
    measurePopup.classList.add(onRightHalf ? 'mp-left' : 'mp-right');
    measurePopup.style.display = 'block';
  }

  function showNewsPopup(date, markerSvgX, markerSvgY) {
    const news = opts.newsHistory?.[date];
    if (!news) { newsPopup.style.display = 'none'; return; }
    // Build content — body + a link to the per-date stock detail page (or study
    // detail page if the news source was from a saved study, not a scan archive).
    const linkHash = news.sourceLink || ('#/' + date + '/stock/' + opts.sym);
    // No emojis per user request — keep label clean and centered in footer.
    const linkLabel = news.sourceType === 'study' ? '開啟 Study 詳細頁' : `開啟 ${date} 詳細頁`;
    newsPopup.innerHTML = `
      <div class="news-popup-header">
        <span class="news-popup-date">${opts.sym} · ${date}</span>
        <button class="news-popup-close" type="button">×</button>
      </div>
      <div class="news-popup-body">${typeof mdNewsToHtml === 'function' ? mdNewsToHtml(news.detail || news.title || '') : (news.detail || news.title || '')}</div>
      <div class="news-popup-footer">
        <a class="news-popup-link" href="${linkHash}">${linkLabel}</a>
      </div>
      <div class="news-popup-arrow"></div>
    `;
    // POSITION: ABSOLUTE (document-relative, so popup tracks the marker
    // when the user scrolls) + ALWAYS ABOVE the marker per user spec.
    newsPopup.style.display = 'block';
    newsPopup.style.left = '-9999px';
    newsPopup.style.top  = '-9999px';
    const popupRect = newsPopup.getBoundingClientRect();
    const popupW = popupRect.width;
    const popupH = popupRect.height;
    const svgRect = svg.getBoundingClientRect();
    // Marker position in DOCUMENT coords (viewport + scroll offset)
    const scrollX = window.pageXOffset || document.documentElement.scrollLeft || 0;
    const scrollY = window.pageYOffset || document.documentElement.scrollTop  || 0;
    const markerPageX = svgRect.left + scrollX + markerSvgX * (svgRect.width / W);
    const markerPageY = svgRect.top  + scrollY + markerSvgY * (svgRect.height / H);
    const left = markerPageX - popupW / 2;
    const top  = markerPageY - popupH - 14;
    newsPopup.style.left = left + 'px';
    newsPopup.style.top  = top + 'px';
    const hidePopup = () => { newsPopup.style.display = 'none'; };
    newsPopup.querySelector('.news-popup-close').onclick = hidePopup;
    // Dismiss the popup when the user clicks "開啟 …詳細頁" (the link triggers
    // a hash route change; the popup is body-singleton and otherwise wouldn't
    // notice the navigation).
    const link = newsPopup.querySelector('.news-popup-link');
    if (link) link.addEventListener('click', hidePopup);
  }

  // ============ EVENT HANDLERS ============
  function clientToSvgCoords(clientX, clientY) {
    const rect = svg.getBoundingClientRect();
    return {
      px: (clientX - rect.left) * (W / rect.width),
      py: (clientY - rect.top)  * (H / rect.height),
    };
  }
  function clientToBarIdx(clientX) {
    const { px } = clientToSvgCoords(clientX, 0);
    const N = state.visibleEnd - state.visibleStart + 1;
    if (N <= 1) return 0;
    // Use effectivePlotW (matches xScale) so crosshair perfectly tracks cursor.
    const ratio = Math.max(0, Math.min(1, (px - padL) / effectivePlotW));
    return Math.round(ratio * (N - 1));
  }

  // Compute a measure endpoint from cursor position.
  // Snap-to-OHLC only when cursor is within SNAP_THRESHOLD svg-pixels of any
  // OHLC value of the bar under cursor. Otherwise free Y position (use cursor's
  // implied price). This matches TC2000: weak/optional magnetic snap.
  const SNAP_THRESHOLD = 6;
  function computeMeasurePoint(absIdx, cursorPy) {
    const bar = bars[absIdx];
    if (!bar || !_yPriceOf) return { idx: absIdx, price: bar?.close ?? 0, snap: false, snapLabel: null };
    const candidates = [
      { name: 'O', price: bar.open  },
      { name: 'H', price: bar.high  },
      { name: 'L', price: bar.low   },
      { name: 'C', price: bar.close },
    ];
    let best = null, bestDist = SNAP_THRESHOLD + 0.01;
    for (const c of candidates) {
      const yc = _yPriceOf(c.price);
      const d = Math.abs(cursorPy - yc);
      if (d < bestDist) { bestDist = d; best = c; }
    }
    if (best) return { idx: absIdx, price: best.price, snap: true, snapLabel: best.name };
    // Free: convert cursor Y → price
    return { idx: absIdx, price: _priceAtY(cursorPy), snap: false, snapLabel: null };
  }

  function onSvgMouseMove(e) {
    const { px, py } = clientToSvgCoords(e.clientX, e.clientY);
    const inMain = (px >= padL && px <= W - padR && py >= mainTop && py <= volBottom);
    if (inMain) {
      state.crosshair = { px, py, barIdx: clientToBarIdx(e.clientX) };
    } else {
      state.crosshair = null;
    }
    // Update measure end (with snap-or-free Y).
    if (state.isMeasuring && state.crosshair) {
      const absIdx = state.visibleStart + state.crosshair.barIdx;
      state.measure = state.measure || { start: null, end: null };
      state.measure.end = computeMeasurePoint(absIdx, py);
    }
    render();
  }
  function onSvgMouseLeave() {
    if (!state.isMeasuring) state.crosshair = null;
    render();
  }

  function onSvgWheel(e) {
    e.preventDefault();
    const currentVisible = state.visibleEnd - state.visibleStart + 1;
    const factor = e.deltaY < 0 ? 0.82 : 1.22;
    let newVisible = Math.round(currentVisible * factor);
    newVisible = Math.max(8, Math.min(bars.length, newVisible));
    state.visibleStart = Math.max(0, state.visibleEnd - newVisible + 1);
    render();
  }

  function onSvgMouseDown(e) {
    // Middle button (button === 1) → pan time axis (drag right = scroll back in time).
    // Suppress the browser's middle-click auto-scroll cursor.
    if (e.button === 1) {
      e.preventDefault();
      state.isPanning = true;
      state.panStartClientX = e.clientX;
      state.panStartVisibleStart = state.visibleStart;
      state.panStartVisibleEnd = state.visibleEnd;
      svg.style.cursor = 'grabbing';
      return;
    }
    // (left button only past this point — right button intentionally ignored)
    if (e.button !== 0) return;
    if (e.target.closest('.news-marker-group')) return;
    if (e.target.classList?.contains('candle-y-axis-zone')) {
      state.isDraggingY = true;
      state.yDragStartClientY = e.clientY;
      state.yDragStartScale = state.yManualScale;
      e.preventDefault();
      return;
    }
    if (e.target.classList?.contains('candle-vol-y-axis-zone')) {
      state.isDraggingVolY = true;
      state.yDragStartClientY = e.clientY;
      state.yDragStartScale = state.volManualScale;
      e.preventDefault();
      return;
    }
    e.preventDefault();
    const { px, py } = clientToSvgCoords(e.clientX, e.clientY);
    if (px < padL || px > W - padR || py < mainTop || py > mainBottom) return;
    const barIdx = clientToBarIdx(e.clientX);
    const absIdx = state.visibleStart + barIdx;
    const startPoint = computeMeasurePoint(absIdx, py);
    state.isMeasuring = true;
    state.measure = { start: startPoint, end: startPoint };
  }
  // Suppress the browser's "auto-scroll" cursor that pops up on middle-click
  // anywhere inside the chart. We're using middle-button for our own pan gesture.
  function onSvgAuxClick(e) { if (e.button === 1) e.preventDefault(); }
  function onSvgClick(e) {
    const grp = e.target.closest('.news-marker-group');
    if (grp) {
      e.stopPropagation();
      const circle = grp.querySelector('.news-marker-circle');
      const cx = circle ? parseFloat(circle.getAttribute('cx')) : null;
      const cy = circle ? parseFloat(circle.getAttribute('cy')) : null;
      if (cx != null && cy != null) showNewsPopup(grp.dataset.date, cx, cy);
    }
  }
  function onDocMouseMove(e) {
    if (state.isPanning) {
      // Pan: convert client-pixel delta into bar-index delta. Drag RIGHT (dx>0)
      // shifts the visible window LEFT (earlier dates appear). Window width
      // (count of visible bars) stays constant.
      const svgRect = svg.getBoundingClientRect();
      const screenPlotW = svgRect.width * (effectivePlotW / W);
      const winN = state.panStartVisibleEnd - state.panStartVisibleStart + 1;
      const pxPerBar = screenPlotW / Math.max(1, winN);
      const dx = e.clientX - state.panStartClientX;
      const barShift = Math.round(dx / pxPerBar);
      let newStart = state.panStartVisibleStart - barShift;
      let newEnd   = state.panStartVisibleEnd   - barShift;
      // Clamp to bars[] boundaries without changing the window width.
      if (newStart < 0) { newEnd -= newStart; newStart = 0; }
      const maxEnd = bars.length - 1;
      if (newEnd > maxEnd) { newStart -= (newEnd - maxEnd); newEnd = maxEnd; }
      if (newStart < 0) newStart = 0;
      state.visibleStart = newStart;
      state.visibleEnd   = newEnd;
      render();
      return;
    }
    if (state.isDraggingY || state.isDraggingVolY) {
      const dy = e.clientY - state.yDragStartClientY;
      const factor = Math.exp(dy / 250);
      if (state.isDraggingY) {
        state.yManualScale = Math.max(0.15, Math.min(8, state.yDragStartScale * factor));
      }
      if (state.isDraggingVolY) {
        state.volManualScale = Math.max(0.15, Math.min(8, state.yDragStartScale * factor));
      }
      render();
    }
  }
  function onDocMouseUp(e) {
    if (state.isPanning) {
      state.isPanning = false;
      svg.style.cursor = '';
    }
    if (state.isDraggingY)    state.isDraggingY = false;
    if (state.isDraggingVolY) state.isDraggingVolY = false;
    if (state.isMeasuring) {
      state.isMeasuring = false;
      state.measure = null;
      render();
    }
  }
  function onDocClick(e) {
    // Close popup on click outside the popup body OR outside a news marker.
    // Popup is now position:fixed (renders outside container), so no longer
    // restricted to the container's bounds.
    if (newsPopup.style.display === 'block' &&
        !newsPopup.contains(e.target) &&
        !e.target.closest('.news-marker-group')) {
      newsPopup.style.display = 'none';
    }
  }

  // Bind
  svg.addEventListener('mousemove', onSvgMouseMove);
  svg.addEventListener('mouseleave', onSvgMouseLeave);
  svg.addEventListener('wheel', onSvgWheel, { passive: false });
  svg.addEventListener('mousedown', onSvgMouseDown);
  svg.addEventListener('auxclick', onSvgAuxClick);   // suppress middle-click default
  svg.addEventListener('click', onSvgClick);
  document.addEventListener('mousemove', onDocMouseMove);
  document.addEventListener('mouseup', onDocMouseUp);
  document.addEventListener('click', onDocClick, true);

  // Register cleanup so a re-render disposes these handlers.
  const dispose = () => {
    document.removeEventListener('mousemove', onDocMouseMove);
    document.removeEventListener('mouseup', onDocMouseUp);
    document.removeEventListener('click', onDocClick, true);
  };
  __candleChartRegistry.set(container, { dispose });

  // Initial paint
  render();
}

function renderChart(c) {
  if (!c) return { eps: '', rev: '' };
  return { eps: svgBarChart(c.quarters, c.eps_reported, c.eps_estimate, c.latest_idx, false), rev: svgBarChart(c.quarters, c.rev_reported_M, c.rev_estimate_M, c.latest_idx, true) };
}

// ── Chart hover tooltip (delegated, installed once on first call) ──────────────────────────
// One global #chart-tooltip element lives at the bottom of <body>. Every .bar-hit rect carries
// data-q (quarter), data-rep, data-est, data-rev so we can build the tooltip content on hover.
// Listeners are delegated on document so they survive route changes / re-renders.
let __chartTooltipInstalled = false;
function installChartTooltip() {
  if (__chartTooltipInstalled) return;
  __chartTooltipInstalled = true;
  const tip = document.getElementById('chart-tooltip');
  if (!tip) return;
  // Build the inner element ONCE at install time, then reuse it across shows.
  // Why: Chromium skips CSS transitions on freshly-inserted nodes (it considers them "first paint")
  // — so replacing the .ct-inner via innerHTML each show meant scale(0.96)→scale(1) never animated.
  // Keeping a stable .ct-inner element means the transition starts from a settled state every time.
  tip.innerHTML = `
    <div class="ct-inner">
      <div class="ct-q"></div>
      <div class="ct-row"><span class="ct-dot rep"></span><span class="ct-lbl">Reported</span><span class="ct-val rep-val"></span></div>
      <div class="ct-row"><span class="ct-dot est"></span><span class="ct-lbl">Estimate</span><span class="ct-val est-val"></span></div>
    </div>`;
  const qEl    = tip.querySelector('.ct-q');
  const repEl  = tip.querySelector('.rep-val');
  const estEl  = tip.querySelector('.est-val');

  const fmt = (raw, isRev) => {
    if (raw === '' || raw == null) return { val: '—', unit: '' };
    const v = parseFloat(raw);
    if (!isFinite(v)) return { val: '—', unit: '' };
    if (isRev) {
      const abs = Math.abs(v);
      if (abs >= 1000) return { val: '$' + (v / 1000).toFixed(2), unit: 'B USD' };
      return { val: '$' + v.toFixed(1), unit: 'M USD' };
    }
    return { val: v.toFixed(2), unit: 'USD' };
  };
  function setCellHtml(cell, parts) {
    cell.textContent = parts.val;
    if (parts.unit) {
      const u = document.createElement('span');
      u.className = 'ct-unit';
      u.textContent = parts.unit;
      cell.appendChild(u);
    }
  }
  // Track the column-highlight rect currently lit so we can dim it when the user pans away.
  let __activeHighlight = null;
  function activateHighlight(barHit) {
    const svg = barHit.ownerSVGElement;
    if (!svg) return;
    const idx = barHit.getAttribute('data-col-idx');
    const highlight = svg.querySelector(`.col-highlight[data-col-idx="${idx}"]`);
    if (highlight === __activeHighlight) return;
    if (__activeHighlight) __activeHighlight.classList.remove('active');
    if (highlight) highlight.classList.add('active');
    __activeHighlight = highlight;
  }
  function clearHighlight() {
    if (__activeHighlight) { __activeHighlight.classList.remove('active'); __activeHighlight = null; }
  }
  function show(rect, ev) {
    const isRev = rect.getAttribute('data-rev') === '1';
    const q   = rect.getAttribute('data-q') || '';
    const rep = fmt(rect.getAttribute('data-rep'), isRev);
    const est = fmt(rect.getAttribute('data-est'), isRev);
    qEl.textContent = q;
    setCellHtml(repEl, rep);
    setCellHtml(estEl, est);
    activateHighlight(rect);
    const wasVisible = tip.classList.contains('visible');
    // Force layout + cache dimensions before position() so position() uses the new content's
    // size (different quarters can have different value widths).
    void tip.offsetWidth;
    measureTip();
    if (!wasVisible) {
      tip.classList.add('snap');
      position(ev);
      void tip.offsetWidth;
      tip.classList.remove('snap');
      tip.classList.add('visible');
    } else {
      position(ev);
    }
    tip.setAttribute('aria-hidden', 'false');
  }
  // Cached tooltip dimensions — getBoundingClientRect() on every mousemove was the perf hot
  // spot (forced sync layout each call). The tooltip size only changes when its content
  // changes (different quarter values), so we measure once per show() + reuse across moves.
  let __tipW = 0, __tipH = 0;
  function measureTip() {
    const r = tip.getBoundingClientRect();
    __tipW = r.width; __tipH = r.height;
  }
  function position(ev) {
    const margin = 14;
    let x = ev.clientX + margin;
    let y = ev.clientY - __tipH - margin;
    if (x + __tipW > window.innerWidth - 8)  x = ev.clientX - __tipW - margin;
    if (y < 8)                                y = ev.clientY + margin;
    // CSS custom props feed `transform: translate3d(--tx, --ty, 0)` — compositor-only, animates
    // smoothly under the outer's transform transition rule.
    tip.style.setProperty('--tx', x + 'px');
    tip.style.setProperty('--ty', y + 'px');
  }
  // rAF-throttled mousemove handler. Without this, every pixel of cursor movement triggered
  // a position() call + a getBoundingClientRect(), which causes the chrome dev-tools "Forced
  // Synchronous Layout" warning and visible jank during hover. Now the handler just stores
  // the latest event and lets the browser's next paint frame consume it.
  let __pendingEv = null, __rafQueued = false;
  function scheduleReposition() {
    if (__rafQueued) return;
    __rafQueued = true;
    requestAnimationFrame(() => {
      __rafQueued = false;
      if (__pendingEv && tip.classList.contains('visible')) position(__pendingEv);
      __pendingEv = null;
    });
  }
  function hide() {
    tip.classList.remove('visible');
    tip.setAttribute('aria-hidden', 'true');
    clearHighlight();
    __pendingEv = null;
  }
  // Expose hide() globally so route() can dismiss the tooltip when the user navigates away
  // (fixes the "tooltip lingers after going back" bug).
  window.__hideChartTooltip = hide;
  document.addEventListener('mouseover', e => {
    const hit = e.target.closest && e.target.closest('rect.bar-hit');
    if (hit) { show(hit, e); measureTip(); }
  });
  document.addEventListener('mousemove', e => {
    if (!tip.classList.contains('visible')) return;
    __pendingEv = e;
    scheduleReposition();
  }, { passive: true });
  document.addEventListener('mouseout', e => {
    const hit = e.target.closest && e.target.closest('rect.bar-hit');
    if (hit && (!e.relatedTarget || !e.relatedTarget.closest || !e.relatedTarget.closest('rect.bar-hit'))) hide();
  });
  // Hide on scroll too — the tooltip's anchor (the hovered bar) can scroll out from under
  // the cursor without firing mouseout, leaving the tooltip floating in mid-air.
  window.addEventListener('scroll', () => {
    if (tip.classList.contains('visible')) hide();
  }, { passive: true });
}

function svgBarChart(quarters, reported, estimate, latestIdx, isRev) {
  const W = 540, H = 240, PAD_L = 44, PAD_R = 12, PAD_T = 24, PAD_B = 40;
  // Slice to the same 8-column window the MS table uses: 4 reported ending at latestIdx
  // + 4 forward estimates. Keeps bar chart and table in visual lock-step and avoids
  // squishing 11+ quarters into the same chart width.
  const totalQs = quarters.length;
  if (totalQs === 0) return '<div style="color:var(--stone);padding:20px">no data</div>';
  const Ntarget = Math.min(8, totalQs);
  const li = (latestIdx != null && latestIdx >= 0) ? latestIdx : (totalQs - 1);
  let wStart = Math.max(0, li - 3);
  let wEnd   = Math.min(totalQs, li + 5);
  if (wEnd - wStart < Ntarget) {
    if (wStart === 0)         wEnd   = Math.min(totalQs, Ntarget);
    else if (wEnd === totalQs) wStart = Math.max(0, totalQs - Ntarget);
  }
  quarters = quarters.slice(wStart, wEnd);
  reported = reported.slice(wStart, wEnd);
  estimate = estimate.slice(wStart, wEnd);
  latestIdx = latestIdx - wStart;   // re-index relative to the sliced view (may be negative if out of window)
  const n = Math.max(quarters.length, reported.length, estimate.length);
  if (n === 0) return '<div style="color:var(--stone);padding:20px">no data</div>';
  const all = [];
  reported.forEach(v => v != null && all.push(v));
  estimate.forEach(v => v != null && all.push(v));
  if (all.length === 0) return '<div style="color:var(--stone);padding:20px">no data</div>';
  const minV = Math.min(0, ...all);
  const maxV = Math.max(0, ...all);
  const range = maxV - minV || 1;
  const innerW = W - PAD_L - PAD_R;
  const innerH = H - PAD_T - PAD_B;
  // Wider gap between quarters: 2 bars take ~57% of column width (was 83%) → ~43% gap.
  const colW = innerW / n;
  const barW = colW / 3.5;
  const yZero = PAD_T + innerH * (maxV / range);
  const scaleY = innerH / range;
  // Format a value for the tooltip. EPS = 2-decimal $; revenue auto-switches M/B.
  const fmtBar = v => {
    if (v == null) return '—';
    if (isRev) return Math.abs(v) >= 1000 ? `$${(v/1000).toFixed(2)}B` : `$${v.toFixed(1)}M`;
    return `$${v.toFixed(2)}`;
  };
  // Column highlight rects — rendered BEFORE bars so they sit behind them. Each carries the same
  // data-col-idx as its matching bar-hit, so on hover we can toggle .active on the right one.
  let highlights = '';
  let bars = '';
  for (let i = 0; i < n; i++) {
    const xCenter = PAD_L + colW * (i + 0.5);
    const qLabel = quarters[i] || `Q${i+1}`;
    const rep = reported[i];
    const est = estimate[i];
    // Highlight rect (initially transparent, lights up via .active class on hover)
    highlights += `<rect class="col-highlight" data-col-idx="${i}" x="${xCenter - colW/2 + 2}" y="${PAD_T}" width="${colW - 4}" height="${innerH}" rx="4"></rect>`;
    if (rep != null) {
      const h = Math.abs(rep) * scaleY;
      const y = rep >= 0 ? yZero - h : yZero;
      bars += `<rect class="bar-reported" x="${xCenter - barW - 1}" y="${y}" width="${barW}" height="${h}" rx="2"></rect>`;
    }
    if (est != null) {
      const h = Math.abs(est) * scaleY;
      const y = est >= 0 ? yZero - h : yZero;
      bars += `<rect class="bar-estimate" x="${xCenter + 1}" y="${y}" width="${barW}" height="${h}" rx="2" opacity="0.85"></rect>`;
    }
    // Column-wide hit rect carries the values + label so the HTML tooltip (installChartTooltip)
    // can read them on hover. data-col-idx pairs it with its highlight rect.
    bars += `<rect class="bar-hit" data-col-idx="${i}" x="${xCenter - colW/2 + 2}" y="${PAD_T}" width="${colW - 4}" height="${innerH}" fill="transparent" pointer-events="all" data-q="${escapeHtml(qLabel)}" data-rep="${rep == null ? '' : rep}" data-est="${est == null ? '' : est}" data-rev="${isRev ? '1' : '0'}"></rect>`;
  }
  bars = highlights + bars;
  let labels = '';
  for (let i = 0; i < quarters.length; i++) {
    if (i % 2 !== 0 && quarters.length > 8) continue;
    const x = PAD_L + colW * (i + 0.5);
    const isLatest = i === latestIdx;
    labels += `<text x="${x}" y="${H - PAD_B + 16}" text-anchor="middle" fill="${isLatest ? '#191c1f' : '#8d969e'}" font-weight="${isLatest ? '700' : '500'}" font-size="11" font-family="Inter, sans-serif">${quarters[i] || ''}</text>`;
  }
  const tickCount = 4;
  let yLabels = '';
  for (let i = 0; i <= tickCount; i++) {
    const val = minV + (range * i / tickCount);
    const y = PAD_T + innerH - (innerH * i / tickCount);
    yLabels += `<line x1="${PAD_L}" y1="${y}" x2="${W - PAD_R}" y2="${y}" stroke="#eef0f3"></line>`;
    yLabels += `<text x="${PAD_L - 6}" y="${y + 3}" text-anchor="end" fill="#8d969e" font-size="10" font-family="Inter">${isRev ? (Math.abs(val) >= 1000 ? (val/1000).toFixed(1)+'B' : val.toFixed(0)+'M') : val.toFixed(2)}</text>`;
  }
  const legend = `<g transform="translate(${PAD_L}, ${PAD_T - 8})"><rect class="bar-reported" x="0" y="-10" width="11" height="11" rx="2"></rect><text x="16" y="0" dy="-1" font-size="11" font-family="Inter" fill="#505a63" font-weight="500">Reported</text><rect class="bar-estimate" x="80" y="-10" width="11" height="11" rx="2" opacity="0.85"></rect><text x="96" y="0" dy="-1" font-size="11" font-family="Inter" fill="#505a63" font-weight="500">Estimate</text></g>`;
  return `<svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${yLabels}${bars}<line x1="${PAD_L}" y1="${yZero}" x2="${W - PAD_R}" y2="${yZero}" stroke="#191c1f" stroke-width="1"></line><g class="axis">${labels}</g>${legend}</svg>`;
}

/* ═══════════════════════════════════════════════════════════════════
   Dark mode + i18n + Studies — added 2026-05-15
   ═══════════════════════════════════════════════════════════════════ */

// ── Dark mode toggle (persisted in localStorage). ──
function installThemeToggle() {
  const KEY = 'sips-theme';
  const apply = (dark) => {
    document.body.classList.toggle('dark', dark);
    const sun = document.getElementById('theme-icon-sun');
    const moon = document.getElementById('theme-icon-moon');
    if (sun)  sun.style.display  = dark ? 'none' : '';
    if (moon) moon.style.display = dark ? '' : 'none';
  };
  // Boot: read pref → apply. Defaults to light per Revolut design (white canvas).
  apply(localStorage.getItem(KEY) === 'dark');
  const btn = document.getElementById('theme-toggle');
  if (btn) btn.onclick = () => {
    const newDark = !document.body.classList.contains('dark');
    localStorage.setItem(KEY, newDark ? 'dark' : 'light');
    apply(newDark);
  };
}

// i18n removed (2026-05-15): user dropped the toggle. UI stays English, dynamic content
// (catalysts / news_detail / claude rationale) stays in 繁體中文 as captured by /SIPs.
// `t(key)` shim preserved for backward compat with existing call sites — returns the EN
// label or the key itself as fallback. Safe to remove later if every t() call gets inlined.
const _UI_LABELS = {
  'save-study': '➕ Save to Studies',
  'saved': '✓ Saved',
  'remove-study': 'Remove',
  'studies-empty': 'No SIPs saved yet. Click "Save to Studies" on any SIP card to add one.',
  'studies-note-placeholder': 'Notes — paste images (Ctrl+V) or drag-drop to embed inline…',
  'studies-export': 'Export JSON',
  'studies-import': 'Import JSON',
  'studies-clear': 'Clear all',
  'studies-clear-confirm': 'Clear all studies? This cannot be undone.',
  'studies-saved-on': 'Saved',
  'ohlcv-date': 'Date', 'ohlcv-open': 'Open', 'ohlcv-high': 'High',
  'ohlcv-low': 'Low', 'ohlcv-close': 'Close', 'ohlcv-prev-close': 'Prev close', 'ohlcv-volume': 'Volume',
  'claude-rationale-label': "Claude's Analysis",
};
function t(key) { return _UI_LABELS[key] || key; }

/* ═══════════ Studies (localStorage-backed personal library) ═══════════
   Schema in localStorage key 'sips-studies':
     [{ symbol, savedAt: ISO, snapshot: {chgPct, catalyst, tv, sessions, ...},
        notes: "...", tags: ["..."], targetPrice: number|null, stopLoss: number|null,
        conviction: 1-5 (default 3) }, ...]
   Studies are user-owned data, not synced to GitHub — Export/Import JSON button gives
   manual cross-device portability. */
const STUDIES_KEY = 'sips-studies';
/* ── IndexedDB image store ────────────────────────────────────────────
   localStorage caps at ~5 MB per origin (small for screenshots). IndexedDB
   has no practical cap on modern browsers — typically 50% of free disk.
   Screenshots get stored here keyed by uuid; the study metadata in
   localStorage holds the key (not the data) so the JSON stays small.
   API:  await putImg(key, dataUrl) / await getImg(key) / await delImg(key)
   ─────────────────────────────────────────────────────────────────── */
const IMG_DB_NAME = 'sips-images';
const IMG_STORE = 'images';
let __imgDB = null;
function openImgDB() {
  if (__imgDB) return Promise.resolve(__imgDB);
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(IMG_DB_NAME, 1);
    req.onupgradeneeded = () => req.result.createObjectStore(IMG_STORE);
    req.onsuccess = () => { __imgDB = req.result; resolve(__imgDB); };
    req.onerror = () => reject(req.error);
  });
}
async function putImg(key, dataUrl) {
  const db = await openImgDB();
  await new Promise((resolve, reject) => {
    const tx = db.transaction(IMG_STORE, 'readwrite');
    tx.objectStore(IMG_STORE).put(dataUrl, key);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
  // Write through to sidecar disk so /SIPs Phase 11 commit picks it up.
  if (STATE.sidecar.available) {
    try {
      const r = await fetch(STATE.sidecar.base + '/api/studies/image', {
        method: 'POST',
        headers: studiesHeaders({'Content-Type': 'application/json'}),
        body: JSON.stringify({ key, dataUrl }),
      });
      if (r.ok) {
        const info = await r.json();
        // Keep client-side index in sync so getImg can serve from disk if IDB ever clears.
        if (info && info.path) {
          STATE.imgIndex = STATE.imgIndex || {};
          STATE.imgIndex[key] = info.path.replace(/^studies\/images\//, '');
        }
      }
    } catch (e) { console.warn('[sidecar] putImg failed', e); }
  }
}
async function getImg(key) {
  // 1. IDB (fast path — everything we wrote locally lands here).
  const db = await openImgDB();
  const idbHit = await new Promise((resolve, reject) => {
    const tx = db.transaction(IMG_STORE, 'readonly');
    const req = tx.objectStore(IMG_STORE).get(key);
    req.onsuccess = () => resolve(req.result || null);
    req.onerror = () => reject(req.error);
  });
  if (idbHit) return idbHit;
  // 2. Fall back to disk-served image (covers read-only hosted + post-IDB-clear cases).
  //    Returns the URL string — the caller uses it as <img src>.
  if (STATE.imgIndex && STATE.imgIndex[key]) {
    return studiesUrl(`studies/images/${STATE.imgIndex[key]}`);
  }
  // 3. Last-ditch extension probe (only the formats we save).
  for (const ext of ['png', 'jpg', 'webp', 'gif']) {
    try {
      const r = await fetch(studiesUrl(`studies/images/${key}.${ext}`), {method: 'HEAD'});
      if (r.ok) return studiesUrl(`studies/images/${key}.${ext}`);
    } catch (_) {}
  }
  return null;
}
async function delImg(key) {
  const db = await openImgDB();
  await new Promise((resolve, reject) => {
    const tx = db.transaction(IMG_STORE, 'readwrite');
    tx.objectStore(IMG_STORE).delete(key);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
  if (STATE.sidecar.available) {
    try {
      await fetch(`${STATE.sidecar.base}/api/studies/image/${encodeURIComponent(key)}`, {method: 'DELETE', headers: studiesHeaders()});
      if (STATE.imgIndex) delete STATE.imgIndex[key];
    } catch (e) { console.warn('[sidecar] delImg failed', e); }
  }
}
async function getAllImgs() {
  const db = await openImgDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(IMG_STORE, 'readonly');
    const store = tx.objectStore(IMG_STORE);
    const out = {};
    const req = store.openCursor();
    req.onsuccess = e => {
      const cur = e.target.result;
      if (cur) { out[cur.key] = cur.value; cur.continue(); }
      else resolve(out);
    };
    req.onerror = () => reject(req.error);
  });
}
function uuid() {
  // Compact 12-char uuid suffix — collision-free enough for per-user image keys.
  return 'img-' + Math.random().toString(36).slice(2, 8) + Date.now().toString(36).slice(-4);
}

// Auto-downscale large screenshots before storage. Max 1600px on long edge, JPEG 0.88 quality.
// Keeps 4K screenshots under ~400 KB without losing legibility for chart annotations.
function downscaleImage(file, maxDim = 1600, quality = 0.88) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const img = new Image();
      img.onload = () => {
        let { width: w, height: h } = img;
        if (w > maxDim || h > maxDim) {
          const scale = maxDim / Math.max(w, h);
          w = Math.round(w * scale); h = Math.round(h * scale);
        }
        const canvas = document.createElement('canvas');
        canvas.width = w; canvas.height = h;
        canvas.getContext('2d').drawImage(img, 0, 0, w, h);
        // PNG → JPEG (massive size reduction). Keep PNG only if image is small + has transparency hints.
        const useJpeg = file.size > 200 * 1024 || file.type === 'image/jpeg';
        resolve(canvas.toDataURL(useJpeg ? 'image/jpeg' : 'image/png', quality));
      };
      img.onerror = reject;
      img.src = reader.result;
    };
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

function loadStudies() {
  try {
    const arr = JSON.parse(localStorage.getItem(STUDIES_KEY) || '[]');
    if (!Array.isArray(arr)) return [];
    // Backfill missing `id` field for legacy studies (created before duplicate-ticker support).
    // For those, id = symbol so old URLs `#/study/FIG` still resolve. New saves get a unique
    // id of form `${sym}-${base36Timestamp}${randomSuffix}`.
    let mutated = false;
    arr.forEach(st => {
      if (st && !st.id) { st.id = st.symbol; mutated = true; }
      // Migration: every study gets a datedSnapshots map keyed by ISO date. The flat
      // st.snapshot + st.ohlcv represent the CURRENTLY ACTIVE date's view; datedSnapshots
      // is the archive of all previously-researched dates. Switching the date pill swaps
      // entries in/out of the active slot. New studies start with one entry (the date they
      // were saved on). See migrateStudyToDated() for the migration logic.
      if (st && !st.datedSnapshots) { migrateStudyToDated(st); mutated = true; }
    });
    if (mutated) localStorage.setItem(STUDIES_KEY, JSON.stringify(arr));
    return arr;
  } catch { return []; }
}
// Fields that are DATE-BOUND — they describe a specific dated research session and live
// inside datedSnapshots[d] per slot. Anything else (id, symbol, conviction, target/stop,
// intent, price, screenshots, savedAt, tags) is study-level and persists across dates.
//
// newsDetail (top-level) is here because the news-detail contenteditable writes to it
// directly as HTML — separate from snapshot.newsDetail which holds the /SIPs-auto-fill
// plain-text/markdown version. Both are date-bound: snapshot.newsDetail mirrors via the
// snapshot field, study.newsDetail (the user's HTML override) mirrors via this entry.
const DATE_BOUND_FIELDS = ['snapshot', 'ohlcv', 'hiddenSections', 'notes', 'customTypes', 'customChart', 'focusQuarterIdx', 'newsDetail'];
// One-shot migration: take a study with flat date-bound fields (legacy schema) and seed
// its datedSnapshots map with one entry keyed by the current ohlcv.date. After this,
// st.datedSnapshots always exists, and the flat fields are the "active view" mirroring
// datedSnapshots[currentDate]. Each dated slot stores all date-bound fields together so
// switching dates restores the full per-date context — snapshot, ohlcv, hiddenSections,
// notes, customTypes, customChart, focusQuarterIdx.
// Idempotent: no-op if datedSnapshots already present.
function migrateStudyToDated(st) {
  if (!st || st.datedSnapshots) return st;
  const key = (st.ohlcv && st.ohlcv.date) || (st.snapshot && st.snapshot.scanDate) || '';
  if (!key) { st.datedSnapshots = {}; return st; }
  st.datedSnapshots = {
    [key]: buildDatedSlot(st),
  };
  return st;
}
// Pluck the date-bound subset out of a study object into a slot. Used by migration +
// archive-on-date-change + updateStudy auto-mirror.
function buildDatedSlot(st) {
  return {
    snapshot: { ...(st.snapshot || {}) },
    ohlcv: { ...(st.ohlcv || {}) },
    hiddenSections: [...(st.hiddenSections || [])],
    notes: st.notes || '',
    customTypes: [...(st.customTypes || [])],
    customChart: st.customChart ? { ...st.customChart } : null,
    focusQuarterIdx: (st.focusQuarterIdx != null) ? st.focusQuarterIdx : null,
    newsDetail: st.newsDetail || null,
  };
}
// List the dates a study has researched data for, sorted newest first. Used for the
// "researched dates" dropdown on the study-detail breadcrumb. Filters out blank
// placeholder slots — only dates with real research data show in the chip + popup.
function listResearchedDates(st) {
  if (!st || !st.datedSnapshots) return [];
  return Object.keys(st.datedSnapshots)
    .filter(d => /^\d{4}-\d{2}-\d{2}$/.test(d))
    .filter(d => hasResearchData(st.datedSnapshots[d]))
    .sort()
    .reverse();
}
// Does this dated slot contain real research (vs. an empty placeholder)?
// "Research" = any meaningful user action on this date: catalyst written, news fetched,
// TV scrape filled, OHLCV bar present, notes written, or custom tags applied. ANY of
// these counts the date as something worth archiving.
function hasResearchData(slot) {
  if (!slot) return false;
  const s = slot.snapshot || {};
  const o = slot.ohlcv || {};
  if (s.newsDetail || s.catalyst || s.tv) return true;
  if (o.open != null || o.close != null) return true;
  if (slot.notes && String(slot.notes).trim()) return true;
  // customTypes counts as research ONLY when the user has diverged from the system
  // default. Switching to a fresh date pre-seeds ['earnings'] so /update-studies knows
  // to run the TV scrape next time — that alone shouldn't mark the date as researched.
  // Counts as research if: 2+ tags, OR a single tag that isn't 'earnings'.
  if (Array.isArray(slot.customTypes)) {
    const ct = slot.customTypes;
    if (ct.length >= 2) return true;
    if (ct.length === 1 && String(ct[0]).toLowerCase() !== 'earnings') return true;
  }
  // The user's HTML newsDetail override counts as research data too — typing into the
  // News Detail card on a fresh date should bump the chip count immediately.
  if (slot.newsDetail && String(slot.newsDetail).trim()) return true;
  return false;
}
// Generate a unique-ish id keyed off symbol + time. Base36 timestamps are short and sortable.
function genStudyId(sym) {
  return `${sym}-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 5)}`;
}
// Debounced POST to /api/studies/save so rapid keystrokes (notes typing, OHLCV editing,
// etc.) coalesce into one disk write per ~600 ms. Latest payload wins.
let __studiesFlushTimer = null;
let __studiesFlushPending = null;
async function postStudiesToDisk(arr) {
  if (!STATE.sidecar.available) return;
  try {
    await fetch(STATE.sidecar.base + '/api/studies/save', {
      method: 'POST',
      headers: studiesHeaders({'Content-Type': 'application/json'}),
      body: JSON.stringify(arr),
    });
  } catch (e) { console.warn('[sidecar] saveStudies failed', e); }
}
function flushStudiesSoon(arr) {
  __studiesFlushPending = arr;
  if (__studiesFlushTimer) return;
  __studiesFlushTimer = setTimeout(() => {
    const payload = __studiesFlushPending;
    __studiesFlushTimer = null;
    __studiesFlushPending = null;
    postStudiesToDisk(payload);
  }, 600);
}
function saveStudies(arr) {
  // localStorage is always written immediately for snappy UI + offline fallback.
  localStorage.setItem(STUDIES_KEY, JSON.stringify(arr));
  // Then flush to disk via sidecar (no-op in read-only hosted mode).
  flushStudiesSoon(arr);
}
// `isStudySaved` is now scan-date-aware: returns true if there's a study for this symbol
// captured on STATE.date (the current SIP scan). A different-date study with the same
// symbol doesn't count — the Save button should still light up for THIS scan.
function isStudySaved(sym, scanDate) {
  const sd = scanDate || STATE.date;
  return loadStudies().some(st => st.symbol === sym && (st.snapshot?.scanDate || '') === sd);
}
function addStudy(stock, opts = {}) {
  const arr = loadStudies();
  const scanDate = opts.scanDate || STATE.date || '';
  // Build the snapshot + ohlcv for this scan day (reused by both code paths below).
  const snapshot = {
    name: stock.name,
    type: stock.type,
    chgPct: stock.chgPct,
    last: stock.last,
    catalyst: stock.catalyst,
    catalyst_en: stock.catalyst_en,
    tv: stock.tv,
    sessions: stock.sessions,
    shortFloat: stock.shortFloat,
    shortRatio: stock.shortRatio,
    marketCap_M: stock.marketCap_M,
    claudeRationale: stock._claudeRationale,
    claudeRationale_en: stock._claudeRationale_en,
    claudeIntent: stock._claudeIntent,
    newsDetail: stock.newsDetail,
    scanDate,
  };
  // Daily OHLCV — auto-filled from stock.prevOhlcv (if /SIPs ran the prev-day fetch),
  // otherwise blank for user to enter via the popup modal. `prev_close` drives the day's
  // %Chg derivation: (close − prev_close) / prev_close · 100.
  // The `date` field ALWAYS falls back to scanDate — that's the canonical trading day
  // the study is anchored to. Leaving date="" when prevOhlcv is missing caused the
  // breadcrumb to display today's date instead of the scan day (ONDS-5/14 bug).
  const ohlcv = stock.prevOhlcv && typeof stock.prevOhlcv === 'object'
    ? { date: stock.prevOhlcv.date || scanDate || '', open: stock.prevOhlcv.open ?? null, high: stock.prevOhlcv.high ?? null, low: stock.prevOhlcv.low ?? null, close: stock.prevOhlcv.close ?? null, prev_close: stock.prevOhlcv.prev_close ?? null, volume: stock.prevOhlcv.volume ?? null }
    : { date: scanDate || '', open: null, high: null, low: null, close: null, prev_close: null, volume: null };
  // Multiple studies per symbol ARE allowed by design — each represents a separate
  // research session (e.g. shorting the gap-up reversal vs. longing the breakout, or
  // different catalysts on different days). What we DON'T want is to lose prior
  // research when creating a new study for an already-researched symbol. So we
  // inherit datedSnapshots / newsDetail / catalyst from the most-recent existing
  // study for the same symbol. The user can edit the new study independently
  // (changes don't sync back to the source), but they start with the existing
  // research baseline. Fixed 2026-05-18 per user feedback.
  //
  // Light dedupe still applies: if THIS exact (symbol, scanDate) was just saved
  // and opts.force is not set, return that study's id (prevents accidental dupes
  // from the SIP-card "Save to Studies" being double-clicked). force=true bypasses.
  if (!opts.force) {
    const sameKey = arr.find(st => st.symbol === stock.symbol && (st.snapshot?.scanDate || '') === scanDate);
    if (sameKey) return sameKey.id;
  }
  // Find newest existing study for this symbol → seed inherited data.
  const existing = arr.filter(st => st.symbol === stock.symbol)
                      .sort((a, b) => (b.savedAt || '').localeCompare(a.savedAt || ''))[0];
  const inheritedDatedSnapshots = existing?.datedSnapshots ? JSON.parse(JSON.stringify(existing.datedSnapshots)) : {};
  // Inherit news / catalyst from existing if the incoming stock doesn't already have it.
  if (existing?.snapshot) {
    if (!snapshot.newsDetail && existing.snapshot.newsDetail) snapshot.newsDetail = existing.snapshot.newsDetail;
    if (!snapshot.catalyst   && existing.snapshot.catalyst)   snapshot.catalyst   = existing.snapshot.catalyst;
    if (!snapshot.catalyst_en && existing.snapshot.catalyst_en) snapshot.catalyst_en = existing.snapshot.catalyst_en;
  }
  // Make sure this scan's snapshot is reflected in datedSnapshots so calendar shows it.
  if (scanDate && !inheritedDatedSnapshots[scanDate]) {
    inheritedDatedSnapshots[scanDate] = {
      snapshot: { ...snapshot },
      ohlcv:    { ...ohlcv },
      customTypes: [],
      hiddenSections: [],
      notes: '',
    };
  }
  const newId = genStudyId(stock.symbol);
  arr.push({
    id: newId,
    symbol: stock.symbol,
    savedAt: new Date().toISOString(),
    snapshot,
    notes: '',
    tags: [],
    targetPrice: null,
    stopLoss: null,
    conviction: 3,
    ohlcv,
    datedSnapshots: inheritedDatedSnapshots,
    // Screenshots — array of { id, label, caption, imgKey }. Image data lives in IndexedDB.
    screenshots: [],
  });
  saveStudies(arr);
  return newId;       // caller can use the new study's id (e.g. to navigate / scroll-to / highlight)
}

// Manually create a placeholder study for a ticker that isn't in any past scan yet.
// All chart/MS/YoY sections start hidden — the page shows only "News Detail" + "Notes"
// until next /SIPs run picks up the ticker and build_dashboard.py backfills the snapshot.
// Validates `sym` so we don't end up with junk like "  Apple Inc  " in the studies file.
function addManualStudy(rawSym) {
  const sym = String(rawSym || '').toUpperCase().trim().replace(/[^A-Z0-9.\-]/g, '');
  if (!sym || !/^[A-Z][A-Z0-9.\-]{0,7}$/.test(sym)) {
    alert(`Invalid ticker: "${rawSym}". Expected 1–8 letters/digits, starting with a letter.`);
    return null;
  }
  // Multiple manual studies per symbol allowed — but inherit research data
  // (newsDetail, datedSnapshots, catalyst) from the newest existing study for the
  // same symbol so the user doesn't lose their prior work. The new placeholder
  // study is independent (editing it doesn't sync back), but starts pre-filled.
  // Fixed 2026-05-18 per user feedback.
  const arr = loadStudies();
  const existingNewest = arr.filter(st => st.symbol === sym)
                            .sort((a, b) => (b.savedAt || '').localeCompare(a.savedAt || ''))[0];
  const inheritedDatedSnapshots = existingNewest?.datedSnapshots
    ? JSON.parse(JSON.stringify(existingNewest.datedSnapshots)) : {};
  const inheritedNews = existingNewest?.snapshot?.newsDetail || '';
  const inheritedCatalyst = existingNewest?.snapshot?.catalyst || '';
  const inheritedCustomTypes = existingNewest?.customTypes ? [...existingNewest.customTypes] : ['earnings'];
  const inheritedHidden = existingNewest && (existingNewest.snapshot?.tv || existingNewest.snapshot?.newsDetail)
    ? []   // existing has real data → don't hide anything in the new one
    : ['eps_chart', 'rev_chart', 'ms_table', 'yoy_block'];
  const newId = genStudyId(sym);
  // Build the new snapshot — inheriting newsDetail / catalyst from the previous
  // same-symbol study if one exists (so the user doesn't lose research when adding
  // another entry). Placeholder flag is dropped if the inherited data is real.
  const hasInheritedData = !!(inheritedNews || inheritedCatalyst || existingNewest?.snapshot?.tv);
  const inheritedTv = existingNewest?.snapshot?.tv || null;
  arr.push({
    id: newId,
    symbol: sym,
    savedAt: new Date().toISOString(),
    snapshot: {
      name: existingNewest?.snapshot?.name || '',
      type: existingNewest?.snapshot?.type || 'momentum',
      chgPct: null, last: null,
      catalyst: inheritedCatalyst,
      catalyst_en: existingNewest?.snapshot?.catalyst_en || '',
      tv: inheritedTv,
      sessions: existingNewest?.snapshot?.sessions || [],
      shortFloat: null, shortRatio: null, marketCap_M: null,
      claudeRationale: '', claudeIntent: null,
      newsDetail: inheritedNews,
      scanDate: STATE.date || '',
      ...(hasInheritedData ? {} : { _placeholder: true }),
    },
    notes: '', tags: [], targetPrice: null, stopLoss: null, conviction: 3,
    ohlcv: { date: '', open: null, high: null, low: null, close: null, prev_close: null, volume: null },
    datedSnapshots: inheritedDatedSnapshots,
    screenshots: [],
    // Hidden sections — if existing same-symbol study has real data, expose all;
    // otherwise hide chart/MS/YoY sections (this is a placeholder).
    hiddenSections: inheritedHidden,
    // Catalyst tag inherited from existing same-symbol study; defaults to 'earnings'
    // for first-time placeholder creates (matches user's most-common workflow).
    customTypes: inheritedCustomTypes,
  });
  saveStudies(arr);
  return newId;
}
async function removeStudy(id) {
  // Full wipe — the entire study object (notes, ohlcv, customChart, screenshots, tags,
  // conviction, …) goes when the user removes a ticker. Re-adding via "Save to Studies"
  // builds a fresh record from the current SIP snapshot — no residue from the prior session.
  // (The snackbar undo restores everything from the cached snapshot, including customChart.)
  const st = loadStudies().find(s => s.id === id);
  if (st?.screenshots?.length) {
    for (const ss of st.screenshots) { try { await delImg(ss.imgKey); } catch {} }
  }
  saveStudies(loadStudies().filter(st => st.id !== id));
}
function updateStudy(id, patch) {
  const arr = loadStudies();
  const idx = arr.findIndex(st => st.id === id);
  if (idx === -1) return;
  const next = { ...arr[idx], ...patch };
  // Auto-sync ALL date-bound fields into datedSnapshots[currentDate] whenever the patch
  // touches any of them. Date-bound = anything that describes a specific dated research
  // session (snapshot, ohlcv, hiddenSections, notes, customTypes, customChart, focus
  // quarter). The flat fields stay as the "active view" + the archive mirrors them.
  const touchesDated = DATE_BOUND_FIELDS.some(f => Object.prototype.hasOwnProperty.call(patch, f));
  if (next.datedSnapshots && touchesDated) {
    const d = next.ohlcv && next.ohlcv.date;
    if (d && /^\d{4}-\d{2}-\d{2}$/.test(d)) {
      const slotPreview = buildDatedSlot(next);
      if (hasResearchData(slotPreview)) {
        next.datedSnapshots = {
          ...next.datedSnapshots,
          [d]: slotPreview,
        };
      } else {
        // Blank placeholder — drop any stale archive entry so cycling through dates
        // doesn't leave breadcrumbs. The next mirror with real data recreates it.
        if (next.datedSnapshots[d]) {
          const cleaned = { ...next.datedSnapshots };
          delete cleaned[d];
          next.datedSnapshots = cleaned;
        }
      }
    }
  }
  arr[idx] = next;
  saveStudies(arr);
  // Fire a custom event so the study-detail page's chip / popup can refresh in place
  // without a full re-render. This is what makes the chip count tick up to "2" the
  // moment the user types content or adds a tag on a fresh date — no need to switch
  // away and back. Listener in renderStudyDetail subscribes via AbortController so the
  // hook auto-disposes on route change.
  try { document.dispatchEvent(new CustomEvent('study-data-changed', { detail: { id, fields: Object.keys(patch) } })); }
  catch (e) { /* CustomEvent not supported on ancient browsers — ignore */ }
}

/* ═══════ Studies list view — small preview cards like Today's SIPs ═══════
   Click a card → #/study/<SYM> for the full editable detail page.
   Each card shows: SYMBOL + chgPct + intent badge + 1-line catalyst preview
   + open→high catalyst-potential % (if OHLCV filled) + saved-on date.
   The card is purely read-only here; all editing happens on the detail page. */
function renderStudies() {
  const app = document.getElementById('app');
  // Sort first (so the filter doesn't depend on order), then filter by active catalyst tags.
  const allStudies = sortStudies(loadStudies());
  const studies = allStudies.filter(studyMatchesFilter);
  app.innerHTML = `
    <h2 class="page-title">My Studies</h2>
    <div class="studies-toolbar">
      <span class="readonly-badge" title="View only. Click to enter the edit password.">&#128274; View only</span>
      <div class="studies-search-wrap">
        <input type="text" class="studies-search" id="studies-search"
               placeholder="Add ticker — search past scans or create new" autocomplete="off" spellcheck="false">
        <div class="studies-search-results" id="studies-search-results"></div>
      </div>
      <button class="studies-filter-btn ${STUDIES_FILTER.size > 0 ? 'active' : ''}" id="studies-filter-btn" type="button" title="Filter by catalyst tag">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3"></polygon>
        </svg>
        <span>Filter</span>
        ${STUDIES_FILTER.size > 0 ? `<span class="studies-filter-count">${STUDIES_FILTER.size}</span>` : ''}
      </button>
      <button class="studies-filter-btn ${STUDIES_SORT !== 'date-desc' ? 'active' : ''}" id="studies-sort-btn" type="button" title="Sort the Studies list">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M3 6h13M3 12h9M3 18h5"></path>
          <path d="M17 16l3 3 3-3M20 19V9"></path>
        </svg>
        <span>Sort</span>
      </button>
      <button class="studies-btn" id="studies-export" style="margin-left:auto">${t('studies-export')}</button>
      <button class="studies-btn" id="studies-import">${t('studies-import')}</button>
      <input type="file" id="studies-import-file" accept="application/json" style="display:none">
      <button class="studies-btn studies-btn-danger" id="studies-clear">${t('studies-clear')}</button>
    </div>
    ${studies.length === 0
      ? `<div class="sip-empty">${STUDIES_FILTER.size > 0
          ? `No studies match the active filter (${Array.from(STUDIES_FILTER).map(escapeHtml).join(', ')}). Clear the filter to see all ${allStudies.length} saved.`
          : t('studies-empty')}</div>`
      : `<div class="sip-grid" id="studies-grid">${studies.map(studyPreviewCardHtml).join('')}</div>`}
  `;
  // Preview cards are read-only — no input wiring. All MS edits happen on detail page.
  // Toolbar
  document.getElementById('studies-export')?.addEventListener('click', async () => {
    // Bundle screenshots inline as base64 so the JSON is self-contained for cross-device transfer.
    // Schema:  { version: 2, studies: [...], images: { imgKey: dataUrl } }
    // Strip `customChart` from each study so a re-import starts with a blank chart — the user
    // explicitly opted into "next import = blank" so MS-table edits don't carry over.
    const studies = loadStudies().map(st => {
      const { customChart, ...rest } = st;
      return rest;
    });
    const images = await getAllImgs();
    const bundle = { version: 2, exportedAt: new Date().toISOString(), studies, images };
    const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `sips-studies-${new Date().toISOString().slice(0,10)}.json`;
    a.click();
    URL.revokeObjectURL(a.href);
  });
  document.getElementById('studies-import')?.addEventListener('click', () => document.getElementById('studies-import-file').click());
  document.getElementById('studies-import-file')?.addEventListener('change', e => {
    const f = e.target.files[0]; if (!f) return;
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        const parsed = JSON.parse(reader.result);
        if (Array.isArray(parsed)) {
          // v1 format: bare array of studies (no images bundle — accept anyway)
          saveStudies(parsed);
        } else if (parsed && parsed.version === 2 && Array.isArray(parsed.studies)) {
          // v2 format: { studies, images }. Restore both, replacing any existing data.
          saveStudies(parsed.studies);
          for (const [key, dataUrl] of Object.entries(parsed.images || {})) {
            try { await putImg(key, dataUrl); } catch (err) { console.warn('import img fail', key, err); }
          }
        } else {
          throw new Error('Unrecognized format');
        }
        renderStudies();
      } catch (err) { alert('Invalid JSON: ' + err.message); }
    };
    reader.readAsText(f);
  });
  // ── Filter button (catalyst-tag) ──
  // Popup uses absolute positioning relative to the search-wrap (which has the same
  // stacking-context boost as the search dropdown — guaranteed above stock cards).
  document.getElementById('studies-filter-btn')?.addEventListener('click', e => {
    e.preventDefault(); e.stopPropagation();
    // Close OWN popup if it's already open — toggle behavior on the filter button.
    const ownPopup = document.querySelector('.studies-filter-popup:not(.sort-popup):not(.fading)');
    if (ownPopup) { dismissFilterPopup(ownPopup); return; }
    // Otherwise fade out any OTHER open popup (sort) before opening this one.
    const otherPopup = document.querySelector('.studies-filter-popup.sort-popup:not(.fading)');
    if (otherPopup) dismissFilterPopup(otherPopup);
    const btn = e.currentTarget;
    const rect = btn.getBoundingClientRect();
    const pop = document.createElement('div');
    pop.className = 'studies-filter-popup';
    // ABSOLUTE positioning (document coords) so the popup tracks the button
    // when the user scrolls. Fixed positioning made it stick to the viewport
    // and float away from the anchor — same bug class as the news popup
    // and the SIPs filter popup.
    pop.style.position = 'absolute';
    pop.style.top  = `${rect.bottom + window.pageYOffset + 6}px`;
    pop.style.left = `${Math.min(rect.left + window.pageXOffset, document.documentElement.clientWidth + window.pageXOffset - 296)}px`;
    pop.style.zIndex = '1500';
    // Count studies per tag + per direction.
    const studies = loadStudies();
    const tagCounts = new Map();
    studies.forEach(st => getStudyTypes(st).forEach(t => tagCounts.set(t, (tagCounts.get(t) || 0) + 1)));
    const longCount  = studies.filter(st => resolveStudyIntent(st) === 'long').length;
    const shortCount = studies.filter(st => resolveStudyIntent(st) === 'short').length;
    const renderFilterOptions = () => {
      const all = getAllCatalystOptions();
      const seen = new Set(all.map(o => o.label.toLowerCase()));
      tagCounts.forEach((_, t) => { if (!seen.has(t.toLowerCase())) all.push({ key: t, label: t, cls: '', isCustom: false }); });
      all.sort((a, b) => {
        const ca = tagCounts.get(a.label) || 0;
        const cb = tagCounts.get(b.label) || 0;
        if (ca !== cb) return cb - ca;
        return a.label.localeCompare(b.label);
      });
      // Direction section — sentinels `__long` / `__short` AND'd with tag filters.
      const longChecked  = STUDIES_FILTER.has('__long');
      const shortChecked = STUDIES_FILTER.has('__short');
      const directionHtml = `
        <div class="sf-section-label">Direction</div>
        <div class="sf-option ${longChecked ? 'checked' : ''}" data-key="__long">
          <span class="tag direction-pill pos" style="font-weight:700;letter-spacing:0.6px;padding:1px 8px;font-size:11px;pointer-events:none;background:rgba(0,168,126,0.10);color:var(--pos)">LONG</span>
          <span class="sf-count">${longCount}</span>
        </div>
        <div class="sf-option ${shortChecked ? 'checked' : ''}" data-key="__short">
          <span class="tag direction-pill neg" style="font-weight:700;letter-spacing:0.6px;padding:1px 8px;font-size:11px;pointer-events:none;background:rgba(226,59,74,0.10);color:var(--neg)">SHORT</span>
          <span class="sf-count">${shortCount}</span>
        </div>
        <div class="sf-section-label" style="margin-top:8px">Catalyst tag</div>
      `;
      if (!all.length) return directionHtml + '<div class="sf-empty">No tags yet — save a few studies first.</div>';
      const tagHtml = all.map(p => {
        const isChecked = STUDIES_FILTER.has(p.label);
        const n = tagCounts.get(p.label) || 0;
        return `<div class="sf-option ${isChecked ? 'checked' : ''}" data-key="${escapeHtml(p.label)}">
          <span class="tag catalyst-type-pill ${p.cls}" style="padding:1px 8px;font-size:11px;pointer-events:none">${escapeHtml(p.label)}</span>
          <span class="sf-count">${n}</span>
        </div>`;
      }).join('');
      return directionHtml + tagHtml;
    };
    pop.innerHTML = `
      <div class="sf-head">
        <span>Filter by tag</span>
        <button class="sf-clear" type="button" ${STUDIES_FILTER.size ? '' : 'disabled'}>Clear all</button>
      </div>
      <div class="sf-options-host">${renderFilterOptions()}</div>
    `;
    document.body.appendChild(pop);
    showFilterPopup(pop);
    // Click an option → toggle inclusion
    pop.querySelector('.sf-options-host').addEventListener('click', ev => {
      const opt = ev.target.closest('.sf-option');
      if (!opt) return;
      ev.preventDefault(); ev.stopPropagation();
      const key = opt.dataset.key;
      if (STUDIES_FILTER.has(key)) STUDIES_FILTER.delete(key);
      else STUDIES_FILTER.add(key);
      pop.querySelector('.sf-options-host').innerHTML = renderFilterOptions();
      pop.querySelector('.sf-clear').disabled = STUDIES_FILTER.size === 0;
      renderStudies();
      // Re-anchor (document coords).
      const newBtn = document.getElementById('studies-filter-btn');
      if (newBtn) {
        const r = newBtn.getBoundingClientRect();
        pop.style.top  = `${r.bottom + window.pageYOffset + 6}px`;
        pop.style.left = `${Math.min(r.left + window.pageXOffset, document.documentElement.clientWidth + window.pageXOffset - 296)}px`;
      }
    });
    pop.querySelector('.sf-clear').addEventListener('click', ev => {
      ev.preventDefault(); ev.stopPropagation();
      STUDIES_FILTER.clear();
      pop.querySelector('.sf-options-host').innerHTML = renderFilterOptions();
      pop.querySelector('.sf-clear').disabled = true;
      renderStudies();
      const newBtn = document.getElementById('studies-filter-btn');
      if (newBtn) {
        const r = newBtn.getBoundingClientRect();
        pop.style.top  = `${r.bottom + window.pageYOffset + 6}px`;
        pop.style.left = `${Math.min(r.left + window.pageXOffset, document.documentElement.clientWidth + window.pageXOffset - 296)}px`;
      }
    });
    // Auto-close on mouseleave (200ms grace period).
    let __leaveTimer = null;
    const __scheduleClose = () => { if (__leaveTimer) clearTimeout(__leaveTimer); __leaveTimer = setTimeout(() => { dismissFilterPopup(pop); }, 200); };
    const __cancelClose = () => { if (__leaveTimer) { clearTimeout(__leaveTimer); __leaveTimer = null; } };
    pop.addEventListener('mouseleave', __scheduleClose);
    pop.addEventListener('mouseenter', __cancelClose);
    btn.addEventListener('mouseenter', __cancelClose);
    // Close on outside click (fallback)
    setTimeout(() => {
      const onDocClick = (ev) => {
        const btnNow = document.getElementById('studies-filter-btn');
        if (!pop.contains(ev.target) && !(btnNow && btnNow.contains(ev.target))) {
          dismissFilterPopup(pop);
          document.removeEventListener('click', onDocClick);
        }
      };
      document.addEventListener('click', onDocClick);
    }, 0);
  });

  // ── Sort button — opens a small popup of sort options, reuses .studies-filter-popup styling ──
  document.getElementById('studies-sort-btn')?.addEventListener('click', e => {
    e.preventDefault(); e.stopPropagation();
    // Toggle own popup if already open.
    const ownPopup = document.querySelector('.studies-filter-popup.sort-popup:not(.fading)');
    if (ownPopup) { dismissFilterPopup(ownPopup); return; }
    // Fade out the filter popup so the swap is smooth.
    const otherPopup = document.querySelector('.studies-filter-popup:not(.sort-popup):not(.fading)');
    if (otherPopup) dismissFilterPopup(otherPopup);
    const btn = e.currentTarget;
    const rect = btn.getBoundingClientRect();
    const pop = document.createElement('div');
    pop.className = 'studies-filter-popup sort-popup';
    // ABSOLUTE (document coords) — same fix as the filter popups so it tracks
    // the button when the user scrolls.
    pop.style.position = 'absolute';
    pop.style.top  = `${rect.bottom + window.pageYOffset + 6}px`;
    pop.style.left = `${Math.min(rect.left + window.pageXOffset, document.documentElement.clientWidth + window.pageXOffset - 256)}px`;
    pop.style.zIndex = '1500';
    pop.style.width = '240px';
    // 3-row grouped layout: each row = one sort dimension (Date / Added / Symbol) with a
    // direction arrow on the right. Click the row to either ACTIVATE it (if not active) or
    // FLIP its direction (if already active). Inactive rows show their default direction
    // muted so the user can predict where activation will land them.
    const { group: curGroup, dir: curDir } = parseSortKey();
    pop.innerHTML = `
      <div class="sf-head"><span>Sort by</span></div>
      <div class="sf-options-host">${STUDIES_SORT_GROUPS.map(g => {
        const isActive = (curGroup === g.key);
        const dir = isActive ? curDir : g.defaultDir;
        const dirText = dir === 'desc' ? g.descLabel : g.ascLabel;
        return `<div class="sort-row ${isActive ? 'active' : ''} dir-${dir}" data-group="${g.key}">
          <span class="sort-label">${escapeHtml(g.label)}</span>
          <span class="sort-dir">
            <span class="sort-dir-text">${escapeHtml(dirText)}</span>
            <svg class="sort-dir-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
          </span>
        </div>`;
      }).join('')}</div>
    `;
    document.body.appendChild(pop);
    showFilterPopup(pop);
    pop.querySelector('.sf-options-host').addEventListener('click', ev => {
      const row = ev.target.closest('.sort-row');
      if (!row) return;
      ev.preventDefault(); ev.stopPropagation();
      const group = row.dataset.group;
      const groupDef = STUDIES_SORT_GROUPS.find(g => g.key === group);
      if (!groupDef) return;
      const { group: prevGroup, dir: prevDir } = parseSortKey();
      let newDir;
      if (prevGroup === group) {
        newDir = prevDir === 'desc' ? 'asc' : 'desc';
      } else {
        newDir = groupDef.defaultDir;
      }
      STUDIES_SORT = `${group}-${newDir}`;
      dismissFilterPopup(pop);
      renderStudies();
    });
    // Auto-close on mouseleave (200ms grace period).
    let __leaveTimer = null;
    const __scheduleClose = () => { if (__leaveTimer) clearTimeout(__leaveTimer); __leaveTimer = setTimeout(() => { dismissFilterPopup(pop); }, 200); };
    const __cancelClose = () => { if (__leaveTimer) { clearTimeout(__leaveTimer); __leaveTimer = null; } };
    pop.addEventListener('mouseleave', __scheduleClose);
    pop.addEventListener('mouseenter', __cancelClose);
    btn.addEventListener('mouseenter', __cancelClose);
    // Close on outside click (fallback)
    setTimeout(() => {
      const onDocClick = (ev) => {
        const btnNow = document.getElementById('studies-sort-btn');
        if (!pop.contains(ev.target) && !(btnNow && btnNow.contains(ev.target))) {
          dismissFilterPopup(pop);
          document.removeEventListener('click', onDocClick);
        }
      };
      document.addEventListener('click', onDocClick);
    }, 0);
  });

  document.getElementById('studies-clear')?.addEventListener('click', async () => {
    const before = loadStudies();
    if (!before.length) return;
    if (!confirm(t('studies-clear-confirm'))) return;
    // Snapshot images so undo is fully reversible
    const beforeImgs = await getAllImgs();
    saveStudies([]);
    for (const k of Object.keys(beforeImgs)) { try { await delImg(k); } catch {} }
    renderStudies();
    showUndoSnackbar(`Cleared ${before.length} studies`, async () => {
      saveStudies(before);
      for (const [k, v] of Object.entries(beforeImgs)) { try { await putImg(k, v); } catch {} }
      renderStudies();
    });
  });

  /* ── Ticker search/add box ──
     Two flows for the user:
       (a) Type a ticker that appeared in a past scan → pick from dropdown → addStudy with that
           snapshot. The study lands fully populated with sessions / tv / catalyst from that
           scan date (most-recent date wins).
       (b) Type a ticker that has NEVER been scanned → "Create new <TICKER>" appears at the
           bottom of the dropdown → click → addManualStudy creates a placeholder. The study
           page renders only News Detail (empty) + Notes; next /SIPs run will backfill the
           rest via build_dashboard.py's placeholder-fill step.
     The search index is built lazily on first focus (one fetch per scan date, memoized). */
  const searchInp = document.getElementById('studies-search');
  const searchRes = document.getElementById('studies-search-results');
  let __searchIndex = null;
  let __activeIdx = -1;
  let __currentMatches = [];

  async function ensureSearchIndex() {
    if (!__searchIndex) __searchIndex = await buildSymbolIndex();
    return __searchIndex;
  }
  function renderSearchDropdown(query) {
    if (!query) { searchRes.classList.remove('show'); searchRes.innerHTML = ''; return; }
    const idx = __searchIndex || new Map();
    const q = query.toUpperCase().trim();
    const allStudies = loadStudies();
    // ── Section 1: existing saved studies matching this query ──
    // The user's #1 question is "have I researched this before?" — surface that
    // answer at the very top of the dropdown. Click an item to OPEN the existing
    // study (NOT create a new one). Multiple studies for the same symbol all
    // show up as separate rows. Sorted newest-first (most recently saved).
    const existingStudies = allStudies
      .filter(st => (st.symbol || '').includes(q))
      .sort((a, b) => (b.savedAt || '').localeCompare(a.savedAt || ''))
      .slice(0, 10);
    // Build a map of symbol → newest-research preview (used by past-scan section).
    const newestBySym = new Map();
    for (const st of allStudies) {
      const dates = listResearchedDates(st);
      if (dates.length === 0) continue;
      const newest = dates[0];
      const slot = st.datedSnapshots?.[newest];
      if (slot?.snapshot) {
        const prev = newestBySym.get(st.symbol);
        if (!prev || newest > prev.date) newestBySym.set(st.symbol, { date: newest, snap: slot.snapshot });
      }
    }
    // Past-scan matches: prefix wins over substring; cap at 8.
    const all = Array.from(idx.entries()).map(([sym, info]) => ({ sym, ...info }));
    const prefix = all.filter(r => r.sym.startsWith(q));
    const substr = all.filter(r => !r.sym.startsWith(q) && r.sym.includes(q));
    __currentMatches = [...prefix, ...substr].slice(0, 8);
    const exact = idx.has(q);
    const symbolsInExisting = new Set(existingStudies.map(st => st.symbol));
    let html = '';
    let runningIdx = 0;
    // Render existing saved studies first.
    if (existingStudies.length > 0) {
      html += `<div class="studies-search-section-header">已存在的研究 (${existingStudies.length}) — 點擊開啟</div>`;
      existingStudies.forEach(st => {
        const dates = listResearchedDates(st);
        const dateLabel = dates[0] || (st.snapshot?.scanDate || '');
        const dateCount = dates.length > 1 ? ` <span style="color:var(--stone)">(+${dates.length - 1} 日期)</span>` : '';
        const rawNews = (st.snapshot?.newsDetail || st.snapshot?.catalyst || '').replace(/<[^>]*>/g,'').replace(/\*\*/g,'').replace(/\n+/g,' ').trim();
        const meta = rawNews.slice(0, 70) || '(no research yet)';
        const isActive = runningIdx === __activeIdx;
        html += `<div class="studies-search-item ${isActive ? 'active' : ''}" data-action="open-existing" data-id="${st.id}">
          <span class="studies-search-sym">${st.symbol}</span>
          <span class="studies-search-meta">${escapeHtml(meta)}</span>
          <span class="studies-search-date">${dateLabel}${dateCount}</span>
        </div>`;
        runningIdx++;
      });
    }
    // Past-scan matches section.
    if (__currentMatches.length === 0 && !exact && existingStudies.length === 0) {
      html += `<div class="studies-search-empty">No past scan or saved study matches "${escapeHtml(q)}"</div>`;
    } else if (__currentMatches.length > 0) {
      if (existingStudies.length > 0) html += `<div class="studies-search-section-header">過去的掃描資料 — 點擊新增為 study</div>`;
      __currentMatches.forEach(r => {
        const alreadySaved = symbolsInExisting.has(r.sym);
        const fresh = newestBySym.get(r.sym);
        const s = fresh ? fresh.snap : (r.snapshot || {});
        const dateShown = fresh ? fresh.date : r.scanDate;
        const cat = (s.catalyst_en || s.catalyst || s.name || '').toString().slice(0, 80);
        const sourceLabel = alreadySaved ? ' <em style="color:var(--pos)">· 已有 study (新增會繼承)</em>' : '';
        const isActive = runningIdx === __activeIdx;
        html += `<div class="studies-search-item ${isActive ? 'active' : ''}" data-action="add" data-sym="${r.sym}" data-date="${r.scanDate}">
          <span class="studies-search-sym">${r.sym}</span>
          <span class="studies-search-meta">${escapeHtml(cat)}${sourceLabel}</span>
          <span class="studies-search-date">${dateShown}</span>
        </div>`;
        runningIdx++;
      });
    }
    // "+ Create / Add another" — always show when query is a plausible ticker.
    if (/^[A-Z][A-Z0-9.\-]{0,7}$/.test(q)) {
      const hasExisting = existingStudies.length > 0;
      const isActive = runningIdx === __activeIdx;
      const labelMain = hasExisting ? `+ 新增另一筆 <strong>${q}</strong>` : `+ Create new <strong>${q}</strong>`;
      const labelHint = hasExisting ? '繼承既有研究資料 (news / OHLCV)' : 'awaits /SIPs data fill';
      html += `<div class="studies-search-create ${isActive ? 'active' : ''}" data-action="create" data-sym="${q}">
        <span>${labelMain}</span>
        <span style="color:var(--mute);font-weight:400;font-size:11px;margin-left:auto">${labelHint}</span>
      </div>`;
    }
    searchRes.innerHTML = html;
    searchRes.classList.add('show');
  }
  async function pickSearchResult(sym, scanDate) {
    // Add from past scan: fetch the snapshot for that date, then force-create a NEW study row.
    // force: true bypasses the (symbol, scanDate) dedup — so picking the same search result
    // twice yields TWO independent study records, each with its own notes/ohlcv/customChart.
    const data = await loadDateData(scanDate);
    const snap = data?.stocks?.[sym];
    if (!snap) { alert(`Couldn't load ${sym} from ${scanDate}`); return; }
    addStudy({ ...snap, symbol: sym }, { scanDate, force: true });
    // Stay on the My Studies list — user explicitly asked NOT to navigate into the detail page.
    // Clear the search box + close the dropdown, then re-render so the new card appears at the top.
    if (searchInp) searchInp.value = '';
    searchRes.classList.remove('show');
    renderStudies();
  }
  function createSearchResult(sym) {
    const newId = addManualStudy(sym);
    if (!newId) return;
    // Same UX as pickSearchResult — stay on list, clear search, re-render. The new placeholder
    // card lands at the top and the user can click into it whenever they want to fill in details.
    if (searchInp) searchInp.value = '';
    searchRes.classList.remove('show');
    renderStudies();
  }

  searchInp?.addEventListener('focus', async () => {
    await ensureSearchIndex();
    if (searchInp.value) renderSearchDropdown(searchInp.value);
  });
  searchInp?.addEventListener('input', async () => {
    await ensureSearchIndex();
    __activeIdx = -1;
    renderSearchDropdown(searchInp.value);
  });
  searchInp?.addEventListener('keydown', e => {
    // Count all interactive items currently in the dropdown to drive arrow-key nav.
    const maxIdx = (searchRes?.querySelectorAll('[data-action]').length || 0) - 1;
    // maxIdx points to the create-new row (matches.length) if shown; else matches.length-1
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      __activeIdx = Math.min(maxIdx, __activeIdx + 1);
      renderSearchDropdown(searchInp.value);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      __activeIdx = Math.max(-1, __activeIdx - 1);
      renderSearchDropdown(searchInp.value);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      // If a row is highlighted, pick it. Otherwise default to the last item (which is
      // "Create new" with whatever they typed, when a valid ticker is in the input).
      const items = searchRes.querySelectorAll('[data-action]');
      const target = (__activeIdx >= 0 && items[__activeIdx]) ? items[__activeIdx] : items[items.length - 1];
      if (!target) return;
      const action = target.dataset.action;
      if (action === 'open-existing') openExistingStudy(target.dataset.id);
      if (action === 'add')           pickSearchResult(target.dataset.sym, target.dataset.date);
      if (action === 'create')        createSearchResult(target.dataset.sym);
    } else if (e.key === 'Escape') {
      searchRes.classList.remove('show');
      searchInp.blur();
    }
  });
  searchRes?.addEventListener('mousedown', e => {
    // mousedown (not click) so the input's blur handler doesn't dismiss the dropdown first
    const item = e.target.closest('[data-action]');
    if (!item) return;
    e.preventDefault();
    if (item.dataset.action === 'open-existing') openExistingStudy(item.dataset.id);
    if (item.dataset.action === 'add')           pickSearchResult(item.dataset.sym, item.dataset.date);
    if (item.dataset.action === 'create')        createSearchResult(item.dataset.sym);
  });
  // Click an "已存在的研究" item → navigate to that study's detail page.
  // Clears the search input + closes the dropdown for a clean transition.
  function openExistingStudy(id) {
    if (!id) return;
    if (searchInp) searchInp.value = '';
    searchRes?.classList.remove('show');
    location.hash = '#/study/' + id;    // singular `study` route → renderStudyDetail
  }
  searchInp?.addEventListener('blur', () => {
    // Defer hide so click handlers on the dropdown run first
    setTimeout(() => searchRes?.classList.remove('show'), 150);
  });
}

// Save-to-Studies button helper — emits a button with inline click handler that stops
// the parent <a class="sip-card"> from navigating. Pulls the stock fresh from DATA.stocks.
function saveStudyBtnHtml(sym, claudeRationale, claudeIntent) {
  const saved = isStudySaved(sym);
  // Stash the rationale + intent on a global so the click handler can pick it up without
  // bloating the inline attribute. Falls back to whatever's in DATA.stocks[sym] anyway.
  window.__claudePendingMeta = window.__claudePendingMeta || {};
  if (claudeRationale) window.__claudePendingMeta[sym] = { rationale: claudeRationale, intent: claudeIntent };
  return `<button class="save-study-btn ${saved ? 'saved' : ''}" data-sym="${sym}"
          onclick="event.stopPropagation();event.preventDefault();handleSaveStudy('${sym}',this);"
          title="${saved ? t('saved') : t('save-study')}">${saved ? t('saved') : t('save-study')}</button>`;
}
window.handleSaveStudy = function(sym, btn) {
  const s = DATA?.stocks?.[sym];
  if (!s) return;
  const meta = (window.__claudePendingMeta || {})[sym] || {};
  const scanDate = STATE.date;
  // Toggle save/unsave for THIS scan's study only. Same-symbol entries saved on other
  // dates are untouched — duplicates across scan dates are now allowed (each captures a
  // distinct snapshot).
  const existing = loadStudies().find(st => st.symbol === sym && (st.snapshot?.scanDate || '') === scanDate);
  if (existing) {
    removeStudy(existing.id);
    btn.classList.remove('saved');
    btn.textContent = t('save-study');
    btn.title = t('save-study');
  } else {
    addStudy({
      ...s,
      _claudeRationale: meta.rationale || s._claudeRationale,
      _claudeIntent:    meta.intent    || s._claudeIntent,
    }, { scanDate });
    btn.classList.add('saved');
    btn.textContent = t('saved');
    btn.title = t('saved');
  }
};

// Small preview card for the Studies list — mirrors the layout of sipCardHtml so the user
// can scan ranks/intent/catalyst at a glance. Clicking the whole card opens the detail page.
function studyPreviewCardHtml(st, idx) {
  const s = st.snapshot || {};
  const o = st.ohlcv || {};
  // gap % priority — derived from OHLCV (open − prev_close) once /update-studies has filled
  // those, otherwise fall back to snapshot.chgPct (the pre/post-market gap captured at scan).
  // The derived form is the OFFICIAL opening gap of the regular session and aligns with what
  // chart sites publish; snapshot.chgPct is a faster but rougher pre-open estimate.
  const derivedGap = (o.open != null && o.prev_close != null && o.prev_close !== 0)
    ? (o.open - o.prev_close) / o.prev_close * 100
    : null;
  const gapPct = (derivedGap != null) ? derivedGap : s.chgPct;
  const intent = resolveStudyIntent(st);
  const movePct = studyMovePct(st);
  // Big header chg: priority same as detail page → move > derived (close-prev_close) > gap.
  const derivedChg = (o.close != null && o.prev_close != null && o.prev_close !== 0)
    ? (o.close - o.prev_close) / o.prev_close * 100
    : null;
  const headerChg = (st.chgPct != null) ? st.chgPct
                  : (movePct != null)    ? movePct
                  : (derivedChg != null) ? derivedChg
                  : gapPct;
  const headerChgCls = (headerChg == null) ? '' : (headerChg >= 0 ? 'pos' : 'neg');
  // Price — user override (study.price) wins; ohlcv.close is the next-best signal of
  // "current/closing price for that day"; snapshot.last is the scan-time fallback.
  const displayPrice = (st.price != null) ? st.price
                     : (o.close != null) ? o.close
                     : s.last;
  // Catalyst types — first 2 pills (full set on detail page)
  const types = getStudyTypes(st).slice(0, 2);
  const typeBadges = types.map(tt => `<span class="tag catalyst-type-pill ${catalystTypeClass(tt)}" style="padding:2px 8px;font-size:11px">${escapeHtml(tt)}</span>`).join(' ');
  const intentBadge = `<span class="tag direction-pill ${intent === 'long' ? 'pos' : 'neg'}" style="font-weight:700;letter-spacing:0.6px;padding:2px 8px;font-size:11px">${intent.toUpperCase()}</span>`;
  const cat = (st.catalyst != null && st.catalyst !== '') ? st.catalyst : (s.catalyst || '');
  // Mini MS table — READ-ONLY snapshot at save time. Shows the latest reported quarter
  // + 4 forward estimates (max 5 quarters total). Hidden entirely if:
  //   • the study has no chart data (placeholder studies, or tickers without TV coverage), OR
  //   • the user has hidden the ms_table section on the detail page (study.hiddenSections
  //     includes 'ms_table') — the preview tracks the detail-page visibility setting so the
  //     two views stay consistent. Editing only happens on detail page.
  const chart = st.customChart || (s.tv && s.tv.chart) || null;
  const msHiddenByUser = Array.isArray(st.hiddenSections) && st.hiddenSections.includes('ms_table');
  const msHtml = (chart && !msHiddenByUser) ? renderCompactReadonlyMsTable(chart, { latestReportDate: s.tv?.latestReportDate }) : '';
  // Date display priority: ohlcv.date (user-filled in the Gain/Stop popup) wins over
  // savedAt (default = creation time). Hover-title spells out which source is being shown
  // so the user can tell at a glance.
  const ohlcvDate = (st.ohlcv && st.ohlcv.date) ? st.ohlcv.date : '';
  const displayDate = ohlcvDate || (st.savedAt || '').slice(0, 10);
  const dateTitle = ohlcvDate
    ? `Trading day from OHLCV (set in the Gain/Stop popup). Saved on ${(st.savedAt || '').slice(0, 10)}.`
    : `Saved on this date. Fill OHLCV.date in the Gain/Stop popup to override with the actual trading day.`;
  // gap / move / day rows — same shape as the detail-page header. Each row shows label + value.
  // day = (close − prev_close) / prev_close · 100 — filled by /update-studies once OHLCV
  // close + prev_close are present.
  const gapMoveRow = `<div class="sip-chg-row">
    ${gapPct != null ? `<span class="chg-cell gap-cell ${cls(gapPct)}" title="${derivedGap != null ? 'Gap % from OHLCV: (Open − Prev close) / Prev close · 100' : 'Gap % at scan time (pre/post-market)'}"><span class="chg-label">gap</span> <span class="gap-pct">${fmtPct(gapPct)}</span></span>` : ''}
    ${movePct != null ? `<span class="chg-cell move-cell ${cls(movePct)}" title="Day's move % from open — ${intent === 'short' ? '(Low − Open) / Open · negative = drop = short profit' : '(High − Open) / Open · positive = rise = long profit'}"><span class="chg-label">move</span> <span class="move-pct">${(movePct >= 0 ? '+' : '') + movePct.toFixed(2)}%</span></span>` : ''}
    ${derivedChg != null ? `<span class="chg-cell day-cell ${cls(derivedChg)}" title="Day's % change — (Close − Prev close) / Prev close · 100"><span class="chg-label">day</span> <span class="day-pct">${(derivedChg >= 0 ? '+' : '') + derivedChg.toFixed(2)}%</span></span>` : ''}
  </div>`;
  return `<a class="sip-card" href="#/study/${st.id || st.symbol}" style="text-decoration:none;color:inherit;display:block;position:relative">
    <button class="study-preview-del" data-id="${st.id || st.symbol}" title="Delete study"
            onclick="event.preventDefault();event.stopPropagation();handleDeleteStudyFromList('${st.id || st.symbol}');">✕</button>
    <span class="sip-rank-row"><span class="sip-rank">#${idx + 1}</span><span class="study-saved-on" title="${dateTitle}">${displayDate}</span></span>
    <div class="sip-header"><div class="sip-sym">${st.symbol}</div><div class="sip-price">${fmtPrice(displayPrice)}</div><div class="sip-chg ${headerChgCls}">${fmtPct(headerChg)}</div></div>
    <div class="sip-name">${escapeHtml(s.name || '')}</div>
    ${gapMoveRow}
    <div class="sip-meta">${intentBadge} ${typeBadges}</div>
    ${cat ? `<div class="sip-catalyst" style="margin-top:8px">${escapeHtml(cat)}</div>` : ''}
    ${msHtml ? `<div class="ms-pre-section-divider">Quarterly EPS / Sales (Reported + Estimate · click any value to edit)</div>${msHtml}` : ''}
  </a>`;
}

// Global delete handler used by the preview card's X — collects the full study + its images
// so the undo snackbar can fully restore. Keyed by study id (not symbol) since duplicate
// tickers are allowed — we delete THIS specific entry, not every study sharing the symbol.
window.handleDeleteStudyFromList = async function(id) {
  const studies = loadStudies();
  const st = studies.find(s => s.id === id) || studies.find(s => s.symbol === id);  // fallback for legacy URLs
  if (!st) return;
  // Snapshot all images attached to this study (from notes <img data-img-key>, legacy screenshots)
  const imgKeys = new Set();
  (st.screenshots || []).forEach(ss => imgKeys.add(ss.imgKey));
  const noteImgs = (st.notes || '').match(/data-img-key="([^"]+)"/g) || [];
  noteImgs.forEach(m => imgKeys.add(m.replace(/data-img-key="|"$/g, '')));
  const beforeImgs = {};
  for (const k of imgKeys) { try { const v = await getImg(k); if (v) beforeImgs[k] = v; } catch {} }
  // Delete THIS study only (not all studies sharing this symbol)
  saveStudies(studies.filter(s => s.id !== st.id));
  for (const k of imgKeys) { try { await delImg(k); } catch {} }
  renderStudies();
  showUndoSnackbar(`Removed ${st.symbol}`, async () => {
    saveStudies([...loadStudies(), st]);
    for (const [k, v] of Object.entries(beforeImgs)) { try { await putImg(k, v); } catch {} }
    renderStudies();
  });
};

/* ═══════ Catalyst-type registry + helpers (used by Studies multi-select pills) ═══════ */
// Preset catalyst types — each maps to a CSS class for color coding. Users can also add
// arbitrary custom types via the "+" pill; custom types get the default surface color.
const CATALYST_PRESETS = [
  { key: 'earnings',       label: 'earnings',       cls: 'cat-type-earnings' },
  { key: 'momentum',       label: 'momentum',       cls: 'cat-type-momentum' },
  { key: 'fda',            label: 'FDA',            cls: 'cat-type-fda' },
  { key: 'ma',             label: 'M&A',            cls: 'cat-type-ma' },
  { key: 'contract',       label: 'contract',       cls: 'cat-type-contract' },
  { key: 'technical',      label: 'technical',      cls: 'cat-type-technical' },
  { key: 'fbo',            label: 'FBO',            cls: 'cat-type-fbo' },
  { key: 'short-squeeze',  label: 'short squeeze',  cls: 'cat-type-short-squeeze' },
  { key: 'sips',           label: 'SIPs',           cls: 'cat-type-sips' },
  { key: 'ep',             label: 'EP',             cls: 'cat-type-ep' },
  { key: 'dep',            label: 'DEP',            cls: 'cat-type-dep' },
];
function catalystTypeClass(key) {
  const p = CATALYST_PRESETS.find(p => p.key === key.toLowerCase().replace(/\s+/g, '-'));
  return p ? p.cls : '';
}
// Custom (user-created) catalyst types — persisted to localStorage. Two parallel lists:
//   • `sips-custom-catalyst-types`         — ACTIVE list, shown in the dropdown.
//   • `sips-custom-catalyst-types-archive` — graveyard. Every type ever created lives here
//     and NEVER gets pruned on delete. Lets "Reset Tags" actually restore everything the
//     user has deleted over time, which is what they expected the button to do.
// Lookup is case-insensitive. Presets (CATALYST_PRESETS) are permanent and never enter
// either list.
const CUSTOM_CAT_TYPES_KEY     = 'sips-custom-catalyst-types';
const CUSTOM_CAT_ARCHIVE_KEY   = 'sips-custom-catalyst-types-archive';
const HIDDEN_CAT_PRESETS_KEY   = 'sips-hidden-preset-catalyst-types';  // legacy; unused now
function loadCustomCatTypes() {
  try {
    const arr = JSON.parse(localStorage.getItem(CUSTOM_CAT_TYPES_KEY) || '[]');
    if (!Array.isArray(arr)) return [];
    // Bootstrap the archive with currently-active customs so the Restore button can recover
    // anything created BEFORE the archive feature existed. Idempotent via appendCustomCatArchive
    // dedup — safe to call on every load.
    arr.forEach(label => appendCustomCatArchive(label));
    return arr;
  } catch { return []; }
}
function saveCustomCatTypes(arr) {
  localStorage.setItem(CUSTOM_CAT_TYPES_KEY, JSON.stringify(arr));
}
function loadCustomCatArchive() {
  try {
    const arr = JSON.parse(localStorage.getItem(CUSTOM_CAT_ARCHIVE_KEY) || '[]');
    return Array.isArray(arr) ? arr : [];
  } catch { return []; }
}
function appendCustomCatArchive(label) {
  // Idempotent (case-insensitive): never grow the archive beyond unique entries.
  const arr = loadCustomCatArchive();
  const lower = label.toLowerCase();
  if (arr.some(a => a.toLowerCase() === lower)) return;
  arr.push(label);
  localStorage.setItem(CUSTOM_CAT_ARCHIVE_KEY, JSON.stringify(arr));
}
function rememberCustomCatType(label) {
  const arr = loadCustomCatTypes();
  const lower = label.toLowerCase();
  if (CATALYST_PRESETS.some(p => p.label.toLowerCase() === lower || p.key === lower.replace(/\s+/g, '-'))) return false;
  if (arr.some(a => a.toLowerCase() === lower)) return false;
  arr.push(label);
  saveCustomCatTypes(arr);
  appendCustomCatArchive(label);   // also stamp into the never-pruned graveyard
  return true;
}
function forgetCustomCatType(label) {
  // Removes from the ACTIVE list only — the archive keeps the entry so Reset can bring it back.
  const arr = loadCustomCatTypes().filter(a => a.toLowerCase() !== label.toLowerCase());
  saveCustomCatTypes(arr);
}
function loadHiddenPresets() {
  try {
    const arr = JSON.parse(localStorage.getItem(HIDDEN_CAT_PRESETS_KEY) || '[]');
    return Array.isArray(arr) ? arr : [];
  } catch { return []; }
}
// All available options for the picker — built-in presets (minus user-hidden ones) + customs.
function getAllCatalystOptions() {
  const hidden = new Set(loadHiddenPresets());
  const presets = CATALYST_PRESETS.filter(p => !hidden.has(p.key));
  const customs = loadCustomCatTypes().map(label => ({
    key: label.toLowerCase().replace(/\s+/g, '-'),
    label,
    cls: '',
    isCustom: true,
  }));
  return [...presets, ...customs];
}

// Resolve a study's effective trade intent. User override (`study.intent` set via the
// Long/Short toggle in the OHLCV modal) wins; otherwise derive from the original gap
// direction (snapshot.chgPct sign). Returns 'long' | 'short'.
function resolveStudyIntent(st) {
  if (st && (st.intent === 'long' || st.intent === 'short')) return st.intent;
  const gap = (st && st.chgPct != null) ? st.chgPct : (st?.snapshot?.chgPct);
  return (gap != null && gap < 0) ? 'short' : 'long';
}
// Day's MOVE % from open — RAW signed price change at the intent-favored extreme.
//   LONG  → (High − Open) / Open · 100  → positive when stock ran up    (profit for long)
//   SHORT → (Low  − Open) / Open · 100  → NEGATIVE when stock fell     (profit for short)
// Same sign convention as Gain on the trade-pill row, so the two readouts agree.
function studyMovePct(st) {
  const o = st?.ohlcv || {};
  if (o.open == null) return null;
  const it = resolveStudyIntent(st);
  if (it === 'short') return (o.low  != null) ? (o.low  - o.open) / o.open * 100 : null;
  else                return (o.high != null) ? (o.high - o.open) / o.open * 100 : null;
}

// Active filter for the Studies list — Set of catalyst labels + intent sentinels.
// Special keys `__long` and `__short` match against resolved study intent. Empty = no filter.
// Lives in memory (session state); cleared on full page reload.
const STUDIES_FILTER = new Set();

// Active sort order for the Studies list. Values: 'date-desc' (default, newest first),
// 'date-asc', 'sym-asc', 'sym-desc'. Date sort uses the DISPLAY date — `ohlcv.date` once
// the user fills it in the Gain/Stop popup, otherwise `savedAt` — so the order matches what
// the user sees on each card. Session state; doesn't survive page reload.
let STUDIES_SORT = 'date-desc';
// Sort groups: 3 logical buckets (Date, Added, Symbol). Each toggles between asc/desc via
// the arrow on the right side of the row in the dropdown. STUDIES_SORT stores the combined
// key (e.g., 'date-desc', 'added-asc', 'sym-asc') so legacy storage still parses cleanly.
const STUDIES_SORT_GROUPS = [
  { key: 'date',  label: 'Date',   descLabel: 'Newest first', ascLabel: 'Oldest first', defaultDir: 'desc' },
  { key: 'added', label: 'Added',  descLabel: 'Newest first', ascLabel: 'Oldest first', defaultDir: 'desc' },
  { key: 'sym',   label: 'Symbol', descLabel: 'Z → A',         ascLabel: 'A → Z',         defaultDir: 'asc'  },
];
function parseSortKey() {
  const [group, dir] = String(STUDIES_SORT || 'date-desc').split('-');
  return { group: group || 'date', dir: dir === 'asc' ? 'asc' : 'desc' };
}
function studyDisplayDate(st) {
  return (st.ohlcv && st.ohlcv.date) ? st.ohlcv.date : (st.savedAt || '').slice(0, 10);
}
function sortStudies(arr) {
  const a = arr.slice();
  switch (STUDIES_SORT) {
    case 'date-asc':   return a.sort((x, y) => studyDisplayDate(x).localeCompare(studyDisplayDate(y))
                                             || (x.savedAt || '').localeCompare(y.savedAt || ''));
    // 'added-desc' uses savedAt only — pure addition order. This is what makes recently-added
    // studies bubble up regardless of which trading day their ohlcv points at. Tiebreak by
    // symbol so studies created in the same second still order deterministically.
    case 'added-desc': return a.sort((x, y) => (y.savedAt || '').localeCompare(x.savedAt || '')
                                             || x.symbol.localeCompare(y.symbol));
    case 'added-asc':  return a.sort((x, y) => (x.savedAt || '').localeCompare(y.savedAt || '')
                                             || x.symbol.localeCompare(y.symbol));
    case 'sym-asc':    return a.sort((x, y) => x.symbol.localeCompare(y.symbol)
                                             || (y.savedAt || '').localeCompare(x.savedAt || ''));
    case 'sym-desc':   return a.sort((x, y) => y.symbol.localeCompare(x.symbol)
                                             || (y.savedAt || '').localeCompare(x.savedAt || ''));
    case 'date-desc':
    default:           return a.sort((x, y) => studyDisplayDate(y).localeCompare(studyDisplayDate(x))
                                             || (y.savedAt || '').localeCompare(x.savedAt || ''));
  }
}
function studyMatchesFilter(study) {
  if (STUDIES_FILTER.size === 0) return true;
  // Direction filter (sentinels `__long` / `__short`) AND'd with tag filter (everything else).
  const directionFilters = new Set();
  if (STUDIES_FILTER.has('__long'))  directionFilters.add('long');
  if (STUDIES_FILTER.has('__short')) directionFilters.add('short');
  if (directionFilters.size > 0 && !directionFilters.has(resolveStudyIntent(study))) return false;
  // Tag filter — at least one selected catalyst tag must be among the study's customTypes.
  const tagFilters = Array.from(STUDIES_FILTER).filter(f => f !== '__long' && f !== '__short');
  if (tagFilters.length === 0) return true;
  const types = getStudyTypes(study).map(t => t.toLowerCase());
  return tagFilters.some(f => types.includes(f.toLowerCase()));
}
function getStudyTypes(study) {
  // Priority: user override → snapshot.type (legacy single-type) → 'momentum'
  if (Array.isArray(study.customTypes) && study.customTypes.length) return study.customTypes;
  const fromSnap = study.snapshot?.type;
  if (fromSnap) return [fromSnap];
  return ['momentum'];
}

/* ═══════ OHLCV date → quarter index mapping ═══════
   Maps an ISO date (YYYY-MM-DD) to a quarter index inside chart.quarters using
   calendar-quarter convention (Q1=Jan-Mar, Q2=Apr-Jun, Q3=Jul-Sep, Q4=Oct-Dec).
   Returns null if no quarter matches (e.g. fiscal-year-offset companies, or date
   out of range).  Quarter labels look like "Q1 '26" — parse "Q<n> '<yy>". */
function dateToQuarterIdx(isoDate, chart) {
  if (!isoDate || !chart || !chart.quarters || !chart.quarters.length) return null;
  const m = isoDate.match(/^(\d{4})-(\d{2})/);
  if (!m) return null;
  const year = parseInt(m[1], 10);
  const month = parseInt(m[2], 10);
  const q = Math.ceil(month / 3);                       // 1-4
  const yy = String(year).slice(-2);
  const target = `Q${q} '${yy}`;
  return chart.quarters.indexOf(target);
}

/* ═══════ Study detail page — #/study/<SYM> ═══════
   Same layout as the standard stock detail page, but every value is editable. Changes
   live on the study object only — never mutates DATA.stocks. Sections:
     • Header (symbol + chgPct + long/short + Save/Delete + Sections gear)
     • Catalyst (free-form textarea)
     • EPS Surp % / Rev Surp % chips → 漲幅 / 止損 chips (click opens OHLCV popup)
     • EPS Quarterly bar chart  ─┐
     • Revenue Quarterly bar chart ─┴─ all driven by study.customChart (overrides snapshot.tv.chart)
     • MS-style quarterly table (editable cells)
     • Forward YoY block
     • Notion-style notes (contenteditable + paste/drop images)
   Section visibility configurable via the gear button. */
async function renderStudyDetail(idOrSym) {
  const app = document.getElementById('app');
  // Resolve study by id first (new schema); fall back to symbol lookup for legacy URLs
  // where multiple studies for the same symbol weren't possible.
  let study = loadStudies().find(st => st.id === idOrSym);
  if (!study) study = loadStudies().find(st => st.symbol === idOrSym);
  if (!study) {
    app.innerHTML = `<div class="empty">Study ${escapeHtml(idOrSym)} not found. <a href="#/studies">← Back to Studies</a></div>`;
    return;
  }
  const id = study.id;
  const sym = study.symbol;
  const s = study.snapshot || {};
  // %Chg priority (highest → lowest) for the BIG number in the header:
  //   1. study.chgPct  — manual override (future-proofing; no UI yet)
  //   2. Gain          — once user fills OHLCV, the intent-aware Gain replaces gap %.
  //                       This is the "今天的漲幅" the user actually traded.
  //   3. derivedChg    — (close − prev_close) / prev_close · 100, when both close + prev_close
  //                       are present but Gain isn't (e.g. user only typed close+prev_close).
  //   4. snapshot.chgPct — the gap % (pre/post-market) baked in at scan time. Default fallback.
  function deriveDayChgPct(ohlcv) {
    if (!ohlcv) return null;
    const close = ohlcv.close, prev = ohlcv.prev_close;
    if (close == null || prev == null || prev === 0) return null;
    return (close - prev) / prev * 100;
  }
  // Intent — user override (study.intent set via OHLCV modal Long/Short toggle) wins;
  // otherwise derive from snapshot.chgPct gap sign. Determines Gain/Stop column anchors.
  const intent = resolveStudyIntent(study);
  // gap % — derived from OHLCV (open − prev_close) once /update-studies has filled those;
  // falls back to snapshot.chgPct (the pre/post-market gap captured at SIP scan time).
  // Derived form is the official regular-session opening gap and aligns with chart sites.
  const derivedGap = (study.ohlcv && study.ohlcv.open != null && study.ohlcv.prev_close != null && study.ohlcv.prev_close !== 0)
    ? (study.ohlcv.open - study.ohlcv.prev_close) / study.ohlcv.prev_close * 100
    : null;
  const gapPct = (derivedGap != null) ? derivedGap : s.chgPct;
  // Custom chart overrides snapshot's TV chart when user edits MS-table values.
  const baseChart = (s.tv && s.tv.chart) ? s.tv.chart : null;
  // Section visibility (hidden set). Defaults: everything visible. Hide via the X on each card.
  const sectionsAll = ['news_detail', 'eps_chart', 'rev_chart', 'ms_table', 'yoy_block', 'price_chart', 'notes'];
  const sectionLabels = { news_detail: 'News Detail', eps_chart: 'EPS Quarterly', rev_chart: 'Revenue Quarterly', ms_table: '季度 EPS / Sales', yoy_block: 'Forward YoY', price_chart: '股價走勢', notes: 'Notes' };
  const hidden = new Set(study.hiddenSections || []);
  const sectionShown = id => !hidden.has(id);
  // Migrate legacy thumbnail screenshots into the notes HTML on first detail-view render
  let notesHtml = study.notes || '';
  if (Array.isArray(study.screenshots) && study.screenshots.length && !study._migratedShots) {
    const tail = study.screenshots.map(ss =>
      `<p><span class="notes-img-wrap" contenteditable="false"><img data-img-key="${ss.imgKey}" alt="${escapeHtml(ss.label || '')}"><button class="notes-img-del" type="button" data-img-key="${ss.imgKey}" title="Delete image">&times;</button></span></p>${ss.label ? `<p><em>${escapeHtml(ss.label)}</em></p>` : ''}`
    ).join('');
    notesHtml = (notesHtml || '') + tail;
    updateStudy(id,{ notes: notesHtml, _migratedShots: true, screenshots: [] });
  }

  // Direction-aware metrics. 漲幅 (gain) = (H-O)/O · 止損 (stop) = (L-O)/O · sign-flipped for short.
  // Gain / Stop now report RAW price movement (signs preserved from the underlying %), so the
  // user can read the chart's actual peak / trough at a glance instead of interpreting an
  // intent-flipped sign.
  //   LONG   Gain = (High − Open) / Open · positive when stock ran up   (your profit)
  //          Stop = (Low  − Open) / Open · negative when stock dropped  (your drawdown)
  //   SHORT  Gain = (Low  − Open) / Open · NEGATIVE when stock dropped  (your profit — easier
  //                                                                       to see "how much it fell")
  //          Stop = (High − Open) / Open · POSITIVE when stock ran up   (your drawdown)
  // Color follows raw sign — green = price rose, red = price fell — which matches the chart
  // and the gap %. The user knows from the LONG/SHORT pill which sign means profit.
  function computeMetrics() {
    const cur = loadStudies().find(st => st.id === id)?.ohlcv || {};
    if (!cur.open) return { gain: null, stop: null };
    let gain = null, stop = null;
    if (intent === 'short') {
      // Gain anchors on LOW, Stop anchors on HIGH. Signs are RAW price direction.
      if (cur.low  != null) gain = (cur.low  - cur.open) / cur.open * 100;   // negative when dropped
      if (cur.high != null) stop = (cur.high - cur.open) / cur.open * 100;   // positive when rose
    } else {
      // LONG — Gain on HIGH (positive), Stop on LOW (negative).
      if (cur.high != null) gain = (cur.high - cur.open) / cur.open * 100;
      if (cur.low  != null) stop = (cur.low  - cur.open) / cur.open * 100;
    }
    return { gain, stop };
  }
  const { gain: initGain, stop: initStop } = computeMetrics();
  const fmtMetric = v => v == null ? '—' : (v >= 0 ? '+' : '') + v.toFixed(2) + '%';
  // Compute the header chg AFTER initGain — Gain wins over the gap % once OHLCV is filled.
  const _derivedChg = deriveDayChgPct(study.ohlcv);
  const chg = (study.chgPct != null) ? study.chgPct
            : (initGain != null)     ? initGain
            : (_derivedChg != null)  ? _derivedChg
            : s.chgPct;
  const chgSource = (study.chgPct != null) ? 'manual override'
                  : (initGain != null)     ? `Gain from OHLCV (${intent === 'short' ? '(Open − Low) / Open' : '(High − Open) / Open'})`
                  : (_derivedChg != null)  ? "derived from OHLCV (close − prev_close) / prev_close"
                  : 'snapshot gap % (pre/post-market)';

  // Build the four pill rows that mirror renderStock — short / surp / NEW trade pills.
  // Sessions row: we used to show pre-market / post-market %chg from the scan-time snapshot.
  // In Studies we want the REAL day's chgPct (close → close), which is what users actually
  // trade against. If we don't have prev_close yet, hide the row entirely — the next /SIPs
  // run (Phase 10b) will fill prev_ohlcv.json and the tag re-appears the day after.
  const _tv = s.tv;
  const renderDayTag = (v) => v == null
    ? ''
    : `<span class="tag" id="study-day-tag" title="Day's chgPct = (close − prev_close) / prev_close · 100">DAY <span class="dot dot-${v >= 0 ? 'up' : 'down'}"></span> ${fmtPctShort(v)}</span>`;
  const sessTags = renderDayTag(_derivedChg);
  // Catalyst types — Notion-style multi-select. Pulls from study.customTypes (an array),
  // falls back to the snapshot's single `type` field for legacy/auto-saved studies.
  // Pill body is clickable to OPEN the type picker in "swap" mode (replaces this pill's
  // value with the chosen one). The X is a separate remove affordance.
  function renderCatalystTypesHtml() {
    const types = getStudyTypes(study);
    const pills = types.map((tt, ti) => {
      const cls = catalystTypeClass(tt);
      return `<span class="tag catalyst-type-pill ${cls}" data-type-idx="${ti}" data-action="edit-cat-type" title="Click to change type"><span class="pill-label">${escapeHtml(tt)}</span><button class="pill-x" type="button" data-action="remove-cat-type" data-type-idx="${ti}" title="Remove">&times;</button></span>`;
    }).join('');
    return `<span class="catalyst-types-row" id="catalyst-types-row">${pills}<button class="catalyst-type-add" type="button" id="catalyst-type-add-btn" title="Add catalyst type">+ Add tag</button></span>`;
  }
  const typeTag = renderCatalystTypesHtml();
  const _surpPill = (lbl, v, title) => v == null
    ? ''
    : `<span class="tag stat-tag ${v >= 0 ? 'pos' : 'neg'}" title="${title}">${lbl} ${(v >= 0 ? '+' : '') + v.toFixed(1)}%</span>`;
  const headerShortPills = [
    s.shortFloat != null ? `<span class="tag stat-tag" title="Short Float — % of float currently shorted">Short Float ${s.shortFloat.toFixed(1)}%</span>` : '',
    s.shortRatio != null ? `<span class="tag stat-tag" title="Days to cover (short ratio)">DTC ${s.shortRatio.toFixed(1)}d</span>` : '',
  ].filter(Boolean).join(' ');
  const headerSurpPills = [
    (_tv && !_tv.surpStale) ? _surpPill('EPS Surp', _tv.surpriseEPS_pct, 'EPS surprise vs consensus (TradingView FQ)') : '',
    (_tv && !_tv.surpStale) ? _surpPill('Rev Surp', _tv.surpriseRev_pct, 'Revenue surprise vs consensus (TradingView FQ)') : '',
  ].filter(Boolean).join(' ');
  // Trade pills row — Gain / Stop, click to open OHLCV popup. Pos/neg tinted.
  const gainCls = initGain == null ? '' : (initGain >= 0 ? 'pos' : 'neg');
  const stopCls = initStop == null ? '' : (initStop >= 0 ? 'pos' : 'neg');
  const dirCls = intent === 'long' ? 'pos' : 'neg';
  const tradePills = `
    <button class="tag stat-tag trade-pill direction-pill ${dirCls}" type="button" id="study-direction-pill" title="Trade direction (Long / Short) · click to change in OHLCV popup">${intent.toUpperCase()}</button>
    <button class="tag stat-tag trade-pill ${gainCls}" type="button" id="study-gain-pill" title="${intent === 'short' ? 'Move = (Low − Open) / Open · raw signed drop · negative = short profit · click to edit OHLCV' : 'Move = (High − Open) / Open · raw signed rise · positive = long profit · click to edit OHLCV'}">Move <span id="study-gain-val">${fmtMetric(initGain)}</span></button>
    <button class="tag stat-tag trade-pill ${stopCls}" type="button" id="study-stop-pill" title="${intent === 'short' ? 'Stop = (High − Open) / Open · raw signed rise · positive = short drawdown · click to edit OHLCV' : 'Stop = (Low − Open) / Open · raw signed drop · negative = long drawdown · click to edit OHLCV'}">Stop <span id="study-stop-val">${fmtMetric(initStop)}</span></button>`;
  // Day-1 badge if applicable (from snapshot's _dayLabel — saved at the time the study was added)
  const dayChip = (study.snapshot?._dayLabel === 'day1') ? `<span class="day-badge day1">day1</span>` : '';
  // Catalyst row from the snapshot — if user has saved a custom catalyst override, prefer it
  const cat = (study.catalyst != null && study.catalyst !== '') ? study.catalyst : (s.catalyst || '');
  // News detail: editable card. User override (`study.newsDetail`) wins over snapshot.newsDetail.
  // Body is contenteditable so the user can fix/embellish the AI-fetched text inline. Stored as
  // HTML (innerHTML) so paragraph breaks survive. The section sits inside a sectionCard so it
  // gets the same X-to-hide / right-click-to-restore treatment as the others. Empty body shows
  // a placeholder prompt — useful for manually-created placeholder studies where /SIPs has
  // not yet filled in newsDetail.
  const userNews = (study.newsDetail != null) ? study.newsDetail : null;
  const snapNews = s.newsDetail || '';
  // Source-link footer — read from study.snapshot.sources (preferred, per the schema
  // populated by /SIPs Phase 7 + /update-studies Phase 4). Falls back to s.sources if the
  // study was hydrated from a per-day data.json blob that put sources on the stock object.
  const newsSources = (study.snapshot && Array.isArray(study.snapshot.sources)) ? study.snapshot.sources
                    : (Array.isArray(s.sources) ? s.sources : null);
  const sourcesFooter = renderNewsSources(newsSources);
  const newsContent = ((userNews != null && userNews !== '') ? userNews
                    : snapNews ? mdNewsToHtml(snapNews)
                    : cat ? `<p>${escapeHtml(cat)}</p>`
                    : '') + sourcesFooter;
  const newsPlaceholder = 'Add catalyst notes, news headlines, or analyst commentary…';
  // Forward YoY block — copies the renderStock pattern exactly so the Copy button works.
  // If the user has edited the MS table (customChart present), regenerate the YoY text from
  // those custom arrays. Otherwise fall back to the snapshot's pre-baked yoyBlock from Python.
  const _customChart = study.customChart || null;
  const _initialYoyTxt = _customChart
    ? buildYoyBlockText(_customChart)
    : (s.tv && s.tv.yoyBlock) || '';
  const yoyHtml = _initialYoyTxt
    ? `<div class="yoy-block" id="yoy-${sym}" data-raw="${escapeHtml(_initialYoyTxt)}"><button class="copy-btn yoy-copy-inside" data-copy-target="yoy-${sym}">Copy</button>${colorizeYoyBlock(_initialYoyTxt)}</div>`
    : '';

  // Helper: render a section card with an X button. Sections can be hidden via the X then
  // re-added via right-click context menu.
  const sectionCard = (id, titleHtml, bodyHtml) => sectionShown(id)
    ? `<div class="stock-card study-section" data-section="${id}"><button class="section-x" type="button" data-section="${id}" title="Hide section (right-click anywhere to restore)">&times;</button>${titleHtml}${bodyHtml}</div>`
    : '';

  // Display price — user override (study.price) wins over snapshot.last.
  const displayPrice = (study.price != null) ? study.price : s.last;
  // Display volume — user override (study.ohlcv.volume) wins over snapshot.volume.
  const displayVol = (study.ohlcv?.volume != null) ? study.ohlcv.volume : s.volume;
  // Placeholder badge — kept in the schema (snapshot._placeholder) so build_dashboard.py
  // can still detect it for auto-fill on next /SIPs run, but no longer rendered in the UI.
  // The user found it visual noise and it didn't enable any action they couldn't take anyway.
  const placeholderBadge = '';

  // Build the date-pill + chip + popup as separate strings so the popup can live OUTSIDE
  // the breadcrumb <span> (a <div> inside a <span> is invalid HTML — browsers auto-correct
  // by closing the span early, which broke the popup positioning + click behavior).
  const breadcrumbParts = (() => {
    // Date the breadcrumb pill shows: prefer the explicit ohlcv.date (trading day), then
    // fall back to snapshot.scanDate (the day this research was about), THEN savedAt as
    // last resort. Previously skipped scanDate and went straight to savedAt, which made
    // studies added via search show today's date instead of the historical scan day.
    const od = (study.ohlcv && study.ohlcv.date) ? study.ohlcv.date : '';
    const scan = (study.snapshot && study.snapshot.scanDate) ? study.snapshot.scanDate : '';
    const sd = od || scan || (study.savedAt || '').slice(0, 10);
    const title = `Click to change the trading-day date. Switching to a previously-researched date restores its saved data; switching to a new date creates a blank slot for /update-studies to fill.`;
    const dates = listResearchedDates(study);
    const chipHtml = (dates.length >= 1) ? `<button class="research-dates-chip" id="research-dates-chip" type="button"
              title="${dates.length} researched dates — click to switch"
              aria-haspopup="true" aria-expanded="false">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="width:11px;height:11px"><rect x="3" y="4" width="18" height="18" rx="2"></rect><line x1="16" y1="2" x2="16" y2="6"></line><line x1="8" y1="2" x2="8" y2="6"></line><line x1="3" y1="10" x2="21" y2="10"></line></svg>
        <span id="research-dates-count">${dates.length}</span>
      </button>` : '';
    const popupHtml = (dates.length >= 1) ? `<div class="research-dates-popup" id="research-dates-popup" role="menu" aria-hidden="true">
        ${dates.map(d => {
          const slot = study.datedSnapshots[d] || {};
          const has = hasResearchData(slot);
          const isActive = (d === sd);
          const cat = (slot.snapshot?.catalyst || '').slice(0, 60);
          return `<div class="research-date-row ${isActive ? 'active' : ''}">
                    <button class="research-date-item ${has ? '' : 'blank'}"
                            data-date="${d}" type="button" role="menuitem">
                      <span class="rd-date">${d}</span>
                      ${has ? `<span class="rd-preview">${escapeHtml(cat)}</span>` : '<span class="rd-preview rd-blank">— blank —</span>'}
                    </button>
                    <button class="research-date-del" data-date="${d}" type="button" title="Delete ${d}'s research" aria-label="Delete ${d}">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="width:13px;height:13px"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"></path><path d="M10 11v6M14 11v6"></path></svg>
                    </button>
                  </div>`;
        }).join('')}
      </div>` : '';
    // Date pill button — calendar icon + ISO date label. Clicking opens our custom
    // .study-detail-cal-popup (rendered as a sibling of the breadcrumb below).
    const dateBtnHtml = sd ? `<button class="study-detail-date-btn" id="study-detail-date-btn" type="button" aria-haspopup="dialog" aria-expanded="false" title="${title}">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2"></rect><line x1="16" y1="2" x2="16" y2="6"></line><line x1="8" y1="2" x2="8" y2="6"></line><line x1="3" y1="10" x2="21" y2="10"></line></svg>
        <span>${sd}</span>
      </button>` : '';
    const datePill = sd ? `&nbsp;·&nbsp;${dateBtnHtml}${chipHtml}` : '';
    // The calendar popup container — rendered as a sibling of the breadcrumb div (NOT
    // inside the span, same fix as the research-dates popup) so its position: fixed
    // escapes the breadcrumb's stacking context cleanly.
    const calPopupHtml = sd ? `<div class="study-detail-cal-popup" id="study-detail-cal-popup" role="dialog" aria-hidden="true"></div>` : '';
    return { datePill, popupHtml, calPopupHtml };
  })();

  // Build prev/next nav across the user's CURRENT studies view (same sort +
  // filter as the My Studies list), so navigating ◀/▶ walks them in the
  // order they're shown on the list page.
  const _studyNavList = sortStudies(loadStudies().filter(studyMatchesFilter))
    .map(st => ({ id: st.id, label: st.symbol }));
  const _studyNavHtml = detailNavHtml('study', _studyNavList, id, 'Studies');
  app.innerHTML = `
    <div class="breadcrumb study-detail-breadcrumb">
      <span><a href="#/studies">← Studies</a> &nbsp;»&nbsp; <b>${sym}</b>${breadcrumbParts.datePill}</span>
      ${_studyNavHtml}
      <button class="study-delete-outer" id="study-delete" type="button" title="Delete this study">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <polyline points="3 6 5 6 21 6"></polyline>
          <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"></path>
          <path d="M10 11v6M14 11v6"></path>
          <path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"></path>
        </svg>
        <span>Delete study</span>
      </button>
    </div>
    ${breadcrumbParts.popupHtml}
    ${breadcrumbParts.calPopupHtml}
    <div class="stock-header" style="position:relative">
      <div class="sym-big">${sym}${dayChip}${placeholderBadge}</div>
      <div>
        <div class="name">${escapeHtml(s.name || '')}</div>
        <div class="stock-header-tags">${sessTags} ${typeTag}</div>
        ${headerShortPills ? `<div class="stock-header-tags stock-header-short">${headerShortPills}</div>` : ''}
        ${headerSurpPills  ? `<div class="stock-header-tags stock-header-surp">${headerSurpPills}</div>`   : ''}
        <div class="stock-header-tags stock-header-trade">${tradePills}</div>
      </div>
      <div style="margin-left:auto;text-align:right">
        <div class="price price-editable" id="study-price-cell" title="Click to edit price"><span class="price-text">${fmtPrice(displayPrice)}</span></div>
        <div class="chg-readout" id="study-chg-readout">
          <span class="chg-cell gap-cell ${cls(gapPct)}" title="${derivedGap != null ? 'Gap % derived from OHLCV: (Open − Prev close) / Prev close · 100. Refreshed by /update-studies.' : 'Gap % at scan time (pre/post-market). Fill OHLCV to switch to the official regular-session opening gap.'}"><span class="chg-label">gap</span> <span class="gap-pct">${fmtPct(gapPct)}</span></span>
          <span class="chg-cell move-cell ${cls(initGain)}" title="Day's move % from open — raw price change at the favourable extreme. ${intent === 'short' ? '(Low − Open) / Open · negative = drop = short profit.' : '(High − Open) / Open · positive = rise = long profit.'}"><span class="chg-label">move</span> <span class="move-pct">${fmtPct(initGain)}</span></span>
          <span class="chg-cell day-cell ${cls(_derivedChg)}" title="Day's % change — (Close − Prev close) / Prev close · 100. Filled by /update-studies once both fields are present."><span class="chg-label">day</span> <span class="day-pct">${fmtPct(_derivedChg)}</span></span>
        </div>
        <div class="vol-readout"><span class="vol-label">vol</span> <span class="vol-editable" id="study-vol-cell" title="Click to edit volume (linked to OHLCV)"><span class="vol-text">${fmtVol(displayVol)}</span></span></div>
      </div>
    </div>
    ${sectionCard('news_detail',
      `<h3>新聞詳情 <span class="label-en">News Detail · click body to edit</span></h3>`,
      `<div class="news-detail-edit" id="study-news-detail" contenteditable="${STATE.sidecar.available ? 'true' : 'false'}" data-placeholder="${newsPlaceholder}">${newsContent}</div>`)}
    <div class="chart-wrap study-charts-wrap" id="study-chart-wrap">
      ${sectionCard('eps_chart', `<h3>EPS Quarterly <span class="label-en">Reported vs Estimate</span></h3>`, `<div id="study-eps-chart-host"></div>`)}
      ${sectionCard('rev_chart', `<h3>Revenue Quarterly <span class="label-en">Reported vs Estimate</span></h3>`, `<div id="study-rev-chart-host"></div>`)}
    </div>
    ${sectionCard('ms_table', `<h3>季度 EPS / Sales <span class="label-en">Reported + Estimate · click any value to edit</span></h3>`,
      `<div class="quarter-switcher-row">
         <span class="qs-label">Focus quarter:</span>
         <select class="qs-select" id="study-quarter-select"></select>
       </div>
       <div id="study-ms-host"></div>`)}
    ${sectionCard('yoy_block', `<h3>Forward YoY <span class="label-en">TradingView FQ — EPS YoY / Rev YoY</span></h3>`, yoyHtml || '<div style="color:var(--stone)">No TradingView quarterly estimate data</div>')}
    ${sectionCard('price_chart', `<h3>股價走勢 <span class="label-en">Price · 6M Daily (anchored on study date)</span></h3>`, `<div id="study-candle-chart-host" class="candle-chart-host"></div>`)}
    ${sectionCard('notes', `<h3>Notes <span class="label-en">paste images (Ctrl+V) or drag-drop · Ctrl+Z to undo</span></h3>`, `<div class="study-notes-rich" id="study-notes" contenteditable="${STATE.sidecar.available ? 'true' : 'false'}" data-placeholder="${t('studies-note-placeholder')}">${notesHtml}</div>`)}
  `;

  // ── Chart + MS-table render helpers (recompute when customChart changes) ──
  function activeChart() {
    return loadStudies().find(st => st.id === id)?.customChart || baseChart;
  }
  // Focus quarter — user-selected anchor that drives bar-chart highlighting, MS-table window,
  // and Forward YoY anchor. Default = customChart.latest_idx (which == baseChart.latest_idx
  // unless the user has edited it). Set via the quarter-select dropdown OR auto-set when the
  // user changes OHLCV.date.
  function activeFocusIdx() {
    const cur = loadStudies().find(st => st.id === id);
    if (cur?.focusQuarterIdx != null) return cur.focusQuarterIdx;
    return (cur?.customChart?.latest_idx ?? baseChart?.latest_idx) ?? 0;
  }
  // Populate the quarter-select dropdown from chart.quarters.
  function refreshQuarterSelect() {
    const sel = document.getElementById('study-quarter-select');
    const c = activeChart();
    if (!sel || !c || !c.quarters) return;
    const cur = activeFocusIdx();
    sel.innerHTML = c.quarters.map((q, i) => `<option value="${i}" ${i === cur ? 'selected' : ''}>${q}</option>`).join('');
  }
  function renderAllCharts() {
    const c = activeChart();
    if (!c) return;
    const fi = activeFocusIdx();
    const eps = document.getElementById('study-eps-chart-host');
    const rev = document.getElementById('study-rev-chart-host');
    if (eps) eps.innerHTML = svgBarChart(c.quarters, c.eps_reported, c.eps_estimate, fi, false);
    if (rev) rev.innerHTML = svgBarChart(c.quarters, c.rev_reported_M, c.rev_estimate_M, fi, true);
    const ms = document.getElementById('study-ms-host');
    if (ms) ms.innerHTML = renderEditableMsTable(c, sym, fi, { latestReportDate: study.snapshot?.tv?.latestReportDate });
    const msRoot = document.getElementById('study-ms-host');
    recomputeMsComputedCells(c, msRoot);
    bindMsTableEditors();
    refreshQuarterSelect();
  }
  // ── 股價走勢 candle chart ──
  // Anchor on the study's effective date (ohlcv.date → snapshot.scanDate → today).
  // Display window = [anchor - 4mo, min(today, anchor + 2mo)] (~6 months); data
  // extends to [anchor - 10mo, anchor + 2mo] (~1 year) so the user can scroll back
  // beyond the default view. News markers are loaded from buildNewsHistory + the
  // study's own datedSnapshots so per-date research is clickable on the chart.
  (function renderStudyCandleChart() {
    const chartHost = document.getElementById('study-candle-chart-host');
    if (!chartHost) return;
    const symBars = STATE.candles?.[sym];
    if (!symBars || symBars.length < 2) {
      chartHost.innerHTML = '<div style="padding:20px;color:var(--mute);text-align:center;font-size:13px">沒有歷史 K 線資料（下次跑 /SIPs 會自動抓）</div>';
      return;
    }
    const anchor = (study.ohlcv && study.ohlcv.date) || study.snapshot?.scanDate || new Date().toISOString().slice(0,10);
    // First-pass render with no news markers (instant).
    renderCandleChartFull(chartHost, symBars, { sym, anchorDate: anchor, newsHistory: {} });
    // Async: load news history (cross-scan archive + this study's datedSnapshots),
    // then re-render with markers.
    buildNewsHistory(sym).then(hist => {
      const newsMap = {};
      (hist || []).forEach(h => {
        if (h.detail || h.title) {
          newsMap[h.date] = { detail: h.detail || h.title, title: h.title,
                              sourceType: 'scan', sourceLink: '#/' + h.date + '/stock/' + sym };
        }
      });
      // Study-only dates (research saved manually for dates not in the scan archive)
      const ds = study.datedSnapshots || {};
      Object.entries(ds).forEach(([date, slot]) => {
        const sn = slot && slot.snapshot;
        const news = sn && (sn.newsDetail || sn.catalyst);
        if (!news || newsMap[date]) return;
        newsMap[date] = { detail: news, title: sn.catalyst || '',
                          sourceType: 'study', sourceLink: '#/study/' + id };
      });
      renderCandleChartFull(chartHost, symBars, { sym, anchorDate: anchor, newsHistory: newsMap });
    });
  })();
  // Editable MS table input listeners — write back into the right array slot of customChart,
  // then re-recompute the dependent YoY/Surp cells + re-render the bar charts.
  function bindMsTableEditors() {
    document.querySelectorAll('.ms-cell-input').forEach(inp => {
      inp.addEventListener('input', () => {
        const cur = loadStudies().find(st => st.id === id);
        if (!cur) return;
        // Lazy-clone the chart so the original snapshot stays untouched
        const c = cur.customChart ? { ...cur.customChart,
          eps_reported: [...(cur.customChart.eps_reported || baseChart.eps_reported)],
          eps_estimate: [...(cur.customChart.eps_estimate || baseChart.eps_estimate)],
          rev_reported_M: [...(cur.customChart.rev_reported_M || baseChart.rev_reported_M)],
          rev_estimate_M: [...(cur.customChart.rev_estimate_M || baseChart.rev_estimate_M)]
        } : {
          quarters: [...baseChart.quarters],
          eps_reported: [...baseChart.eps_reported],
          eps_estimate: [...baseChart.eps_estimate],
          rev_reported_M: [...baseChart.rev_reported_M],
          rev_estimate_M: [...baseChart.rev_estimate_M],
          latest_idx: baseChart.latest_idx,
        };
        const qi = parseInt(inp.dataset.qi, 10);
        const isRep = inp.dataset.isrep === '1';
        // data-scale is the storage-unit multiplier: 1 for $M (or EPS), 1000 for $B.
        // The user types in the displayed unit (e.g. "10.27" when row is $B); we multiply
        // back to millions before persisting so YoY/Surprise/charts all stay in storage unit.
        const scale = parseFloat(inp.dataset.scale || '1') || 1;
        const raw = inp.value === '' ? null : parseFloat(inp.value);
        const v = (raw != null && !isNaN(raw)) ? raw * scale : null;
        if (inp.dataset.row === 'eps') { (isRep ? c.eps_reported : c.eps_estimate)[qi] = v; }
        else                            { (isRep ? c.rev_reported_M : c.rev_estimate_M)[qi] = v; }
        updateStudy(id,{ customChart: c });
        // Re-render bar charts immediately + update computed cells (use focus quarter, not raw latest_idx)
        const fi = activeFocusIdx();
        const epsHost = document.getElementById('study-eps-chart-host');
        const revHost = document.getElementById('study-rev-chart-host');
        if (epsHost) epsHost.innerHTML = svgBarChart(c.quarters, c.eps_reported, c.eps_estimate, fi, false);
        if (revHost) revHost.innerHTML = svgBarChart(c.quarters, c.rev_reported_M, c.rev_estimate_M, fi, true);
        recomputeMsComputedCells(c, document.getElementById('study-ms-host'));
        refreshYoyBlock(c);
      });
    });
  }
  // Re-paint the Forward YoY card from a (possibly customized) chart object so it stays
  // in sync with MS-table edits AND the focus-quarter selection. Uses buildYoyBlockText
  // (JS twin of parse_tv.yoy) — anchored at focusQuarterIdx so the user can compare YoY
  // around any historical reported quarter, not just the most-recent.
  function refreshYoyBlock(chart) {
    const host = document.getElementById(`yoy-${sym}`);
    if (!host) return;
    const fi = activeFocusIdx();
    const txt = buildYoyBlockText(chart, fi);
    const copyBtnHtml = `<button class="copy-btn yoy-copy-inside" data-copy-target="yoy-${sym}">Copy</button>`;
    if (!txt) {
      host.innerHTML = copyBtnHtml + '<span class="nm">No quarterly data</span>';
      host.removeAttribute('data-raw');
      return;
    }
    host.setAttribute('data-raw', txt);
    host.innerHTML = copyBtnHtml + colorizeYoyBlock(txt);
    // Re-bind the freshly-inserted Copy button to the global click handler
    host.querySelector('.copy-btn')?.addEventListener('click', async (e) => {
      e.preventDefault();
      const tgt = document.getElementById(`yoy-${sym}`);
      const text = tgt?.dataset.raw || tgt?.textContent || '';
      try { await navigator.clipboard.writeText(text); }
      catch { const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove(); }
      const btn = e.currentTarget;
      btn.textContent = 'Copied!'; btn.classList.add('copied');
      setTimeout(() => { btn.textContent = 'Copy'; btn.classList.remove('copied'); }, 1200);
    });
  }
  renderAllCharts();

  // ── Quarter-select dropdown: user picks an anchor quarter to focus on ──
  document.getElementById('study-quarter-select')?.addEventListener('change', e => {
    const newIdx = parseInt(e.target.value, 10);
    if (Number.isInteger(newIdx)) {
      updateStudy(id,{ focusQuarterIdx: newIdx });
      renderAllCharts();
      refreshYoyBlock(activeChart());
    }
  });

  // ── Top-of-page date pill: change the study's active date ──
  // Archive/restore model: every study carries a datedSnapshots map keyed by ISO date.
  // The flat study.snapshot + study.ohlcv mirror datedSnapshots[currentDate]. Switching
  // the date pill:
  //   1. Saves the current view (with any pending edits) to datedSnapshots[oldDate]
  //   2. If datedSnapshots[newDate] EXISTS → restore it (user gets back their previous
  //      research on this ticker for that date — catalyst, news, TV, OHLCV all intact)
  //   3. If datedSnapshots[newDate] is NEW → create a blank placeholder slot so the
  //      next /update-studies run pulls fresh data for the new date
  //
  // This lets a single CRCL study hold multiple dated catalysts: research 5/15, switch
  // to 4/30 (blank → /update-studies fills it), switch back to 5/15 → original 5/15
  // catalyst + news returns. No re-entry needed.
  //
  // Study-level fields (notes, tags, customTypes, conviction, target/stop, intent,
  // price, screenshots) are NOT date-bound and persist across all dates.
  //
  // Extracted into a function so the custom calendar popup AND the research-dates chip
  // popup AND any other caller can trigger the same flow. Previously was inlined as the
  // native input.change handler.
  function applyStudyDateChange(newDate) {
    if (!newDate) return;
    const cur = loadStudies().find(st => st.id === id);
    if (!cur) return;
    migrateStudyToDated(cur);   // defensive — ensures datedSnapshots exists before we touch it
    const oldDate = cur.ohlcv?.date || '';
    if (newDate === oldDate) return;
    // STEP 1: archive the current view to datedSnapshots[oldDate] BEFORE swapping —
    // but ONLY if it has real research data. Empty placeholders shouldn't pollute the
    // archive (otherwise cycling through dates would record each visit even when blank).
    // The full date-bound slot is archived: snapshot, ohlcv, hiddenSections, notes,
    // customTypes, customChart, focusQuarterIdx — so the new date is a clean swap.
    const dated = { ...(cur.datedSnapshots || {}) };
    if (oldDate && /^\d{4}-\d{2}-\d{2}$/.test(oldDate)) {
      const oldSlot = buildDatedSlot(cur);
      if (hasResearchData(oldSlot)) {
        dated[oldDate] = oldSlot;
      } else {
        delete dated[oldDate];
      }
    }
    // STEP 2 or 3: does newDate have research already?
    const existing = dated[newDate];
    let patch;
    if (existing && hasResearchData(existing)) {
      // RESTORE — bring back the full per-date context exactly as the user left it.
      patch = {
        datedSnapshots: dated,
        snapshot: { ...(existing.snapshot || {}) },
        ohlcv: { ...(existing.ohlcv || {}) },
        hiddenSections: [...(existing.hiddenSections || [])],
        notes: existing.notes || '',
        customTypes: [...(existing.customTypes || [])],
        customChart: existing.customChart ? { ...existing.customChart } : null,
        focusQuarterIdx: (existing.focusQuarterIdx != null) ? existing.focusQuarterIdx : null,
        newsDetail: existing.newsDetail || null,
      };
    } else {
      // NEW DATE — blank placeholder so /update-studies + /SIPs fill it on next run.
      // Identity fields (name, type) come from the existing snapshot since the ticker
      // identity is stable across dates.
      const oldSnap = cur.snapshot || {};
      const blankSnapshot = {
        name: oldSnap.name || '',
        type: oldSnap.type || '?',
        catalyst: '',
        newsDetail: '',
        sources: null,
        tv: null,
        sessions: [],
        chgPct: null,
        last: null,
        publishedAt: null,
        publishedTimezone: null,
        scanDate: newDate,
        _placeholder: true,
        _newsFetched: false,
      };
      const blankOhlcv = { date: newDate, open: null, high: null, low: null, close: null, prev_close: null, volume: null };
      delete dated[newDate];   // don't seed blank placeholder into archive
      patch = {
        datedSnapshots: dated,
        snapshot: blankSnapshot,
        ohlcv: blankOhlcv,
        // Each date gets a fresh layout: data-dependent sections collapse since they'd
        // render empty "No data" cards. Notes section is visible by default for new dates.
        hiddenSections: ['eps_chart', 'rev_chart', 'ms_table', 'yoy_block'],
        notes: '',           // notes are date-bound now — fresh date starts with empty notes
        // customTypes are date-bound. Default to ['earnings'] on a fresh date — most
        // study work centers around earnings catalysts, and /update-studies relies on
        // the earnings tag to trigger the TV scrape on the next refresh. User can
        // remove the tag if the new date is actually an M&A / FDA / contract event.
        customTypes: ['earnings'],
        customChart: null,
        focusQuarterIdx: null,
        newsDetail: null,    // user's HTML newsDetail override is date-bound too — clear on fresh date
      };
    }
    updateStudy(id, patch);
    renderStudyDetail(id);
  }

  // ── Custom calendar popup: toggle on date-pill click ──
  // Replaces the native <input type=date> to eliminate the OS-themed black flash and to
  // give us full control over styling. Calendar reuses .cal-grid / .cal-day from the
  // topbar calendar but allows ANY date (the topbar calendar restricts to scan dates).
  const dateBtn = document.getElementById('study-detail-date-btn');
  const datePop = document.getElementById('study-detail-cal-popup');
  if (dateBtn && datePop) {
    let __studyCalMonth = null;
    const openDatePopup = () => {
      const live = loadStudies().find(st => st.id === id) || {};
      const cur = (live.ohlcv && live.ohlcv.date) || (live.snapshot && live.snapshot.scanDate) || '';
      const refDate = (cur && /^\d{4}-\d{2}-\d{2}$/.test(cur)) ? new Date(cur + 'T00:00:00') : new Date();
      __studyCalMonth = { year: refDate.getFullYear(), month: refDate.getMonth() };
      renderStudyCalendar();
      datePop.classList.add('open');
      dateBtn.classList.add('open');
      dateBtn.setAttribute('aria-expanded', 'true');
      const r = dateBtn.getBoundingClientRect();
      datePop.style.left = r.left + 'px';
      datePop.style.top  = (r.bottom + 6) + 'px';
    };
    const closeDatePopup = () => {
      datePop.classList.remove('open');
      dateBtn.classList.remove('open');
      dateBtn.setAttribute('aria-expanded', 'false');
    };
    function renderStudyCalendar() {
      const { year, month } = __studyCalMonth;
      const monthNames = ['January','February','March','April','May','June','July','August','September','October','November','December'];
      const dowNames = ['Su','Mo','Tu','We','Th','Fr','Sa'];
      const firstDay = new Date(year, month, 1);
      const lastDay = new Date(year, month + 1, 0);
      const startWeekday = firstDay.getDay();
      const daysInMonth = lastDay.getDate();
      const live = loadStudies().find(st => st.id === id) || {};
      const activeIso = (live.ohlcv && live.ohlcv.date) || '';
      const researchedSet = new Set(listResearchedDates(live));
      const todayIso = new Date().toISOString().slice(0,10);
      let html = `<div class="cal-header"><button class="cal-nav-btn" type="button" data-nav="prev" aria-label="Previous month">‹</button><div class="month-label">${monthNames[month]} ${year}</div><button class="cal-nav-btn" type="button" data-nav="next" aria-label="Next month">›</button></div><div class="cal-grid">`;
      // Sa (idx 6) + Su (idx 0) headers get the .weekend class so they render grayed.
      dowNames.forEach((d, i) => html += `<div class="cal-dow${(i === 0 || i === 6) ? ' weekend' : ''}">${d}</div>`);
      for (let i = 0; i < startWeekday; i++) {
        const prevDate = new Date(year, month, -startWeekday + i + 1);
        html += `<button class="cal-day outside" type="button" disabled>${prevDate.getDate()}</button>`;
      }
      for (let day = 1; day <= daysInMonth; day++) {
        const iso = `${year}-${String(month + 1).padStart(2,'0')}-${String(day).padStart(2,'0')}`;
        const isResearched = researchedSet.has(iso);
        const isActive = iso === activeIso;
        const isToday = iso === todayIso;
        const isFuture = iso > todayIso;
        const dow = new Date(year, month, day).getDay();
        const isWeekend = (dow === 0 || dow === 6);
        const classes = ['cal-day'];
        if (isActive) classes.push('active');
        else if (isWeekend) classes.push('weekend');
        else if (isResearched) classes.push('has-data');
        if (isToday && !isActive) classes.push('today');
        if (isFuture && !isActive) classes.push('future');
        // Weekends disabled (US market closed).
        const disabled = isWeekend;
        html += `<button class="${classes.join(' ')}" type="button" data-iso="${iso}" ${disabled ? 'disabled' : ''}>${day}</button>`;
      }
      html += '</div>';
      datePop.innerHTML = html;
      datePop.querySelectorAll('.cal-nav-btn').forEach(b => {
        b.addEventListener('click', evt => {
          evt.stopPropagation();
          const dir = b.dataset.nav;
          if (dir === 'prev') {
            __studyCalMonth.month--;
            if (__studyCalMonth.month < 0) { __studyCalMonth.month = 11; __studyCalMonth.year--; }
          } else {
            __studyCalMonth.month++;
            if (__studyCalMonth.month > 11) { __studyCalMonth.month = 0; __studyCalMonth.year++; }
          }
          renderStudyCalendar();
        });
      });
      datePop.querySelectorAll('.cal-day:not(.outside)').forEach(b => {
        b.addEventListener('click', evt => {
          evt.stopPropagation();
          const iso = b.dataset.iso;
          if (!iso) return;
          closeDatePopup();
          applyStudyDateChange(iso);
        });
      });
    }
    dateBtn.addEventListener('click', evt => {
      evt.stopPropagation();
      if (datePop.classList.contains('open')) { closeDatePopup(); return; }
      // Close the research-dates popup if it's open — only one breadcrumb popup visible
      // at a time. Same mutual-close pattern as the studies-toolbar Filter / Sort buttons.
      const chipPop = document.getElementById('research-dates-popup');
      const chipBtnEl = document.getElementById('research-dates-chip');
      if (chipPop?.classList.contains('open')) {
        chipPop.classList.remove('open');
        chipBtnEl?.setAttribute('aria-expanded', 'false');
      }
      openDatePopup();
    });
    document.addEventListener('click', evt => {
      if (!datePop.classList.contains('open')) return;
      if (datePop.contains(evt.target) || dateBtn.contains(evt.target)) return;
      closeDatePopup();
    });
    window.addEventListener('scroll', () => {
      if (datePop.classList.contains('open')) closeDatePopup();
    }, { passive: true });
  }

  // ── Research-dates chip: toggle the dates popup ──
  // Click chip to open list of all researched dates for this study. Click an item to
  // switch the active date — uses the same archive/restore flow as the date input so the
  // current view's edits get saved first, then the chosen date's snapshot is restored.
  // Rebuild the research-dates popup body in place — used by both the initial wiring AND
  // the live-update hook below. Re-binds item click handlers on each rebuild.
  function rebuildResearchDatesPopupItems() {
    const popup = document.getElementById('research-dates-popup');
    if (!popup) return;
    const updated = loadStudies().find(st => st.id === id);
    if (!updated) return;
    const dates = listResearchedDates(updated);
    const currentDate = (updated.ohlcv && updated.ohlcv.date) || '';
    popup.innerHTML = dates.map(d => {
      const slot = updated.datedSnapshots[d] || {};
      const isActive = (d === currentDate);
      const cat = (slot.snapshot?.catalyst || '').slice(0, 60);
      const has = hasResearchData(slot);
      return `<div class="research-date-row ${isActive ? 'active' : ''}">
                <button class="research-date-item ${has ? '' : 'blank'}"
                        data-date="${d}" type="button" role="menuitem">
                  <span class="rd-date">${d}</span>
                  ${has ? `<span class="rd-preview">${escapeHtml(cat)}</span>` : '<span class="rd-preview rd-blank">— blank —</span>'}
                </button>
                <button class="research-date-del" data-date="${d}" type="button" title="Delete ${d}'s research" aria-label="Delete ${d}">
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="width:13px;height:13px"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"></path><path d="M10 11v6M14 11v6"></path></svg>
                </button>
              </div>`;
    }).join('');
    // Re-bind item clicks (lost when we replaced innerHTML)
    popup.querySelectorAll('.research-date-item').forEach(item => {
      item.addEventListener('click', e => {
        e.stopPropagation();
        const d = item.dataset.date;
        if (!d) return;
        popup.classList.remove('open');
        document.getElementById('research-dates-chip')?.setAttribute('aria-expanded', 'false');
        // Direct call (no synthetic input.change event needed — input is gone, replaced
        // by the custom calendar popup which also calls applyStudyDateChange).
        applyStudyDateChange(d);
      });
    });
    // Re-bind delete-date clicks. Deletes immediately (no confirm dialog — that broke the
    // flow) and shows an Undo snackbar with a 10s grace period. Click Undo OR press Ctrl+Z
    // to restore. Uses the same showUndoSnackbar infra as "Delete study" / "Delete image".
    popup.querySelectorAll('.research-date-del').forEach(del => {
      del.addEventListener('click', async e => {
        e.stopPropagation();
        const d = del.dataset.date;
        if (!d) return;
        const cur2 = loadStudies().find(st => st.id === id);
        if (!cur2) return;
        // Capture the slot BEFORE deletion so Undo can restore it byte-for-byte.
        const deletedSlot = cur2.datedSnapshots?.[d] ? JSON.parse(JSON.stringify(cur2.datedSnapshots[d])) : null;
        const wasActive = (cur2.ohlcv?.date === d);
        // Also capture the pre-delete flat snapshot/ohlcv if we're about to switch away,
        // so undo can restore the entire view exactly.
        const preActive = wasActive ? {
          snapshot: JSON.parse(JSON.stringify(cur2.snapshot || {})),
          ohlcv: JSON.parse(JSON.stringify(cur2.ohlcv || {})),
          hiddenSections: [...(cur2.hiddenSections || [])],
          notes: cur2.notes || '',
          customTypes: [...(cur2.customTypes || [])],
          customChart: cur2.customChart ? JSON.parse(JSON.stringify(cur2.customChart)) : null,
          focusQuarterIdx: cur2.focusQuarterIdx ?? null,
          newsDetail: cur2.newsDetail ?? null,
        } : null;
        const dated = { ...(cur2.datedSnapshots || {}) };
        delete dated[d];
        if (wasActive) {
          const remaining = Object.keys(dated)
            .filter(k => /^\d{4}-\d{2}-\d{2}$/.test(k))
            .filter(k => hasResearchData(dated[k]))
            .sort().reverse();
          if (remaining.length > 0) {
            const target = remaining[0];
            const slot = dated[target];
            updateStudy(id, {
              datedSnapshots: dated,
              snapshot: { ...(slot.snapshot || {}) },
              ohlcv: { ...(slot.ohlcv || {}) },
              hiddenSections: [...(slot.hiddenSections || [])],
              notes: slot.notes || '',
              customTypes: [...(slot.customTypes || [])],
              customChart: slot.customChart ? { ...slot.customChart } : null,
              focusQuarterIdx: (slot.focusQuarterIdx != null) ? slot.focusQuarterIdx : null,
              newsDetail: slot.newsDetail || null,
            });
          } else {
            const oldSnap = cur2.snapshot || {};
            updateStudy(id, {
              datedSnapshots: dated,
              snapshot: { name: oldSnap.name || '', type: oldSnap.type || '?', catalyst: '',
                newsDetail: '', sources: null, tv: null, sessions: [], chgPct: null, last: null,
                publishedAt: null, publishedTimezone: null, scanDate: '', _placeholder: true, _newsFetched: false },
              ohlcv: { date: '', open: null, high: null, low: null, close: null, prev_close: null, volume: null },
              hiddenSections: ['eps_chart', 'rev_chart', 'ms_table', 'yoy_block'],
              notes: '', customTypes: [], customChart: null, focusQuarterIdx: null, newsDetail: null,
            });
          }
          renderStudyDetail(id);
        } else {
          updateStudy(id, { datedSnapshots: dated });
          rebuildResearchDatesPopupItems();
          const countEl = document.getElementById('research-dates-count');
          if (countEl) {
            const dates = listResearchedDates(loadStudies().find(st => st.id === id) || {});
            countEl.textContent = dates.length;
          }
        }
        // Undo handler — restore the deleted slot, plus the pre-active flat view if we
        // were on this date. Re-render so the UI reflects the restored state.
        const undoFn = async () => {
          const live = loadStudies().find(st => st.id === id);
          if (!live) return;
          const restoredDated = { ...(live.datedSnapshots || {}) };
          if (deletedSlot) restoredDated[d] = deletedSlot;
          if (preActive) {
            updateStudy(id, {
              datedSnapshots: restoredDated,
              snapshot: preActive.snapshot,
              ohlcv: preActive.ohlcv,
              hiddenSections: preActive.hiddenSections,
              notes: preActive.notes,
              customTypes: preActive.customTypes,
              customChart: preActive.customChart,
              focusQuarterIdx: preActive.focusQuarterIdx,
              newsDetail: preActive.newsDetail,
            });
            renderStudyDetail(id);
          } else {
            updateStudy(id, { datedSnapshots: restoredDated });
            rebuildResearchDatesPopupItems();
            const countEl = document.getElementById('research-dates-count');
            if (countEl) {
              const dates = listResearchedDates(loadStudies().find(st => st.id === id) || {});
              countEl.textContent = dates.length;
            }
          }
        };
        showUndoSnackbar(`Deleted ${d}`, undoFn);
        pushUndoStack(`Deleted ${d}`, undoFn);
      });
    });
  }

  // Refresh chip count + popup contents whenever updateStudy fires a data-changed event
  // for THIS study. AbortController scopes the listener to this render — it disposes
  // automatically when the user navigates away via hashchange, no leak.
  const chipUpdateCtrl = new AbortController();
  document.addEventListener('study-data-changed', evt => {
    if (evt.detail?.id !== id) return;
    const updated = loadStudies().find(st => st.id === id);
    if (!updated) return;
    const dates = listResearchedDates(updated);
    const countEl = document.getElementById('research-dates-count');
    const chipBtn = document.getElementById('research-dates-chip');
    if (countEl) countEl.textContent = dates.length;
    if (chipBtn) chipBtn.title = `${dates.length} researched dates — click to switch`;
    rebuildResearchDatesPopupItems();
  }, { signal: chipUpdateCtrl.signal });
  window.addEventListener('hashchange', () => chipUpdateCtrl.abort(), { once: true });

  const chipBtn = document.getElementById('research-dates-chip');
  const chipPopup = document.getElementById('research-dates-popup');
  if (chipBtn && chipPopup) {
    const closePopup = () => {
      chipPopup.classList.remove('open');
      chipBtn.setAttribute('aria-expanded', 'false');
    };
    chipBtn.addEventListener('click', e => {
      e.stopPropagation();
      const isOpen = chipPopup.classList.contains('open');
      if (isOpen) { closePopup(); return; }
      // Close the calendar date popup if it's open — mutual-close pattern matching the
      // date-button side. Only one breadcrumb popup visible at a time.
      const datePop = document.getElementById('study-detail-cal-popup');
      const dateBtnEl = document.getElementById('study-detail-date-btn');
      if (datePop?.classList.contains('open')) {
        datePop.classList.remove('open');
        dateBtnEl?.classList.remove('open');
        dateBtnEl?.setAttribute('aria-expanded', 'false');
      }
      // Position below chip using viewport coords (matches position:fixed in CSS so the
      // popup stays anchored even when the topbar's stacking context would otherwise
      // trap an absolutely-positioned child).
      const r = chipBtn.getBoundingClientRect();
      chipPopup.style.left = r.left + 'px';
      chipPopup.style.top  = (r.bottom + 6) + 'px';
      chipPopup.classList.add('open');
      chipBtn.setAttribute('aria-expanded', 'true');
    });
    // Close on outside click (use document-level listener that lives as long as the popup
    // does — single shot was too brittle when other handlers re-rendered the page).
    const outsideHandler = (evt) => {
      if (!chipPopup.classList.contains('open')) return;
      if (chipPopup.contains(evt.target) || chipBtn.contains(evt.target)) return;
      closePopup();
    };
    document.addEventListener('click', outsideHandler);
    // Close on scroll — fixed-position popup would otherwise stay anchored to its viewport
    // coords while the underlying page scrolls away from the chip.
    window.addEventListener('scroll', () => {
      if (chipPopup.classList.contains('open')) closePopup();
    }, { passive: true });
    // Bind item-click + delete-button handlers via the consolidated rebuild helper.
    // That function is the single source of truth for the popup's interactive bindings.
    rebuildResearchDatesPopupItems();
  }

  // ── Editable Volume — linked to ohlcv.volume so OHLCV popup stays in sync ──
  const volCell = document.getElementById('study-vol-cell');
  volCell?.addEventListener('click', () => {
    if (!STATE.sidecar.available) return;
    if (volCell.querySelector('input')) return;
    const span = volCell.querySelector('.vol-text');
    const cur = (loadStudies().find(st => st.id === id)?.ohlcv?.volume);
    const seed = (cur != null) ? cur : s.volume;
    const inp = document.createElement('input');
    // Text input so we can accept "1.5M" / "1,500,000" / "1500000". Parser handles the rest.
    inp.type = 'text'; inp.inputMode = 'decimal';
    inp.className = 'vol-edit-input';
    inp.style.width = '110px';
    inp.value = fmtVolFull(seed);
    inp.placeholder = '1.5M / 1,500,000';
    span.style.display = 'none';
    volCell.appendChild(inp);
    inp.focus(); inp.select();
    let done = false;
    const finish = (cancel) => {
      if (done) return; done = true;
      if (!cancel) {
        const final = parseVolumeStr(inp.value);
        const ohlcv = loadStudies().find(st => st.id === id)?.ohlcv || {};
        updateStudy(id,{ ohlcv: { ...ohlcv, volume: final } });
        span.textContent = fmtVol(final);
      }
      span.style.display = '';
      inp.remove();
    };
    inp.addEventListener('blur', () => finish(false));
    inp.addEventListener('keydown', ev => {
      if (ev.key === 'Enter')  { ev.preventDefault(); finish(false); }
      if (ev.key === 'Escape') { ev.preventDefault(); finish(true); }
    });
  });

  // ── Catalyst-types multi-select (Notion-style) ──
  // One stable click listener on the persistent #catalyst-types-row container, using event
  // delegation. This way we never re-attach listeners — pill HTML inside the row can be
  // swapped via innerHTML and the row's click handler keeps firing correctly.
  // Re-render only updates the row's INNER html (pills + add button) — the outer container
  // and its listener remain attached.
  function renderCatalystInner(currentStudy) {
    const types = getStudyTypes(currentStudy);
    const pills = types.map((tt, ti) => {
      const cls = catalystTypeClass(tt);
      return `<span class="tag catalyst-type-pill ${cls}" data-type-idx="${ti}" data-action="edit-cat-type" title="Click to change type"><span class="pill-label">${escapeHtml(tt)}</span><button class="pill-x" type="button" data-action="remove-cat-type" data-type-idx="${ti}" title="Remove">&times;</button></span>`;
    }).join('');
    return pills + `<button class="catalyst-type-add" type="button" id="catalyst-type-add-btn" title="Add catalyst type">+ Add tag</button>`;
  }
  function reRenderCatalystRow() {
    const host = document.getElementById('catalyst-types-row');
    if (!host) return;
    host.innerHTML = renderCatalystInner(loadStudies().find(st => st.id === id) || study);
  }
  function wireCatalystRow() {
    const host = document.getElementById('catalyst-types-row');
    if (!host || host.__wired) return;
    host.__wired = true;
    host.addEventListener('click', e => {
      // Order matters: check most-specific first.
      const xBtn = e.target.closest('[data-action="remove-cat-type"]');
      if (xBtn) {
        e.preventDefault(); e.stopPropagation();
        const ti = parseInt(xBtn.dataset.typeIdx, 10);
        const cur = loadStudies().find(st => st.id === id);
        if (!cur) return;
        const types = getStudyTypes(cur).slice();
        types.splice(ti, 1);
        updateStudy(id, { customTypes: types });
        reRenderCatalystRow();
        return;
      }
      const addBtn = e.target.closest('#catalyst-type-add-btn');
      if (addBtn) {
        e.preventDefault(); e.stopPropagation();
        openCatalystPopup(addBtn, { mode: 'add' });
        return;
      }
      const editPill = e.target.closest('[data-action="edit-cat-type"]');
      if (editPill) {
        e.preventDefault(); e.stopPropagation();
        const ti = parseInt(editPill.dataset.typeIdx, 10);
        openCatalystPopup(editPill, { mode: 'swap', editIdx: ti });
        return;
      }
    });
  }
  // Notion-style picker popup. `opts.mode` is 'swap' (replace one pill) or 'add' (toggle).
  // Renders via position: fixed at the BODY level so it can't be clipped by any
  // ancestor stacking context (the bug where stock-card backgrounds covered it).
  function openCatalystPopup(anchor, opts = {}) {
    document.querySelector('.catalyst-type-popup')?.remove();
    const mode = opts.mode || 'add';
    const editIdx = (opts.editIdx != null) ? opts.editIdx : -1;
    const rect = anchor.getBoundingClientRect();
    const pop = document.createElement('div');
    pop.className = 'catalyst-type-popup';
    pop.style.position = 'fixed';
    pop.style.top = `${rect.bottom + 6}px`;
    pop.style.left = `${Math.min(rect.left, window.innerWidth - 260)}px`;
    pop.style.zIndex = '9999';
    // `selected` recomputed on every renderOptions call so the ✓ ticks track the actual
    // current store state (not a stale capture from popup-open time).
    // Option source = built-in presets + user-remembered custom types (from localStorage).
    // Custom types render with a small "forget" × so the user can clean up the dropdown
    // list without affecting any study that still uses the type.
    const renderOptions = (query) => {
      const cur = loadStudies().find(st => st.id === id);
      const selected = new Set(getStudyTypes(cur || study));
      const q = (query || '').toLowerCase().trim();
      const all = getAllCatalystOptions();
      const matches = all.filter(p => !q || p.label.toLowerCase().includes(q) || p.key.includes(q));
      const optHtml = matches.map(p => {
        const isSel = mode === 'add' && (selected.has(p.label) || selected.has(p.key));
        // Only CUSTOM tags get a delete-X. Built-in presets can't be removed from the
        // dropdown — they're the always-available baseline. Use the Reset button at the
        // bottom of the popup to wipe all customs back to defaults.
        const forgetX = p.isCustom
          ? `<button class="cat-forget-x" type="button" data-action="forget-custom" data-key="${escapeHtml(p.label)}" title="Forget this custom tag (undoable)">&times;</button>`
          : '';
        return `<div class="cat-option ${isSel ? 'selected' : ''}" data-key="${escapeHtml(p.label)}">
          <span class="tag catalyst-type-pill ${p.cls}" style="padding:1px 8px;font-size:11px;pointer-events:none">${escapeHtml(p.label)}</span>
          ${forgetX}
        </div>`;
      }).join('');
      const showCreate = q && !all.some(p => p.label.toLowerCase() === q || p.key === q);
      const createHtml = showCreate ? `<div class="cat-create" data-action="create" data-key="${escapeHtml(q)}">+ ${mode === 'swap' ? 'Set to' : 'Create'} "${escapeHtml(q)}"</div>` : '';
      return optHtml + createHtml;
    };
    const placeholder = (mode === 'swap') ? 'Change tag to…' : 'Search or create new…';
    pop.innerHTML = `
      <input class="cat-search" type="text" placeholder="${placeholder}" autocomplete="off">
      <div class="cat-options-host">${renderOptions('')}</div>
      <div class="cat-popup-foot">
        <button class="cat-reset" type="button" data-action="restore-customs" title="Bring back every custom tag you have ever created (from the archive)">↺ Restore deleted tags</button>
      </div>
    `;
    document.body.appendChild(pop);
    const inp = pop.querySelector('input.cat-search');
    const host = pop.querySelector('.cat-options-host');
    inp.focus();
    inp.addEventListener('input', () => { host.innerHTML = renderOptions(inp.value); });
    inp.addEventListener('keydown', e => { if (e.key === 'Escape') pop.remove(); });
    // Restore-deleted-tags button (popup footer) — pulls everything ever created from the
    // archive back into the active dropdown list. Lives outside `host` so it gets its own
    // listener. Undoable: snackbar Undo reverts to the active list as it was before clicking.
    pop.querySelector('[data-action="restore-customs"]')?.addEventListener('click', (e) => {
      e.preventDefault(); e.stopPropagation();
      const before  = loadCustomCatTypes();
      const archive = loadCustomCatArchive();
      // Compute net additions (archive minus already-active, case-insensitive).
      const activeLower = new Set(before.map(a => a.toLowerCase()));
      const newlyRestored = archive.filter(a => !activeLower.has(a.toLowerCase()));
      if (newlyRestored.length === 0) {
        const msg = archive.length === 0
          ? 'No custom tags to restore — none have been created yet (presets are always available).'
          : `Nothing to restore — all ${archive.length} archived custom tag${archive.length === 1 ? ' is' : 's are'} already in the dropdown.`;
        showUndoSnackbar(msg, () => {});
        return;
      }
      // Active list = before ∪ archive (dedup'd, archive order appended after current order)
      saveCustomCatTypes([...before, ...newlyRestored]);
      // Also clear the legacy hidden-presets list in case it was lingering from older builds.
      localStorage.removeItem(HIDDEN_CAT_PRESETS_KEY);
      host.innerHTML = renderOptions(inp.value);
      showUndoSnackbar(`Restored ${newlyRestored.length} custom tag${newlyRestored.length === 1 ? '' : 's'}: ${newlyRestored.slice(0, 3).map(escapeHtml).join(', ')}${newlyRestored.length > 3 ? `, +${newlyRestored.length - 3} more` : ''}`, () => {
        saveCustomCatTypes(before);
        const stillOpen = document.querySelector('.catalyst-type-popup .cat-options-host');
        if (stillOpen) stillOpen.innerHTML = renderOptions(inp.value);
      });
    });

    host.addEventListener('click', e => {
      // Forget X (custom tags only) — undoable via snackbar. Click stops here so it doesn't
      // bubble to the parent .cat-option (which would otherwise toggle/swap the tag).
      const forgetBtn = e.target.closest('[data-action="forget-custom"]');
      if (forgetBtn) {
        e.preventDefault(); e.stopPropagation();
        const removed = forgetBtn.dataset.key;
        forgetCustomCatType(removed);
        host.innerHTML = renderOptions(inp.value);
        showUndoSnackbar(`Forgot custom tag "${removed}"`, () => {
          rememberCustomCatType(removed);
          const stillOpen = document.querySelector('.catalyst-type-popup .cat-options-host');
          if (stillOpen) stillOpen.innerHTML = renderOptions(inp.value);
        });
        return;
      }
      const opt = e.target.closest('.cat-option, .cat-create');
      if (!opt) return;
      e.preventDefault(); e.stopPropagation();
      const key = opt.dataset.key;
      const isCreate = opt.dataset.action === 'create';
      // If this is a "+ Create new X" click, persist the new type to the global dropdown
      // remembered-list FIRST so it's available for future sessions (and this one).
      if (isCreate) rememberCustomCatType(key);
      const cur = loadStudies().find(st => st.id === id);
      if (!cur) return;
      const types = getStudyTypes(cur).slice();
      if (mode === 'swap' && editIdx >= 0 && editIdx < types.length) {
        // Swap mode — replace the clicked pill's value in place + close popup
        types[editIdx] = key;
        updateStudy(id, { customTypes: types });
        reRenderCatalystRow();
        pop.remove();
      } else {
        // Add mode — toggle preset/custom membership; "create new" always adds.
        const existingIdx = types.indexOf(key);
        if (!isCreate && existingIdx >= 0) {
          types.splice(existingIdx, 1);   // already present → toggle off
        } else if (!types.includes(key)) {
          types.push(key);                  // add new
        }
        updateStudy(id, { customTypes: types });
        reRenderCatalystRow();
        host.innerHTML = renderOptions(inp.value);
      }
    });
    setTimeout(() => {
      const onDocClick = (ev) => {
        if (!pop.contains(ev.target) && !anchor.contains(ev.target)) {
          pop.remove();
          document.removeEventListener('click', onDocClick);
        }
      };
      document.addEventListener('click', onDocClick);
    }, 0);
  }
  wireCatalystRow();

  // Refresh Gain / Stop trade pills (called from OHLCV popup on every keystroke)
  function refreshTradeMetrics() {
    const m = computeMetrics();
    const gainEl = document.getElementById('study-gain-val');
    const stopEl = document.getElementById('study-stop-val');
    const gainBtn = document.getElementById('study-gain-pill');
    const stopBtn = document.getElementById('study-stop-pill');
    if (gainEl) gainEl.textContent = fmtMetric(m.gain);
    if (stopEl) stopEl.textContent = fmtMetric(m.stop);
    if (gainBtn) gainBtn.className = `tag stat-tag trade-pill ${m.gain == null ? '' : (m.gain >= 0 ? 'pos' : 'neg')}`;
    if (stopBtn) stopBtn.className = `tag stat-tag trade-pill ${m.stop == null ? '' : (m.stop >= 0 ? 'pos' : 'neg')}`;
  }

  // Editable price — click swaps the readout for an <input>, blur/Enter commits, Esc cancels.
  // Stored as study.price (user override); fallback display order: study.price → s.last → "—".
  // Hosted (read-only) mode disables the click via CSS (.readonly-mode .price-editable { cursor: default }).
  const priceCell = document.getElementById('study-price-cell');
  priceCell?.addEventListener('click', () => {
    if (!STATE.sidecar.available) return;        // read-only
    if (priceCell.querySelector('input')) return; // already editing
    const span = priceCell.querySelector('.price-text');
    const cur = (loadStudies().find(st => st.id === id)?.price);
    const seed = (cur != null) ? cur : s.last;
    const inp = document.createElement('input');
    inp.type = 'number'; inp.step = '0.01'; inp.min = '0';
    inp.className = 'price-edit-input';
    inp.value = (seed != null) ? seed : '';
    inp.placeholder = '—';
    span.style.display = 'none';
    priceCell.appendChild(inp);
    inp.focus(); inp.select();
    let committed = false;
    const finish = (cancel) => {
      if (committed) return;
      committed = true;
      if (!cancel) {
        const raw = inp.value.trim();
        const v = (raw === '') ? null : parseFloat(raw);
        const final = (v != null && isFinite(v)) ? v : null;
        updateStudy(id,{ price: final });
        span.textContent = fmtPrice(final);
      }
      span.style.display = '';
      inp.remove();
    };
    inp.addEventListener('blur', () => finish(false));
    inp.addEventListener('keydown', ev => {
      if (ev.key === 'Enter')  { ev.preventDefault(); finish(false); }
      if (ev.key === 'Escape') { ev.preventDefault(); finish(true); }
    });
  });

  // Re-render the gap + move pair in the header — runs whenever OHLCV changes.
  // gap = snapshot.chgPct (static), move = intent-aware gain from OHLCV (recomputed live).
  function refreshChgReadout() {
    const cur = loadStudies().find(st => st.id === id);
    if (!cur) return;
    const { gain: liveGain } = computeMetrics();
    const derived = deriveDayChgPct(cur.ohlcv);
    // Live gap derivation — matches the static-render priority: derived from OHLCV when both
    // open + prev_close are present, otherwise fall back to snapshot.chgPct.
    const co = cur.ohlcv || {};
    const liveDerivedGap = (co.open != null && co.prev_close != null && co.prev_close !== 0)
      ? (co.open - co.prev_close) / co.prev_close * 100
      : null;
    const liveGap = (liveDerivedGap != null) ? liveDerivedGap : s.chgPct;
    const el = document.getElementById('study-chg-readout');
    if (el) {
      // Update gap-cell text + class
      const gapCell = el.querySelector('.gap-cell');
      const gapPctEl = el.querySelector('.gap-pct');
      if (gapCell && gapPctEl) {
        gapPctEl.textContent = fmtPct(liveGap);
        gapCell.className = `chg-cell gap-cell ${cls(liveGap)}`;
        gapCell.title = (liveDerivedGap != null)
          ? 'Gap % derived from OHLCV: (Open − Prev close) / Prev close · 100. Refreshed by /update-studies.'
          : 'Gap % at scan time (pre/post-market). Fill OHLCV to switch to the official regular-session opening gap.';
      }
      // Update move-cell text + class
      const moveCell = el.querySelector('.move-cell');
      const movePct  = el.querySelector('.move-pct');
      if (moveCell && movePct) {
        movePct.textContent = fmtPct(liveGain);
        moveCell.className = `chg-cell move-cell ${cls(liveGain)}`;
      }
      // Update day-cell text + class
      const dayCell = el.querySelector('.day-cell');
      const dayPctEl = el.querySelector('.day-pct');
      if (dayCell && dayPctEl) {
        dayPctEl.textContent = fmtPct(derived);
        dayCell.className = `chg-cell day-cell ${cls(derived)}`;
      }
    }
    // Day tag (sessTags row) — close-vs-prev_close derived chg. Hidden until both filled.
    const dayTagHost = document.querySelector('.stock-header .stock-header-tags');
    const existing = document.getElementById('study-day-tag');
    if (derived == null) {
      existing?.remove();
    } else if (existing) {
      existing.innerHTML = `DAY <span class="dot dot-${derived >= 0 ? 'up' : 'down'}"></span> ${fmtPctShort(derived)}`;
    } else if (dayTagHost) {
      dayTagHost.insertAdjacentHTML('afterbegin', renderDayTag(derived) + ' ');
    }
  }

  // ── OHLCV popup modal — opens when user clicks either trade metric chip ──
  function openOhlcvModal() {
    const curStudy = loadStudies().find(st => st.id === id);
    const cur = curStudy?.ohlcv || {};
    const curIntent = resolveStudyIntent(curStudy || study);
    const modal = document.createElement('div');
    modal.className = 'ohlcv-modal-overlay';
    modal.innerHTML = `
      <div class="ohlcv-modal" onclick="event.stopPropagation()">
        <div class="ohlcv-modal-head">
          <h3>OHLCV — ${sym}</h3>
          <button class="ohlcv-modal-close" type="button">&times;</button>
        </div>
        <div class="ohlcv-direction-row" title="Trade direction — flips the Gain/Stop column anchors">
          <span class="ohlcv-direction-label">Direction</span>
          <div class="ohlcv-direction-toggle">
            <button class="dir-btn ${curIntent === 'long'  ? 'active' : ''}" data-direction="long"  type="button">Long</button>
            <button class="dir-btn ${curIntent === 'short' ? 'active' : ''}" data-direction="short" type="button">Short</button>
          </div>
        </div>
        <div class="ohlcv-modal-body">
          <label class="study-ohlcv-field"><span>${t('ohlcv-date')}</span><input data-field="date" type="date" value="${cur.date || ''}"></label>
          <label class="study-ohlcv-field"><span>${t('ohlcv-open')}</span><input data-field="open" type="number" step="0.01" value="${cur.open ?? ''}" placeholder="—"></label>
          <label class="study-ohlcv-field"><span>${t('ohlcv-high')}</span><input data-field="high" type="number" step="0.01" value="${cur.high ?? ''}" placeholder="—"></label>
          <label class="study-ohlcv-field"><span>${t('ohlcv-low')}</span><input data-field="low" type="number" step="0.01" value="${cur.low ?? ''}" placeholder="—"></label>
          <label class="study-ohlcv-field"><span>${t('ohlcv-close')}</span><input data-field="close" type="number" step="0.01" value="${cur.close ?? ''}" placeholder="—"></label>
          <label class="study-ohlcv-field" title="Prior-day close — drives the day's %Chg derivation. Auto-filled by /SIPs Phase 10b when available."><span>${t('ohlcv-prev-close')}</span><input data-field="prev_close" type="number" step="0.01" value="${cur.prev_close ?? ''}" placeholder="—"></label>
          <label class="study-ohlcv-field" title="Accepts plain numbers (1500000), commas (1,500,000), and shorthand suffixes (1.5M, 800K, 1.2B)."><span>${t('ohlcv-volume')}</span><input data-field="volume" type="text" inputmode="decimal" value="${fmtVolFull(cur.volume)}" placeholder="e.g. 1.5M or 1,500,000"></label>
        </div>
        <div class="ohlcv-modal-foot">
          <button class="studies-btn" type="button" id="ohlcv-modal-done">Done</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
    requestAnimationFrame(() => modal.classList.add('show'));
    const close = () => { modal.classList.remove('show'); setTimeout(() => modal.remove(), 180); };
    modal.onclick = close;
    modal.querySelector('.ohlcv-modal-close').onclick = close;
    modal.querySelector('#ohlcv-modal-done').onclick = close;
    modal.querySelectorAll('input').forEach(inp => {
      inp.addEventListener('input', e => {
        const field = e.target.dataset.field;
        const ohlcv = loadStudies().find(st => st.id === id)?.ohlcv || {};
        let val;
        if (field === 'date')        val = e.target.value;
        else if (field === 'volume') val = parseVolumeStr(e.target.value);   // 1.5M / 1,500,000 / 1500000 all OK
        else                          val = (parseFloat(e.target.value) || null);
        updateStudy(id,{ ohlcv: { ...ohlcv, [field]: val } });
        refreshTradeMetrics();
        refreshChgReadout();
        // Mirror the new volume into the header's Vol readout (kept in sync with ohlcv.volume).
        if (field === 'volume') {
          const volSpan = document.querySelector('#study-vol-cell .vol-text');
          if (volSpan) volSpan.textContent = fmtVol(val);
        }
        // OHLCV.date change → auto-snap the focus quarter to the calendar quarter containing it.
        // This is what the user asked for: editing the Gain/Stop date drives the quarter view,
        // but manually picking the quarter dropdown below does NOT bounce the date back.
        if (field === 'date') {
          const c = activeChart();
          const qi = dateToQuarterIdx(val, c);
          if (qi != null && qi >= 0) {
            updateStudy(id,{ focusQuarterIdx: qi });
            renderAllCharts();
            refreshYoyBlock(activeChart());
          }
        }
      });
    });
    // Direction-toggle buttons inside the modal — set study.intent then re-render the detail
    // page in place so Gain/Stop anchors, header chg, move %, etc. all flip together.
    modal.querySelectorAll('.dir-btn').forEach(btn => {
      btn.addEventListener('click', e => {
        e.preventDefault(); e.stopPropagation();
        const dir = btn.dataset.direction;
        if (dir !== 'long' && dir !== 'short') return;
        updateStudy(id, { intent: dir });
        modal.querySelectorAll('.dir-btn').forEach(b => b.classList.toggle('active', b.dataset.direction === dir));
        renderStudyDetail(id);
      });
    });
    // Focus first empty input for fast entry
    const focusInp = Array.from(modal.querySelectorAll('input')).find(i => !i.value) || modal.querySelector('input');
    focusInp?.focus();
  }
  // All three pills open the same OHLCV modal — Direction toggle lives inside.
  document.getElementById('study-direction-pill')?.addEventListener('click', openOhlcvModal);
  document.getElementById('study-gain-pill')?.addEventListener('click', openOhlcvModal);
  document.getElementById('study-stop-pill')?.addEventListener('click', openOhlcvModal);

  // ── Per-section X to hide + right-click menu to bring back ──
  app.querySelectorAll('.section-x').forEach(btn => {
    btn.addEventListener('click', e => {
      e.preventDefault();
      const sid = e.target.dataset.section;
      const cur = loadStudies().find(st => st.id === id);
      if (!cur) return;
      const next = new Set(cur.hiddenSections || []);
      next.add(sid);
      updateStudy(id,{ hiddenSections: Array.from(next) });
      const card = e.target.closest('.study-section');
      if (card) card.remove();
    });
  });
  // Right-click anywhere on the detail page → context menu listing hidden sections to restore
  app.addEventListener('contextmenu', e => {
    const cur = loadStudies().find(st => st.id === id);
    const hiddenList = (cur?.hiddenSections || []).filter(id => sectionsAll.includes(id));
    if (hiddenList.length === 0) return;   // default browser menu wins when nothing to restore
    e.preventDefault();
    // Remove any open menu
    document.querySelectorAll('.study-ctx-menu').forEach(m => m.remove());
    const menu = document.createElement('div');
    menu.className = 'study-ctx-menu';
    menu.style.left = e.clientX + 'px';
    menu.style.top  = e.clientY + 'px';
    menu.innerHTML = `<div class="study-ctx-menu-title">Restore hidden section</div>` +
      hiddenList.map(id => `<button class="study-ctx-menu-item" data-section="${id}">+ ${sectionLabels[id] || id}</button>`).join('');
    document.body.appendChild(menu);
    const close = () => menu.remove();
    menu.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
      const sid = b.dataset.section;
      const cur2 = loadStudies().find(st => st.id === id);
      const remaining = (cur2?.hiddenSections || []).filter(x => x !== sid);
      updateStudy(id,{ hiddenSections: remaining });
      close();
      renderStudyDetail(sym);   // re-render so the restored card appears in its original slot
    }));
    setTimeout(() => document.addEventListener('click', close, { once: true }), 0);
  });
  // Hydrate all <img data-img-key> inside notes from IndexedDB. For legacy imgs that aren't
  // already wrapped in .notes-img-wrap (older format), retro-fit the wrap + delete X so the
  // user can manage them the same way as freshly-pasted ones.
  for (const img of app.querySelectorAll('#study-notes img[data-img-key]')) {
    const key = img.getAttribute('data-img-key');
    if (key && !img.src) {
      try { const data = await getImg(key); if (data) img.src = data; } catch {}
    }
    img.style.cursor = 'zoom-in';
    // Retro-wrap legacy imgs (no parent .notes-img-wrap)
    if (img.parentElement && !img.parentElement.classList?.contains('notes-img-wrap')) {
      const wrap = document.createElement('span');
      wrap.className = 'notes-img-wrap';
      wrap.contentEditable = 'false';
      img.replaceWith(wrap);
      wrap.appendChild(img);
      const del = document.createElement('button');
      del.type = 'button';
      del.className = 'notes-img-del';
      del.dataset.imgKey = key;
      del.title = 'Delete image';
      del.innerHTML = '&times;';
      wrap.appendChild(del);
    }
  }
  // Delegated click handler for notes block — handles X (delete) + img click (lightbox).
  // Image delete is wrapped in an undo snackbar so accidental clicks are recoverable:
  //   • capture full notes innerHTML (with img src still attached) + the IDB image data
  //   • remove the wrap + delImg
  //   • on undo: putImg the data back + restore notes innerHTML to the pre-delete state
  app.querySelector('#study-notes')?.addEventListener('click', async e => {
    const delBtn = e.target.closest?.('.notes-img-del');
    if (delBtn) {
      e.preventDefault();
      const key = delBtn.dataset.imgKey;
      const notesEl = document.getElementById('study-notes');
      const wrap = delBtn.closest('.notes-img-wrap');
      // Snapshot for undo BEFORE mutation
      const beforeHtml = notesEl?.innerHTML;
      let beforeImg = null;
      try { beforeImg = await getImg(key); } catch {}
      // Apply delete
      wrap?.remove();
      try { await delImg(key); } catch {}
      // Persist the post-delete notes
      notesEl?.dispatchEvent(new Event('input', { bubbles: true }));
      // Undo: put the image back into IDB/disk + restore the notes HTML at original position
      showUndoSnackbar('Image deleted', async () => {
        if (beforeImg) { try { await putImg(key, beforeImg); } catch {} }
        if (notesEl && beforeHtml != null) {
          notesEl.innerHTML = beforeHtml;
          // Re-hydrate any img missing a src (defensive — beforeHtml already has src baked in)
          for (const img of notesEl.querySelectorAll('img[data-img-key]')) {
            if (!img.src) {
              const k = img.getAttribute('data-img-key');
              try { const v = await getImg(k); if (v) img.src = v; } catch {}
            }
          }
          notesEl.dispatchEvent(new Event('input', { bubbles: true }));
        }
      });
      return;
    }
    if (e.target.tagName === 'IMG' && e.target.src) {
      openShotLightbox(e.target.src);
    }
  });
  // Wire Copy buttons (Forward YoY) — mirrors the renderStock pattern
  app.querySelectorAll('.copy-btn').forEach(btn => {
    btn.onclick = async () => {
      const tgt = document.getElementById(btn.dataset.copyTarget);
      if (!tgt) return;
      const text = tgt.dataset.raw || tgt.textContent;
      try { await navigator.clipboard.writeText(text); }
      catch (e) { const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove(); }
      btn.textContent = 'Copied!'; btn.classList.add('copied');
      setTimeout(() => { btn.textContent = 'Copy'; btn.classList.remove('copied'); }, 1200);
    };
  });
  // Delete with snackbar undo (instead of confirm dialog, since clear-all already pattern)
  document.getElementById('study-delete')?.addEventListener('click', async () => {
    const snapshot = loadStudies().find(st => st.id === id);
    if (!snapshot) return;
    // Collect image keys for restore
    const imgKeys = new Set();
    const noteImgs = (snapshot.notes || '').match(/data-img-key="([^"]+)"/g) || [];
    noteImgs.forEach(m => imgKeys.add(m.replace(/data-img-key="|"$/g, '')));
    const beforeImgs = {};
    for (const k of imgKeys) { try { const v = await getImg(k); if (v) beforeImgs[k] = v; } catch {} }
    saveStudies(loadStudies().filter(s => s.id !== id));
    for (const k of imgKeys) { try { await delImg(k); } catch {} }
    location.hash = '#/studies';
    showUndoSnackbar(`Deleted ${sym}`, async () => {
      saveStudies([...loadStudies(), snapshot]);
      for (const [k, v] of Object.entries(beforeImgs)) { try { await putImg(k, v); } catch {} }
      location.hash = '#/study/' + id;
    });
  });
  // Notion-style notes — contenteditable with inline image paste/drop. Save innerHTML on input
  // (debounced via animation frame to batch fast typing).
  const notes = document.getElementById('study-notes');
  let saveTimer = null;
  const flushSave = () => {
    // Strip inline data: URIs from src before storage — images live in IndexedDB by data-img-key
    const clone = notes.cloneNode(true);
    clone.querySelectorAll('img[data-img-key]').forEach(img => img.removeAttribute('src'));
    updateStudy(id,{ notes: clone.innerHTML });
  };
  const scheduleSave = () => {
    if (saveTimer) cancelAnimationFrame(saveTimer);
    saveTimer = requestAnimationFrame(flushSave);
  };
  notes?.addEventListener('input', scheduleSave);
  // News Detail editor — saves to study.newsDetail (user override). Debounced via rAF
  // so fast typing doesn't slam saveStudies on every keystroke.
  const newsEl = document.getElementById('study-news-detail');
  let newsTimer = null;
  newsEl?.addEventListener('input', () => {
    if (newsTimer) cancelAnimationFrame(newsTimer);
    newsTimer = requestAnimationFrame(() => updateStudy(id, { newsDetail: newsEl.innerHTML }));
  });
  // Image paste handler — insert <span.notes-img-wrap><img><button.notes-img-del>✕</button></span>
  // at cursor via execCommand so browser-native Ctrl+Z still works.
  const insertImgAtCursor = (dataUrl, key) => {
    const safeUrl = dataUrl.replace(/"/g, '&quot;');
    const html = `<span class="notes-img-wrap" contenteditable="false">` +
      `<img src="${safeUrl}" data-img-key="${key}" class="notes-inline-img" style="cursor:zoom-in">` +
      `<button class="notes-img-del" type="button" data-img-key="${key}" title="Delete image">&times;</button>` +
    `</span><br>`;
    notes.focus();
    if (!document.execCommand('insertHTML', false, html)) {
      // Fallback if execCommand is unavailable in the future
      const wrap = document.createElement('span');
      wrap.className = 'notes-img-wrap';
      wrap.contentEditable = 'false';
      wrap.innerHTML = `<img src="${safeUrl}" data-img-key="${key}" class="notes-inline-img" style="cursor:zoom-in"><button class="notes-img-del" type="button" data-img-key="${key}" title="Delete image">&times;</button>`;
      notes.appendChild(wrap);
      notes.appendChild(document.createElement('br'));
    }
    scheduleSave();
  };
  notes?.addEventListener('paste', async e => {
    const items = Array.from(e.clipboardData?.items || []);
    const imgItem = items.find(it => it.type.startsWith('image/'));
    if (imgItem) {
      e.preventDefault();
      const file = imgItem.getAsFile();
      const dataUrl = await downscaleImage(file);
      const key = uuid();
      await putImg(key, dataUrl);
      insertImgAtCursor(dataUrl, key);
    }
    // For non-image paste, also strip rich formatting (paste as plain text)
    else {
      const text = e.clipboardData?.getData('text/plain');
      if (text) {
        e.preventDefault();
        document.execCommand('insertText', false, text);
      }
    }
  });
  notes?.addEventListener('dragover', e => { e.preventDefault(); notes.classList.add('drag-over'); });
  notes?.addEventListener('dragleave', () => notes.classList.remove('drag-over'));
  notes?.addEventListener('drop', async e => {
    e.preventDefault();
    notes.classList.remove('drag-over');
    const files = Array.from(e.dataTransfer?.files || []).filter(f => f.type.startsWith('image/'));
    for (const file of files) {
      const dataUrl = await downscaleImage(file);
      const key = uuid();
      await putImg(key, dataUrl);
      insertImgAtCursor(dataUrl, key);
    }
  });
}

// Lightbox modal for clicking any image (used both in notes inline + legacy screenshots)
function openShotLightbox(dataUrl, caption) {
  const overlay = document.createElement('div');
  overlay.className = 'shot-lightbox';
  overlay.innerHTML = `<img src="${dataUrl}">${caption ? `<div class="shot-caption">${escapeHtml(caption)}</div>` : ''}`;
  overlay.onclick = () => overlay.remove();
  document.body.appendChild(overlay);
}

// ── Undo snackbar ───────────────────────────────────────────────
// Reusable bottom-of-screen toast for destructive actions. Caller passes
// (message, undoFn). 10s auto-dismiss; click Undo to invoke undoFn.
/* ═══════ Multi-step undo stack ═══════
   Every destructive operation that calls showUndoSnackbar also gets pushed onto a global
   UNDO_STACK so it can be reverted later (long after the snackbar expired). Press Ctrl+Z
   (or Cmd+Z on macOS) anywhere outside an input/contenteditable to pop and replay the
   most recent inverse. Stack is capped to 100 entries to avoid unbounded memory growth.
   Each entry already executed once via the snackbar Undo button is removed from the stack
   so we don't undo it twice. */
const UNDO_STACK = [];
const UNDO_STACK_MAX = 100;
function pushUndoStack(label, undoFn) {
  UNDO_STACK.push({ label, undoFn, ts: Date.now() });
  if (UNDO_STACK.length > UNDO_STACK_MAX) UNDO_STACK.shift();
}
async function popUndoOne() {
  const entry = UNDO_STACK.pop();
  if (!entry) return null;
  try { await entry.undoFn(); } catch (e) { console.warn('[undo]', entry.label, e); }
  return entry;
}
// Lightweight toast (no Undo button) — used to confirm Ctrl+Z replays.
function showToast(message, ms = 2200) {
  const old = document.getElementById('undo-toast');
  if (old) old.remove();
  const t = document.createElement('div');
  t.id = 'undo-toast';
  t.className = 'undo-snackbar';
  t.style.background = 'rgba(15,15,25,0.92)';
  t.innerHTML = `<span></span>`;
  t.querySelector('span').textContent = message;
  document.body.appendChild(t);
  requestAnimationFrame(() => t.classList.add('show'));
  setTimeout(() => { t.classList.remove('show'); setTimeout(() => t.remove(), 300); }, ms);
}
// Global Ctrl/Cmd+Z handler — undoes the latest stack entry. Ignored while focus is in
// inputs / textareas / contenteditable so the browser's native undo still works there.
document.addEventListener('keydown', async (e) => {
  if (!(e.ctrlKey || e.metaKey) || e.key !== 'z' || e.shiftKey) return;
  const t = e.target;
  if (t && (t.matches('input, textarea, select') || t.isContentEditable)) return;
  if (UNDO_STACK.length === 0) return;
  e.preventDefault();
  const entry = await popUndoOne();
  if (entry) showToast(`Undone: ${entry.label}${UNDO_STACK.length ? ` · ${UNDO_STACK.length} more in history` : ''}`);
});

function showUndoSnackbar(message, undoFn, ms = 10000) {
  // Push into the multi-step stack first so Ctrl+Z still works after the snackbar expires.
  // The snackbar's Undo button pops the entry directly so we don't risk a double-undo.
  pushUndoStack(message, undoFn);
  const old = document.getElementById('undo-snackbar');
  if (old) old.remove();
  const snack = document.createElement('div');
  snack.id = 'undo-snackbar';
  snack.className = 'undo-snackbar';
  snack.innerHTML = `<span></span><button class="undo-btn">Undo</button>`;
  snack.querySelector('span').textContent = message;
  document.body.appendChild(snack);
  requestAnimationFrame(() => snack.classList.add('show'));
  let dismissed = false;
  const dismiss = () => {
    if (dismissed) return; dismissed = true;
    snack.classList.remove('show');
    setTimeout(() => snack.remove(), 300);
  };
  const timer = setTimeout(dismiss, ms);
  snack.querySelector('.undo-btn').onclick = async () => {
    clearTimeout(timer);
    // Locate this entry in the stack (by reference identity) and remove it BEFORE running
    // the undo function — otherwise Ctrl+Z could replay the same undo a second time.
    const idx = UNDO_STACK.findIndex(e => e.undoFn === undoFn);
    if (idx >= 0) UNDO_STACK.splice(idx, 1);
    try { await undoFn(); } catch (e) { console.warn('undo failed', e); }
    dismiss();
  };
}

boot();
</script>
</body>
</html>
'''

with open(os.path.join(DASH_DIR, 'index.html'), 'w', encoding='utf-8') as f:
    f.write(INDEX_HTML)
print(f'[OK] index.html ({len(INDEX_HTML)} bytes) written to {DASH_DIR}')

# (Setup 手冊複製步驟已移除 — trade_setups.json 僅作內部 playbook,不上站)

# 模型預測注入(model_predict.py + model_params.json;缺檔就跳過,不影響 build)
try:
    import subprocess, sys as _sys
    _mp = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'model_predict.py')
    if os.path.exists(_mp):
        _r = subprocess.run([_sys.executable, _mp, '--date', DATE], check=False, timeout=120)
        if _r.returncode != 0:
            # 2026-08-07 事故:注入失敗時 preserve 會靜默帶回舊格式 modelPred(卡片缺列)
            print(f'[!! MODEL-PREDICT-FAIL !!] exit={_r.returncode} — 卡片會殘留舊格式,push 前必須修復重注入')
except Exception as _e:
    print(f'[!! MODEL-PREDICT-FAIL !!] {_e} — 卡片會殘留舊格式,push 前必須修復重注入')
