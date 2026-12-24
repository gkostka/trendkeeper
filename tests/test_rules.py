from dataclasses import replace

import pandas as pd
from pathlib import Path

import pytest

from bot import config, engine
from bot.data import load_snapshot
from bot.engine import Lot, Rules

HERE = Path(__file__).parent

# A strategy on funds with real prices, so whole shares can be bought.
PRICED = """
[instrument.SSO]
tracks = "SPY"
leverage = 2
cost = 0.0182

[[strategy]]
id = "sso_mix"
name = "60% SSO trend, 40% SPY"
rebalance = "monthly"
tax_rate = 0.0

  [[strategy.slice]]
  weight = 0.60
  fund = "SSO"
  rule = "trend"
  signal = "SPY"
  windows = [200, 250, 300]

  [[strategy.slice]]
  weight = 0.40
  fund = "SPY"
  rule = "hold"
"""


@pytest.fixture(scope="module")
def cfg():
    return config.loads((HERE / "research.toml").read_text() + PRICED)


@pytest.fixture(scope="module")
def market(cfg):
    return engine.build_market(cfg, load_snapshot(HERE / "data" / "prices.csv.gz"))


def run(cfg, market, sid, start="2007-01-01", value=20_000.0, **rules):
    return engine.backtest(cfg.strategies[sid], market, Rules.from_config(cfg, **rules), start=start, value=value)


def test_tax_offsets_losses_carried_forward():
    assert engine._tax(100.0, 0.0, 0.25) == (25.0, 0.0)
    assert engine._tax(-40.0, 0.0, 0.25) == (0.0, 40.0)
    assert engine._tax(100.0, 40.0, 0.25) == (15.0, 0.0)
    assert engine._tax(30.0, 40.0, 0.25) == (0.0, 10.0)


def test_lots_sell_first_in_first_out():
    lots, basis = engine._sell_lots((Lot(10, 100.0), Lot(10, 300.0)), 15)
    assert basis == pytest.approx(100 + 150)
    assert lots == (Lot(5, 150.0),)


def test_cash_interest_follows_ibkr_terms():
    r = Rules(cash_spread=0.005, cash_free=10_000, cash_full_rate_nav=100_000)
    bench = 0.04 / 252
    assert engine._cash_rate(bench, 5_000, 200_000, r) == 0.0
    full = engine._cash_rate(bench, 20_000, 200_000, r)
    assert full == pytest.approx((0.04 - 0.005) / 252 * 0.5)
    assert engine._cash_rate(bench, 20_000, 50_000, r) == pytest.approx(full * 0.5)


def test_whole_shares_buy_only_whole_shares(cfg, market):
    values, trades, state = run(cfg, market, "sso_mix", whole_shares=True)
    quoted = [s.shares * market.scale[sl.fund][-1] for sl, s in zip(cfg.strategies["sso_mix"].slices, state.slices)]
    assert trades and all(abs(n - round(n)) < 1e-6 for n in quoted)
    fractional = run(cfg, market, "sso_mix")[0]
    assert values.iloc[-1] == pytest.approx(fractional.iloc[-1], rel=0.01)


def test_whole_shares_need_real_prices(cfg, market):
    with pytest.raises(ValueError, match="real prices"):
        run(cfg, market, "mix_30_30_40", whole_shares=True)


def test_min_trade_skips_small_rebalances(cfg, market):
    values, trades, _ = run(cfg, market, "sso_mix", min_trade=0.02)
    rebalances = [t for t in trades if t.reason == "rebalance"]
    assert rebalances and all(abs(t.amount) >= 0.02 * values[t.day] * 0.999 for t in rebalances)
    all_small = [t for t in run(cfg, market, "sso_mix")[1] if t.reason == "rebalance"]
    assert len(rebalances) < len(all_small)


def test_buy_and_hold_pays_tax_on_the_gain_when_valued_at_the_end(cfg, market):
    spy = replace(cfg.strategies["spy"], tax_rate=0.25)
    values, _, state = engine.backtest(spy, market, Rules.from_config(cfg), start="2007-01-01", value=20_000.0)
    fee = state.value * cfg.trade_cost
    assert values.iloc[-1] == pytest.approx(state.value - fee - 0.25 * (state.value - fee - 20_000.0))


def test_trading_strategy_pays_tax_as_it_goes(cfg, market):
    taxed = replace(cfg.strategies["mix_30_30_40"], tax_rate=0.25)
    rules = Rules.from_config(cfg)
    v0 = engine.backtest(cfg.strategies["mix_30_30_40"], market, rules)[0]
    v1, trades, state = engine.backtest(taxed, market, rules)
    assert state.tax_paid > 0 and any(t.tax > 0 for t in trades)
    assert v1.iloc[-1] < v0.iloc[-1]


