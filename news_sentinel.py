"""
Pre-Trade Live News & Catalyst Sentinel.

Fetches recent (<= 18h) symbol-specific headlines from Yahoo Finance RSS and
Google News RSS (zero API keys required, fail-fast 3s timeout, 10-min TTL cache)
and classifies catalysts as SUPPORTIVE, NEUTRAL, COUNTER_NEWS_BLOCKED, or
HEADLINE_RISK_HALT relative to the proposed trade direction (BUY / SELL).
"""

from datetime import datetime, timezone
import email.utils
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
import requests

NEWS_CACHE_TTL_SECS = 600.0
_NEWS_CACHE = {}

COMMODITY_NEWS_PROFILES = {
    'GOLD': {'yahoo': 'GC=F', 'query': '"gold price" OR "gold futures" OR "COMEX gold"', 'terms': ('gold', 'bullion', 'fed', 'fomc', 'treasury', 'dollar', 'mcx')},
    'GOLDM': {'yahoo': 'GC=F', 'query': '"gold price" OR "gold futures" OR "MCX gold"', 'terms': ('gold', 'bullion', 'fed', 'fomc', 'dollar', 'mcx')},
    'GOLDTEN': {'yahoo': 'GC=F', 'query': '"gold price" OR "gold futures" OR "MCX gold"', 'terms': ('gold', 'bullion', 'fed', 'fomc', 'dollar', 'mcx')},
    'SILVER': {'yahoo': 'SI=F', 'query': '"silver price" OR "silver futures" OR "COMEX silver"', 'terms': ('silver', 'bullion', 'comex', 'mcx', 'fed')},
    'SILVERM': {'yahoo': 'SI=F', 'query': '"silver price" OR "silver futures" OR "MCX silver"', 'terms': ('silver', 'bullion', 'comex', 'mcx')},
    'SILVERMIC': {'yahoo': 'SI=F', 'query': '"silver price" OR "silver futures" OR "MCX silver"', 'terms': ('silver', 'bullion', 'comex', 'mcx')},
    'CRUDEOIL': {'yahoo': 'CL=F', 'query': '"crude oil" OR "oil price" OR "WTI" OR "OPEC"', 'terms': ('crude', 'oil', 'wti', 'brent', 'opec', 'petroleum', 'eia')},
    'CRUDEOILM': {'yahoo': 'CL=F', 'query': '"crude oil" OR "oil price" OR "WTI" OR "OPEC"', 'terms': ('crude', 'oil', 'wti', 'brent', 'opec', 'petroleum', 'eia')},
    'NATURALGAS': {'yahoo': 'NG=F', 'query': '"natural gas" OR "Henry Hub" OR "natgas"', 'terms': ('natural gas', 'natgas', 'henry hub', 'lng', 'storage', 'eia', 'weather')},
    'NATURALGASM': {'yahoo': 'NG=F', 'query': '"natural gas" OR "Henry Hub" OR "natgas"', 'terms': ('natural gas', 'natgas', 'henry hub', 'lng', 'storage', 'eia', 'weather')},
    'NATGASMINI': {'yahoo': 'NG=F', 'query': '"natural gas" OR "Henry Hub" OR "natgas"', 'terms': ('natural gas', 'natgas', 'henry hub', 'lng', 'storage', 'eia', 'weather')},
    'ZINC': {'yahoo': 'ZNC=F', 'query': '"zinc price" OR "LME zinc" OR "base metals"', 'terms': ('zinc', 'lme', 'base metal', 'copper', 'smelter')},
    'ZINCM': {'yahoo': 'ZNC=F', 'query': '"zinc price" OR "LME zinc" OR "base metals"', 'terms': ('zinc', 'lme', 'base metal')},
    'ZINCMINI': {'yahoo': 'ZNC=F', 'query': '"zinc price" OR "LME zinc" OR "base metals"', 'terms': ('zinc', 'lme', 'base metal')},
}

SEVERE_RISK_KEYWORDS = (
    'trading halt', 'suspended', 'sebi ban', 'bankruptcy', 'insolvency',
    'fraud', 'enforcement directorate', 'ed raid', 'income tax raid',
    'pipeline explosion', 'force majeure', 'opec emergency',
    'emergency rate cut', 'bank failure', 'embargo', 'restatement',
    'default', 'delisting', 'cyber incident', 'circuit halt', 'plant fire',
)

COMMODITY_BULLISH_KEYWORDS = (
    'cold snap', 'arctic blast', 'freeze', 'colder weather', 'heating demand',
    'lng export', 'supply disruption', 'outage', 'opec cut', 'production cut',
    'inventory draw', 'bigger draw', 'storage draw', 'rate cut', 'dovish fed',
    'dollar falls', 'dollar drops', 'dollar weakens', 'geopolitical tension',
    'tight supply', 'sanctions', 'strike', 'surges', 'rallies', 'jumps', 'climbs',
)

