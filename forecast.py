"""Forecast test: can Qwen beat Polymarket's own odds? (Jack 2026-12-11: "ok yes build it")

No betting, no accounts, no money. Once a day:
  1. settle: questions that closed since last time get their real outcome;
  2. forecast: up to 30 new yes/no questions closing in 1-14 days, mixed across topics. For each, Qwen plans its own
     searches and reads the results (research.py); price questions also get the live price and a volatility model
     (pricemodel.py). Qwen NEVER sees the market's price (Forecast Arena's design). It answers 3 times in parallel and
     the median is the forecast. The market's price at that moment is stored beside it;
  3. report: Brier score (lower is better, 0.25 = coin flip) for Qwen vs the market, per version and per topic, plus
     what flat $10 bets would have made where they disagree by 10+ points (before fees). One Telegram line.
A topic where Qwen's Brier beats the market's over enough questions is the niche; until then this is measurement.

Every row carries the pipeline version that made it, so a change is judged on its own questions. --rematch has the
current version re-forecast the questions an older version made that are still open: a head-to-head on the same
questions.

Usage: forecast.py [--no-new] [--no-telegram] [--limit N] [--rematch]
"""
import gzip
import json
import sqlite3
import statistics
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pricemodel
import research

VERSION = "v0.2"
HOME = Path("/srv/forecast")
DB = HOME / "forecast.db"
GAMMA = "https://gamma-api.polymarket.com"
LLM = "http://127.0.0.1:11540/card/pascal/v1/chat/completions"
MODEL = "qwen4-35b-a3b-ud-q4_k_xl"
POOL_STATUS = "http://127.0.0.1:11540/pool/status"
TG_ENV = Path("/etc/autogod/telegram.env")  # AutogodATL2bot; read by reference, never copied or logged
PER_DAY, PER_EVENT, PER_TOPIC = 30, 1, 8  # one per event: a "who wins X" event has dozens of correlated markets
MIN_VOL24, P_LO, P_HI = 5_000, 0.05, 0.95
SAMPLES = 3
EDGE, STAKE = 0.10, 10.0
# first tag that matches wins; anything else is "other"
TOPICS = ["Esports", "Sports", "Politics", "Elections", "Crypto", "Economy", "Finance", "Business", "Tech", "AI",
          "Science", "Weather", "Culture", "Pop Culture", "Entertainment", "World", "Geopolitics"]
SCHEMA = {"type": "object", "properties": {
    "status_quo": {"type": "string", "description": "what happens if nothing changes before the close"},
    "reasoning": {"type": "string", "description": "a few sentences, the evidence that decided it"},
    "probability": {"type": "number", "minimum": 0, "maximum": 1}},
    "required": ["status_quo", "reasoning", "probability"]}
COLS = ("market_id", "version", "question", "outcome0", "topic", "tags", "event", "end_date", "made_at", "market_p",
        "qwen_p", "samples", "model_p", "queries", "evidence", "reasoning", "seconds", "result", "settled_at")


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %I:%M:%S %p} {msg}", flush=True)


