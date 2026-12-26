import sqlite3
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from bot import cli, config, daily, engine, store
from bot.data import load_snapshot

HERE = Path(__file__).parent
CONFIG = HERE.parent / "bot" / "config.toml"
PX = load_snapshot(HERE / "data" / "prices.csv.gz", HERE / "data" / "eur.csv.gz")
DAY = pd.Timestamp("2026-09-30")
PREV = pd.Timestamp("2026-09-29")
EVENING = datetime(2026, 9, 30, 18, 5, tzinfo=daily.NY)
LATER = datetime(2026, 9, 30, 19, 30, tzinfo=daily.NY)


def fetch(cfg, start):
    return PX[PX.index >= start]


def second_close(ticker, shift=0.0):
    return second_close_on(ticker, DAY, shift)


def second_close_on(ticker, day, shift=0.0):
    return day, float(PX[f"{ticker}.close"][day]) * (1 + shift)


class Outbox:
    def __init__(self, failing=()):
        self.sent, self.failing = [], set(failing)
        self.senders = {ch: self._sender(ch) for ch in ("slack", "email")}

    def _sender(self, ch):
        def send(cfg, subject, text):
            if ch in self.failing:
                raise ConnectionError(f"{ch} down")
            self.sent.append((ch, subject, text))
        return send


def run(tmp_path, outbox=None, now=EVENING, second=second_close):
    outbox = outbox or Outbox()
    pings = []
    code = daily.run(CONFIG, now=now, fetch=fetch, second_close=second, senders=outbox.senders,
                     pinger=lambda suffix="": pings.append(suffix), data_root=tmp_path)
    return code, outbox, pings


def test_a_run_logs_the_day_writes_the_status_and_pings(tmp_path):
    code, outbox, pings = run(tmp_path)
    assert code == 0 and pings == [""]
    status = (tmp_path / "status.txt").read_text()
    assert "Trendkeeper · 30-09-2026 Wednesday" in status and "Mix 30/30/40" in status
    assert "Actions needed" in status and "Treasuries" in status
    db = store.connect(tmp_path / "tk.db")
    logged = {s: store.decisions(db, s, 1)[0] for s in ("mix_30_30_40", "spy", "qqq")}
    assert all(d["day"] == "2026-09-30" and d["held_back"] is None for d in logged.values())
    daily_sent = [(ch, text) for ch, subject, text in outbox.sent if subject == "Trendkeeper · 30-09-2026"]
    assert [ch for ch, _ in daily_sent] == ["slack"]
    tables = [b for b in daily_sent[0][1]["blocks"] if b["type"] == "table"]
    assert len(tables) == 7  # strategies, actions, one portfolio, market, three backtests
    # Slack rejects the whole message over one zero-length cell.
    assert all(c["elements"][0]["elements"][0]["text"] for t in tables for r in t["rows"] for c in r)
    assert "Paper portfolio" not in status


def test_the_email_has_the_tables_as_html_and_the_text_as_its_plain_part(tmp_path):
    _, outbox, _ = run(tmp_path, Outbox(failing={"slack"}))
    mail = [text for ch, subject, text in outbox.sent if ch == "email" and subject == "Trendkeeper · 30-09-2026"]
    assert len(mail) == 1 and mail[0]["html"].count("<table") == 7
    assert mail[0]["text"].startswith("Trendkeeper · 30-09-2026 Wednesday") and "Portfolios:" in mail[0]["text"]


def test_running_twice_logs_once_and_does_not_repeat_alerts(tmp_path):
    run(tmp_path)
    _, outbox, _ = run(tmp_path)
    db = store.connect(tmp_path / "tk.db")
    assert len(store.decisions(db, "mix_30_30_40")) == 1
    assert not [s for _, s, _ in outbox.sent if "alert" in s]