COMMODITY_BEARISH_KEYWORDS = (
    'warm weather', 'mild forecast', 'warmer temperatures', 'bearish weather',
    'inventory build', 'larger build', 'storage build', 'solid storage',
    'oversupply', 'opec hike', 'output hike', 'production rise', 'rate hike',
    'hawkish fed', 'dollar surges', 'dollar strengthens', 'glut',
    'slips', 'tumbles', 'plunges', 'drops', 'falls', 'weigh down',
)

EQUITY_BULLISH_KEYWORDS = (
    'beats estimates', 'profit jumps', 'profit surges', 'strong earnings',
    'order win', 'wins contract', 'bags order', 'upgrade', 'raises target',
    'buyback', 'bonus issue', 'dividend', 'regulatory approval', 'usfda approval',
    'acquisition', 'strategic partnership', 'surges', 'rallies',
)

EQUITY_BEARISH_KEYWORDS = (
    'misses estimates', 'profit falls', 'profit drops', 'loss widens',
    'downgrade', 'cuts target', 'maintains sell', 'underperform', 'penalty',
    'fine', 'lawsuit', 'regulatory notice', 'showcause', 'probe',
    'block deal', 'promoter stake sale', 'resigns', 'ceo exits', 'cfo exits',
    'margin pressure', 'slumps', 'plunges', 'tumbles',
)

MACRO_CALENDAR_QUERY = '"Fed rate decision" OR "Fed rate verdict" OR "FOMC" OR "US CPI" OR "inflation data"'

IMMINENT_MACRO_PATTERNS = (
    ("US Fed FOMC Rate Decision", (
        'fed rate decision', 'fed rate verdict', 'fomc', 'ahead of fed',
        'leading up to the fed', 'ahead of the fed', 'fed policy decision',
        'fed interest rate', 'powell decision', 'powell press conference',
    )),
    ("US CPI Inflation Release", (
        'us cpi', 'cpi report', 'cpi data', 'cpi inflation',
        'ahead of cpi', 'consumer price index',
    )),
    ("US Nonfarm Payrolls (NFP)", (
        'nonfarm payrolls', 'non-farm payrolls', 'jobs report', 'ahead of nfp',
    )),
)


def detect_imminent_macro_event(headlines):
    """Detects imminent scheduled high-volatility macro releases (FOMC/CPI/NFP) from news headlines."""
    for it in (headlines or []):
        title = it.get('title', '') if isinstance(it, dict) else str(it)
        if not title:
            continue
        low = title.lower()
        for event_label, phrases in IMMINENT_MACRO_PATTERNS:
            if any(p in low for p in phrases):
                return event_label, title
    return None, None


def fetch_macro_calendar_news(max_age_hours=18.0, cache_ttl=NEWS_CACHE_TTL_SECS, limit=8):
    """Fetches & caches recent US macro event headlines (FOMC/CPI/NFP) for cross-commodity shielding."""
    now_ts = time.time()
    cached = _NEWS_CACHE.get('__MACRO_US__')
    if cached and (now_ts - cached['ts']) <= cache_ttl:
        return list(cached['items'])[:limit]

    g_url = f"https://news.google.com/rss/search?q={urllib.parse.quote(MACRO_CALENDAR_QUERY + ' when:1d')}&hl=en-US&gl=US&ceid=US:en"
    items = _fetch_rss_items(g_url, 'GoogleMacroRSS', max_age_hours=max_age_hours)
    items.sort(key=lambda x: x.get('age_hours', 99.0))
    _NEWS_CACHE['__MACRO_US__'] = {'ts': now_ts, 'items': items}
    return list(items)[:limit]


def _strip_html(text):
    return re.sub(r'<[^>]+>', '', text or '').strip()


