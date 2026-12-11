"""Forecast test: can Qwen beat Polymarket's own odds? (Jack 2026-12-11: "ok yes build it")

No betting, no accounts, no money. Once a day:
  1. settle: questions that closed since last time get their real outcome;
  2. forecast: up to 30 new yes/no questions closing in 1-14 days, mixed across topics. Qwen gets the question, its
     rules and 5 SearXNG news results, but NEVER the market price (Forecast Arena's design), and gives a probability;
     the market's price at that moment is stored beside it;
  3. report: Brier score (lower is better, 0.25 = coin flip) for Qwen vs the market, overall and per topic, plus what
     flat $10 bets would have made where they disagree by 10+ points (before fees). One Telegram line.
A topic where Qwen's Brier beats the market's over enough questions is the niche; until then this is measurement.

Usage: forecast.py [--no-new] [--no-telegram] [--limit N]
"""
import gzip
import json
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path("/srv/forecast")
DB = HOME / "forecast.db"
GAMMA = "https://gamma-api.polymarket.com"
SEARX = "http://127.0.0.1:11530/search"
LLM = "http://127.0.0.1:11540/card/pascal/v1/chat/completions"
MODEL = "qwen4-35b-a3b-ud-q4_k_xl"
POOL_STATUS = "http://127.0.0.1:11540/pool/status"
TG_ENV = Path("/etc/autogod/telegram.env")  # AutogodATL2bot; read by reference, never copied or logged
PER_DAY, PER_EVENT, PER_TOPIC = 30, 1, 8  # one per event: a "who wins X" event has dozens of correlated markets
MIN_VOL24, P_LO, P_HI = 5_000, 0.05, 0.95
EDGE, STAKE = 0.10, 10.0
ODDS_WORDS = ("polymarket", "kalshi", "manifold", "metaculus", "predictit", "odds", "betting", "sportsbook",
              "bookmaker", "implied probability", "prediction market")
# first tag that matches wins; anything else is "other"
TOPICS = ["Esports", "Sports", "Politics", "Elections", "Crypto", "Economy", "Finance", "Business", "Tech", "AI",
          "Science", "Weather", "Culture", "Pop Culture", "Entertainment", "World", "Geopolitics"]
SCHEMA = {"type": "object", "properties": {
    "reasoning": {"type": "string", "description": "a few sentences, the evidence that decided it"},
    "probability": {"type": "number", "minimum": 0, "maximum": 1}}, "required": ["reasoning", "probability"]}


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %I:%M:%S %p} {msg}", flush=True)