def get(url, timeout=30, **headers):
    # Polymarket serves /events pages over 50 gzip-only (406 without this header)
    req = urllib.request.Request(url, headers={"User-Agent": "jack-forecast-test/0.2", "Accept-Encoding": "gzip",
                                               **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        return json.loads(gzip.decompress(data) if r.headers.get("Content-Encoding") == "gzip" else data)


def db():
    c = sqlite3.connect(DB)
    old = [r[1] for r in c.execute("PRAGMA table_info(f)")]
    if old and "version" not in old:  # v0.1 table: one row per market. Now one per (market, version).
        c.execute("ALTER TABLE f RENAME TO f_v01")
    c.execute("""CREATE TABLE IF NOT EXISTS f (
        market_id TEXT, version TEXT, question TEXT, outcome0 TEXT, topic TEXT, tags TEXT, event TEXT, end_date TEXT,
        made_at TEXT, market_p REAL, qwen_p REAL, samples TEXT, model_p REAL, queries TEXT, evidence TEXT,
        reasoning TEXT, seconds REAL, result INTEGER, settled_at TEXT, PRIMARY KEY (market_id, version))""")
    if old and "version" not in old:
        c.execute("""INSERT INTO f (market_id, version, question, outcome0, topic, tags, event, end_date, made_at,
                     market_p, qwen_p, reasoning, seconds, result, settled_at)
                     SELECT market_id, 'v0.1', question, outcome0, topic, tags, event, end_date, made_at, market_p,
                     qwen_p, reasoning, seconds, result, settled_at FROM f_v01""")
        c.execute("DROP TABLE f_v01")
        c.commit()
    return c


def topic_of(tags):
    for t in TOPICS:
        if t in tags:
            return t
    return "other"


def market_row(m, tags, event, desc=""):
    """A Gamma market as a question we'd forecast, or None if it isn't one (not yes/no, no doubt left, no trading)."""
    try:
        outs, prices = json.loads(m["outcomes"]), [float(p) for p in json.loads(m["outcomePrices"])]
    except (KeyError, ValueError, TypeError):
        return None
    if len(outs) != 2 or not m.get("active") or m.get("closed") or not P_LO <= prices[0] <= P_HI:
        return None
    return {"id": m["id"], "question": m["question"], "outcome0": outs[0], "outcome1": outs[1],
            "rules": (m.get("description") or desc or "")[:1500], "end": m.get("endDate"), "price": prices[0],
            "event": event, "tags": tags, "topic": topic_of(tags)}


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
            if m["id"] in have or float(m.get("volume24hr") or 0) < MIN_VOL24:
                continue
            k = market_row(m, tags, e.get("title"), e.get("description") or "")
            if k:
                out.append(k)
                n += 1
            if n >= PER_EVENT:
                break
    return out


def pick(cands, limit):
    per, chosen = {}, []
    for k in cands:  # already in volume order; each topic capped so one hot topic can't fill the day
        if per.get(k["topic"], 0) < PER_TOPIC:
            chosen.append(k)
            per[k["topic"]] = per.get(k["topic"], 0) + 1
        if len(chosen) >= limit:
            break
    return chosen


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


def ask_json(prompt, schema, temperature=0.7, session="forecast"):
    """One Qwen call through the AUTOGOD pool at low priority; llama.cpp enforces the JSON shape."""
    body = {"model": MODEL, "max_tokens": 12000, "temperature": temperature,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "out", "schema": schema}}}
    wait_for_farm()
    req = urllib.request.Request(LLM, json.dumps(body).encode(), {
        "Content-Type": "application/json", "X-Autogod-Class": "agent", "X-Autogod-Priority": "low",
        "X-Autogod-Session": session})
    with urllib.request.urlopen(req, timeout=900) as r:
        choice = json.load(r)["choices"][0]
    if choice.get("finish_reason") == "length":  # it thought until the budget ran out and never wrote the answer
        raise ValueError("out of tokens before the answer")
    return json.loads(choice["message"]["content"])


def days_left(end):
    try:
        e = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return 7.0
    return max(0.05, (e - datetime.now(timezone.utc)).total_seconds() / 86400)


def forecast_one(k, today):
    t = time.time()
    sess = f"forecast-{k['id']}"
    ask = lambda p, s, temperature=0.7: ask_json(p, s, temperature, sess)
    queries, evidence = research.gather(ask, get, k["question"], k["rules"], today)
    model_text, model_p = pricemodel.describe(k["question"], days_left(k["end"]))
    prompt = (f"You are a careful, calibrated forecaster. Today is {today}.\n\n"
              f"Question: {k['question']}\nIt closes: {k['end']} (about {days_left(k['end']):.1f} days from now)\n"
              f"Resolution rules: {k['rules']}\n\n"
              + (f"{model_text}\n\n" if model_text else "")
              + f"Evidence from web searches ({'; '.join(queries)}), may be incomplete or stale:\n{evidence}\n\n"
              f"Give the probability that the answer is \"{k['outcome0']}\" (the other outcome is \"{k['outcome1']}\").\n"
              "Method: first say what happens if nothing changes before the close (the status quo). Then start from "
              "the base rate for this kind of question, and move off it only as far as the evidence supports. Over "
              "short windows the status quo usually holds. When evidence is thin, lean on the status quo and the base "
              "rate; don't retreat to 50%, which is only right for a genuine coin flip.")
    with ThreadPoolExecutor(SAMPLES) as ex:
        outs = [o for o in ex.map(lambda _: _try(ask, prompt), range(SAMPLES)) if o]
    if not outs:
        raise RuntimeError("all samples failed")
    ps = [min(1.0, max(0.0, float(o["probability"]))) for o in outs]
    med = statistics.median(ps)
    why = min(outs, key=lambda o: abs(float(o["probability"]) - med))
    return {"qwen_p": med, "samples": json.dumps([round(p, 3) for p in ps]), "model_p": model_p,
            "queries": json.dumps(queries), "evidence": evidence, "seconds": round(time.time() - t, 1),
            "reasoning": f"Status quo: {why['status_quo']}\n{why['reasoning']}"}


def _try(ask, prompt):
    try:
        return ask(prompt, SCHEMA)
    except Exception as e:
        log(f"  sample failed: {type(e).__name__}: {e}")
        return None


