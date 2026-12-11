#!/usr/bin/env python3
"""Run the round-2 strategies (r2_strategies.SPECS) through the walk-forward
framework (wf.py) with the pre-registered defaults.

Run:  python3 -B r2_run.py
Data: wf.load_daily_panels(markets=None) with UPBIT_EXT_DIR pointing at the full
      back-to-listing daily files from r2_download_long.py (KRW-BTC / KRW-ETH are
      the same ext files every earlier result used). All currently listed KRW
      markets are in the panel; the strategies choose coins point-in-time.

Pass 1 runs every strategy and registers its trials in trial_log.json.
Pass 2 re-runs every strategy unchanged (adds no trials), so criterion 4 of
every strategy is judged at the SAME final cumulative trial count N.

Extra robustness checks (reported, NOT part of the 7 criteria): 1-day extra
execution delay and slippage 0.30%/side. They are run against a temporary COPY
of trial_log.json, so they do not change the real counter (they are the same
rules under worse execution, not new rules to choose from).

Writes r2_<name>.json (full detail, pass 2) and r2_results.json (summary).
"""
from __future__ import annotations

import json
import math
import os
import shutil
import sys
import time
from pathlib import Path

os.environ.setdefault("UPBIT_EXT_DIR", "/tmp/claude-0/s/949277283019/scratchpad/ext_r2")
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import wf  # noqa: E402
import r2_strategies as R  # noqa: E402

SCR = Path("/tmp/claude-0/s/949277283019/scratchpad")
TMP_LOG = SCR / "r2_robust_trial_log.json"


def strategies():
    return [wf.Strategy(name, fn, grid, markets=None, family=name) for name, fn, grid in R.SPECS]


def delayed(fn):
    def g(panels, **p):
        return fn(panels, **p).shift(1).fillna(0.0)
    return g


def break_even(res) -> dict:
    """largest trial count N at which each half of criterion 4 would still pass."""
    st = res["stats"]
    r = wf.daily_returns(res["_equity"])
    n_dsr = 0
    for n in range(1, 20001):
        if wf.deflated_sharpe(r, n, st["sr_var_across_grid"])["dsr"] > 0.95:
            n_dsr = n
        else:
            break
    p = st["p_boot_raw"]
    n_sidak = int(math.floor(math.log(0.95) / math.log(1 - p))) if 0 < p < 1 else 0
    return dict(dsr_breakeven_N=n_dsr, sidak_breakeven_N=n_sidak,
                note="Sidak break-even uses the raw p at this run's resample count")


def period_returns(eq: pd.Series, btc: pd.Series, starts) -> dict:
    out = {}
    for s in starts:
        t = pd.Timestamp(s, tz="UTC")
        a, b = eq.loc[:t - wf.DAY], btc.loc[:t - wf.DAY]
        if not len(a):
            continue
        e2, b2 = eq.loc[t:], btc.loc[t:]
        r = wf.daily_returns(e2, float(a.iloc[-1]))
        out[s] = dict(strategy=float(e2.iloc[-1] / a.iloc[-1] - 1), btc=float(b2.iloc[-1] / b.iloc[-1] - 1),
                      strategy_sharpe=float(r.mean() / r.std(ddof=1) * math.sqrt(365)) if r.std() > 0 else 0.0,
                      strategy_maxdd=float((e2 / e2.cummax() - 1).min()))
    return out


def brief(res) -> dict:
    st, c = res["stats"], res["criteria"]
    return dict(oos_return=res["oos"]["total_return"], sharpe=res["oos"]["sharpe"],
                maxdd=res["oos"]["max_drawdown"], stress_return=res["oos_stress"]["total_return"],
                btc_sharpe=res["btc_hold"]["sharpe"], btc_maxdd=res["btc_hold"]["max_drawdown"],
                n_trials=st["n_trials"], dsr=st["dsr"], p_boot_raw=st["p_boot_raw"], p_boot_adj=st["p_boot_adj"],
                criteria={k: v for k, v in c.items()})