def test_closes_that_disagree_hold_back_the_advice_and_alert(tmp_path):
    _, outbox, _ = run(tmp_path, second=lambda t: second_close(t, 0.01))
    d = store.decisions(store.connect(tmp_path / "tk.db"), "mix_30_30_40", 1)[0]
    assert d["held_back"] and d["advice"] == []
    assert any(s == daily.alert_subject("cross-check:SPY") for _, s, _ in outbox.sent)
    _, outbox, _ = run(tmp_path, now=LATER)  # sources agree again: the alert clears, once
    assert any(s == daily.alert_subject("cross-check:SPY", cleared=True) for _, s, _ in outbox.sent)
    # The log keeps both runs, and the latest says what was advised in the end.
    both = store.decisions(store.connect(tmp_path / "tk.db"), "mix_30_30_40")
    assert [bool(d["held_back"]) for d in both] == [False, True] and both[0]["advice"]


def test_a_late_run_says_so(tmp_path):
    run(tmp_path, now=datetime(2026, 10, 1, 15, 0, tzinfo=daily.NY))
    assert "late" in store.open_alerts(store.connect(tmp_path / "tk.db"))


def test_a_failed_channel_falls_back_and_is_reported(tmp_path):
    _, outbox, _ = run(tmp_path, Outbox(failing={"slack"}))
    daily_sent = [(ch, text) for ch, s, text in outbox.sent if s == "Trendkeeper · 30-09-2026"]
    assert [ch for ch, _ in daily_sent] == ["email"] and "```" not in daily_sent[0][1]  # plain text, not Slack's
    assert "notify" in store.open_alerts(store.connect(tmp_path / "tk.db"))


def test_a_crash_writes_the_failure_and_pings_fail(tmp_path):
    def broken(cfg, start):
        raise ConnectionError("Yahoo is down")
    pings, outbox = [], Outbox()
    with pytest.raises(ConnectionError):
        daily.run(CONFIG, now=EVENING, fetch=broken, second_close=second_close, senders=outbox.senders,
                  pinger=lambda suffix="": pings.append(suffix), data_root=tmp_path)
    assert pings == ["/fail"] and "FAILED" in (tmp_path / "status.txt").read_text()
    assert any(s == "❌ Trendkeeper: the daily run failed" for _, s, _ in outbox.sent)


def test_overrides_replace_a_bad_price(tmp_path):
    (tmp_path / "overrides.csv").write_text("day,series,value\n2026-09-30,SPY.close,1.0\n")
    px = daily.apply_overrides(PX, tmp_path / "overrides.csv")
    assert px.loc[DAY, "SPY.close"] == 1.0 and PX.loc[DAY, "SPY.close"] != 1.0