def test_buffer_cuts_quick_reversals(cfg):
    buffered = (HERE / "research.toml").read_text().replace(
        "windows = [200, 250, 300]\n", "windows = [200, 250, 300]\n  buffer = 0.02\n")
    px = load_snapshot(HERE / "data" / "prices.csv.gz")
    signal_trades = []
    for c in (cfg, config.loads(buffered)):
        m = engine.build_market(c, px)
        _, trades, _ = engine.backtest(c.strategies["mix_30_30_40"], m, Rules.from_config(c))
        signal_trades.append(sum(t.reason == "signal" for t in trades))
    assert signal_trades[1] < signal_trades[0] * 0.8


@pytest.fixture(scope="module")
def eur():
    from bot.config import load
    cfg = load(HERE.parent / "bot" / "config.toml")
    px = load_snapshot(HERE / "data" / "prices.csv.gz", HERE / "data" / "eur.csv.gz")
    return cfg, px, engine.build_market(cfg, px)


def eur_states(cfg, market, start="1999-01-04"):
    strategy = cfg.strategies["mix_30_30_40"]
    rules = Rules.from_config(cfg, execution="next_open")
    state = engine.start_state(strategy, market, start, cfg.start_value, rules)
    for day in market.dates[market.dates > start]:
        state, trades = engine.step(strategy, state, market, day, rules)
        yield state, trades


def test_buys_never_spend_more_cash_than_there_is(eur):
    cfg, _, market = eur
    assert min(sum(s.cash for s in state.slices) for state, _ in eur_states(cfg, market)) >= -1e-6


def test_next_open_rebalances_at_the_open_after_the_month_ends(eur):
    cfg, _, market = eur
    rebalances = [t for _, trades in eur_states(cfg, market) for t in trades if t.reason == "rebalance"]
    days = market.dates
    assert rebalances and all(t.at == "open" for t in rebalances)
    assert all(days[market.pos(t.day) - 1].month != t.day.month for t in rebalances)


def test_a_start_before_the_data_is_refused(eur):
    cfg, _, market = eur
    with pytest.raises(ValueError, match="no data at the start"):
        engine.backtest(cfg.strategies["mix_30_30_40"], market, Rules.from_config(cfg), start="1994-01-03")


def test_whole_shares_are_counted_at_the_quote_after_a_split(eur):
    cfg, px, market = eur
    quote = px["LQQ.PA.close"].dropna()
    assert market.price["LQQ.PA"][-1] * market.scale["LQQ.PA"][-1] == pytest.approx(quote.iloc[-1], rel=1e-6)
    assert market.price["LQQ.PA"][-1] > 50 * quote.iloc[-1]


def test_no_look_ahead_in_euros(eur):
    cfg, px, market = eur
    # After every fund has listed: before that, a fund's price is scaled to its listing price, a later day.
    cut = pd.Timestamp("2024-12-31")
    full = [s for s, _ in eur_states(cfg, market) if s.day <= cut][-1]
    part = [s for s, _ in eur_states(cfg, engine.build_market(cfg, px[px.index <= cut]))][-1]
    assert full == part


def test_usd_funds_are_valued_in_euros(eur):
    cfg, px, market = eur
    d = market.dates
    sel = (d > "1999-01-04") & (d <= "2026-09-29")
    growth = (1 + market.close_r["SPY"][sel]).prod()
    spy, fx = px["SPY.close"].ffill(), px["EURUSD.close"].ffill()
    a, b = d[sel][0] - pd.Timedelta(days=1), d[sel][-1]
    want = (spy.asof(b) / fx.asof(b)) / (spy.asof(d[d <= a][-1]) / fx.asof(d[d <= a][-1]))
    assert growth == pytest.approx(want, rel=1e-9)


def test_splits_and_bad_prints_are_repaired_and_reported(eur):
    _, _, market = eur
    assert pd.Timestamp("2015-01-02") in market.repaired["LQQ.PA"]
    assert abs(market.close_r["LQQ.PA"]).max() < 0.5 and abs(market.close_r["DBPG.DE"]).max() < 0.5


def test_calibrated_cost_makes_the_model_grow_like_the_fund():
    from bot.calibrate import measured_cost
    extra = '\n[instrument.SSO]\ntracks = "SPY"\nleverage = 2\n'
    cfg = config.loads((HERE / "research.toml").read_text() + extra)
    px = load_snapshot(HERE / "data" / "prices.csv.gz")
    cost = measured_cost(cfg, px, "SSO")
    assert cost == pytest.approx(0.0156, abs=5e-4)