def _parse_pub_dt(pub_str):
    if not pub_str:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(pub_str.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _resolve_news_query(symbol, company_name=None):
    sym = str(symbol or '').strip().upper()
    clean = sym.replace('-FUT', '').replace('.NS', '').replace('.BO', '')
    if clean in COMMODITY_NEWS_PROFILES:
        prof = COMMODITY_NEWS_PROFILES[clean]
        return clean, True, prof['yahoo'], prof['query'], prof['terms']
    yahoo_sym = f"{clean}.NS"
    terms = [clean.lower()]
    if company_name:
        first_word = re.sub(r'[^a-z0-9 ]', '', str(company_name).lower()).strip()
        if first_word and len(first_word) >= 3:
            terms.append(first_word.split()[0])
        q = f'"{clean}" OR "{company_name}" NSE stock'
    else:
        q = f'"{clean}" NSE stock'
    return clean, False, yahoo_sym, q, tuple(dict.fromkeys(terms))


def _is_relevant_headline(title, terms, is_comm):
    low = (title or '').lower()
    if is_comm:
        return any(t in low for t in terms)
    return any(t in low for t in terms) or ('nifty' in low and 'sensex' in low)


def _fetch_rss_items(url, source_label, max_age_hours=18.0, timeout=3.0):
    items = []
    try:
        resp = requests.get(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=timeout)
        if resp.status_code != 200 or not resp.content:
            return items
        root = ET.fromstring(resp.content)
        now_utc = datetime.now(timezone.utc)
        for node in root.findall('.//item')[:20]:
            title = _strip_html(node.findtext('title'))
            if not title:
                continue
            pub_raw = node.findtext('pubDate') or ''
            pub_dt = _parse_pub_dt(pub_raw)
            if pub_dt is not None:
                age_hours = (now_utc - pub_dt).total_seconds() / 3600.0
                if age_hours > max_age_hours or age_hours < -1.0:
                    continue
            else:
                age_hours = 0.0
            items.append({
                'title': title,
                'source': source_label,
                'pub_date': pub_raw,
                'age_hours': round(age_hours, 2),
                'link': (node.findtext('link') or '').strip(),
            })
    except Exception:
        pass
    return items


def fetch_asset_news(symbol, max_age_hours=18.0, cache_ttl=NEWS_CACHE_TTL_SECS, limit=10, company_name=None):
    """Fetches & caches recent Yahoo + Google News headlines for a commodity or NSE stock."""
    clean, is_comm, yahoo_sym, query, rel_terms = _resolve_news_query(symbol, company_name=company_name)
    now_ts = time.time()
    cached = _NEWS_CACHE.get(clean)
    if cached and (now_ts - cached['ts']) <= cache_ttl:
        return list(cached['items'])[:limit]

    y_url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(yahoo_sym)}&region=US&lang=en-US"
    g_url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query + ' when:1d')}&hl=en-IN&gl=IN&ceid=IN:en"

    combined = []
    seen_titles = set()
    for it in _fetch_rss_items(g_url, 'GoogleNews', max_age_hours=max_age_hours) + _fetch_rss_items(y_url, 'YahooRSS', max_age_hours=max_age_hours):
        if not _is_relevant_headline(it['title'], rel_terms, is_comm):
            continue
        norm = re.sub(r'\s+', ' ', it['title'].lower()).strip()
        if norm and norm not in seen_titles:
            seen_titles.add(norm)
            combined.append(it)

    combined.sort(key=lambda x: x.get('age_hours', 99.0))
    _NEWS_CACHE[clean] = {'ts': now_ts, 'items': combined}
    return list(combined)[:limit]


