# Trendkeeper

A daily trend-following advisor for a small ETF portfolio. After each US close it checks SPY and QQQ against their 200, 250 and 300-day moving averages. It then tells you what to buy or sell in a 30/30/40 mix: 2× S&P 500, 2× Nasdaq-100 and Treasuries, held through UCITS funds at Interactive Brokers.

It runs unattended on a home Raspberry Pi or Jetson on Tailscale. Alerts and summaries go to Slack and email, and `tk` shows the status over SSH. It only advises: you place the trades. Placing orders through IBKR is optional and comes last.

## Status

Milestone 1 is closed (1 Oct 2026). The engine reproduces the research, and the gate passes for the UCITS funds in EUR with next-day trading: 12.36% a year against 8.80% for SPY since 1999, worst drop −30.7%. Since 22 Nov 2026 the followed strategy is `mix_30_30_40_b2`, the same mix with a 2% exit buffer: it passes at 12.90%, worst drop −27.1%. The original (12.29%, worst drop −30.7%) and a version with a volatility cap (12.54%, worst drop −22.2%) are tracked beside it, not traded. Since the averages count only each index's own trading days (24 Dec 2026), the three return 12.56%, 11.99% and 12.33%, with worst drops of −27.1%, −30.7% and −22.5%, and all pass; the figures before this sentence predate that. These figures hold the bonds in VAGT, Vanguard's USD Treasury fund on Xetra in EUR, as if from the start; with SXRM before 14 Dec 2026 they were 12.96%, 12.36% and 12.66%. Re-run it with `python -m bot.gate bot/config.toml tests/data/prices.csv.gz,tests/data/eur.csv.gz mix_30_30_40_b2 spy next_open 1999-01-04`. `python -m bot.stress` with the same arguments, minus the execution, shows how it holds up after tax, always invested, with its bonds as cash and on a one-day crash. The trade cost, tax rate and portfolio size are still placeholders; setting them and passing the gate again comes before any real money (milestone 3). Milestone 2, the daily monitor on the Pi, is built on the `milestone-2` branch: `python -m bot.daily` runs the day, `python -m bot.cli` is `tk`, and [deploy/README.md](deploy/README.md) sets up the device and lists the failure drills that close it. Tests: `python -m pytest`.

To get advice sized to what you own, put a `holdings.csv` in the data folder: the header `fund,shares`, a row per fund (`CL2.PA,120`) and a `cash` row in euros, money market fund included. It applies to the first strategy in `follow`. A trade is advised every day until the file shows it, so update it after you trade.

## Docs

| File | Contents |
| --- | --- |
| [docs/01-architecture-and-plan.md](docs/01-architecture-and-plan.md) | Architecture, config, running at home, milestones, the milestone 1 gate, open questions |
| [docs/02-framework-review.md](docs/02-framework-review.md) | Why not NautilusTrader, LEAN, Lumibot or pysystemtrade |
| [docs/03-strategy-candidates.md](docs/03-strategy-candidates.md) | Strategies tested and how 30/30/40 was chosen |
| [docs/04-strategy-rules.md](docs/04-strategy-rules.md) | The trading rule, holding periods, UCITS funds, when to stop |

The docs are exports of a live doc, which is the source of truth.

## Research

The scripts in `research/` produced the numbers in the docs. They need Python 3.12 with `pandas`, `numpy` and `yfinance`, and they download prices from Yahoo Finance. Some scripts load others, so run them from inside the folder:

```sh
cd research
python bt6.py
```

`engine.py` reproduces them, so they are frozen: kept as a record, no longer changed.

## Disclaimer

This is a personal tool, not investment advice. Leveraged ETFs can lose most of their value, and backtest results don't guarantee future returns.