def get(url, timeout=30, **headers):
    # Polymarket serves /events pages over 50 gzip-only (406 without this header)
    req = urllib.request.Request(url, headers={"User-Agent": "jack-forecast-test/0.1", "Accept-Encoding": "gzip",
                                               **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        return json.loads(gzip.decompress(data) if r.headers.get("Content-Encoding") == "gzip" else data)


def db():
    c = sqlite3.connect(DB)
    c.execute("""CREATE TABLE IF NOT EXISTS f (
        market_id TEXT PRIMARY KEY, question TEXT, outcome0 TEXT, topic TEXT, tags TEXT, event TEXT, end_date TEXT,
        made_at TEXT, market_p REAL, qwen_p REAL, reasoning TEXT, seconds REAL, result INTEGER, settled_at TEXT)""")
    return c


def topic_of(tags):
    for t in TOPICS:
        if t in tags:
            return t
    return "other"


def candidates(c, now):
    """Open binary questions closing in 1-14 days with real uncertainty and real trading, spread across topics."""
    have = {r[0] for r in c.execute("SELECT market_id FROM f")}
    q = urllib.parse.urlencode({"active": "true", "closed": "false", "limit": 200, "order": "volume24hr",
                                "ascending": "false", "end_date_min": (now + timedelta(days=1)).isoformat(),
                                "end_date_max": (now + timedelta(days=14)).isoformat()})
    out = []
    for e in get(f"{GAMMA}/events?{q}"):
        tags = [t.get("label") or "" for t in e.get("tags") or []]
        n = 0
        for m in sorted(e.get("markets") or [], key=lambda m: -float(m.get("volume24hr") or 0)):
            try:
                outs, prices = json.loads(m["outcomes"]), [float(p) for p in json.loads(m["outcomePrices"])]
            except (KeyError, ValueError, TypeError):
                continue
            if (len(outs) != 2 or m["id"] in have or not m.get("active") or m.get("closed")
                    or float(m.get("volume24hr") or 0) < MIN_VOL24 or not P_LO <= prices[0] <= P_HI):
                continue
            out.append({"id": m["id"], "question": m["question"], "outcome0": outs[0], "outcome1": outs[1],
                        "rules": (m.get("description") or e.get("description") or "")[:1500],
                        "end": m.get("endDate"), "price": prices[0], "event": e.get("title"),
                        "tags": tags, "topic": topic_of(tags)})
            n += 1
            if n >= PER_EVENT:
                break
    return out


def pick(cands, limit):
    per, chosen = {}, []
    for k in cands:  # already in volume order; round-robin-ish by capping each topic
        if per.get(k["topic"], 0) < PER_TOPIC:
            chosen.append(k)
            per[k["topic"]] = per.get(k["topic"], 0) + 1
        if len(chosen) >= limit:
            break
    return chosen


def news(question):
    try:
        res = get(f"{SEARX}?{urllib.parse.urlencode({'q': question, 'format': 'json'})}", timeout=20)["results"]
    except Exception as e:
        return f"(search failed: {type(e).__name__})"
    # drop anything quoting market/bookmaker odds: the 2026-12-11 test run had Qwen reading "Polymarket had them at 8%"
    # back out of the news, which is copying the price, not forecasting
    clean = [r for r in res if not any(w in f"{r.get('url')} {r.get('title')} {r.get('content')}".lower()
                                       for w in ODDS_WORDS)]
    lines = [f"- {r.get('title')} ({r.get('publishedDate') or 'undated'}): {(r.get('content') or '')[:300]}"
             for r in clean[:5]]
    return "\n".join(lines) or "(no results)"


def wait_for_farm():
    """pascal cards the farm is draining/holding: same courtesy as the trading bot, so farm-whisper never waits on us."""
    for _ in range(120):
        try:
            cards = get(POOL_STATUS, timeout=10)["cards"]
        except Exception:
            return
        if not [c for c in cards if c["box"] == "pascal" and (c["draining"] or c["drained"] or c["lease"]
                                                              or c["handoff"])]:
            return
        time.sleep(15)


def ask(k, today):
    prompt = (f"Today is {today}. Forecast this prediction-market question.\n\n"
              f"Question: {k['question']}\nIt closes: {k['end']}\n"
              f"Resolution rules: {k['rules']}\n\n"
              f"Recent search results (may be incomplete or stale):\n{news(k['question'])}\n\n"
              f"Give the probability that the answer is \"{k['outcome0']}\" (the other outcome is "
              f"\"{k['outcome1']}\"). Be calibrated: use the base rate, the evidence above and how much time is left.")
    body = {"model": MODEL, "max_tokens": 6000, "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "forecast", "schema": SCHEMA}}}
    wait_for_farm()
    req = urllib.request.Request(LLM, json.dumps(body).encode(), {
        "Content-Type": "application/json", "X-Autogod-Class": "agent", "X-Autogod-Priority": "low",
        "X-Autogod-Session": f"forecast-{k['id']}"})
    with urllib.request.urlopen(req, timeout=900) as r:
        out = json.loads(json.load(r)["choices"][0]["message"]["content"])
    return min(1.0, max(0.0, float(out["probability"]))), out["reasoning"]


def settle(c):
    n = 0
    for (mid,) in c.execute("SELECT market_id FROM f WHERE result IS NULL").fetchall():
        try:
            m = get(f"{GAMMA}/markets?id={mid}")[0]
            prices = [float(p) for p in json.loads(m["outcomePrices"])]
        except Exception:
            continue
        if m.get("closed") and sorted(prices) == [0.0, 1.0]:
            c.execute("UPDATE f SET result=?, settled_at=? WHERE market_id=?",
                      (int(prices[0] == 1.0), datetime.now(timezone.utc).isoformat(), mid))
            n += 1
    c.commit()
    return n


def report(c):
    rows = c.execute("SELECT topic, market_p, qwen_p, result FROM f WHERE result IS NOT NULL").fetchall()
    if not rows:
        return "nothing settled yet"

    def score(rs):
        bq = sum((q - y) ** 2 for _, _, q, y in rs) / len(rs)
        bm = sum((m - y) ** 2 for _, m, _, y in rs) / len(rs)
        pnl = 0.0
        for _, m, q, y in rs:  # $10 on whichever side Qwen favors when it disagrees with the price by 10+ points
            if q - m >= EDGE:
                pnl += STAKE * (y / m - 1)
            elif m - q >= EDGE:
                pnl += STAKE * ((1 - y) / (1 - m) - 1)
        return bq, bm, pnl

    bq, bm, pnl = score(rows)
    lines = [f"{len(rows)} settled: Qwen Brier {bq:.3f} vs market {bm:.3f} ({'Qwen' if bq < bm else 'market'} "
             f"better), $10 bets on 10+ pt disagreements {pnl:+.0f} before fees"]
    by = {}
    for r in rows:
        by.setdefault(r[0], []).append(r)
    for t, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
        tq, tm, tp = score(rs)
        lines.append(f"  {t}: n={len(rs)} Qwen {tq:.3f} vs market {tm:.3f}, bets {tp:+.0f}")
    return "\n".join(lines)


def tg_send(text):
    env = dict(l.split("=", 1) for l in TG_ENV.read_text().splitlines() if "=" in l and not l.startswith("#"))
    req = urllib.request.Request(f"https://api.telegram.org/bot{env['AUTOGOD_TG_TOKEN'].strip()}/sendMessage",
                                 json.dumps({"chat_id": env["AUTOGOD_TG_CHAT"].strip(), "text": text[:4000]}).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return bool(json.load(r).get("ok"))


def main():
    args = sys.argv[1:]
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else PER_DAY
    c = db()
    now = datetime.now(timezone.utc)
    settled = settle(c)
    made = failed = 0
    if "--no-new" not in args:
        today = now.date().isoformat()
        already = c.execute("SELECT COUNT(*) FROM f WHERE made_at LIKE ?", (today + "%",)).fetchone()[0]
        for k in pick(candidates(c, now), max(0, limit - already)):
            t = time.time()
            try:
                p, why = ask(k, today)
            except Exception as e:
                log(f"{k['id']} {k['question'][:70]}: {type(e).__name__}: {e}")
                failed += 1
                continue
            c.execute("INSERT INTO f (market_id, question, outcome0, topic, tags, event, end_date, made_at, market_p, "
                      "qwen_p, reasoning, seconds) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (k["id"], k["question"], k["outcome0"], k["topic"], ",".join(k["tags"]), k["event"], k["end"],
                       datetime.now(timezone.utc).isoformat(), k["price"], p, why, round(time.time() - t, 1)))
            c.commit()
            made += 1
            log(f"{k['topic']:<10} {k['question'][:70]} | Qwen {p:.2f} market {k['price']:.2f} ({time.time() - t:.0f} s)")
    pending = c.execute("SELECT COUNT(*) FROM f WHERE result IS NULL").fetchone()[0]
    msg = (f"Forecast test (paper, Qwen vs Polymarket): {made} new, {failed} failed, {settled} settled today, "
           f"{pending} waiting.\n" + report(c))
    log(msg.replace("\n", " / "))
    if "--no-telegram" not in args:
        tg_send(msg)


if __name__ == "__main__":
    main()
