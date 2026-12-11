#!/usr/bin/env python3
"""Run the round-3 strategies (r3_strategies.SPECS) through the walk-forward
framework (wf.py) with the pre-registered defaults.

Run:  python3 -B r3_run.py
Data: wf.load_daily_panels(markets=[KRW-BTC, KRW-ETH]) (long ext files 2017-09~
      plus newer d1 rows; the still-forming candle of today is dropped). These
      are the same BTC/ETH series every earlier round-2 result used.

Pass 1 runs every strategy and registers its trials in trial_log.json.
Pass 2 re-runs every strategy unchanged (adds no trials), so criterion 4 of
every strategy is judged at the SAME final cumulative trial count N.

Extra checks (reported, NOT part of the 7 criteria):
  - robustness: 1-day extra execution delay and slippage 0.30%/side, run
    against a temporary COPY of trial_log.json (same rules under worse
    execution, not new rules to choose from);
  - loss-minimisation view: worst calendar year, Calmar (CAGR/|maxDD|), longest
    time under water, and returns over recent periods, next to BTC hold and the
    round-2 baselines (E_fixed50 / E_grid, from baseline_e_*.json).

Writes r3_<name>.json (full detail, pass 2) and r3_results.json (summary).
"""
from __future__ import annotations

import json
import math
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import wf  # noqa: E402
import r3_strategies as R  # noqa: E402

SCR = Path("/tmp/claude-0/s/949277283019/scratchpad")
TMP_LOG = SCR / "r3_robust_trial_log.json"
RECENT = ["2022-01-01", "2023-08-28", "2025-08-06", "2026-01-01"]


def strategies():
    return [wf.Strategy(name, fn, grid, markets=mk, family=name) for name, fn, grid, mk in R.SPECS]


def delayed(fn):
    def g(panels, **p):
        return fn(panels, **p).shift(1).fillna(0.0)
    return g


def break_even(res) -> dict:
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
                note="largest trial count at which each half of criterion 4 would still pass; "
                     "Sidak break-even uses the raw p at this run's resample count")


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
                      strategy_maxdd=float((e2 / e2.cummax() - 1).min()),
                      btc_maxdd=float((b2 / b2.cummax() - 1).min()))
    return out


def loss_view(eq: pd.Series, initial=wf.hz.INITIAL_CAPITAL) -> dict:
    yr = wf.yearly_returns(eq, initial)
    days = (eq.index[-1] - eq.index[0]).days + 1
    cagr = float((eq.iloc[-1] / initial) ** (365.0 / days) - 1)
    full = pd.concat([pd.Series([initial], index=[eq.index[0] - wf.DAY]), eq])
    dd = full / full.cummax() - 1
    mdd = float(dd.min())
    uw, longest = 0, 0
    for v in (dd < -1e-12).to_numpy():
        uw = uw + 1 if v else 0
        longest = max(longest, uw)
    me = full.resample("ME").last()
    mret = (me / me.shift(1) - 1).dropna()
    return dict(cagr=cagr, max_drawdown=mdd, calmar=cagr / abs(mdd) if mdd < 0 else None,
                worst_year=min(yr.values()), worst_year_label=int(min(yr, key=yr.get)),
                n_negative_years=int(sum(v < 0 for v in yr.values())), n_years=len(yr),
                worst_month=float(mret.min()), longest_underwater_days=int(longest))


def brief(res) -> dict:
    st, c = res["stats"], res["criteria"]
    return dict(oos_return=res["oos"]["total_return"], sharpe=res["oos"]["sharpe"],
                maxdd=res["oos"]["max_drawdown"], stress_return=res["oos_stress"]["total_return"],
                btc_sharpe=res["btc_hold"]["sharpe"], btc_maxdd=res["btc_hold"]["max_drawdown"],
                n_trials=st["n_trials"], dsr=st["dsr"], p_boot_raw=st["p_boot_raw"], p_boot_adj=st["p_boot_adj"],
                criteria={k: v for k, v in c.items()})


