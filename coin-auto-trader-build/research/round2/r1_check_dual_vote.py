#!/usr/bin/env python3
"""Extra diagnostics for R1_dual_vote (the only round-1 strategy with all_pass):
bootstrap-seed sensitivity of criterion 4 and recent sub-period returns.
Adds no trials (register=False re-run of the identical procedure)."""
import sys, json
from pathlib import Path
import numpy as np, pandas as pd
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import wf, r1_strategies as R

panels = wf.load_daily_panels(markets=[wf.BTC, "KRW-ETH"])
name, fn, grid, mk = [s for s in R.SPECS if s[0] == "R1_dual_vote"][0]
N = wf.trial_total()
out = {"n_trials": N, "seeds": {}, "subperiods": {}}
for seed in (12345, 1, 2, 3, 4, 5, 6, 7):
    s = wf.Strategy(name, fn, grid, markets=mk, family=name)
    res = wf.run_walk_forward(s, panels, register=False, verbose=False, boot_seed=seed)
    st = res["stats"]
    out["seeds"][seed] = dict(p_raw=st["p_boot_raw"], p_adj=wf.sidak(st["p_boot_raw"], N), dsr=st["dsr"])
    print(seed, out["seeds"][seed], flush=True)
eq, be = res["_equity"], res["_btc_equity"]
for a in ("2023-08-28", "2025-08-06", "2026-01-01"):
    t = pd.Timestamp(a, tz="UTC")
    def sub(e):
        prev = e.loc[:t - wf.DAY]
        return float(e.iloc[-1] / prev.iloc[-1] - 1)
    out["subperiods"][a] = dict(strategy=sub(eq), btc=sub(be))
    print(a, out["subperiods"][a])
(HERE / "r1_check_dual_vote.json").write_text(json.dumps(out, indent=1, default=float))