def main():
    t0 = time.time()
    panels = wf.load_daily_panels(markets=None)
    cl = panels["close"]
    print("data", cl.index[0].date(), "..", cl.index[-1].date(), "markets", cl.shape[1], flush=True)
    print("markets with a candle on 2018-03-24:", int(cl.loc["2018-03-24"].notna().sum()),
          "| 2020-01-01:", int(cl.loc["2020-01-01"].notna().sum()),
          "| 2022-01-01:", int(cl.loc["2022-01-01"].notna().sum()), flush=True)
    n0 = wf.trial_total()
    print("trial total before round 2:", n0, flush=True)
    for s in strategies():                                   # pass 1: register
        r = wf.run_walk_forward(s, panels, verbose=False)
        print(f"  pass1 {s.name}: ret {r['oos']['total_return']:+.1%} N {r['stats']['n_trials']} "
              f"({time.time()-t0:.0f}s)", flush=True)
    n1 = wf.trial_total()
    print("trial total after pass 1:", n1, flush=True)

    out = {"description": "Round 2 / direction 2 (point-in-time liquid-universe rotation, per-coin trend basket, "
                          "breadth regime, core-satellite), walk-forward with pre-registered defaults; criterion 4 "
                          "judged at the final trial count.",
           "data_span": [str(cl.index[0].date()), str(cl.index[-1].date())],
           "n_markets_in_panel": int(cl.shape[1]),
           "survivorship_note": "Only markets listed on Upbit today are in the data (delisted markets are not "
                                "served by the API). Rotation results are therefore biased upward.",
           "trials_before_round2": n0, "trials_total": n1, "strategies": []}
    for s in strategies():                                   # pass 2: report
        res = wf.run_walk_forward(s, panels, verbose=False)
        assert res["stats"]["n_trials"] == n1, "pass 2 must not add trials"
        wf.save_json(res, HERE / f"r2_{s.name}.json")
        print(wf.summarize(res))
        print("  windows:", "; ".join(f"{w['test_start']} {w['params']} {w['test_return']:+.1%}"
                                       for w in res["windows"]))
        st, cd = res["stats"], res["criteria_detail"]
        be = break_even(res)
        per = period_returns(res["_equity"], res["_btc_equity"], ["2023-08-28", "2025-08-06", "2026-01-01"])
        print("  break-even N:", be, "\n  recent:", per, flush=True)

        # robustness (temporary trial log copy)
        shutil.copy2(wf.TRIAL_LOG, TMP_LOG)
        rob = {}
        sd = wf.Strategy(s.name + "_delay1", delayed(s.fn), s.grid, markets=None, family=s.name + "_delay1")
        rob["delay1"] = brief(wf.run_walk_forward(sd, panels, verbose=False, trial_log=TMP_LOG))
        rob["slip030"] = brief(wf.run_walk_forward(s, panels, verbose=False, trial_log=TMP_LOG, slippage=0.003))
        print("  robustness:", json.dumps(rob, default=float), flush=True)

        out["strategies"].append(dict(
            name=s.name, rule=R.RULES[s.name], grid=res["grid"], oos_span=res["oos_span"],
            n_windows=cd["c1"]["n_windows"], oos=res["oos"], oos_stress=res["oos_stress"],
            btc_hold=res["btc_hold"], oos_yearly=res["oos_yearly"], btc_yearly=res["btc_yearly"],
            selected_params=[w["params"] for w in res["windows"]],
            stats={k: st[k] for k in ("n_trials", "dsr", "sr", "sr0", "sr_annual", "sr_var_across_grid",
                                      "p_boot_raw", "p_boot_adj", "p_boot_vs_btc_raw", "p_boot_vs_btc_adj",
                                      "boot_B")},
            c4_break_even=be, recent_periods=per, robustness_not_in_criteria=rob,
            neighbors=[{k: n[k] for k in ("label", "total_return", "sharpe", "ok")} for n in res["neighbors"]],
            concentration=res["concentration"], leak=cd["c7"], fixed_param_oos=res["fixed_param_oos"],
            criteria=res["criteria"], criteria_detail=cd,
            criteria_passed=[i + 1 for i, k in enumerate(list(res["criteria"])[:7]) if res["criteria"][k]]))
        (HERE / "r2_results.json").write_text(json.dumps(out, indent=1, default=float, ensure_ascii=False))
        print(flush=True)
    out["runtime_s"] = round(time.time() - t0, 1)
    (HERE / "r2_results.json").write_text(json.dumps(out, indent=1, default=float, ensure_ascii=False))
    print("wrote r2_results.json; trials total", n1, f"({out['runtime_s']}s)")


if __name__ == "__main__":
    main()
