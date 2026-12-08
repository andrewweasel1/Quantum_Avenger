"""Shadow replay: causal slicing, P&L timing, and the backtest's accounting."""

from datetime import date, timedelta

import numpy as np
import polars as pl
import pytest
from new_pipeline.scripts import shadow_book
from new_pipeline.scripts.paper_trade_book import compute_targets
from new_pipeline.scripts.shadow_book import replay


def _panel(days, names, scores_by_day):
    rows = [{"date": d, "ticker": t, "sector": "Tech", "score": scores_by_day[i][j]}
            for i, d in enumerate(days) for j, t in enumerate(names)]
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date))


def _business_days(start, n):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _hold(panel, params, state, market, causal_span=252, returns_by_date=None):
    return dict(state.get("held", {})), state


def test_each_session_is_decided_only_on_what_it_could_have_known(monkeypatch):
    """The market value stored at a date is that date's return INTO the next
    session, so a session may only see it for dates strictly before itself.
    Scores and per-name returns are known through the session's own close."""
    days = _business_days(date(2021, 1, 4), 5)
    seen = []

    def spy(panel, params, state, market, causal_span=252, returns_by_date=None):
        seen.append((panel["date"].max(), max(market), max(returns_by_date)))
        return _hold(panel, params, state, market)

    monkeypatch.setattr(shadow_book, "compute_targets", spy)
    replay(_panel(days, ["A", "B"], [[1, 2]] * 5), {}, {"held": {"A": 0.5, "B": -0.5}},
           {d: 0.001 for d in days}, {d: {"A": 0.0, "B": 0.0} for d in days}, days[1:])
    assert len(seen) == 4
    for (panel_max, market_max, returns_max), session in zip(seen, days[1:], strict=True):
        assert panel_max == session, "scores through the session's close"
        assert returns_max == session, "per-name returns through the session"
        assert market_max < session, "no next-day market return the session could not know"


def test_a_decision_earns_the_next_session_not_its_own(monkeypatch):
    """The live book trades near the close, so weights set AT a session earn
    from that close onward. Crediting a session with its own decision would
    hand the replay the return it was deciding on."""
    days = _business_days(date(2021, 1, 4), 3)

    def flip(panel, params, state, market, causal_span=252, returns_by_date=None):
        new = {"A": -1.0}
        return new, {**state, "held": new,
                     "last_rebalance_date": str(panel["date"].max())}

    monkeypatch.setattr(shadow_book, "compute_targets", flip)
    rows = replay(_panel(days, ["A"], [[1]] * 3), {"cost_bps": 0.0}, {"held": {"A": 1.0}},
                  {d: 0.0 for d in days}, {d: {"A": 0.10} for d in days}, days[1:])
    assert rows[0]["gross"] == pytest.approx(0.10), "long 1.0 was held INTO session 1"
    assert rows[1]["gross"] == pytest.approx(-0.10), "the flip made at session 1 earns session 2"


def test_forced_exits_and_costs_follow_the_backtest_accounting(monkeypatch):
    """tournament/long_short.py: turnover is 0.5*sum|dw| on a rebalance plus
    0.5*|w| per forced exit, and net = gross - cost_bps/1e4 * turnover."""
    days = _business_days(date(2021, 1, 4), 3)
    monkeypatch.setattr(shadow_book, "compute_targets", _hold)
    rows = replay(_panel(days, ["A"], [[1]] * 3), {"cost_bps": 10.0},
                  {"held": {"A": 0.5, "GONE": -0.5}},
                  {d: 0.0 for d in days}, {d: {"A": 0.02} for d in days}, days[1:2])
    row = rows[0]
    assert row["forced_exits"] == 1
    assert row["turnover"] == pytest.approx(0.25)
    assert row["gross"] == pytest.approx(0.5 * 0.02)
    assert row["net"] == pytest.approx(0.5 * 0.02 - 10.0 / 1e4 * 0.25)
    assert not row["rebalanced"] and row["n_short"] == 0


