#!/usr/bin/env python3
"""Resume round-2 pass 2 (the r2_run.py process was stopped after its first
strategy, R2_rot_btc). Pass 1 had already registered every trial (trial_log
total 383), so this only re-runs the SAME pre-registered strategies unchanged.

Usage: python3 -B r2_resume.py <strategy name>     -> writes r2_part_<name>.json
       python3 -B r2_resume.py --merge             -> merges parts into r2_results.json

Each worker runs against its own COPY of trial_log.json (the real file holds all
these keys already; a copy avoids concurrent writes when workers run in parallel)
and asserts that the cumulative count equals the real one, i.e. no new trial.
The per-strategy report is built by exactly the same code as r2_run.py.
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import r2_run as RR  # noqa: E402  (sets UPBIT_EXT_DIR before importing wf)
import wf  # noqa: E402
import r2_strategies as R  # noqa: E402

SCR = RR.SCR


def run_one(name: str):
    t0 = time.time()
    n_real = wf.trial_total()
    log_copy = SCR / f"r2_resume_log_{name}.json"
    rob_copy = SCR / f"r2_resume_rob_{name}.json"
    shutil.copy2(wf.TRIAL_LOG, log_copy)
    panels = wf.load_daily_panels(markets=None)
    s = [x for x in RR.strategies() if x.name == name][0]
    res = wf.run_walk_forward(s, panels, verbose=False, trial_log=log_copy)
    assert res["stats"]["n_trials"] == n_real, (res["stats"]["n_trials"], n_real)
    wf.save_json(res, HERE / f"r2_{s.name}.json")
    print(wf.summarize(res), flush=True)
    st, cd = res["stats"], res["criteria_detail"]
    be = RR.break_even(res)
    per = RR.period_returns(res["_equity"], res["_btc_equity"], ["2023-08-28", "2025-08-06", "2026-01-01"])
    shutil.copy2(wf.TRIAL_LOG, rob_copy)
    rob = {}
    sd = wf.Strategy(s.name + "_delay1", RR.delayed(s.fn), s.grid, markets=None, family=s.name + "_delay1")
    rob["delay1"] = RR.brief(wf.run_walk_forward(sd, panels, verbose=False, trial_log=rob_copy))
    rob["slip030"] = RR.brief(wf.run_walk_forward(s, panels, verbose=False, trial_log=rob_copy, slippage=0.003))
    print("  robustness:", json.dumps(rob, default=float), flush=True)
    entry = dict(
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
        criteria_passed=[i + 1 for i, k in enumerate(list(res["criteria"])[:7]) if res["criteria"][k]],
        runtime_s=round(time.time() - t0, 1))
    (HERE / f"r2_part_{s.name}.json").write_text(json.dumps(entry, indent=1, default=float, ensure_ascii=False))
    print("done", name, f"{time.time()-t0:.0f}s", flush=True)


def merge():
    out = json.loads((HERE / "r2_results.json").read_text())
    have = {e["name"]: e for e in out["strategies"]}
    for name, _, _ in R.SPECS:
        p = HERE / f"r2_part_{name}.json"
        if p.exists():
            have[name] = json.loads(p.read_text())
    out["strategies"] = [have[n] for n, _, _ in R.SPECS if n in have]
    out["trials_total"] = wf.trial_total()
    out["resume_note"] = ("r2_run.py stopped after R2_rot_btc in pass 2; the other strategies' pass-2 reports "
                          "were produced by r2_resume.py (same code, same pre-registered rules, no new trials).")
    (HERE / "r2_results.json").write_text(json.dumps(out, indent=1, default=float, ensure_ascii=False))
    print("merged", [e["name"] for e in out["strategies"]], "trials", out["trials_total"])


if __name__ == "__main__":
    if sys.argv[1] == "--merge":
        merge()
    else:
        run_one(sys.argv[1])