def save(c, k, out):
    row = {"market_id": k["id"], "version": VERSION, "question": k["question"], "outcome0": k["outcome0"],
           "topic": k["topic"], "tags": ",".join(k["tags"]), "event": k["event"], "end_date": k["end"],
           "made_at": datetime.now(timezone.utc).isoformat(), "market_p": k["price"], **out}
    c.execute(f"INSERT OR REPLACE INTO f ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
    c.commit()
    m = f" model {out['model_p']:.2f}" if out["model_p"] is not None else ""
    log(f"{k['topic']:<10} {k['question'][:64]} | Qwen {out['qwen_p']:.2f} {out['samples']} market "
        f"{k['price']:.2f}{m} ({out['seconds']:.0f} s)")


def run(c, ks, today):
    made = failed = 0
    for k in ks:
        try:
            save(c, k, forecast_one(k, today))
            made += 1
        except Exception as e:
            log(f"{k['id']} {k['question'][:70]}: {type(e).__name__}: {e}")
            failed += 1
    return made, failed


def rematch(c):
    """Still-open questions an older version forecast and this one hasn't, at today's market price."""
    rows = c.execute("""SELECT market_id, topic, tags, event FROM f WHERE result IS NULL AND version != ?
                        AND market_id NOT IN (SELECT market_id FROM f WHERE version = ?) GROUP BY market_id""",
                     (VERSION, VERSION)).fetchall()
    out = []
    for mid, topic, tags, event in rows:
        try:
            k = market_row(get(f"{GAMMA}/markets?id={mid}")[0], (tags or "").split(","), event)
        except Exception:
            continue
        if k:
            k["topic"] = topic
            out.append(k)
    return out


def settle(c):
    n = 0
    for (mid,) in c.execute("SELECT DISTINCT market_id FROM f WHERE result IS NULL").fetchall():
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


def score(rs):
    """(Qwen Brier, market Brier, flat-bet P&L) over (market_p, qwen_p, result) rows."""
    bq = sum((q - y) ** 2 for m, q, y in rs) / len(rs)
    bm = sum((m - y) ** 2 for m, q, y in rs) / len(rs)
    pnl = 0.0
    for m, q, y in rs:  # $10 on whichever side Qwen favors when it disagrees with the price by 10+ points
        if q - m >= EDGE:
            pnl += STAKE * (y / m - 1)
        elif m - q >= EDGE:
            pnl += STAKE * ((1 - y) / (1 - m) - 1)
    return bq, bm, pnl


def report(c):
    rows = c.execute("SELECT version, topic, market_p, qwen_p, result, market_id FROM f WHERE result IS NOT NULL"
                     ).fetchall()
    if not rows:
        return "nothing settled yet"
    lines = []
    for v in sorted({r[0] for r in rows}, reverse=True):
        rs = [r for r in rows if r[0] == v]
        bq, bm, pnl = score([r[2:5] for r in rs])
        lines.append(f"{v}: {len(rs)} settled, Qwen Brier {bq:.3f} vs market {bm:.3f} "
                     f"({'Qwen' if bq < bm else 'market'} better), $10 bets {pnl:+.0f} before fees")
        by = {}
        for r in rs:
            by.setdefault(r[1], []).append(r[2:5])
        for t, trs in sorted(by.items(), key=lambda kv: -len(kv[1])):
            tq, tm, tp = score(trs)
            lines.append(f"  {t}: n={len(trs)} Qwen {tq:.3f} vs market {tm:.3f}, bets {tp:+.0f}")
    pm = c.execute("SELECT market_p, model_p, qwen_p, result FROM f WHERE result IS NOT NULL AND model_p IS NOT NULL "
                   "AND version = ?", (VERSION,)).fetchall()
    if pm:  # price questions: does Qwen add anything over the volatility model it was handed?
        b = lambda i: sum((r[i] - r[3]) ** 2 for r in pm) / len(pm)
        lines.append(f"Price questions ({len(pm)}): Qwen {b(2):.3f}, vol model alone {b(1):.3f}, market {b(0):.3f}")
    both = {}
    for r in rows:
        both.setdefault(r[5], {})[r[0]] = r[3:5]
    pairs = [(d[VERSION], d[o]) for d in both.values() if VERSION in d for o in d if o != VERSION]
    if pairs:
        new = sum((q - y) ** 2 for (q, y), _ in pairs) / len(pairs)
        old = sum((q - y) ** 2 for _, (q, y) in pairs) / len(pairs)
        lines.append(f"Same questions, {VERSION} vs older: Brier {new:.3f} vs {old:.3f} over {len(pairs)}")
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
    today = now.date().isoformat()
    settled = settle(c)
    made = failed = 0
    if "--rematch" in args:
        ks = rematch(c)[:limit]
        log(f"rematch: {len(ks)} open questions from older versions")
        made, failed = run(c, ks, today)
    elif "--no-new" not in args:
        already = c.execute("SELECT COUNT(*) FROM f WHERE made_at LIKE ? AND version = ?",
                            (today + "%", VERSION)).fetchone()[0]
        made, failed = run(c, pick(candidates(c, now), max(0, limit - already)), today)
    pending = c.execute("SELECT COUNT(DISTINCT market_id) FROM f WHERE result IS NULL").fetchone()[0]
    msg = (f"Forecast test {VERSION} (paper, Qwen vs Polymarket): {made} new, {failed} failed, {settled} settled "
           f"today, {pending} waiting.\n" + report(c))
    log(msg.replace("\n", " / "))
    if "--no-telegram" not in args:
        tg_send(msg)


if __name__ == "__main__":
    main()
