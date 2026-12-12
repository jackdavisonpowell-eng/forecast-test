"""Evidence for one question: Qwen writes its own searches (v0.1 searched the raw question and got thin, stale results),
SearXNG runs them, and the top two pages are read. Anything that quotes market or bookmaker odds is dropped: results
whole, page text sentence by sentence (v0.1's test run read "Polymarket had them at 8%" back out of the news).
"""
import re
import time
import urllib.parse
import urllib.request

SEARX = "http://127.0.0.1:11530/search"
ODDS_WORDS = ("polymarket", "kalshi", "manifold", "metaculus", "predictit", "odds", "betting", "sportsbook",
              "bookmaker", "implied probability", "prediction market", "bettors", "wager")
PER_QUERY, MAX_RESULTS, PAGES, PAGE_CHARS = 4, 10, 2, 1800
MIN_RAW, MIN_SOURCES = 5, 3
UA = "jack-forecast-test/0.2"
QUERY_SCHEMA = {"type": "object", "properties": {
    "queries": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 3}}, "required": ["queries"]}


def leaky(text: str) -> bool:
    t = (text or "").lower()
    return any(w in t for w in ODDS_WORDS)


def plan(ask_json, question: str, rules: str, today: str) -> list[str]:
    """2-3 web searches that would settle the question, written by Qwen; the question itself if that fails."""
    try:
        out = ask_json(f"Today is {today}. You will forecast this question:\n{question}\n\nRules: {rules[:800]}\n\n"
                       "Write 2 or 3 short web searches (like you'd type into Google) that find the CURRENT facts "
                       "deciding it: the latest status, numbers so far, schedules, official announcements. Don't "
                       "search for odds or predictions.", QUERY_SCHEMA, temperature=0.3)
        qs = [q.strip() for q in out["queries"] if q.strip()][:3]
        return qs or [question]
    except Exception:
        return [question]


def search(query: str, get_json) -> list[dict]:
    """Up to PER_QUERY clean results. SearXNG's engines flake under load (2026-12-11: a run got 4 generic Wikipedia
    hits for a query that returns 29 good ones a minute later), so a thin answer is retried once."""
    res = []
    for attempt in range(2):
        try:
            res = get_json(f"{SEARX}?{urllib.parse.urlencode({'q': query, 'format': 'json'})}", timeout=20)["results"]
        except Exception:
            res = []
        if len(res) >= MIN_RAW:
            break
        time.sleep(8)
    return [r for r in res if not leaky(f"{r.get('url')} {r.get('title')} {r.get('content')}")][:PER_QUERY]


def page_text(url: str) -> str:
    """Readable paragraphs of one page, odds sentences removed, capped. Empty on any failure."""
    from bs4 import BeautifulSoup  # in the tradingagents venv this runs under

    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            if "html" not in (r.headers.get("Content-Type") or ""):
                return ""
            soup = BeautifulSoup(r.read(2_000_000), "html.parser")
    except Exception:
        return ""
    paras = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
    text = " ".join(p for p in paras if len(p) > 60)
    sentences = re.split(r"(?<=[.!?])\s+", text)
    return " ".join(s for s in sentences if not leaky(s))[:PAGE_CHARS]


class ThinEvidence(Exception):
    """Too few sources to forecast on: skip the question rather than score a search outage as Qwen's judgment."""


def gather(ask_json, get_json, question: str, rules: str, today: str) -> tuple[list[str], str]:
    """(the searches, an evidence block for the prompt). Raises ThinEvidence under MIN_SOURCES results."""
    queries = plan(ask_json, question, rules, today)
    seen, results = set(), []
    for q in queries:
        for r in search(q, get_json):
            if r.get("url") not in seen:
                seen.add(r.get("url"))
                results.append(r)
    results = results[:MAX_RESULTS]
    if len(results) < MIN_SOURCES:
        raise ThinEvidence(f"{len(results)} sources from {len(queries)} searches")
    lines = [f"[{i + 1}] {r.get('title')} ({r.get('publishedDate') or 'undated'}) {r.get('url')}\n"
             f"    {(r.get('content') or '')[:300]}" for i, r in enumerate(results)]
    pages = []
    for r in results:
        if len(pages) >= PAGES:
            break
        t = page_text(r.get("url") or "")
        if t:
            pages.append(f"From [{results.index(r) + 1}] {r.get('url')}:\n{t}")
    block = "\n".join(lines) or "(no search results)"
    if pages:
        block += "\n\nPage extracts:\n" + "\n\n".join(pages)
    return queries, block