def test_the_decision_log_is_append_only(tmp_path):
    run(tmp_path)
    db = store.connect(tmp_path / "tk.db")
    for sql in ("UPDATE decisions SET data = '{}'", "DELETE FROM decisions"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(sql)


def test_next_xetra_open_skips_weekends_and_holidays():
    holidays = {pd.Timestamp("2026-12-24").date(), pd.Timestamp("2026-12-25").date()}
    assert daily.next_xetra_open(pd.Timestamp("2026-12-23"), holidays) == pd.Timestamp("2026-12-28")
    assert daily.next_xetra_open(pd.Timestamp("2026-10-02"), set()) == pd.Timestamp("2026-10-05")


def test_tk_prints_the_status_and_why(tmp_path, monkeypatch, capsys):
    run(tmp_path)
    monkeypatch.setenv("TK_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TK_CONFIG", str(CONFIG))
    assert cli.main([]) == 0 and "30-09-2026 Wednesday" in capsys.readouterr().out
    assert cli.main(["why"]) == 0 and "200-day average" in capsys.readouterr().out
    assert cli.main(["why", "mix_30_30_40_b2v"]) == 0 and "volatility cap" in capsys.readouterr().out


def test_tk_check_names_missing_secrets(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TK_DATA_DIR", str(tmp_path))
    for v in ("TK_SLACK_WEBHOOK", "TK_SMTP_HOST", "TK_SMTP_USER", "TK_SMTP_PASSWORD", "TK_HEALTHCHECK_DAILY"):
        monkeypatch.delenv(v, raising=False)
    assert cli.main(["check"]) == 1
    out = capsys.readouterr().out
    assert "TK_SLACK_WEBHOOK" in out and "TK_HEALTHCHECK_DAILY" in out


def test_backup_copies_the_database_and_personal_files(tmp_path):
    from bot.backup import backup
    root, dest = tmp_path / "data", tmp_path / "backups"
    run(root)
    (root / "transactions.csv").write_text("date,type\n")
    out = backup(root, dest)
    copy = store.connect(out / "tk.db")
    assert store.decisions(copy, "mix_30_30_40") and (out / "transactions.csv").exists()
    assert (root / "backup.ok").exists()


def test_an_old_or_missing_backup_raises_an_alert(tmp_path, monkeypatch):
    monkeypatch.setenv("TK_BACKUP_DIR", str(tmp_path / "backups"))
    run(tmp_path)
    assert store.open_alerts(store.connect(tmp_path / "tk.db"))["backup"][1] == "no backup yet"
    (tmp_path / "backup.ok").write_text(EVENING.isoformat() + "\n")
    run(tmp_path)
    assert "backup" not in store.open_alerts(store.connect(tmp_path / "tk.db"))


def test_a_late_run_advises_the_next_open_still_ahead():
    late = datetime(2026, 10, 1, 12, 46, tzinfo=daily.NY)  # 18:46 in Frankfurt: the 1 Oct open has passed
    assert daily.next_xetra_open(DAY, set(), EVENING) == pd.Timestamp("2026-10-01")
    assert daily.next_xetra_open(DAY, set(), late) == pd.Timestamp("2026-10-02")


def test_a_rebalance_that_would_not_trade_is_not_advised(tmp_path):
    # Day one: the pending buys already bring every slice to its weight, so no rebalance line.
    run(tmp_path)
    d = store.decisions(store.connect(tmp_path / "tk.db"), "mix_30_30_40", 1)[0]
    assert {a["action"] for a in d["advice"]} == {"buy"}


def test_a_drifted_portfolio_is_advised_to_rebalance():
    from bot import config, engine
    cfg = config.load(CONFIG)
    strategy, rules = cfg.strategies["mix_30_30_40"], engine.Rules.from_config(cfg)
    market = engine.build_market(cfg, PX)
    i = market.pos(DAY)
    s = [engine.SliceState(fund=12000, cash=0, held=1.0), engine.SliceState(fund=9000, cash=0, held=1.0),
         engine.SliceState(fund=9000, cash=0, held=1.0)]
    advice = daily.rebalance_advice(strategy, engine.State(DAY, tuple(s)), market, i, rules)
    assert [(a["fund"], a["action"], a["amount"]) for a in advice] == [("DBPG.DE", "sell", 3000), ("VAGT.DE", "buy", 3000)]
    s[0] = engine.SliceState(fund=9000, cash=0, held=1.0)
    s[2] = engine.SliceState(fund=12000, cash=0, held=1.0)
    assert not daily.rebalance_advice(strategy, engine.State(DAY, tuple(s)), market, i, rules)


def test_a_sell_signal_sells_the_holding_not_the_slice_with_its_cash():
    # A rebalance left the slice €139 of cash: the exit sells the €8,489 held, as the engine does, not €8,628.
    from bot import config, engine
    cfg = config.load(CONFIG)
    strategy, market = cfg.strategies["mix_30_30_40"], engine.build_market(cfg, PX)
    i = market.pos(DAY)
    s = [engine.SliceState(fund=8996, cash=0, held=1.0), engine.SliceState(fund=8489, cash=139, held=1.0, pending=0.0),
         engine.SliceState(fund=11669, cash=-139, held=1.0)]
    advice = daily.signal_advice(strategy, engine.State(DAY, tuple(s)), market, i)
    assert [(a["fund"], a["action"], a["amount"]) for a in advice] == [("LQQ.PA", "sell", 8489)]


def test_rebalance_advice_matches_what_the_engine_trades():
    # The last month the engine rebalanced: the advice at the close before against its trades at the open.
    # The open moves the portfolio overnight, so amounts agree to within 1% of its value, not exactly.
    from bot import config, engine
    cfg = config.load(CONFIG)
    strategy = cfg.strategies["mix_30_30_40"]
    rules = engine.Rules.from_config(cfg, whole_shares=False)
    market = engine.build_market(cfg, PX)
    _, trades, _ = engine.backtest(strategy, market, rules, start="2016-01-04", value=30000)
    day = max(t.day for t in trades if t.reason == "rebalance")
    done = {t.fund: t.amount for t in trades if t.reason == "rebalance" and t.day == day}
    _, _, state = engine.backtest(strategy, market, rules, start="2016-01-04", end=day, value=30000, liquidate=False)
    advice = daily.rebalance_advice(strategy, state, market, market.pos(day) - 1, rules)
    assert {a["fund"] for a in advice} == set(done)
    for a in advice:
        assert (a["amount"] if a["action"] == "buy" else -a["amount"]) == pytest.approx(done[a["fund"]],
                                                                                         abs=0.01 * state.value)


def test_a_run_before_the_close_ignores_todays_live_price(tmp_path):
    run(tmp_path, now=datetime(2026, 9, 30, 11, 0, tzinfo=daily.NY), second=lambda t: second_close_on(t, PREV))
    db = store.connect(tmp_path / "tk.db")
    assert store.decisions(db, "mix_30_30_40", 1)[0]["day"] == f"{PREV:%Y-%m-%d}"
    assert store.last_price_day(db, "SPY.close") == PREV


def test_a_dividend_that_rescales_history_is_fetched_in_full(tmp_path):
    run(tmp_path)
    # Yahoo after an ex-dividend day: every earlier SPY price lowered by the dividend.
    adjusted = PX.copy()
    adjusted.loc[adjusted.index < DAY, "SPY.close"] *= 0.99
    daily.run(CONFIG, now=LATER, fetch=lambda cfg, start: adjusted[adjusted.index >= start], second_close=second_close,
              senders=Outbox().senders, pinger=lambda suffix="": None, data_root=tmp_path)
    cached = store.load_prices(store.connect(tmp_path / "tk.db"))
    assert cached.loc["2020-01-02", "SPY.close"] == pytest.approx(PX.loc["2020-01-02", "SPY.close"] * 0.99)


def test_tk_why_works_for_a_user_who_can_only_read(tmp_path, monkeypatch, capsys):
    run(tmp_path)
    monkeypatch.setenv("TK_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TK_CONFIG", str(CONFIG))
    files = list(tmp_path.iterdir())
    try:
        for p in files:
            p.chmod(0o444)
        tmp_path.chmod(0o555)
        assert cli.main(["why"]) == 0 and "Paper action" in capsys.readouterr().out
    finally:
        tmp_path.chmod(0o755)
        for p in files:
            p.chmod(0o644)


def test_a_us_holiday_is_not_a_late_run(tmp_path):
    def upto(day):
        return lambda cfg, start: PX[(PX.index >= start) & (PX.index <= day)]
    for now in (datetime(2026, 9, 29, 18, 5, tzinfo=daily.NY), EVENING):  # no US close on the 30th
        daily.run(CONFIG, now=now, fetch=upto(PREV), second_close=lambda t: second_close_on(t, PREV),
                  senders=Outbox().senders, pinger=lambda suffix="": None, data_root=tmp_path)
    assert "late" not in store.open_alerts(store.connect(tmp_path / "tk.db"))


def test_an_empty_holiday_list_raises_an_alert():
    holidays = (pd.Timestamp("2026-12-24").date(), pd.Timestamp("2026-12-31").date())
    assert daily.holiday_alert(holidays, pd.Timestamp("2026-10-01").date()) is None
    assert "2027" in daily.holiday_alert(holidays, pd.Timestamp("2026-12-01").date())
    assert "no day ahead" in daily.holiday_alert(holidays, pd.Timestamp("2027-01-04").date())


def test_a_channel_that_stays_down_does_not_clear_and_reopen_each_run(tmp_path):
    down = Outbox(failing={"slack"})
    run(tmp_path, down)
    run(tmp_path, down, now=LATER)
    notices = [s for _, s, _ in down.sent if "Messages failed" in s]
    assert notices == [daily.alert_subject("notify")]  # once, by email; never cleared while Slack is down
    up = Outbox()
    run(tmp_path, up, now=datetime(2026, 9, 30, 20, 0, tzinfo=daily.NY))
    assert [s for _, s, _ in up.sent if "Messages failed" in s] == [daily.alert_subject("notify", cleared=True)] * 2


def test_a_new_portfolio_starts_in_cash_and_is_told_to_buy_every_fund(tmp_path):
    run(tmp_path)
    d = store.decisions(store.connect(tmp_path / "tk.db"), "mix_30_30_40", 1)[0]
    assert all(s["shares"] == 0 for s in d["slices"])
    assert sorted(a["fund"] for a in d["advice"]) == ["DBPG.DE", "LQQ.PA", "VAGT.DE"]


def test_the_shares_held_are_counted_at_the_exchange_price(tmp_path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(CONFIG.read_text().replace("start = 2026-10-01", "start = 2026-01-02"))
    daily.run(cfg_file, now=EVENING, fetch=fetch, second_close=second_close, senders=Outbox().senders,
              pinger=lambda suffix="": None, data_root=tmp_path)
    d = store.decisions(store.connect(tmp_path / "tk.db"), "mix_30_30_40", 1)[0]
    held = {s["fund"]: s["holding"] / s["shares"] for s in d["slices"] if s["fund"] in ("DBPG.DE", "LQQ.PA")}
    assert held == {f: pytest.approx(PX[f"{f}.close"].ffill()[DAY], rel=1e-6) for f in held}


def test_trailing_measures_a_year_and_need_the_history():
    days = pd.bdate_range("2014-01-01", "2026-09-30")
    values = pd.Series(1.1 ** ((days - days[0]).days / 365.25), index=days)
    values[(values.index >= "2020-03-02") & (values.index < "2020-04-01")] *= 0.8  # a 20% dip for a month
    got = daily.trailing(values, days[-1], years=(1, 10, 25))
    assert got["return"][1] == pytest.approx(0.1, abs=1e-3) and got["return"][10] == pytest.approx(0.1, abs=1e-3)
    assert got["drawdown"][1] == pytest.approx(0) and got["drawdown"][10] == pytest.approx(-0.2, abs=1e-3)
    assert got["sharpe"][10] > 0 and got["return"][25] is None and got["sharpe"][25] is None


def test_tk_warns_when_the_status_is_older_than_the_last_run_due(tmp_path, capsys):
    import os
    from bot.cli import NY as CLI_NY
    (tmp_path / "status.txt").write_text("Trendkeeper status\n")
    friday_run = datetime(2026, 10, 2, 18, 30, tzinfo=CLI_NY).timestamp()
    os.utime(tmp_path / "status.txt", (friday_run, friday_run))
    monday_noon = datetime(2026, 10, 5, 12, 0, tzinfo=CLI_NY)   # Monday's run isn't due yet: Friday's is fine
    assert cli.status(tmp_path, monday_noon) == 0 and "Warning" not in capsys.readouterr().out
    tuesday = datetime(2026, 10, 6, 9, 0, tzinfo=CLI_NY)        # Monday 17:15 never wrote one
    assert cli.status(tmp_path, tuesday) == 1 and "before the run due 2026-10-05 17:15" in capsys.readouterr().out


def test_tk_check_flags_the_placeholder_email(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("TK_CONFIG", raising=False)
    monkeypatch.setenv("TK_DATA_DIR", str(tmp_path))
    cli.main(["check"])
    assert "placeholder you@example.com" in capsys.readouterr().out


def test_followed_strategies_share_one_summary(tmp_path):
    two = CONFIG.read_text().replace('follow = "mix_30_30_40_b2"', 'follow = ["mix_30_30_40_b2", "small"]') + """
[[strategy]]
id = "small"
name = "Small"
start_value = 1000
start = 2026-09-01
tax_rate = 0.0

  [[strategy.slice]]
  weight = 1.0
  fund = "VAGT.DE"
  rule = "hold"
"""
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(two)
    outbox = Outbox()
    daily.run(cfg_file, now=EVENING, fetch=fetch, second_close=second_close, senders=outbox.senders,
              pinger=lambda suffix="": None, data_root=tmp_path)
    sent = [text for ch, s, text in outbox.sent if s == "Trendkeeper · 30-09-2026"]
    assert len(sent) == 1
    overview = next(b for b in sent[0]["blocks"] if b["type"] == "table")
    names = [row[0]["elements"][0]["elements"][0]["text"] for row in overview["rows"][1:]]
    assert names == ["Mix 30/30/40, 2% buffer", "Small", "Mix 30/30/40", "Mix 30/30/40, buffer + vol cap", "S&P 500", "Nasdaq-100"]
    small = store.decisions(store.connect(tmp_path / "tk.db"), "small", 1)[0]
    assert small["since"] == "2026-09-01" and small["value"] == pytest.approx(1000, rel=0.05)
    status = (tmp_path / "status.txt").read_text()
    assert "\nSmall · €" in status and status.count("Trendkeeper · 30-09-2026") == 1


def test_a_portfolio_and_its_benchmarks_are_bought_at_the_start_days_open(tmp_path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(CONFIG.read_text().replace("start = 2026-10-01", "start = 2026-09-01"))
    daily.run(cfg_file, now=EVENING, fetch=fetch, second_close=second_close, senders=Outbox().senders,
              pinger=lambda suffix="": None, data_root=tmp_path)
    db = store.connect(tmp_path / "tk.db")
    mix, spy = (store.decisions(db, s, 1)[0] for s in ("mix_30_30_40", "spy"))
    assert mix["since"] == spy["since"] == "2026-09-01" and mix["from"] == spy["from"] == "2026-08-31"
    eur = PX["EURUSD.close"].ffill()
    held = PX["SPY.close"][DAY] / eur[DAY] / (PX["SPY.open"]["2026-09-01"] / eur["2026-09-01"]) - 1
    assert spy["since_start"] == pytest.approx(held, abs=0.002)


def test_a_benchmark_in_usd_returns_what_the_index_did_in_usd(tmp_path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(CONFIG.read_text().replace("start = 2026-10-01", "start = 2026-09-01")
                        .replace('report_currencies = ["EUR", "USD", "PLN"]', 'report_currencies = ["EUR", "USD"]'))
    daily.run(cfg_file, now=EVENING, fetch=fetch, second_close=second_close, senders=Outbox().senders,
              pinger=lambda suffix="": None, data_root=tmp_path)
    spy = store.decisions(store.connect(tmp_path / "tk.db"), "spy", 1)[0]
    assert spy["since_start_in"]["USD"] == pytest.approx(PX["SPY.close"][DAY] / PX["SPY.open"]["2026-09-01"] - 1,
                                                         abs=0.001)


def test_a_fund_without_the_days_close_raises_an_alert(tmp_path):
    def gap(cfg, start):
        px = fetch(cfg, start).copy()
        px.loc[DAY, "DBPG.DE.close"] = float("nan")
        return px
    daily.run(CONFIG, now=EVENING, fetch=gap, second_close=second_close, senders=Outbox().senders,
              pinger=lambda suffix="": None, data_root=tmp_path)
    assert "DBPG.DE price is missing: no close for 2026-09-30 yet, valued at the 2026-09-29 price" in (
        tmp_path / "status.txt").read_text()


def test_a_second_source_a_day_behind_checks_the_day_before(tmp_path):
    run(tmp_path, second=lambda t: second_close_on(t, PREV))
    assert not [k for k in store.open_alerts(store.connect(tmp_path / "tk.db")) if k.startswith("cross-check")]
    run(tmp_path / "off", second=lambda t: (PREV, second_close_on(t, PREV)[1] * 1.01))
    d = store.decisions(store.connect(tmp_path / "off" / "tk.db"), "mix_30_30_40", 1)[0]
    assert d["held_back"] == "SPY closes disagree"


def test_prices_and_rates_are_fetched_up_to_today(monkeypatch):
    from bot import config, data
    ends = {}
    monkeypatch.setattr(data, "download", lambda tickers, start, end: ends.setdefault("yahoo", end) and pd.DataFrame())
    monkeypatch.setattr(data, "download_ecb", lambda names, start, end: ends.setdefault("ecb", end) and pd.DataFrame())
    data.fetch(config.load(CONFIG), "2026-10-01")
    assert ends["yahoo"] == ends["ecb"] > datetime.now().date().isoformat()


def test_an_ecb_download_that_fails_is_tried_again(monkeypatch):
    from bot import data
    calls, waits = [], []

    class Body:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass
        def read(self):
            return b"TIME_PERIOD,OBS_VALUE\n2026-11-06,1.08\n"

    def urlopen(url, timeout):
        calls.append(url)
        if len(calls) < 3:
            raise ConnectionResetError("reset by peer")
        return Body()
    monkeypatch.setattr(data.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(data.time, "sleep", waits.append)
    assert data.download_ecb(["EURUSD"], start="2026-11-01", end="2026-11-07")["EURUSD.close"].tolist() == [1.08]
    assert waits == [10, 30]
    monkeypatch.setattr(data.urllib.request, "urlopen", lambda url, timeout: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(TimeoutError):
        data.download_ecb(["EURUSD"], start="2026-11-01")


def _model(day=DAY):
    cfg = daily.config.load(CONFIG)
    market = daily.engine.build_market(cfg, PX)
    rules = daily.engine.Rules.from_config(cfg)
    s = cfg.strategies["mix_30_30_40_b2"]
    state = daily.engine.backtest(s, market, rules, start="2026-01-02", end=day + pd.Timedelta(days=1), value=1e6,
                                  liquidate=False)[2]
    return s, market, rules, state, market.pos(day)


def _owned(s, state, market, i, share=0.1):
    """A copy of the model's portfolio at `share` of its size."""
    out = {sl.fund: x.fund * share / (market.price[sl.fund][i] * market.scale[sl.fund][i])
           for sl, x in zip(s.slices, state.slices)}
    return out | {"cash": sum(x.cash for x in state.slices) * share}


def test_a_trade_missed_on_an_earlier_day_is_advised_until_the_holdings_show_it():
    s, market, rules, state, i = _model()
    owned = _owned(s, state, market, i)
    assert daily.holdings_advice(s, state, market, i, rules, [], owned)[0] == []
    # The model sold long ago and has nothing pending; you never did.
    sold = daily.engine.replace(state, slices=(state.slices[0], daily.engine.replace(
        state.slices[1], fund=0.0, cash=state.slices[1].value, held=0.0, lots=()), state.slices[2]))
    (a,), total = daily.holdings_advice(s, sold, market, i, rules, [], owned)
    assert (a["fund"], a["action"]) == ("LQQ.PA", "sell") and a["shares"] == pytest.approx(owned["LQQ.PA"], abs=0.01)
    assert total == pytest.approx(state.value * 0.1)
    done = owned | {"LQQ.PA": 0.0, "cash": owned["cash"] + a["amount"]}
    assert daily.holdings_advice(s, sold, market, i, rules, [], done)[0] == []


def test_holdings_advice_uses_the_strategys_own_smallest_trade():
    s, market, rules, state, i = _model()
    owned = _owned(s, state, market, i)
    gap = 0.03 * state.value * 0.1
    owned["VAGT.DE"] -= gap / (market.price["VAGT.DE"][i] * market.scale["VAGT.DE"][i])
    owned["cash"] += gap
    assert [a["fund"] for a in daily.holdings_advice(s, state, market, i, rules, [], owned)[0]] == ["VAGT.DE"]
    patient = daily.engine.replace(s, min_trade=0.05)
    assert daily.holdings_advice(patient, state, market, i, rules, [], owned)[0] == []


def test_new_cash_is_invested_without_spending_more_than_there_is():
    s, market, rules, state, i = _model()
    advice, total = daily.holdings_advice(s, state, market, i, rules, [], {"cash": 20000.0})
    assert total == 20000 and {a["action"] for a in advice} == {"buy"} and len(advice) == 3
    assert sum(a["amount"] for a in advice) * (1 + rules.cost) <= 20000
    assert all(a["shares"] == int(a["shares"]) for a in advice)


def test_holdings_size_the_followed_strategys_advice(tmp_path):
    (tmp_path / "holdings.csv").write_text("fund,shares\ncash,20000\n")
    run(tmp_path)
    d = store.decisions(store.connect(tmp_path / "tk.db"), "mix_30_30_40_b2", 1)[0]
    assert d["your_value"] == 20000 and 0 < sum(a["amount"] for a in d["advice"]) <= 20000
    assert "sized to your holdings" in (tmp_path / "status.txt").read_text()


@pytest.mark.parametrize("text", ["fund,shares\nDBPG.DE,5\n", "fund,shares\ncash,abc\n", "fund,shares\ncash,-5\n",
                                  "fund,shares\ncash,1\ncash,2\n", "fund,shares\ncash,100\nXXX,5\n"])
def test_bad_holdings_raise_an_alert_and_advise_nothing(tmp_path, text):
    (tmp_path / "holdings.csv").write_text(text)
    run(tmp_path)
    db = store.connect(tmp_path / "tk.db")
    assert "holdings" in store.open_alerts(db)
    assert store.decisions(db, "mix_30_30_40_b2", 1)[0]["advice"] == []
    assert "No actions needed" not in (tmp_path / "status.txt").read_text()


def test_the_next_trade_line_counts_the_buffer():
    cfg = daily.config.load(CONFIG)

    def line(*windows, buffer=0.02):
        g = {"signal": "SPY", "buffer": buffer, "windows": [{"distance": d, "held": h} for d, h in windows]}
        return daily.next_trade(cfg, [{"signals": [g]}])

    assert "falls about 2.3% (sell)" in line((0.003, True), (0.03, True)) and "close" not in line((0.003, True))
    assert "falls about 1.0% (sell)" in line((-0.01, True))  # below the average, inside the buffer: still held
    out = line((-0.013, False), (0.009, True))
    assert "rises about 1.3% (buy)" in out and "falls about 2.9% (sell)" in out
    assert "falls about 0.3% (sell)" in line((0.003, True), buffer=0.0)


def test_a_strategys_trade_limits_are_named_in_the_rules_column(tmp_path):
    text = CONFIG.read_text().replace('rebalance = "monthly"', 'rebalance = "monthly"\nmin_trade = 0.05\nmin_step = 0.33', 1)
    (tmp_path / "c.toml").write_text(text)
    outbox = Outbox()
    daily.run(tmp_path / "c.toml", now=EVENING, fetch=fetch, second_close=second_close, senders=outbox.senders,
              pinger=lambda suffix="": None, data_root=tmp_path)
    assert (tmp_path / "status.txt").read_text().count("steps ≥ 33%; rebalance ≥ 5%") == 1


def test_the_backtest_tables_run_every_followed_strategy_from_one_day():
    cfg = config.load(CONFIG)
    market = engine.build_market(cfg, PX)
    follow = ("mix_30_30_40", "mix_30_30_40_b2")
    history = {sid: engine.backtest(cfg.strategies[sid], market, engine.Rules.from_config(cfg), start=start)[0]
               for sid, start in zip(follow, (pd.Timestamp("1999-01-04"), pd.Timestamp("2000-08-30")))}

    def starts(first):
        got = daily.same_start(cfg, market, engine.Rules.from_config(cfg), history, follow, first, DAY)
        return [v.index[0] for v in got.values()]
    assert starts(date(2001, 1, 1)) == [pd.Timestamp("2000-12-29")] * 2
    # A start too recent to cover 25 years, or before one of them has data, or none: the first day all have data.
    for first in (date(2026, 1, 1), date(1999, 6, 1), None):
        assert starts(first) == [pd.Timestamp("2000-08-30")] * 2