def test_a_fund_leveraged_in_its_own_currency_counts_fx_twice():
    from bot.config import load
    extra = "".join(f'\n[instrument.{k}]\ncurrency = "EUR"\ntracks = "SPY"\nleverage = 2\nfx = "{k}"\n'
                    for k in ("converted", "leveraged"))
    extra += ('\n[[strategy]]\nid = "probe"\nname = "probe"\ntax_rate = 0.0\n'
              '  [[strategy.slice]]\n  weight = 0.5\n  fund = "converted"\n  rule = "hold"\n'
              '  [[strategy.slice]]\n  weight = 0.5\n  fund = "leveraged"\n  rule = "hold"\n')
    cfg = config.loads((HERE.parent / "bot" / "config.toml").read_text() + extra)
    px = load_snapshot(HERE / "data" / "prices.csv.gz", HERE / "data" / "eur.csv.gz")
    market = engine.build_market(cfg, px)
    usd = 1 / px["EURUSD.close"].ffill().reindex(market.dates)
    fx_move = (usd / usd.shift(1) - 1).to_numpy()[1:]
    # (2u + 2x + 2ux - f) - ((1 + 2u - f)(1 + x) - 1) = x(1 + f): one more FX move, and f is under 0.03% a day
    diff = (market.close_r["leveraged"] - market.close_r["converted"])[1:]
    has_rate = ~pd.isna(fx_move)
    assert abs(diff - fx_move)[has_rate].max() < 1e-5
    assert abs(fx_move[has_rate]).max() > 0.01


def test_vol_cap_cuts_the_position_in_wild_markets_only(eur):
    cfg, px, market = eur
    sl = replace(cfg.strategies["mix_30_30_40"].slices[0], vol_window=20, vol_scale=1.5)
    cap = pd.Series(market.vol_cap(sl.signal, 20, 1.5), market.dates)
    assert set(cap.unique()) <= {0.0, 1 / 3, 2 / 3, 1.0}
    assert cap["2020-03-16"] < 1 and cap["2017-01-02":"2017-12-29"].min() == 1
    assert (market.target(sl) <= market.above(sl.signal, sl.windows, sl.buffer)).all()


def test_vol_cap_has_no_look_ahead(eur):
    cfg, px, market = eur
    sl = replace(cfg.strategies["mix_30_30_40"].slices[1], vol_window=20, vol_scale=1.5)
    cut = pd.Timestamp("2018-12-31")
    part = engine.build_market(cfg, px[px.index <= cut])
    n = len(part.dates)
    assert (market.target(sl)[:n] == part.target(sl)).all()


def test_config_rejects_a_bad_vol_window():
    text = (HERE.parent / "bot" / "config.toml").read_text().replace("vol_window = 20", "vol_window = 1", 1)
    with pytest.raises(config.ConfigError, match="vol_window"):
        config.loads(text)


def test_averages_count_only_the_signals_own_sessions(eur):
    cfg, px, market = eur
    spy = px["SPY.close"].dropna()
    assert len(market.dates) > len(market.levels["SPY"])  # Europe trades on some US holidays
    for w in (200, 300):
        level = market.levels["SPY"]
        assert (level.iloc[-1] / level.rolling(w).mean().iloc[-1]
                == pytest.approx(spy.iloc[-1] / spy.rolling(w).mean().iloc[-1], rel=1e-9))


def test_min_step_skips_small_moves_but_never_all_or_nothing(eur):
    cfg, _, market = eur
    sl = cfg.strategies["mix_30_30_40_b2v"].slices[0]
    raw, kept = market.target(sl), market.target(sl, 0.33)
    moves = abs(pd.Series(kept).diff().dropna())
    to_an_end = pd.Series(kept[1:]).isin([0.0, 1.0]).to_numpy()
    assert (moves[(moves > 0).to_numpy() & ~to_an_end] >= 0.33).all()
    assert all(kept[i] == raw[i] for i in range(len(raw)) if raw[i] in (0.0, 1.0))
    assert 0 < (moves > 0).sum() < (abs(pd.Series(raw).diff()) > 0).sum()


def test_min_step_has_no_look_ahead(eur):
    cfg, px, market = eur
    sl = cfg.strategies["mix_30_30_40_b2v"].slices[1]
    part = engine.build_market(cfg, px[px.index < "2020-04-01"])
    assert (market.target(sl, 0.33)[:len(part.dates)] == part.target(sl, 0.33)).all()


def test_a_strategys_own_min_trade_replaces_the_configs(eur):
    cfg, _, market = eur
    s, rules = cfg.strategies["mix_30_30_40_b2v"], Rules.from_config(cfg)

    def rebalances(**kw):
        trades = engine.backtest(replace(s, **kw), market, rules, start="2010-01-04", value=30000)[1]
        return sum(t.reason == "rebalance" for t in trades)

    assert rebalances() == rebalances(min_trade=rules.min_trade) > rebalances(min_trade=0.10)


@pytest.mark.parametrize("bad", ["min_trade = 1.5", "min_step = -0.1", "min_step = 2"])
def test_config_rejects_bad_trade_limits(bad):
    text = (HERE.parent / "bot" / "config.toml").read_text()
    with pytest.raises(config.ConfigError, match=bad.split()[0]):
        config.loads(text.replace('rebalance = "monthly"', f'rebalance = "monthly"\n{bad}', 1))
