"""Shadow replay of the paper book over sessions it was not run.

Answers one question: what would the book have earned had it been run, as
designed, on every session of a window where it was not? It is the honest
counterpart to the account's real equity, which over such a window reflects a
STALE book — the last run's positions held untouched, with no rebalance and no
vol-target response.

How it works. It builds the scoring frame and panel exactly as
``paper_trade_book.main`` does, starts from the ledger as COMMITTED at the
last real run (read from git, so a real run later the same day cannot
contaminate the start), and calls ``compute_targets`` once per session with
the panel, the regime series and the returns each sliced to what that session
could have known:

- panel rows dated <= the session (``compute_targets`` takes "today" from the
  panel's last date, so slicing IS the replay);
- the market's next-day return only for dates BEFORE the session, since the
  value stored at a date is that date's return INTO the next session;
- per-name returns through the session, which advance the shadow book's
  unit-return series exactly as a live run does.

Accounting is the BACKTEST's (``tournament/long_short.py``), so the numbers
are comparable with the gauntlet's: weights held constant between rebalances,
``gross_t = sum(w * ret_t)``, turnover ``0.5 * sum|delta w|`` on rebalance
sessions plus ``0.5 * |w|`` for forced exits, ``net_t = gross_t -
cost_bps/1e4 * turnover_t``. The live book also trims drift on hold days; the
backtest charges nothing for that, and neither does this.

What it is NOT:

- Not share-level. It replays the SELECTED book. Live, shorts are held in
  whole shares and the unsizeable ones are dropped (83 of 294 at 0.66 gross on
  2026-11-16), so the account's realized short leg is narrower than this one.
- Not intraday-faithful. A live run scores off a partial session bar; this
  scores off the completed close.
- Not an order path. It never writes models/prod/book_state.json, never
  constructs a broker that can trade, and never submits anything.

    python -m new_pipeline.scripts.shadow_book --state-ref <commit> \\
        --out models/prod/evidence/shadow_<start>_<end>
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import polars as pl
from new_pipeline.evaluation.promotion import PromotionRegistry
from new_pipeline.scripts.paper_trade_book import (
    _BACKFILL_WINDOW_DAYS,
    LONG_SHORT_KEY,
    compute_targets,
)
from new_pipeline.tournament.trainer import load_booster, predict_proba

_logger = logging.getLogger(__name__)
STATE_PATH = "models/prod/book_state.json"
NEW_YORK = ZoneInfo("America/New_York")


def state_at(ref: str) -> dict:
    """The ledger as committed at ``ref`` — never the working file."""
    raw = subprocess.run(["git", "show", f"{ref}:{STATE_PATH}"], check=True,
                         capture_output=True, text=True).stdout
    return json.loads(raw)


def replay(panel: pl.DataFrame, params: dict, state: dict, market_by_date: dict,
           returns_by_date: dict, sessions: list, causal_span: int = 252) -> list[dict]:
    """One row per session: the P&L of the weights in force entering it, then
    the book's decision AT it. Pure — no I/O — so it can be tested on fakes.

    The weights entering the first session are ``state['held']``: the targets
    the last real run set, which is what the book would have held."""
    cost = float(params.get("cost_bps", 0.0)) / 1e4
    weights = dict(state.get("held", {}))
    rows = []
    for session in sessions:
        rets = returns_by_date.get(session, {})
        forced = [t for t in weights if t not in rets]
        turnover = 0.5 * sum(abs(weights.pop(t)) for t in forced)
        gross = float(sum(w * rets[t] for t, w in weights.items()))
        targets, state = compute_targets(
            panel.filter(pl.col("date") <= session), params, state,
            {d: v for d, v in market_by_date.items() if d < session},
            causal_span=causal_span,
            returns_by_date={d: v for d, v in returns_by_date.items() if d <= session})
        rebalanced = state.get("last_rebalance_date") == str(session)
        if rebalanced:
            names = set(weights) | set(targets)
            turnover += 0.5 * sum(abs(targets.get(t, 0.0) - weights.get(t, 0.0))
                                  for t in names)
            weights = dict(targets)
        rows.append({
            "date": session, "gross": gross, "turnover": turnover,
            "net": gross - cost * turnover, "rebalanced": rebalanced,
            "book_gross": float(sum(abs(w) for w in weights.values())),
            "n_long": sum(1 for w in weights.values() if w > 0),
            "n_short": sum(1 for w in weights.values() if w < 0),
            "forced_exits": len(forced),
        })
    return rows


def stale_returns(start_weights: dict, returns_by_date: dict, sessions: list) -> dict:
    """{session: gross return of the START book held unchanged}.

    The same selected weights the replay starts from, never re-targeted, with
    forced exits dropped as the backtest drops them. Against the replay it
    isolates what running the book would have changed (rebalances and the vol
    target); against the account it isolates the selected-versus-executed gap
    (whole-share shorts, fills, drift) from the decision not to run."""
    weights = dict(start_weights)
    out = {}
    for session in sessions:
        rets = returns_by_date.get(session, {})
        for name in [t for t in weights if t not in rets]:
            weights.pop(name)
        out[session] = float(sum(w * rets[t] for t, w in weights.items()))
    return out


def account_history(start: date, end: date, capital: float) -> dict:
    """{session: account P&L as a fraction of capital}, read-only."""
    from alpaca.trading.client import TradingClient
    from alpaca.trading.requests import GetPortfolioHistoryRequest

    client = TradingClient(os.environ["QA_ALPACA__API_KEY"],
                           os.environ["QA_ALPACA__SECRET_KEY"], paper=True)
    hist = client.get_portfolio_history(GetPortfolioHistoryRequest(
        timeframe="1D", start=f"{start}T00:00:00-05:00",
        end=f"{end + timedelta(days=1)}T00:00:00-05:00"))
    # Alpaca stamps each daily row at 20:00 New York (01:00 UTC the NEXT day;
    # the Thanksgiving-week half day at 17:00). Converting in the container's
    # UTC shifted every row forward a day — onto Saturdays and Thanksgiving,
    # with Mondays missing. Convert in New York. profit_loss is the API's own
    # daily P&L: it equals the equity delta on a quiet day and, unlike it,
    # excludes deposits and withdrawals.
    return daily_pnl(hist.timestamp, hist.profit_loss, start, end, capital)


def daily_pnl(timestamps, profit_loss, start: date, end: date, capital: float) -> dict:
    """{New York session date: P&L / capital} for sessions in (start, end]."""
    out = {}
    for ts, pnl in zip(timestamps, profit_loss, strict=True):
        day = datetime.fromtimestamp(ts, tz=NEW_YORK).date()
        if pnl is not None and start < day <= end:
            out[day] = float(pnl) / capital
    return out


def spy_returns(start: date, end: date) -> dict:
    """{session: SPY close-to-close return}, for market context only."""
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    client = StockHistoricalDataClient(os.environ["QA_ALPACA__API_KEY"],
                                       os.environ["QA_ALPACA__SECRET_KEY"])
    bars = client.get_stock_bars(StockBarsRequest(
        symbol_or_symbols="SPY", timeframe=TimeFrame.Day,
        start=start - timedelta(days=7), end=end + timedelta(days=1),
        adjustment="all")).data.get("SPY", [])
    closes = sorted((b.timestamp.astimezone(NEW_YORK).date(), float(b.close))
                    for b in bars)
    return {d: c / p - 1.0 for (_, p), (d, c) in zip(closes, closes[1:], strict=False)
            if start < d <= end}


def plot_shadow(rows: list[dict], path: Path, title: str) -> None:
    """Cumulative shadow vs account vs SPY, plus daily net returns.

    Both panels use integer session positions labelled with dates: sessions
    are not evenly spaced in calendar time (weekends, Thanksgiving), and a
    shared x-axis cannot mix date coordinates with bar positions — the first
    draft did, and collapsed every line onto one edge of the frame."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    x = np.arange(len(rows))
    labels = [r["date"].strftime("%b %d") for r in rows]
    shadow = np.cumsum([r["net"] for r in rows]) * 100
    account = np.cumsum([r["account"] or 0.0 for r in rows]) * 100
    spy = (np.cumprod([1 + (r["spy"] or 0.0) for r in rows]) - 1) * 100
    stale = np.cumsum([r.get("stale") or 0.0 for r in rows]) * 100
    fig, (top, bottom) = plt.subplots(
        2, 1, figsize=(10, 7), sharex=True, gridspec_kw={"height_ratios": [3, 2]})
    for i, r in enumerate(rows):
        if r["rebalanced"]:
            top.axvspan(i - 0.5, i + 0.5, color="#2563eb", alpha=0.10, lw=0)
            bottom.axvspan(i - 0.5, i + 0.5, color="#2563eb", alpha=0.10, lw=0)
    top.plot(x, shadow, color="#2563eb", lw=2.2, marker="o", ms=3,
             label="Shadow: book run as designed (net of 10 bps)")
    top.plot(x, stale, color="#7c3aed", lw=1.6, ls=":",
             label="Stale: last run's SELECTED book held, never re-run")
    top.plot(x, account, color="#dc2626", lw=2.2, marker="o", ms=3,
             label="Account: actual (last run's book held, never re-run)")
    top.plot(x, spy, color="#6b7280", lw=1.4, ls="--",
             label="SPY (context; the book is dollar-neutral, NOT beta-neutral)")
    top.axhline(0, color="black", lw=0.6)
    top.set_ylabel("cumulative return, % of capital")
    top.set_title(title, fontsize=11)
    top.legend(loc="best", fontsize=8.5, framealpha=0.85)
    top.grid(alpha=0.25)
    width = 0.38
    bottom.bar(x - width / 2, [r["net"] * 100 for r in rows], width,
               color="#2563eb", label="shadow")
    bottom.bar(x + width / 2, [(r["account"] or 0.0) * 100 for r in rows], width,
               color="#dc2626", label="account")
    bottom.axhline(0, color="black", lw=0.6)
    bottom.set_xticks(x)
    bottom.set_xticklabels(labels, rotation=45, fontsize=8)
    bottom.set_ylabel("daily, % of capital")
    bottom.legend(loc="best", fontsize=8.5, framealpha=0.85)
    bottom.grid(alpha=0.25, axis="y")
    fig.text(0.99, 0.005, "shaded = sessions where the shadow book rebalanced",
             ha="right", fontsize=7.5, color="#6b7280")
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)


