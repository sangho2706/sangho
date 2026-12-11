#!/usr/bin/env python3
"""Adversarial verification of the round-2 candidate R2_core_sat (default verdict:
REFUTED unless it clearly survives).

Usage (each part writes a JSON into the scratchpad; `merge` writes verify_r2.json):
    python3 -B verify_r2.py repro      # full wf.run_walk_forward re-run (copy of trial log)
    python3 -B verify_r2.py A          # light re-run check, decomposition, survivorship drag, ex-2021
    python3 -B verify_r2.py B          # delay / slippage / start-date / window-boundary / window-length
    python3 -B verify_r2.py C          # extended truncation test, bootstrap/DSR at honest trial counts
    python3 -B verify_r2.py merge

Does NOT touch trial_log.json or any existing file. Every walk-forward here uses
the same selection rule as wf.py (highest train Sharpe, ties -> first in grid).
"light" walk-forward = selection + stitched OOS only, with weights computed once on
the full panel. That is equivalent to wf.py's truncated computation only because
the weights are causal; part C re-checks causality at 40 extra cut dates, and part A
checks that the light run reproduces the reported OOS number.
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
import r2_run as RR  # noqa: E402  (sets UPBIT_EXT_DIR before importing wf)
import wf  # noqa: E402
import r2_strategies as R  # noqa: E402
import harness as hz  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

SCR = Path("/tmp/claude-0/s/949277283019/scratchpad/verify_r2")
SCR.mkdir(parents=True, exist_ok=True)
NAME = "R2_core_sat"
FN = R.core_sat
GRID = [g for n, f, g in R.SPECS if n == NAME][0]
REPORTED = json.loads((HERE / "r2_results.json").read_text())
REP = [s for s in REPORTED["strategies"] if s["name"] == NAME][0]
BTC = R.BTC
VARIANTS = []          # configurations evaluated by this file (for the honest trial count)


def note_variant(label):
    VARIANTS.append(label)


def metrics(res):
    return wf._m(res)


def sharpe_of(r):
    r = np.asarray(r, float)
    return float(r.mean() / r.std(ddof=1) * math.sqrt(365)) if r.std() > 0 else 0.0


def mdd(eq):
    return float((eq / eq.cummax() - 1).min())


# ----------------------------------------------------------------- light walk-forward
class Light:
    def __init__(self, panels, fn=FN, grid=GRID, delay=0):
        self.panels = panels
        self.grid = grid
        self.strat = wf.Strategy("v", fn, grid)
        self.W = {}
        for p in grid:
            w = wf._weights(self.strat, panels, p)
            if delay:
                w = w.shift(delay).fillna(0.0)
            self.W[wf.pstr(p)] = w

    def run(self, train_days=365, min_train_days=180, test_days=91, first_test=None,
            slippage=hz.SLIPPAGE, fee=hz.FEE, sim_panels=None):
        sp = sim_panels or self.panels
        idx = self.panels["close"].index
        wins = wf.make_windows(idx, train_days, min_train_days, test_days, first_test)
        chosen = []
        for w in wins:
            best = None
            for p in self.grid:
                r = wf._simulate(self.strat, sp, self.W[wf.pstr(p)], w["train_start"], w["train_end"], slippage, fee)
                sc = r.metrics.get("sharpe", float("nan"))
                sc = sc if sc == sc and np.isfinite(sc) else -np.inf
                if best is None or sc > best[1]:
                    best = (p, sc)
            chosen.append(best[0])
        Wst = pd.concat([self.W[wf.pstr(p)].loc[w["test_start"]:w["test_end"]] for w, p in zip(wins, chosen)]).fillna(0.0)
        s0, s1 = wins[0]["test_start"], wins[-1]["test_end"]
        res = wf._simulate(self.strat, sp, Wst, s0, s1, slippage, fee)
        btc = wf._btc_hold(sp, s0, s1, slippage, fee)
        return dict(res=res, btc=btc, W=Wst, wins=wins, chosen=[wf.pstr(p) for p in chosen], s0=s0, s1=s1)


def summary(out, extra=None):
    m, b = metrics(out["res"]), metrics(out["btc"])
    d = dict(oos_span=[str(out["s0"].date()), str(out["s1"].date())], n_windows=len(out["wins"]),
             ret=m["total_return"], sharpe=m["sharpe"], mdd=m["max_drawdown"],
             btc_ret=b["total_return"], btc_sharpe=b["sharpe"], btc_mdd=b["max_drawdown"],
             c2_like=bool(m["total_return"] > 0 and m["sharpe"] > b["sharpe"] and m["max_drawdown"] > b["max_drawdown"]))
    if extra:
        d.update(extra)
    return d


def sim_fixed(panels, W, s0, s1, slippage=hz.SLIPPAGE, fee=hz.FEE):
    st = wf.Strategy("fixed", lambda p: W, [{}])
    return wf._simulate(st, panels, W, s0, s1, slippage, fee)


def btc_timing_weights(panels, F=50):
    g = R._above(panels["close"][BTC], F)
    return pd.DataFrame({BTC: g})


def save(part, obj):
    obj["variants_evaluated"] = VARIANTS
    (SCR / f"part_{part}.json").write_text(json.dumps(obj, indent=1, default=float, ensure_ascii=False))
    print("wrote", SCR / f"part_{part}.json", flush=True)


# ----------------------------------------------------------------- parts
def part_repro():
    t0 = time.time()
    log = SCR / "trial_log_copy_repro.json"
    shutil.copy2(wf.TRIAL_LOG, log)
    panels = wf.load_daily_panels(markets=None)
    s = [x for x in RR.strategies() if x.name == NAME][0]
    res = wf.run_walk_forward(s, panels, verbose=False, trial_log=log)
    print(wf.summarize(res), flush=True)
    keys = ("total_return", "sharpe", "max_drawdown")
    cmp = {k: dict(reported=REP["oos"][k], rerun=res["oos"][k]) for k in keys}
    cmp.update({"stress_" + k: dict(reported=REP["oos_stress"][k], rerun=res["oos_stress"][k]) for k in keys})
    cmp["btc_total_return"] = dict(reported=REP["btc_hold"]["total_return"], rerun=res["btc_hold"]["total_return"])
    cmp["p_boot_raw"] = dict(reported=REP["stats"]["p_boot_raw"], rerun=res["stats"]["p_boot_raw"])
    cmp["dsr"] = dict(reported=REP["stats"]["dsr"], rerun=res["stats"]["dsr"])
    cmp["selected_params_identical"] = [w["params"] for w in res["windows"]] == REP["selected_params"]
    cmp["criteria_rerun"] = res["criteria"]
    cmp["criteria_reported"] = REP["criteria"]
    cmp["n_trials_in_copy"] = res["stats"]["n_trials"]
    eq = res["_equity"]
    eq.to_frame("equity").assign(btc=res["_btc_equity"]).to_csv(SCR / "repro_equity.csv")
    cmp["runtime_s"] = round(time.time() - t0, 1)
    save("repro", dict(repro=cmp))


def part_A():
    t0 = time.time()
    panels = wf.load_daily_panels(markets=None)
    cl = panels["close"]
    out = {}
    L = Light(panels)
    base = L.run()
    note_variant("light base (reproduction)")
    out["light_base"] = summary(base, dict(reported_ret=REP["oos"]["total_return"],
                                           selected_identical=base["chosen"] == REP["selected_params"]))
    print("light base", out["light_base"], flush=True)
    W, s0, s1 = base["W"], base["s0"], base["s1"]
    W.to_pickle(SCR / "base_W.pkl")
    base["res"].equity.to_pickle(SCR / "base_eq.pkl")
    base["btc"].equity.to_pickle(SCR / "btc_eq.pkl")

    # --- decomposition of the actual stitched OOS weights
    alt_cols = [c for c in W.columns if c != BTC]
    W_core = W.copy(); W_core[alt_cols] = 0.0
    W_sat = W.copy(); W_sat[BTC] = 0.0
    csel = pd.Series(1.0, index=W.index)
    for w, p in zip(base["wins"], base["chosen"]):
        c = float(dict(kv.split("=") for kv in p.split(","))["c"])
        csel.loc[w["test_start"]:w["test_end"]] = c
    W_sat100 = W_sat.div(1.0 - csel, axis=0)
    Wbt = btc_timing_weights(panels).reindex(index=W.index).fillna(0.0)
    dec = {}
    for lab, ww in [("core_only_cBTC_rest_cash", W_core), ("satellite_only_rest_cash", W_sat),
                    ("satellite_scaled_to_100pct", W_sat100), ("btc_timing_100pct_F50", Wbt)]:
        r = sim_fixed(panels, ww, s0, s1)
        dec[lab] = metrics(r)
        note_variant("decomp " + lab)
        print(lab, dec[lab], flush=True)
    dec["core_sat"] = metrics(base["res"])
    dec["btc_hold"] = metrics(base["btc"])
    # satellite yearly + top contributing coins (by PnL in KRW, from the sat-only run)
    rs = sim_fixed(panels, W_sat100, s0, s1)
    dec["satellite_100pct_yearly"] = wf.yearly_returns(rs.equity)
    tr = rs.trades.copy()
    tr["year"] = pd.to_datetime(tr["entry_time"]).dt.year
    dec["satellite_100pct_top_trades"] = tr.sort_values("pnl_krw", ascending=False).head(8)[
        ["market", "entry_time", "exit_time", "ret", "pnl_krw"]].astype(str).to_dict("records")
    dec["satellite_100pct_pnl_by_market_top10"] = tr.groupby("market")["pnl_krw"].sum().sort_values(
        ascending=False).head(10).to_dict()
    dec["satellite_100pct_pnl_by_market_bottom5"] = tr.groupby("market")["pnl_krw"].sum().sort_values().head(5).to_dict()
    out["decomposition"] = dec

    # --- exposure-matched comparison: c in BTC timing + (1-c) cash, same chosen c
    # (already = core_only). And: bootstrap of core_sat minus core_only daily returns is in part C.

    # --- year-removal (2021 = best year)
    eq, beq = base["res"].equity, base["btc"].equity
    r, rb = pd.Series(wf.daily_returns(eq), eq.index), pd.Series(wf.daily_returns(beq), beq.index)
    yr = {}
    for y in sorted(set(eq.index.year)):
        m = r.index.year != y
        mb = rb.index.year != y
        yr[f"ex_{y}"] = dict(ret=float((1 + r[m]).prod() - 1), sharpe=sharpe_of(r[m]),
                             btc_ret=float((1 + rb[mb]).prod() - 1), btc_sharpe=sharpe_of(rb[mb]))
    out["year_removed"] = yr

    # --- subperiod table vs BTC and vs cash
    sub = {}
    for a, b in [("2018-03-24", "2019-12-31"), ("2020-01-01", "2021-12-31"), ("2022-01-01", "2023-12-31"),
                 ("2024-01-01", "2026-12-10"), ("2025-08-06", "2026-12-10"), ("2022-01-01", "2026-12-10")]:
        rr, bb = r.loc[a:b], rb.loc[a:b]
        sub[f"{a}..{b}"] = dict(ret=float((1 + rr).prod() - 1), sharpe=sharpe_of(rr),
                               mdd=mdd((1 + rr).cumprod()), btc_ret=float((1 + bb).prod() - 1),
                               btc_sharpe=sharpe_of(bb), btc_mdd=mdd((1 + bb).cumprod()))
    out["subperiods"] = sub

    # --- survivorship: how thin was the panel early on, and a drag sensitivity
    counts = {}
    for d in ["2017-10-01", "2018-03-24", "2019-01-01", "2020-01-01", "2021-01-01", "2022-01-01",
              "2023-01-01", "2024-01-01", "2025-01-01", "2026-12-10"]:
        counts[d] = int(cl.loc[d].notna().sum()) if pd.Timestamp(d, tz="UTC") in cl.index else None
    out["panel_markets_with_candle"] = counts
    out["panel_note"] = ("panel = markets listed on Upbit TODAY only; 89 of them have back-to-listing history "
                         "(ext_r2), the rest start at most ~1400 days ago. Coins delisted before today are absent.")
    drag = {}
    days = np.arange(len(cl.index), dtype=float)
    for d in (0.0, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0):
        f = pd.Series(np.exp(-d * days / 365.0), index=cl.index)
        sp = dict(panels)
        for k in ("open", "high", "low", "close"):
            x = panels[k].copy()
            ac = [c for c in x.columns if c != BTC]
            x[ac] = x[ac].mul(f, axis=0)
            sp[k] = x
        o = L.run(sim_panels=sp)          # signals on true prices, P&L with a drag on every non-BTC holding
        note_variant(f"survivorship drag {d}/yr on non-BTC holdings")
        drag[f"{d:.2f}_per_year"] = summary(o, dict(chosen_same_as_base=o["chosen"] == base["chosen"]))
        print("drag", d, drag[f"{d:.2f}_per_year"], flush=True)
    out["survivorship_drag_on_altcoins"] = drag
    out["runtime_s"] = round(time.time() - t0, 1)
    save("A", out)


def part_B():
    t0 = time.time()
    panels = wf.load_daily_panels(markets=None)
    out = {}
    L = Light(panels)
    L1 = Light(panels, delay=1)
    runs = {
        "delay1": (L1, {}),
        "slip0.30": (L, dict(slippage=0.003)),
        "slip0.15": (L, dict(slippage=0.0015)),
        "delay1_slip0.15": (L1, dict(slippage=0.0015)),
        "delay1_slip0.30": (L1, dict(slippage=0.003)),
        "first_test+30d": (L, dict(first_test="2018-04-23")),
        "first_test+61d": (L, dict(first_test="2018-05-24")),
        "first_test=2019-01-01": (L, dict(first_test="2019-01-01")),
        "first_test=2020-01-01": (L, dict(first_test="2020-01-01")),
        "first_test=2021-01-01": (L, dict(first_test="2021-01-01")),
        "first_test=2022-01-01": (L, dict(first_test="2022-01-01")),
        "first_test=2023-01-01": (L, dict(first_test="2023-01-01")),
        "test_days=30": (L, dict(test_days=30)),
        "test_days=61": (L, dict(test_days=61)),
        "test_days=182": (L, dict(test_days=182)),
        "train_days=180": (L, dict(train_days=180)),
        "train_days=730": (L, dict(train_days=730)),
    }
    for lab, (obj, kw) in runs.items():
        o = obj.run(**kw)
        note_variant("WF " + lab)
        out[lab] = summary(o)
        print(lab, out[lab], f"({time.time()-t0:.0f}s)", flush=True)
    # BTC 50d timing alone over the same default OOS span, base and delay1 (reference rule already in the bot)
    base = L.run()
    for lab, sh in [("btc_timing_F50", 0), ("btc_timing_F50_delay1", 1)]:
        Wbt = btc_timing_weights(panels).shift(sh).fillna(0.0).reindex(index=panels["close"].index).fillna(0.0)
        r = sim_fixed(panels, Wbt, base["s0"], base["s1"])
        out["ref_" + lab] = metrics(r)
    out["runtime_s"] = round(time.time() - t0, 1)
    save("B", out)


def part_C():
    t0 = time.time()
    panels = wf.load_daily_panels(markets=None)
    out = {}
    # --- extended truncation test: 40 cut dates (all weekdays), 4 param sets incl. most selected ones
    idx = panels["close"].index
    span = idx[idx >= pd.Timestamp("2018-03-24", tz="UTC")]
    rng = np.random.default_rng(7)
    cuts = sorted(set(span[rng.choice(len(span) - 2, 40, replace=False)]))
    plist = [dict(L=60, K=5, c=0.7, F=50, U=20), dict(L=30, K=3, c=0.7, F=50, U=20),
             dict(L=90, K=5, c=0.5, F=50, U=20), dict(L=30, K=5, c=0.5, F=50, U=20)]
    st = wf.Strategy("leak", FN, plist)
    leak = wf.truncation_test(st, panels, plist, cuts)
    out["truncation_40cuts"] = dict(n_checks=leak["n_checks"], n_fail=leak["n_fail"], failures=leak["failures"],
                                    cut_weekdays=sorted({int(c.dayofweek) for c in cuts}))
    print("leak", out["truncation_40cuts"], flush=True)
    # data-content check: does any market's first candle in the panel predate its value_krw history? (sanity)
    v = panels["value_krw"]; c = panels["close"]
    out["value_missing_where_close_present"] = int((c.notna() & v.isna()).sum().sum())

    # --- multiple testing at honest trial counts, using the light base OOS series
    while not (SCR / "base_eq.pkl").exists():
        time.sleep(10)
    time.sleep(2)
    eq = pd.read_pickle(SCR / "base_eq.pkl")
    beq = pd.read_pickle(SCR / "btc_eq.pkl")
    r = wf.daily_returns(eq)
    rb = wf.daily_returns(beq)
    Wbt = btc_timing_weights(panels).reindex(index=panels["close"].index).fillna(0.0)
    rt = wf.daily_returns(sim_fixed(panels, Wbt, eq.index[0], eq.index[-1]).equity)
    sr_var = REP["stats"]["sr_var_across_grid"]
    log_r1 = json.loads((HERE / "verify_r1.json").read_text())
    n_r1_var = int(log_r1["J_multiple_testing"]["variant_keys_added_by_this_file"])
    n_reg = int(wf.trial_total())
    rob_r2 = 33   # r2 robustness runs registered only in a copy of the log (416 - 383, see r2_results.json)
    # this file: repro adds nothing new; parts A/B evaluate the variants listed in their outputs (~29)
    n_this = 29
    Ns = {"registered (reported)": n_reg, "+ r2 robustness copies": n_reg + rob_r2,
          "+ verify_r1 variants": n_reg + rob_r2 + n_r1_var,
          "+ this file": n_reg + rob_r2 + n_r1_var + n_this}
    boot = {}
    for blk in (5, 20, 60):
        for seed in (12345, 999):
            boot[f"block{blk}_seed{seed}"] = wf.stationary_bootstrap_p(r, 20000, blk, seed)
    boot["vs_btc_hold_block20"] = wf.stationary_bootstrap_p(r - rb, 20000, 20, 12346)
    boot["vs_btc_timing_F50_block20"] = wf.stationary_bootstrap_p(r - rt, 20000, 20, 12347)
    out["bootstrap_raw_p"] = boot
    p = boot["block20_seed12345"]
    pmin = min(v for k, v in boot.items() if k.startswith("block"))
    mt = {}
    for lab, N in list(Ns.items()) + [("N=1 (no correction)", 1), ("N=5", 5), ("N=12 (this grid only)", 12)]:
        ds = wf.deflated_sharpe(r, N, sr_var)
        mt[lab] = dict(N=N, dsr=ds["dsr"], sr0_daily=ds["sr0"], p_adj_sidak=wf.sidak(p, N),
                       p_adj_sidak_most_favourable_block=wf.sidak(pmin, N),
                       c4_pass=bool(ds["dsr"] > 0.95 and wf.sidak(p, N) < 0.05))
    out["multiple_testing"] = mt
    out["sr_daily"] = wf._sr(r)
    out["sr_annual"] = wf._sr(r) * math.sqrt(365)
    out["runtime_s"] = round(time.time() - t0, 1)
    save("C", out)


def merge():
    res = {"candidate": NAME, "rule": REP["rule"], "reported": dict(
        oos_return=REP["oos"]["total_return"], sharpe=REP["oos"]["sharpe"], mdd=REP["oos"]["max_drawdown"],
        stress_return=REP["oos_stress"]["total_return"], criteria_passed=REP["criteria_passed"],
        n_trials=REP["stats"]["n_trials"])}
    for part in ("repro", "A", "B", "C"):
        f = SCR / f"part_{part}.json"
        if f.exists():
            res[part] = json.loads(f.read_text())
    (HERE / "verify_r2.json").write_text(json.dumps(res, indent=1, default=float, ensure_ascii=False))
    print("wrote", HERE / "verify_r2.json")


if __name__ == "__main__":
    {"repro": part_repro, "A": part_A, "B": part_B, "C": part_C, "merge": merge}[sys.argv[1]]()
