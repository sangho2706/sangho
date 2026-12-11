#!/usr/bin/env python3
"""Baseline for round 2: E_btc_timing (hold KRW-BTC while daily close > SMA(N),
else cash) through the walk-forward framework.

Run:  python3 -B run_baseline_e.py
Writes baseline_e_fixed50.json, baseline_e_grid.json and prints summaries.

  E_fixed50 : N = 50 in every window (the rule now in the bot). NOTE: N=50 was
              picked by the earlier study on 2023-08-28..2025-08-05, which lies
              inside this OOS span, so this run is NOT a clean out-of-sample
              test for those dates; it is the reference line.
  E_grid    : N chosen per train window from N in (20, 30, 50, 75, 100, 150, 200)
              by highest train Sharpe (pre-registered rule).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import wf  # noqa: E402

E_GRID = (20, 30, 50, 75, 100, 150, 200)


def e_btc_timing(panels, N):
    c = panels["close"][wf.BTC]
    on = (c > c.rolling(int(N), min_periods=int(N)).mean()).astype(float)
    return pd.DataFrame({wf.BTC: on}, index=c.index)


def main():
    panels = wf.load_daily_panels(markets=[wf.BTC, "KRW-ETH"])
    print("data", panels["close"].index[0].date(), "..", panels["close"].index[-1].date())
    runs = {
        "baseline_e_fixed50.json": wf.Strategy("E_fixed50", e_btc_timing, [dict(N=50)],
                                               markets=[wf.BTC], family="E_btc_timing"),
        "baseline_e_grid.json": wf.Strategy("E_grid", e_btc_timing, [dict(N=n) for n in E_GRID],
                                            markets=[wf.BTC], family="E_btc_timing"),
    }
    for fname, s in runs.items():
        res = wf.run_walk_forward(s, panels)
        wf.save_json(res, HERE / fname)
        print(wf.summarize(res))
        print("  windows:", "; ".join(f"{w['test_start']} {w['params']} {w['test_return']:+.1%}"
                                       for w in res["windows"]))
        print()


if __name__ == "__main__":
    main()
