"""Price questions ("Will Bitcoin be above $48,000 on December 13?") get a number to start from: the live price, its
recent volatility, and what a plain no-drift lognormal model says. Qwen gets that number (never the market's price),
so it stops guessing where Bitcoin is (v0.1 said 72% for a market at 18%, with BTC at $46,935).

parse() and prob() are pure; quote() is the only part that goes to the network (Yahoo via yfinance).
"""
import math
import re
from dataclasses import dataclass

# names Polymarket uses -> Yahoo symbols; anything in parentheses that looks like a ticker also counts
ASSETS = {"bitcoin": "BTC-USD", "btc": "BTC-USD", "ethereum": "ETH-USD", "eth": "ETH-USD", "solana": "SOL-USD",
          "xrp": "XRP-USD", "dogecoin": "DOGE-USD", "s&p 500": "^GSPC", "s&p": "^GSPC", "nasdaq": "^IXIC",
          "dow jones": "^DJI", "gold": "GC=F", "crude oil": "CL=F", "nvidia": "NVDA", "tesla": "TSLA",
          "apple": "AAPL", "microsoft": "MSFT"}
MONEY = r"\$\s?([\d,]+(?:\.\d+)?)\s?([kKmMbB])?"
UP = ("reach", "hit", "surpass", "high of", "rise to", "climb to", "go above")
DOWN = ("dip", "fall to", "drop to", "low of", "sink to", "go below")
ABOVE = ("above", "over", "higher than", "at least", "or more", "greater than")
BELOW = ("below", "under", "lower than", "or less", "less than")


@dataclass
class PriceQ:
    symbol: str
    kind: str        # "above" / "below" at the close, "touch_up" / "touch_down" during the window, "range"
    lo: float
    hi: float | None = None


def _money(m) -> float:
    v = float(m[0].replace(",", ""))
    return v * {"k": 1e3, "m": 1e6, "b": 1e9}.get((m[1] or "").lower(), 1)


def parse(question: str) -> PriceQ | None:
    """The asset and the level(s) a price question is about, or None for anything else."""
    q = question.lower()
    sym = next((s for name, s in ASSETS.items() if re.search(rf"(?<![a-z]){re.escape(name)}(?![a-z])", q)), None)
    if not sym:
        t = re.search(r"\(([A-Z]{1,5})\)", question)
        sym = t[1] if t else None
    levels = [_money(m) for m in re.findall(MONEY, question)]
    if not sym or not levels:
        return None
    if len(levels) >= 2 and "between" in q:
        return PriceQ(sym, "range", min(levels[:2]), max(levels[:2]))
    lv = levels[0]
    if any(w in q for w in DOWN):
        return PriceQ(sym, "touch_down", lv)
    if any(w in q for w in UP):
        return PriceQ(sym, "touch_up", lv)
    if any(w in q for w in BELOW):
        return PriceQ(sym, "below", lv)
    if any(w in q for w in ABOVE):
        return PriceQ(sym, "above", lv)
    return None


def _cdf(z: float) -> float:
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def prob(pq: PriceQ, spot: float, vol_daily: float, days: float) -> float:
    """No-drift lognormal. Touch probabilities use the reflection principle (2x the chance of ending past the level)."""
    s = vol_daily * math.sqrt(max(days, 1e-6))
    z = lambda x: math.log(x / spot) / s
    if pq.kind == "above":
        return 1 - _cdf(z(pq.lo))
    if pq.kind == "below":
        return _cdf(z(pq.lo))
    if pq.kind == "touch_up":
        return 1.0 if spot >= pq.lo else min(1.0, 2 * (1 - _cdf(z(pq.lo))))
    if pq.kind == "touch_down":
        return 1.0 if spot <= pq.lo else min(1.0, 2 * _cdf(z(pq.lo)))
    return max(0.0, _cdf(z(pq.hi)) - _cdf(z(pq.lo)))


def quote(symbol: str) -> tuple[float, float, bool] | None:
    """(last price, daily volatility from the last ~30 sessions, trades 24/7?) from Yahoo, or None."""
    import yfinance as yf  # only here, so the pure parts import without it

    closes = yf.Ticker(symbol).history(period="3mo", interval="1d")["Close"].dropna()
    if len(closes) < 10:
        return None
    rets = [math.log(b / a) for a, b in zip(closes[-31:-1], closes[-30:])]
    mean = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
    return float(closes.iloc[-1]), vol, symbol.endswith("-USD")


def describe(question: str, days_left: float) -> tuple[str, float | None]:
    """A paragraph for the prompt and the model's probability, or ("", None) when this isn't a price question."""
    pq = parse(question)
    if not pq:
        return "", None
    try:
        got = quote(pq.symbol)
    except Exception:
        got = None
    if not got:
        return "", None
    spot, vol, always_open = got
    days = days_left if always_open else days_left * 252 / 365  # stocks only move on trading days
    p = prob(pq, spot, vol, days)
    return text(pq, spot, vol, days_left, p), p


def text(pq: PriceQ, spot: float, vol: float, days_left: float, p: float) -> str:
    if pq.kind == "range":
        what = f"between {pq.lo:,.2f} and {pq.hi:,.2f} at the close"
    else:
        what = {"above": "above {:,.2f} at the close", "below": "below {:,.2f} at the close",
                "touch_up": "touching {:,.2f} before the close",
                "touch_down": "touching {:,.2f} before the close"}[pq.kind].format(pq.lo)
    return (f"Live data: {pq.symbol} last traded at {spot:,.2f}. Its daily volatility over the last 30 sessions is "
            f"{vol * 100:.1f}%. About {days_left:.1f} days are left. A plain no-drift lognormal model gives "
            f"{p * 100:.0f}% for {what}. Treat that as the base rate; move off it only for specific evidence "
            f"(scheduled events, a trend the model can't see).")
