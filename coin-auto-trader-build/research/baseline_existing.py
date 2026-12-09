"""
Baseline: the bot's EXISTING strategy (RsiMaCrossStrategy, current defaults) on
real Upbit 15-minute candles, one market at a time.

Three variants per market and window:
  asis    : the bot's own patches/backtest.py run_backtest, unmodified.
            It decides on bar i's close and FILLS AT THAT SAME CLOSE, charges
            0.05% fee per side and no slippage (optimistic).
  next05  : same decisions loop, but the order fills at the NEXT bar's open with
            0.05% fee + 0.05% slippage per side (harness base case).
  next15  : as next05 with 0.15% slippage per side (stress).
Windows: full (~180 days) and oos (last 35% of time, fresh start).

Usage: python3 baseline_existing.py [n_processes=4]
"""
from __future__ import annotations

import os
import sys
import tempfile
from multiprocessing import Pool
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "patches"))
if os.path.isdir("/dev/shm"):
    tempfile.tempdir = "/dev/shm"      # run_backtest saves its ledger JSON every bar

import numpy as np
import pandas as pd

import harness as hz
from backtest import run_backtest
from exchange import UPBIT_FEE_RATE
from strategy import PositionState, RsiMaCrossStrategy

BUDGET = 1_000_000.0
MIN_BARS = 30
PARAMS = dict(stop_loss_pct=0.05, trail_start_pct=0.05, trail_drawdown_pct=0.03,
              use_pullback_entry=True, pullback_rsi_below=55,
              use_strong_trend_entry=True, strong_entry_rsi_max=65)
OUT = HERE / "baseline_existing_results.csv"


class FastStrategy(RsiMaCrossStrategy):
    """Identical decisions, but only the last TAIL rows are handed to decide().

    The strategy uses plain rolling(5), rolling(20) means and a rolling(14) RSI
    and reads only the last two values, so rows older than ~40 bars cannot
    affect the result. This turns the O(n^2) backtest into O(n).
    (Equivalence is checked by --check.)"""
    TAIL = 64

    def decide(self, df, position=None):
        return super().decide(df.iloc[-self.TAIL:], position)


def run_next_open(df: pd.DataFrame, strategy, budget: float, fee: float,
                  slippage: float, min_bars: int = MIN_BARS) -> dict:
    """Same decision loop as run_backtest, but orders fill at the next bar's open
    with slippage. Position bookkeeping mirrors ledger.py (entry price = KRW
    spent / volume, high water from closes, bars_held counted per bar)."""
    o = df["open"].to_numpy(float)
    c = df["close"].to_numpy(float)
    cash, vol, cost, hw, held_bars = budget, 0.0, 0.0, 0.0, 0
    pending = None
    rets, reasons = [], []
    eq = np.empty(len(df) - min_bars)
    for i in range(min_bars, len(df)):
        if pending == "buy" and vol == 0 and cash > 1000:
            px = o[i] * (1 + slippage)
            vol = cash * (1 - fee) / px
            cost, cash = cash, 0.0
            hw, held_bars = cost / vol, 0
        elif pending == "sell" and vol > 0:
            cash = vol * o[i] * (1 - slippage) * (1 - fee)
            rets.append(cash / cost - 1)
            vol = cost = hw = 0.0
            held_bars = 0
        pending = None
        price = c[i]
        if vol > 0:
            held_bars += 1
            hw = max(hw, price)
            pos = PositionState(entry_price=cost / vol, high_water=max(hw, cost / vol),
                                bars_held=held_bars)
        else:
            pos = PositionState()
        d = strategy.decide(df.iloc[max(0, i - 80): i + 1], pos)
        if d.signal == "buy" and vol == 0:
            pending = "buy"
        elif d.signal == "sell" and vol > 0:
            pending = "sell"
            reasons.append(d.reason.split(" ")[0])
        eq[i - min_bars] = cash + vol * price
    final = eq[-1]
    rets = np.array(rets)
    wins, losses = rets[rets > 0], rets[rets <= 0]
    peak = np.maximum.accumulate(np.concatenate([[budget], eq]))
    return {"pnl_pct": (final / budget - 1) * 100, "n_sells": len(rets),
            "win_rate_pct": (len(wins) / len(rets) * 100) if len(rets) else np.nan,
            "avg_trade_pct": rets.mean() * 100 if len(rets) else np.nan,
            "avg_win_pct": wins.mean() * 100 if len(wins) else np.nan,
            "avg_loss_pct": losses.mean() * 100 if len(losses) else np.nan,
            "max_dd_pct": float((1 - np.concatenate([[budget], eq]) / peak).max() * 100),
            "exposure_pct": np.nan, "rets": rets, "reasons": reasons}