def evaluate_news_catalyst(symbol, action=None, headlines=None, fetch_live=False, max_age_hours=18.0, company_name=None):
    """
    Evaluates live or supplied headlines against proposed action (BUY / SELL).
    Returns dict with:
      - passed (bool)
      - status ('CLEAR' | 'SUPPORTIVE_NEWS' | 'COUNTER_NEWS_BLOCKED' | 'HEADLINE_RISK_HALT')
      - impact ('POSITIVE' | 'NEGATIVE' | 'NEUTRAL' | 'CRITICAL_HALT')
      - bull_hits, bear_hits, matched_headlines, headlines_checked, reason
    """
    clean, is_comm, _, _, _ = _resolve_news_query(symbol, company_name=company_name)
    items = list(headlines or [])
    if not items and fetch_live:
        items = fetch_asset_news(symbol, max_age_hours=max_age_hours, company_name=company_name)

    macro_items = list(items)
    if fetch_live and is_comm:
        macro_items = macro_items + fetch_macro_calendar_news(max_age_hours=max_age_hours)
    imminent_macro_event, imminent_macro_headline = detect_imminent_macro_event(macro_items)

    if not items:
        return {
            'passed': True,
            'status': 'CLEAR',
            'impact': 'NEUTRAL',
            'bull_hits': 0,
            'bear_hits': 0,
            'headlines_checked': 0,
            'matched_headlines': [],
            'top_headlines': [],
            'imminent_macro_event': imminent_macro_event,
            'imminent_macro_headline': imminent_macro_headline,
            'reason': f"No material breaking headlines in last {int(max_age_hours)}h for {clean}.",
        }

    bull_kws = COMMODITY_BULLISH_KEYWORDS if is_comm else EQUITY_BULLISH_KEYWORDS
    bear_kws = COMMODITY_BEARISH_KEYWORDS if is_comm else EQUITY_BEARISH_KEYWORDS

    bull_hits = 0
    bear_hits = 0
    matched = []
    top_titles = []

    for it in items:
        title = it.get('title', '') if isinstance(it, dict) else str(it)
        if not title:
            continue
        if len(top_titles) < 3:
            top_titles.append(title)
        low = title.lower()

        # Check asset-halting shocks first
        for skw in SEVERE_RISK_KEYWORDS:
            if skw in low:
                return {
                    'passed': False,
                    'status': 'HEADLINE_RISK_HALT',
                    'impact': 'CRITICAL_HALT',
                    'bull_hits': bull_hits,
                    'bear_hits': bear_hits,
                    'headlines_checked': len(items),
                    'matched_headlines': [title],
                    'top_headlines': top_titles,
                    'imminent_macro_event': imminent_macro_event,
                    'imminent_macro_headline': imminent_macro_headline,
                    'reason': f"Breaking News Risk Halt: '{skw.upper()}' flagged in headline: \"{title}\"",
                }

        b_hit = any(k in low for k in bull_kws)
        s_hit = any(k in low for k in bear_kws)
        if b_hit and not s_hit:
            bull_hits += 1
            matched.append(f"[BULLISH] {title}")
        elif s_hit and not b_hit:
            bear_hits += 1
            matched.append(f"[BEARISH] {title}")

    act = str(action or '').upper()
    if act == 'BUY':
        if bear_hits >= 2 and bear_hits > bull_hits:
            return {
                'passed': False,
                'status': 'COUNTER_NEWS_BLOCKED',
                'impact': 'NEGATIVE',
                'bull_hits': bull_hits,
                'bear_hits': bear_hits,
                'headlines_checked': len(items),
                'matched_headlines': matched[:4],
                'top_headlines': top_titles,
                'imminent_macro_event': imminent_macro_event,
                'imminent_macro_headline': imminent_macro_headline,
                'reason': f"Counter-News Guard Blocked BUY: {bear_hits} bearish vs {bull_hits} bullish headlines (e.g. {matched[0]}).",
            }
        if bull_hits > bear_hits and bull_hits >= 1:
            return {
                'passed': True,
                'status': 'SUPPORTIVE_NEWS',
                'impact': 'POSITIVE',
                'bull_hits': bull_hits,
                'bear_hits': bear_hits,
                'headlines_checked': len(items),
                'matched_headlines': matched[:4],
                'top_headlines': top_titles,
                'imminent_macro_event': imminent_macro_event,
                'imminent_macro_headline': imminent_macro_headline,
                'reason': f"Supportive Bullish News ({bull_hits} positive vs {bear_hits} negative headlines): {top_titles[0]}",
            }
    elif act == 'SELL':
        if bull_hits >= 2 and bull_hits > bear_hits:
            return {
                'passed': False,
                'status': 'COUNTER_NEWS_BLOCKED',
                'impact': 'NEGATIVE',
                'bull_hits': bull_hits,
                'bear_hits': bear_hits,
                'headlines_checked': len(items),
                'matched_headlines': matched[:4],
                'top_headlines': top_titles,
                'imminent_macro_event': imminent_macro_event,
                'imminent_macro_headline': imminent_macro_headline,
                'reason': f"Counter-News Guard Blocked SELL: {bull_hits} bullish vs {bear_hits} bearish headlines (e.g. {matched[0]}).",
            }
        if bear_hits > bull_hits and bear_hits >= 1:
            return {
                'passed': True,
                'status': 'SUPPORTIVE_NEWS',
                'impact': 'POSITIVE',
                'bull_hits': bull_hits,
                'bear_hits': bear_hits,
                'headlines_checked': len(items),
                'matched_headlines': matched[:4],
                'top_headlines': top_titles,
                'imminent_macro_event': imminent_macro_event,
                'imminent_macro_headline': imminent_macro_headline,
                'reason': f"Supportive Bearish News ({bear_hits} negative vs {bull_hits} positive headlines): {top_titles[0]}",
            }

    return {
        'passed': True,
        'status': 'CLEAR',
        'impact': 'NEUTRAL',
        'bull_hits': bull_hits,
        'bear_hits': bear_hits,
        'headlines_checked': len(items),
        'matched_headlines': matched[:4],
        'top_headlines': top_titles,
        'imminent_macro_event': imminent_macro_event,
        'imminent_macro_headline': imminent_macro_headline,
        'reason': f"News scan clear ({len(items)} headlines: {bull_hits} bullish / {bear_hits} bearish): {top_titles[0]}",
    }
