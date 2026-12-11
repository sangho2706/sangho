#!/usr/bin/env python3
"""Run the round-1 strategies (r1_strategies.SPECS) through the walk-forward
framework with the pre-registered defaults.

Run:  python3 -B r1_run.py
Pass 1 runs every strategy and registers its trials in trial_log.json.
Pass 2 re-runs every strategy unchanged; it adds no trials, so every strategy's
criterion 4 is judged with the SAME final cumulative trial count N (the most
conservative choice, and independent of run order).
Writes r1_<name>.json (full detail, pass 2) and r1_results.json (summary).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import wf  # noqa: E402
import r1_strategies as R  # noqa: E402


def strategies():
    return [wf.Strategy(name, fn, grid, markets=mk, family=name) for name, fn, grid, mk in R.SPECS]


def main():
    panels = wf.load_daily_panels(markets=[wf.BTC, "KRW-ETH"])
    print("data", panels["close"].index[0].date(), "..", panels["close"].index[-1].date(), flush=True)
    n0 = wf.trial_total()
    print("trial total before:", n0)
    for s in strategies():                                   # pass 1: register
        wf.run_walk_forward(s, panels, verbose=False)
    n1 = wf.trial_total()
    print("trial total after pass 1:", n1, flush=True)

    out = {"description": "Round 2 / direction 1 (low-frequency trend + risk management), walk-forward "
                          "with pre-registered defaults; criterion 4 judged at the final trial count.",
           "data_span": [str(panels["close"].index[0].date()), str(panels["close"].index[-1].date())],
           "trials_before_round1": n0, "trials_total": n1, "strategies": []}
    for s in strategies():                                   # pass 2: report
        res = wf.run_walk_forward(s, panels, verbose=False)
        assert res["stats"]["n_trials"] == n1, "pass 2 must not add trials"
        wf.save_json(res, HERE / f"r1_{s.name}.json")
        print(wf.summarize(res))
        print("  windows:", "; ".join(f"{w['test_start']} {w['params']} {w['test_return']:+.1%}"
                                       for w in res["windows"]))
        print(flush=True)
        st, cd = res["stats"], res["criteria_detail"]
        out["strategies"].append(dict(
            name=s.name, rule=R.RULES[s.name], grid=res["grid"], oos_span=res["oos_span"],
            n_windows=cd["c1"]["n_windows"], oos=res["oos"], oos_stress=res["oos_stress"],
            btc_hold=res["btc_hold"], oos_yearly=res["oos_yearly"], btc_yearly=res["btc_yearly"],
            selected_params=[w["params"] for w in res["windows"]],
            stats={k: st[k] for k in ("n_trials", "dsr", "sr", "sr0", "sr_annual", "p_boot_raw", "p_boot_adj",
                                      "p_boot_vs_btc_raw", "p_boot_vs_btc_adj", "boot_B")},
            neighbors=[{k: n[k] for k in ("label", "total_return", "sharpe", "ok")} for n in res["neighbors"]],
            concentration=res["concentration"], leak=cd["c7"], fixed_param_oos=res["fixed_param_oos"],
            criteria=res["criteria"], criteria_passed=[i + 1 for i, k in enumerate(list(res["criteria"])[:7])
                                                       if res["criteria"][k]]))
    (HERE / "r1_results.json").write_text(json.dumps(out, indent=1, default=float, ensure_ascii=False))
    print("wrote r1_results.json; trials total", n1)


if __name__ == "__main__":
    main()
