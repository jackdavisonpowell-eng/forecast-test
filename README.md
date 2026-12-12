# forecast-test

Can a local model beat Polymarket's own odds? This measures it. No betting, no accounts, no money.

## Why the naive version is useless

Ask a model "will X happen?" with the market page in front of it and it just copies the market's price back.
So here the model **never sees the market's price**. It plans its own web searches, reads the results, answers
three times, and the median is its forecast. The market's price at that moment is stored next to it, and both are
scored once the question settles.

Odds also leak through the news ("traders give it a 70% chance"), so search results that quote odds are filtered out.

## What it does, once a day

1. **settle**: questions that closed get their real outcome.
2. **forecast**: up to 30 new yes/no questions closing in 1-14 days, mixed across topics. Price questions also get
   the live price and a simple volatility model (`pricemodel.py`).
3. **report**: Brier score (lower is better, 0.25 = coin flip) for the model vs the market, per topic and per
   pipeline version, plus what flat $10 bets would have made where they disagree by 10+ points (before fees).

Every row carries the pipeline version that made it, so a change is judged on its own questions.
`--rematch` re-forecasts open questions with the current version for a head-to-head.

## Status

Measurement, not a strategy. No published AI betting bot has shown a lasting edge over prediction markets;
a topic where the model's Brier beats the market's over enough settled questions would be the first sign of one.

## Run

```
python forecast.py [--no-new] [--no-telegram] [--limit N] [--rematch]
```

Needs an OpenAI-compatible model endpoint and a search backend; `systemd/` has the daily timer.
