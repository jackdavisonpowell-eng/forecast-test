"""The parts that decide a score without touching the network. Run: python -m pytest -q test_forecast.py"""
import math

import pricemodel as pm
import research
from forecast import score


def test_parse_real_polymarket_wordings():
    assert pm.parse("Will the price of Bitcoin be above $48,000 on December 13?") == pm.PriceQ("BTC-USD", "above", 48000)
    assert pm.parse("Will Bitcoin reach $50,000 December 7-13?") == pm.PriceQ("BTC-USD", "touch_up", 50000)
    assert pm.parse("Will Ethereum dip to $1,300 December 7-13?") == pm.PriceQ("ETH-USD", "touch_down", 1300)
    assert pm.parse("Will Bitcoin be between $44,000 and $46,000 on Dec 15?") == pm.PriceQ("BTC-USD", "range", 44000,
                                                                                          46000)
    assert pm.parse("Will NVIDIA (NVDA) close above $200 on Friday?").symbol == "NVDA"


def test_parse_leaves_other_questions_alone():
    assert pm.parse("Will FURIA Win the PGL Major Singapore 2026?") is None
    assert pm.parse("Will Golden State win on Friday?") is None          # "gold" inside a word isn't gold
    assert pm.parse("No change in Bank of England's interest rates after December meeting?") is None


def test_prob_sanity():
    at = pm.PriceQ("BTC-USD", "above", 100.0)
    assert abs(pm.prob(at, 100.0, 0.03, 5) - 0.5) < 1e-9                   # at the money: a coin flip
    assert pm.prob(pm.PriceQ("X", "above", 130.0), 100.0, 0.03, 2) < 0.01  # 30% away, 2 days of 3% vol
    assert pm.prob(pm.PriceQ("X", "touch_up", 90.0), 100.0, 0.03, 2) == 1.0  # already past it
    up = pm.prob(pm.PriceQ("X", "touch_up", 105.0), 100.0, 0.03, 5)
    end = pm.prob(pm.PriceQ("X", "above", 105.0), 100.0, 0.03, 5)
    assert math.isclose(up, 2 * end)                                       # reflection principle
    rng = pm.prob(pm.PriceQ("X", "range", 95.0, 105.0), 100.0, 0.03, 5)
    below = pm.prob(pm.PriceQ("X", "below", 95.0), 100.0, 0.03, 5)
    assert math.isclose(rng + below + end, 1.0)


def test_leak_filter():
    assert research.leaky("Polymarket had them at 8%")
    assert research.leaky("Bettors now favour Vitality")
    assert not research.leaky("FURIA beat Team Spirit 2-1 in the quarter-final")


def test_score():
    bq, bm, pnl = score([(0.5, 0.9, 1), (0.5, 0.1, 0)])
    assert math.isclose(bq, 0.01) and math.isclose(bm, 0.25)
    assert math.isclose(pnl, 20.0)                     # two $10 bets at 50c that both won
    assert score([(0.6, 0.65, 1)])[2] == 0.0           # 5 points apart: no bet


def test_text_every_kind():
    for q in (pm.PriceQ("BTC-USD", "above", 48000), pm.PriceQ("BTC-USD", "touch_down", 40000),
              pm.PriceQ("BTC-USD", "range", 44000, 46000)):
        s = pm.text(q, 46935.0, 0.029, 1.6, 0.2)
        assert "46,935.00" in s and "20%" in s