def one_market(args):
    market, df, oos_start = args
    row = {"market": market, "bars": len(df), "start": df.index[0], "end": df.index[-1]}
    extra = {"reasons": [], "rets05": []}
    for win, d in (("full", df), ("oos", df[df.index >= oos_start])):
        if len(d) < MIN_BARS + 50:
            continue
        r = run_backtest(d, FastStrategy(**PARAMS), BUDGET, min_bars=MIN_BARS)
        sells = [t for t in r["trades"] if t["side"] == "sell"]
        row.update({
            f"{win}_bars": len(d),
            f"{win}_bh_pct": r["buy_and_hold_pct"],
            f"{win}_asis_pct": r["pnl_pct"],
            f"{win}_asis_sells": r["num_sells"],
            f"{win}_asis_win_rate_pct": r["win_rate_pct"],
            f"{win}_asis_profit_factor": r["profit_factor"],
            f"{win}_asis_max_dd_pct": r["max_drawdown_pct"],
        })
        for tag, slip in (("next05", hz.SLIPPAGE), ("next15", hz.SLIPPAGE_STRESS)):
            n = run_next_open(d, FastStrategy(**PARAMS), BUDGET, hz.FEE, slip)
            row.update({f"{win}_{tag}_pct": n["pnl_pct"], f"{win}_{tag}_sells": n["n_sells"],
                        f"{win}_{tag}_win_rate_pct": n["win_rate_pct"],
                        f"{win}_{tag}_avg_trade_pct": n["avg_trade_pct"],
                        f"{win}_{tag}_avg_win_pct": n["avg_win_pct"],
                        f"{win}_{tag}_avg_loss_pct": n["avg_loss_pct"],
                        f"{win}_{tag}_max_dd_pct": n["max_dd_pct"]})
            if tag == "next05" and win == "full":
                extra["reasons"] = n["reasons"]
                extra["rets05"] = list(n["rets"])
        if win == "full":
            extra["asis_reasons"] = [t["reason"].split(" ")[0] for t in sells]
    return row, extra


def check_equivalence(data):
    """FastStrategy must reproduce the unmodified strategy exactly."""
    m = "KRW-BTC" if "KRW-BTC" in data else sorted(data)[0]
    d = data[m].iloc[:2500]
    a = run_backtest(d, RsiMaCrossStrategy(**PARAMS), BUDGET, min_bars=MIN_BARS)
    b = run_backtest(d, FastStrategy(**PARAMS), BUDGET, min_bars=MIN_BARS)
    same = (a["final_value"] == b["final_value"]
            and [(t["i"], t["side"]) for t in a["trades"]] == [(t["i"], t["side"]) for t in b["trades"]])
    print(f"equivalence check on {m} (2500 bars, {a['num_trades']} trades): "
          f"{'IDENTICAL' if same else 'MISMATCH'}")
    if not same:
        raise SystemExit("FastStrategy differs from the original strategy - abort")


def summarize(df: pd.DataFrame, win: str) -> pd.DataFrame:
    bh = df[f"{win}_bh_pct"]
    rows = {}
    rows["buy_and_hold (no costs)"] = [bh.mean(), bh.median(), (bh > 0).mean() * 100, np.nan, np.nan]
    for tag, label in (("asis", "asis: same-close fill, fee 0.05%, no slip"),
                       ("next05", "next-open fill, fee 0.05% + slip 0.05%"),
                       ("next15", "next-open fill, fee 0.05% + slip 0.15%")):
        s = df[f"{win}_{tag}_pct"]
        rows[label] = [s.mean(), s.median(), (s > 0).mean() * 100, (s > bh).mean() * 100,
                       df[f"{win}_{tag}_sells"].mean()]
    return pd.DataFrame(rows, index=["mean_%", "median_%", "pct_profitable",
                                     "pct_beating_B&H", "avg_round_trips"]).T


def main():
    nproc = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 4
    data = hz.load_m15(min_bars=1000)
    panels = hz.build_panels(data, fields=("close",))
    idx = panels["close"].index
    ins, oos = hz.split_in_out(idx, 0.65)
    print(f"m15 markets: {len(data)} | {idx[0]} .. {idx[-1]} | OOS starts {oos[0]}")
    print(f"bot backtester fee: {UPBIT_FEE_RATE} per side, slippage: none, fill: signal bar close")
    print(f"strategy params: {PARAMS}")
    check_equivalence(data)

    jobs = [(m, d[["open", "high", "low", "close", "volume"]], oos[0]) for m, d in data.items()]
    with Pool(nproc) as pool:
        out = pool.map(one_market, jobs, chunksize=1)
    res = pd.DataFrame([r for r, _ in out]).sort_values("market")
    res.to_csv(OUT, index=False, float_format="%.4f")
    print(f"\nsaved {OUT} ({len(res)} markets)")

    pd.set_option("display.width", 200, "display.float_format", "{:.2f}".format)
    for win in ("full", "oos"):
        sub = res.dropna(subset=[f"{win}_bh_pct"])
        print(f"\n=== {win.upper()} window, {len(sub)} markets, "
              f"mean bars {sub[f'{win}_bars'].mean():.0f} ===")
        print(summarize(sub, win))
    rets = np.array([x for _, e in out for x in e["rets05"]])
    print(f"\npooled round trips (full, next05): n={len(rets)}, mean {rets.mean()*100:+.3f}%, "
          f"median {np.median(rets)*100:+.3f}%, win rate {(rets > 0).mean()*100:.1f}%, "
          f"avg win {rets[rets > 0].mean()*100:+.2f}%, avg loss {rets[rets <= 0].mean()*100:+.2f}%")
    reasons = pd.Series([x for _, e in out for x in e["reasons"]]).value_counts()
    print("exit reasons (full, next05):")
    print(reasons.to_string())
    cols = ["market", "full_bh_pct", "full_asis_pct", "full_next05_pct", "full_next15_pct",
            "full_next05_sells", "oos_bh_pct", "oos_asis_pct", "oos_next05_pct"]
    print("\nper market:")
    print(res[cols].to_string(index=False))


if __name__ == "__main__":
    main()