def main() -> None:  # pragma: no cover - operational I/O around tested core
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state-ref", required=True,
                        help="git ref whose committed ledger starts the replay "
                             "(the last real run's state commit)")
    parser.add_argument("--end", default=None,
                        help="last session to replay (default: the last session "
                             "before today, i.e. the last COMPLETE close)")
    parser.add_argument("--lookback-days", type=int, default=420)
    parser.add_argument("--registry", default="./models/prod/promotion_registry.json")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    # Same champion configuration as paper_trade_book.main — the book must be
    # scored by the frame it was promoted under.
    from new_pipeline.api.overrides import build_overridden_config

    body = json.loads(Path("new_pipeline/config/champion_run_body.json").read_text())
    overrides = body["overrides"]
    overrides.pop("news", None)
    overrides.setdefault("fusion", {})["enabled"] = False
    overrides.setdefault("system", {})["run_mode"] = "paper"
    cfg = build_overridden_config(overrides)
    champions = PromotionRegistry(args.registry).active_champions()
    manifest_path = Path(champions[LONG_SHORT_KEY])
    params = json.loads(manifest_path.read_text())["best_params"]
    boosters = {}
    for candidate in sorted(manifest_path.parent.glob("*_candidate.json")):
        if candidate.name.startswith("universe_long_short"):
            continue
        selected = json.loads(candidate.with_name(candidate.name.replace(
            "_candidate.json", "_candidate_features.json")).read_text())
        key = selected.get("metadata", {}).get("sector", candidate.stem)
        boosters[key] = (load_booster(candidate), selected["features"])

    state = state_at(args.state_ref)
    start = date.fromisoformat(state["last_return_date"])

    from new_pipeline.adapters import StaticUniverseProvider
    from new_pipeline.adapters.factory import build_fundamentals_source
    from new_pipeline.tournament.pipeline import build_training_frame

    universe = StaticUniverseProvider(
        Path(cfg.data.universe_path) if cfg.data.universe_path else None)
    sectors = universe.sectors()
    frame = build_training_frame(
        list(sectors), sectors, date.today() - timedelta(days=args.lookback_days),
        date.today(), cfg=cfg,
        fundamentals_source=build_fundamentals_source(cfg, universe),
        membership=universe.members())
    market_by_date = dict(
        frame.select("date", "market_next_ret").drop_nulls().unique(subset=["date"])
        .sort("date").iter_rows())
    rows = []
    for key, (booster, selected) in boosters.items():
        sub = frame.filter(pl.col("sector") == key).with_columns(
            pl.col(selected).fill_nan(None)).drop_nulls(subset=selected)
        if not sub.is_empty():
            rows.append(sub.select("date", "ticker", "sector").with_columns(
                pl.Series("score", predict_proba(booster, sub.select(selected).to_numpy()))))
    panel = pl.concat(rows)
    latest = frame["date"].max()
    recent = (frame.select("date", "ticker", "close").sort(["ticker", "date"])
              .with_columns((pl.col("close") / pl.col("close").shift(1).over("ticker")
                             - 1.0).alias("ret"))
              .drop_nulls("ret")
              .filter(pl.col("date") > latest - timedelta(days=_BACKFILL_WINDOW_DAYS)))
    returns_by_date: dict = {}
    for d, t, r in recent.select("date", "ticker", "ret").iter_rows():
        returns_by_date.setdefault(d, {})[t] = r

    end = (date.fromisoformat(args.end) if args.end
           else max(d for d in returns_by_date if d < date.today()))
    sessions = sorted(d for d in returns_by_date if start < d <= end)
    _logger.info("replaying %d sessions %s..%s from the ledger at %s",
                 len(sessions), sessions[0], sessions[-1], args.state_ref)

    capital = cfg.execution.account_capital
    out_rows = replay(panel, params, state, market_by_date, returns_by_date, sessions,
                      causal_span=params.get("causal_window_days", 252))
    actual = account_history(start, end, capital)
    spy = spy_returns(start, end)
    stale = stale_returns(state["held"], returns_by_date, sessions)
    for row in out_rows:
        row["account"] = actual.get(row["date"])
        row["spy"] = spy.get(row["date"])
        row["stale"] = stale.get(row["date"])

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(out_rows).write_csv(out / "shadow_daily.csv")
    net = np.array([r["net"] for r in out_rows])
    acct = np.array([r["account"] or 0.0 for r in out_rows])
    spyr = np.array([r["spy"] or 0.0 for r in out_rows])
    curve = np.cumsum(net)
    summary = {
        "state_ref": args.state_ref, "start_after": str(start), "end": str(end),
        "sessions": len(out_rows), "capital": capital,
        "cost_bps": params.get("cost_bps"),
        "shadow_net_return": float(net.sum()),
        "shadow_gross_return": float(sum(r["gross"] for r in out_rows)),
        "shadow_cost": float(sum(r["gross"] - r["net"] for r in out_rows)),
        "shadow_vol_annual": float(net.std(ddof=1) * np.sqrt(252)) if len(net) > 1 else None,
        "shadow_max_drawdown": float((curve - np.maximum.accumulate(
            np.concatenate([[0.0], curve]))[1:]).min()),
        "stale_selected_return": float(sum(stale.values())),
        "account_return": float(acct.sum()),
        "account_vol_annual": float(acct.std(ddof=1) * np.sqrt(252)) if len(acct) > 1 else None,
        "spy_return": float(np.prod(1 + spyr) - 1),
        "rebalances": [{"date": str(r["date"]), "book_gross": round(r["book_gross"], 4),
                        "n_long": r["n_long"], "n_short": r["n_short"]}
                       for r in out_rows if r["rebalanced"]],
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str))
    plot_shadow(out_rows, out / "shadow_vs_account.png",
                f"Paper book, {sessions[0]:%b %d} - {end:%b %d %Y}: "
                f"shadow {summary['shadow_net_return']:+.2%} vs account "
                f"{summary['account_return']:+.2%} (SPY {summary['spy_return']:+.2%})")
    print(json.dumps(summary, indent=1, default=str))


if __name__ == "__main__":
    main()
