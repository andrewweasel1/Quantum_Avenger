# Shadow replay: 14 unrun sessions, 2026-11-17 .. 2026-12-07

The paper book was last run on 2026-11-16 and next run on 2026-12-08. In
between, SPY fell ~6.8% peak to trough over four sessions (Nov 17-20, with
-1.96% and -3.64% on the last two), rebounded +4.71% on Nov 23, and finished
the window -2.54%. This replays what the book would have done had it been run,
as designed, on every one of those sessions.

Produced by `new_pipeline/scripts/shadow_book.py --state-ref 6d53019` (the
committed Nov 16 ledger). Files: `shadow_daily.csv`, `summary.json`,
`shadow_vs_account.png`.

## Headline

| series | return, % of capital | what it is |
|---|---|---|
| **Shadow** | **-0.83%** | the book run as designed, net of 10 bps |
| Stale | -1.09% | the Nov 16 *selected* book, held unchanged |
| **Account** | **-1.30%** | what actually happened: Alpaca's daily P&L |
| SPY | -2.54% | market context |

Running the book would have lost **0.47% of capital less — about $470** — but
it would still have lost money. The missed runs made a bad stretch slightly
worse; they did not cause it.

## Where the $470 comes from

| step | difference | driver |
|---|---|---|
| shadow - stale | **+0.25%** | the value of running: three rebalances, and the vol target cutting gross 0.66 -> 0.62 -> 0.55 into the drawdown |
| stale - account | **+0.21%** | the selected book versus the one the account actually holds: whole-share shorts (~83 of 294 unsizeable), fills, drift, and stranded names |

The two are about equal. The second exists whether or not the book is run.
Dec 3 alone carries 0.29 points of it (stale +0.01%, account -0.28%), which
this replay cannot attribute to positions.

## Against expectation

The champion's backtest (net Sharpe 1.01 at a 5% vol target) implies about
**+0.28%** over 14 sessions. The shadow realized **-0.83%**: a shortfall of
1.11 points against a 14-session standard deviation of 1.29%, or **-0.86 sd**.
That is a poor two weeks, not evidence that anything is broken. Fourteen
sessions cannot distinguish the two.

The vol target behaved as designed: the shadow's realized vol was **5.47%**
against the 5% target (account 5.11%).

## The book is dollar-neutral, not beta-neutral

| | beta to SPY | R^2 |
|---|---|---|
| all 14 sessions | +0.139 | 0.59 |
| excluding the two days with \|SPY\| > 3% | **+0.237** | 0.60 |

Beta accounts for about -0.33% of the shadow's -0.83%. It is not an artifact
of the two extreme days: removing them makes it larger. It is a property of
the SELECTED book (the shadow holds all 294 shorts), so the whole-share short
truncation does not explain it.

This differs from the October drawdown attribution, which found market tilt
explained at most R^2 0.11 of the live book over a calmer window. Twelve or
fourteen observations cannot settle it. It is the one result here worth
watching over the next weeks rather than filing.

## What this replay is and is not

- **Weight-level.** It replays the selected book (294 shorts), not the
  whole-share book the account can hold (~211).
- **Completed closes.** Each session is scored off its final close; a live run
  scores off a partial bar.
- **Backtest accounting.** Costs on rebalance turnover (0.65 in total, so
  0.065%) and forced exits only. The live book also trims drift on hold days,
  which the backtest does not charge; at this book size that is a few basis
  points over the window.
- **Causal.** Each session sees scores and returns through its own close and
  the market's next-day return only for earlier dates (pinned by a test).