def test_the_real_book_holds_inside_the_grid_and_rebalances_on_it():
    """With the real compute_targets: sessions inside the 5-day spacing hold
    the weights (no turnover), and the 5th business day re-targets."""
    days = _business_days(date(2021, 1, 4), 8)
    names = [f"T{i}" for i in range(8)]
    panel = _panel(days, names, [[8, 7, 6, 5, 4, 3, 2, 1]] * 4
                   + [[1, 2, 3, 4, 5, 6, 7, 8]] * 4)
    params = {"quantile": 0.25, "rebalance_days": 5, "min_names_per_day": 4,
              "score_smoothing_days": 1, "cost_bps": 10.0}
    mkt = {d: 0.001 for d in days}
    rets = {d: {t: 0.001 * (i + 1) for i, t in enumerate(names)} for d in days}
    _, start = compute_targets(panel.filter(pl.col("date") <= days[0]), params, {},
                               {d: v for d, v in mkt.items() if d < days[0]}, 252,
                               returns_by_date={days[0]: rets[days[0]]})
    rows = replay(panel, params, start, mkt, rets, days[1:7])
    flags = [r["rebalanced"] for r in rows]
    assert flags == [False, False, False, False, True, False], flags
    assert all(r["turnover"] == 0.0 for r in rows[:4]), "hold days trade nothing"
    assert rows[4]["turnover"] > 0.0, "the scores reversed, so the rebalance turns the book"
    assert np.isclose(sum(r["net"] for r in rows),
                      sum(r["gross"] for r in rows) - 1e-3 * sum(r["turnover"] for r in rows))


def test_the_replay_never_mutates_the_ledger_it_starts_from(monkeypatch):
    """The start state is read from git and must come out unchanged: the
    replay is analysis, and nothing it does may leak into a real ledger."""
    days = _business_days(date(2021, 1, 4), 3)
    monkeypatch.setattr(shadow_book, "compute_targets", _hold)
    start = {"held": {"A": 0.5, "B": -0.5}, "unit_returns": [0.001]}
    snapshot = {"held": dict(start["held"]), "unit_returns": list(start["unit_returns"])}
    replay(_panel(days, ["A", "B"], [[1, 2]] * 3), {}, start, {d: 0.0 for d in days},
           {d: {"A": 0.01} for d in days}, days[1:])
    assert start == snapshot


def test_account_rows_land_on_their_new_york_session_date():
    """Alpaca stamps daily portfolio rows at 20:00 New York — 01:00 UTC the
    NEXT day — and the Thanksgiving-week half day at 17:00. Read in UTC, every
    row shifted a day: onto Saturdays and Thanksgiving, with Mondays lost.
    These are the stamps the API actually returned for 2026-11-20..11-30."""
    from new_pipeline.scripts.shadow_book import daily_pnl

    stamps = [1795222800, 1795482000, 1795654800, 1795816800, 1796086800]
    pnl = [-691.16, 210.44, 23.14, 271.56, 401.32]
    got = daily_pnl(stamps, pnl, date(2026, 11, 19), date(2026, 11, 30), 100_000.0)
    assert sorted(got) == [date(2026, 11, 20), date(2026, 11, 23), date(2026, 11, 25),
                           date(2026, 11, 27), date(2026, 11, 30)]
    assert all(d.weekday() < 5 for d in got) and date(2026, 11, 26) not in got
    assert got[date(2026, 11, 20)] == pytest.approx(-0.0069116)


def test_the_stale_book_never_retargets_and_drops_forced_exits():
    """The comparison series: the start book held as-is. A name that loses
    its return is dropped from that session on, as the backtest drops it."""
    from new_pipeline.scripts.shadow_book import stale_returns

    d1, d2 = date(2021, 1, 5), date(2021, 1, 6)
    got = stale_returns({"A": 0.5, "B": -0.5},
                        {d1: {"A": 0.02, "B": 0.01}, d2: {"A": 0.02}}, [d1, d2])
    assert got[d1] == pytest.approx(0.5 * 0.02 - 0.5 * 0.01)
    assert got[d2] == pytest.approx(0.5 * 0.02), "B left the universe on d2"