def baselines() -> dict:
    out = {}
    for tag, f in (("E_fixed50", "baseline_e_fixed50.json"), ("E_grid", "baseline_e_grid.json")):
        p = HERE / f
        if p.exists():
            d = json.loads(p.read_text())
            out[tag] = dict(oos=d["oos"], oos_stress=d["oos_stress"], oos_yearly=d["oos_yearly"],
                            n_trials_then=d["stats"]["n_trials"], dsr_then=d["stats"]["dsr"],
                            p_boot_raw=d["stats"]["p_boot_raw"], criteria_then=d["criteria"])
    return out


def main():
    t0 = time.time()
    panels = wf.load_daily_panels(markets=[R.BTC, R.ETH])
    cl = panels["close"]
    print("data", cl.index[0].date(), "..", cl.index[-1].date(), flush=True)
    n0 = wf.trial_total()
    print("trial total before round 3:", n0, flush=True)
    for s in strategies():                                   # pass 1: register
        r = wf.run_walk_forward(s, panels, verbose=False)
        print(f"  pass1 {s.name}: ret {r['oos']['total_return']:+.1%} N {r['stats']['n_trials']} "
              f"({time.time()-t0:.0f}s)", flush=True)
    n1 = wf.trial_total()
    print("trial total after pass 1:", n1, flush=True)

    out = {"description": "Round 3 (last round): loss-minimisation style rules (static cash buffer, cash floor + "
                          "trend, DCA-style staged entry with trend filter, parameter-free trend-length ensembles), "
                          "walk-forward with pre-registered defaults; criterion 4 judged at the final trial count.",
           "data_span": [str(cl.index[0].date()), str(cl.index[-1].date())],
           "trials_before_round3": n0, "trials_total": n1,
           "baselines_round2": baselines(), "strategies": []}
    btc_view = None
    for s in strategies():                                   # pass 2: report
        res = wf.run_walk_forward(s, panels, verbose=False)
        assert res["stats"]["n_trials"] == n1, "pass 2 must not add trials"
        wf.save_json(res, HERE / f"r3_{s.name}.json")
        print(wf.summarize(res))
        print("  windows:", "; ".join(f"{w['test_start']} {w['params']} {w['test_return']:+.1%}"
                                       for w in res["windows"]))
        st, cd = res["stats"], res["criteria_detail"]
        be = break_even(res)
        per = period_returns(res["_equity"], res["_btc_equity"], RECENT)
        lv = loss_view(res["_equity"])
        if btc_view is None:
            btc_view = loss_view(res["_btc_equity"])
            out["btc_hold_loss_view"] = btc_view
        print("  break-even N:", be, "\n  loss view:", lv, "\n  recent:", per, flush=True)

        shutil.copy2(wf.TRIAL_LOG, TMP_LOG)
        rob = {}
        sd = wf.Strategy(s.name + "_delay1", delayed(s.fn), s.grid, markets=s.markets, family=s.name + "_delay1")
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
            c4_break_even=be, loss_view=lv, recent_periods=per, robustness_not_in_criteria=rob,
            neighbors=[{k: n[k] for k in ("label", "total_return", "sharpe", "ok")} for n in res["neighbors"]],
            concentration=res["concentration"], leak=cd["c7"], fixed_param_oos=res["fixed_param_oos"],
            criteria=res["criteria"], criteria_detail=cd,
            criteria_passed=[i + 1 for i, k in enumerate(list(res["criteria"])[:7]) if res["criteria"][k]]))
        (HERE / "r3_results.json").write_text(json.dumps(out, indent=1, default=float, ensure_ascii=False))
        print(flush=True)
    out["runtime_s"] = round(time.time() - t0, 1)
    (HERE / "r3_results.json").write_text(json.dumps(out, indent=1, default=float, ensure_ascii=False))
    print("wrote r3_results.json; trials total", n1, f"({out['runtime_s']}s)")


if __name__ == "__main__":
    main()
