#!/usr/bin/env python3
"""Adversarial verification of the round-3 candidates R3_dual_ens, R3_btc_ens,
R3_cash_floor, R3_dca_trend (default verdict: REFUTED unless clearly surviving).

Usage (each part writes a JSON into the scratchpad; `merge` writes verify_r3.json):
    python3 -B verify_r3.py repro   # full wf.run_walk_forward re-run of the 4 candidates (COPY of trial log)
    python3 -B verify_r3.py B       # execution delay / slippage / start date / window boundaries / subperiods
    python3 -B verify_r3.py C       # data checks, truncation (40 cuts), hidden-choice sensitivity
                                    # (ensemble length sets, DCA weekday, BTC+X sleeve universe)
    python3 -B verify_r3.py D       # multiple testing at honest trial counts (needs B and C for the count)
    python3 -B verify_r3.py merge

Does NOT touch trial_log.json or any existing file. "light" walk-forward = the
same selection rule as wf.py (highest train Sharpe, ties -> first) with weights
computed once on the full panel; equivalent to wf.py's truncated computation
only because the weights are causal, which part C re-checks at 40 cut dates and
part B checks by reproducing the reported OOS numbers.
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
import harness as hz  # noqa: E402
import r3_strategies as R  # noqa: E402

SCR = Path("/tmp/claude-0/s/949277283019/scratchpad/verify_r3")
SCR.mkdir(parents=True, exist_ok=True)
BTC, ETH = R.BTC, R.ETH
CANDS = ["R3_dual_ens", "R3_btc_ens", "R3_cash_floor", "R3_dca_trend"]
SPEC = {n: (f, g, mk) for n, f, g, mk in R.SPECS}
REPORTED = json.loads((HERE / "r3_results.json").read_text())
REP = {s["name"]: s for s in REPORTED["strategies"]}
VARIANTS = []


def note(label):
    VARIANTS.append(label)


def sharpe_of(r):
    r = np.asarray(r, float)
    return float(r.mean() / r.std(ddof=1) * math.sqrt(365)) if len(r) > 2 and r.std() > 0 else 0.0


def mdd(eq):
    eq = pd.Series(eq)
    return float((eq / eq.cummax() - 1).min())


def save(part, obj):
    obj["variants_evaluated"] = VARIANTS
    (SCR / f"part_{part}.json").write_text(json.dumps(obj, indent=1, default=float, ensure_ascii=False))
    print("wrote", SCR / f"part_{part}.json", flush=True)


def panels_btc_eth():
    return wf.load_daily_panels(markets=[BTC, ETH])


# ----------------------------------------------------------------- light walk-forward
class Light:
    def __init__(self, panels, fn, grid, markets, delay=0):
        self.panels = panels
        self.grid = grid
        self.strat = wf.Strategy("v", fn, grid, markets=markets)
        self.markets = markets
        self.W = {}
        for p in grid:
            w = wf._weights(self.strat, panels, p)
            if delay:
                w = w.shift(delay).fillna(0.0)
            self.W[wf.pstr(p)] = w

    def _select(self, wins, slippage, fee):
        chosen = []
        for w in wins:
            best = None
            for p in self.grid:
                if len(self.grid) == 1:
                    best = (p, 0.0)
                    break
                r = wf._simulate(self.strat, self.panels, self.W[wf.pstr(p)], w["train_start"], w["train_end"],
                                 slippage, fee)
                sc = r.metrics.get("sharpe", float("nan"))
                sc = sc if sc == sc and np.isfinite(sc) else -np.inf
                if best is None or sc > best[1]:
                    best = (p, sc)
            chosen.append(best[0])
        return chosen

    def _stitched(self, wins, chosen, slippage, fee):
        Wst = pd.concat([self.W[wf.pstr(p)].loc[w["test_start"]:w["test_end"]]
                         for w, p in zip(wins, chosen)]).fillna(0.0)
        s0, s1 = wins[0]["test_start"], wins[-1]["test_end"]
        return wf._simulate(self.strat, self.panels, Wst, s0, s1, slippage, fee), Wst

    def run(self, train_days=365, min_train_days=180, test_days=91, first_test=None,
            slippage=hz.SLIPPAGE, fee=hz.FEE, stress=True):
        idx = self.panels["close"].index
        fv = self.panels["close"][self.markets].dropna(how="all").index[0]
        idx = idx[idx >= fv]
        wins = wf.make_windows(idx, train_days, min_train_days, test_days, first_test)
        chosen = self._select(wins, slippage, fee)
        res, Wst = self._stitched(wins, chosen, slippage, fee)
        s0, s1 = wins[0]["test_start"], wins[-1]["test_end"]
        btc = wf._btc_hold(self.panels, s0, s1, slippage, fee)
        out = dict(res=res, btc=btc, W=Wst, wins=wins, chosen=[wf.pstr(p) for p in chosen], s0=s0, s1=s1)
        if stress:
            ss = max(slippage, hz.SLIPPAGE_STRESS)
            ch_s = self._select(wins, ss, fee)
            out["res_stress"] = self._stitched(wins, ch_s, ss, fee)[0]
        return out


def summary(o, extra=None):
    m, b = wf._m(o["res"]), wf._m(o["btc"])
    conc = wf._concentration(o["res"])
    d = dict(oos_span=[str(o["s0"].date()), str(o["s1"].date())], n_windows=len(o["wins"]),
             ret=m["total_return"], sharpe=m["sharpe"], mdd=m["max_drawdown"], trades=m["n_trades"],
             btc_ret=b["total_return"], btc_sharpe=b["sharpe"], btc_mdd=b["max_drawdown"],
             ex_best_trade=conc["total_ex_best_trade"], ex_best_month=conc["total_ex_best_month"],
             c2_like=bool(m["total_return"] > 0 and m["sharpe"] > b["sharpe"] and m["max_drawdown"] > b["max_drawdown"]),
             c6_like=bool(conc["total_ex_best_trade"] > 1e-6 and conc["total_ex_best_month"] > 0))
    if "res_stress" in o:
        d["stress_ret"] = float(o["res_stress"].metrics["total_return"])
        d["c3_like"] = bool(d["stress_ret"] > 0)
    if extra:
        d.update(extra)
    return d


def sim_fixed(panels, W, s0, s1, markets, slippage=hz.SLIPPAGE, fee=hz.FEE):
    st = wf.Strategy("fixed", lambda p: W, [{}], markets=markets)
    return wf._simulate(st, panels, W, s0, s1, slippage, fee)


def btc50_weights(panels):
    c = panels["close"][BTC]
    return pd.DataFrame({BTC: R._above(c, 50)}, index=c.index)


# ----------------------------------------------------------------- repro
def part_repro():
    t0 = time.time()
    log = SCR / "trial_log_copy_repro.json"
    shutil.copy2(wf.TRIAL_LOG, log)
    panels = panels_btc_eth()
    out = {}
    for name in CANDS:
        fn, grid, mk = SPEC[name]
        s = wf.Strategy(name, fn, grid, markets=mk, family=name)
        res = wf.run_walk_forward(s, panels, verbose=False, trial_log=log)
        rep = REP[name]
        keys = ("total_return", "sharpe", "max_drawdown", "n_trades")
        cmp = {k: dict(reported=rep["oos"][k], rerun=res["oos"][k]) for k in keys}
        cmp["stress_total_return"] = dict(reported=rep["oos_stress"]["total_return"],
                                          rerun=res["oos_stress"]["total_return"])
        cmp["btc_hold"] = dict(reported=rep["btc_hold"], rerun=res["btc_hold"])
        for k in ("dsr", "p_boot_raw", "p_boot_adj", "p_boot_vs_btc_raw", "n_trials"):
            cmp[k] = dict(reported=rep["stats"][k], rerun=res["stats"][k])
        cmp["selected_params_identical"] = [w["params"] for w in res["windows"]] == rep["selected_params"]
        cmp["criteria_rerun"] = res["criteria"]
        cmp["criteria_reported_passed"] = rep["criteria_passed"]
        cmp["concentration"] = res["concentration"]
        cmp["max_rel_diff_main"] = max(abs(res["oos"][k] - rep["oos"][k]) / max(abs(rep["oos"][k]), 1e-12)
                                       for k in ("total_return", "sharpe", "max_drawdown"))
        res["_equity"].to_frame("equity").assign(btc=res["_btc_equity"]).to_csv(SCR / f"repro_eq_{name}.csv")
        out[name] = cmp
        print(name, "ret", res["oos"]["total_return"], "rep", rep["oos"]["total_return"],
              "crit", res["criteria"], f"({time.time()-t0:.0f}s)", flush=True)
    out["runtime_s"] = round(time.time() - t0, 1)
    save("repro", out)


# ----------------------------------------------------------------- B: execution / dates / windows
def part_B():
    t0 = time.time()
    panels = panels_btc_eth()
    out = {}
    for name in CANDS:
        fn, grid, mk = SPEC[name]
        L0 = Light(panels, fn, grid, mk)
        L1 = Light(panels, fn, grid, mk, delay=1)
        L2 = Light(panels, fn, grid, mk, delay=2)
        runs = {
            "base": (L0, {}),
            "delay1": (L1, {}),
            "delay2": (L2, {}),
            "slip0.30": (L0, dict(slippage=0.003)),
            "slip0.50": (L0, dict(slippage=0.005)),
            "delay1_slip0.30": (L1, dict(slippage=0.003)),
            "first_test+30d": (L0, dict(first_test="2018-04-23")),
            "first_test+61d": (L0, dict(first_test="2018-05-24")),
            "first_test=2019-01-01": (L0, dict(first_test="2019-01-01")),
            "first_test=2020-01-01": (L0, dict(first_test="2020-01-01")),
            "first_test=2021-01-01": (L0, dict(first_test="2021-01-01")),
            "first_test=2021-11-10(BTC peak)": (L0, dict(first_test="2021-11-10")),
            "first_test=2022-01-01": (L0, dict(first_test="2022-01-01")),
            "first_test=2023-01-01": (L0, dict(first_test="2023-01-01")),
            "first_test=2024-01-01": (L0, dict(first_test="2024-01-01")),
            "first_test=2024-03-14(peak)": (L0, dict(first_test="2024-03-14")),
            "first_test=2025-01-01": (L0, dict(first_test="2025-01-01")),
            "first_test=2025-08-06": (L0, dict(first_test="2025-08-06")),
            "test_days=30": (L0, dict(test_days=30)),
            "test_days=61": (L0, dict(test_days=61)),
            "test_days=182": (L0, dict(test_days=182)),
            "train_days=180": (L0, dict(train_days=180)),
            "train_days=730": (L0, dict(train_days=730)),
        }
        res = {}
        base = None
        for lab, (obj, kw) in runs.items():
            o = obj.run(**kw)
            if lab == "base":
                base = o
                res[lab] = summary(o, dict(reported_ret=REP[name]["oos"]["total_return"],
                                           selected_identical=o["chosen"] == REP[name]["selected_params"]))
            else:
                note(f"{name} WF {lab}")
                res[lab] = summary(o)
            print(name, lab, {k: (round(v, 3) if isinstance(v, float) else v) for k, v in res[lab].items()
                              if k in ("ret", "sharpe", "mdd", "btc_ret", "btc_sharpe", "btc_mdd", "stress_ret",
                                       "c2_like", "c6_like")}, f"({time.time()-t0:.0f}s)", flush=True)
        # subperiods + year removal of the base stitched OOS
        eq, beq = base["res"].equity, base["btc"].equity
        r = pd.Series(wf.daily_returns(eq), eq.index)
        rb = pd.Series(wf.daily_returns(beq), beq.index)
        Wbt = btc50_weights(panels).reindex(index=panels["close"].index).fillna(0.0)
        rt_eq = sim_fixed(panels, Wbt, base["s0"], base["s1"], [BTC]).equity
        rt = pd.Series(wf.daily_returns(rt_eq), rt_eq.index)
        sub = {}
        for a, b in [("2018-03-24", "2018-12-31"), ("2019-01-01", "2019-12-31"), ("2020-01-01", "2021-12-31"),
                     ("2022-01-01", "2022-12-31"), ("2023-01-01", "2023-12-31"), ("2024-01-01", "2024-12-31"),
                     ("2025-01-01", "2025-12-31"), ("2026-01-01", "2026-12-10"), ("2022-01-01", "2026-12-10"),
                     ("2023-08-28", "2026-12-10"), ("2025-08-06", "2026-12-10")]:
            rr, bb, tt = r.loc[a:b], rb.loc[a:b], rt.loc[a:b]
            sub[f"{a}..{b}"] = dict(ret=float((1 + rr).prod() - 1), sharpe=sharpe_of(rr), mdd=mdd((1 + rr).cumprod()),
                                   btc_ret=float((1 + bb).prod() - 1), btc_sharpe=sharpe_of(bb),
                                   btc_mdd=mdd((1 + bb).cumprod()),
                                   bot_btc50_ret=float((1 + tt).prod() - 1), bot_btc50_sharpe=sharpe_of(tt),
                                   beats_cash=bool((1 + rr).prod() > 1),
                                   c2_like=bool((1 + rr).prod() > 1 and sharpe_of(rr) > sharpe_of(bb)
                                                and mdd((1 + rr).cumprod()) > mdd((1 + bb).cumprod())))
        yr = {}
        for y in sorted(set(eq.index.year)):
            m = r.index.year != y
            yr[f"ex_{y}"] = dict(ret=float((1 + r[m]).prod() - 1), sharpe=sharpe_of(r[m]))
        m2 = ~r.index.year.isin([2020, 2021])
        yr["ex_2020_2021"] = dict(ret=float((1 + r[m2]).prod() - 1), sharpe=sharpe_of(r[m2]),
                                  btc_ret=float((1 + rb[m2]).prod() - 1), btc_sharpe=sharpe_of(rb[m2]),
                                  mdd=mdd((1 + r[m2]).cumprod()), btc_mdd=mdd((1 + rb[m2]).cumprod()))
        # excess over the rule already in the bot (BTC > SMA50) on the same span
        res["vs_bot_btc50"] = dict(bot_ret=float((1 + rt).prod() - 1), bot_sharpe=sharpe_of(rt),
                                   bot_mdd=mdd(rt_eq), strat_minus_bot_mean_daily=float((r - rt).mean()),
                                   sharpe_of_difference=sharpe_of(r - rt))
        res["subperiods"] = sub
        res["year_removed"] = yr
        pd.DataFrame({"r": r, "btc": rb, "bot50": rt}).to_pickle(SCR / f"base_r_{name}.pkl")
        out[name] = res
    out["runtime_s"] = round(time.time() - t0, 1)
    save("B", out)


# ----------------------------------------------------------------- C: data, leak, hidden choices
def ens_set(lengths, sleeves):
    def fn(panels, **_):
        cl = panels["close"]
        cols = {}
        for m in sleeves:
            c = cl[m]
            cols[m] = sum(R._above(c, n) for n in lengths) / len(lengths) / len(sleeves)
        return pd.DataFrame(cols, index=cl.index)
    return fn


def dca_weekday(day):
    def fn(panels, N, K, mode):
        c = panels["close"][BTC]
        up = (c > R._sma(c, N)).to_numpy()
        wd = (c.index.dayofweek == day)
        valid = c.notna().to_numpy()
        step = 1.0 / max(1, int(K))
        L, out = 0.0, np.zeros(len(c))
        for t in range(len(c)):
            if valid[t]:
                if up[t]:
                    if wd[t]:
                        L = min(1.0, L + step)
                elif mode == "exit":
                    L = 0.0
            out[t] = L
        return pd.DataFrame({BTC: np.round(out, 12)}, index=c.index)
    return fn


def part_C():
    t0 = time.time()
    out = {}
    panels = panels_btc_eth()
    cl = panels["close"]
    # --- data checks
    dc = {}
    for m in (BTC, ETH):
        c, o = panels["close"][m].dropna(), panels["open"][m]
        full = pd.date_range(c.index[0], c.index[-1], freq="1D")
        gap = (o.shift(-1) / panels["close"][m] - 1).dropna()
        dc[m] = dict(first=str(c.index[0].date()), last=str(c.index[-1].date()),
                     missing_days=[str(d.date()) for d in full.difference(c.index)][:10],
                     max_abs_daily_ret=float(c.pct_change().abs().max()),
                     median_abs_open_next_vs_close=float(gap.abs().median()),
                     p95_abs_open_next_vs_close=float(gap.abs().quantile(0.95)))
    # compare with an independent fresh copy if present
    fresh = Path("/tmp/claude-0/s/949277283019/scratchpad/ext_fresh")
    for m in (BTC, ETH):
        f = fresh / f"{m}.csv.gz"
        if f.exists():
            e = hz._load_one(f)
            j = e[["open", "close"]].join(panels["close"][[m]].rename(columns={m: "pc"}), how="inner")
            j = j.join(panels["open"][[m]].rename(columns={m: "po"}), how="inner")
            dc[m]["fresh_compare"] = dict(n=len(j), n_close_diff=int((~np.isclose(j["close"], j["pc"])).sum()),
                                          n_open_diff=int((~np.isclose(j["open"], j["po"])).sum()),
                                          fresh_last=str(e.index[-1].date()))
    out["data"] = dc
    print("data", dc, flush=True)

    # --- truncation test, 40 random cut dates over the OOS, all params incl. neighbours
    idx = cl.index
    span = idx[idx >= pd.Timestamp("2018-03-24", tz="UTC")]
    rng = np.random.default_rng(11)
    cuts = sorted(set(span[rng.choice(len(span) - 2, 40, replace=False)]))
    leak = {}
    for name in CANDS:
        fn, grid, mk = SPEC[name]
        pl = list(grid)
        for p in grid:
            for k, v in p.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    for f in (0.5, 1.5):
                        pl.append(wf._neighbor(p, k, f))
        pl = list({wf.pstr(p): p for p in pl}.values())
        st = wf.Strategy("leak", fn, pl, markets=mk)
        lt = wf.truncation_test(st, panels, pl, cuts)
        leak[name] = dict(n_checks=lt["n_checks"], n_fail=lt["n_fail"], failures=lt["failures"])
        print("leak", name, leak[name], flush=True)
    out["truncation_40cuts"] = leak
    out["truncation_cut_weekdays"] = sorted({int(c.dayofweek) for c in cuts})

    # --- hidden choice 1: ensemble length set (fixed, no selection, default OOS span)
    sets = {"20,50,100,200 (reported)": (20, 50, 100, 200), "10,20,50,100": (10, 20, 50, 100),
            "50,100,200": (50, 100, 200), "20,50,100": (20, 50, 100), "20,40,80,160": (20, 40, 80, 160),
            "30,60,120,240": (30, 60, 120, 240), "10,30,90,270": (10, 30, 90, 270),
            "15,30,60,120": (15, 30, 60, 120), "5,10,20,40": (5, 10, 20, 40), "100,200": (100, 200),
            "40,80,160,320": (40, 80, 160, 320), "SMA20": (20,), "SMA50": (50,), "SMA100": (100,),
            "SMA200": (200,)}
    ens = {}
    for sleeves_lab, sleeves in (("btc", [BTC]), ("btc_eth", [BTC, ETH])):
        for lab, Ls in sets.items():
            L0 = Light(panels, ens_set(Ls, sleeves), [{}], sleeves)
            o = L0.run()
            note(f"ens set {sleeves_lab} {lab}")
            ens[f"{sleeves_lab} {lab}"] = summary(o)
            print("ens", sleeves_lab, lab, round(ens[f"{sleeves_lab} {lab}"]["ret"], 2),
                  round(ens[f"{sleeves_lab} {lab}"]["sharpe"], 3), round(ens[f"{sleeves_lab} {lab}"]["mdd"], 3),
                  flush=True)
            if lab.startswith("20,50,100,200"):
                o["res"].equity.to_pickle(SCR / f"ens_eq_{sleeves_lab}.pkl")
            pd.Series(wf.daily_returns(o["res"].equity), o["res"].equity.index).to_pickle(
                SCR / f"ens_r_{sleeves_lab}_{lab.split(' ')[0]}.pkl")
    out["ensemble_length_sets"] = ens

    # --- hidden choice 2: DCA weekday (Sunday in the rule) with the same grid and selection
    fn, grid, mk = SPEC["R3_dca_trend"]
    dw = {}
    for d in range(7):
        o = Light(panels, dca_weekday(d), grid, mk).run()
        note(f"dca weekday {d}")
        dw[["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][d]] = summary(o, dict(chosen=sorted(set(o["chosen"]))))
        print("dca weekday", d, round(dw[list(dw)[-1]]["ret"], 2), round(dw[list(dw)[-1]]["sharpe"], 3), flush=True)
    out["dca_weekday"] = dw

    # --- hidden choice 3: second sleeve of dual_ens (ETH) vs other long-history Upbit coins
    wf.EXT_DIR = Path("/tmp/claude-0/s/949277283019/scratchpad/ext_r2")
    alts = ["KRW-ETH", "KRW-ADA", "KRW-BCH", "KRW-ETC", "KRW-NEO", "KRW-QTUM", "KRW-SNT", "KRW-STEEM",
            "KRW-WAVES", "KRW-XLM", "KRW-XRP"]
    pu = wf.load_daily_panels(markets=[BTC] + alts)
    wf.EXT_DIR = Path("/tmp/claude-0/s/949277283019/scratchpad/ext")
    uni = {}
    for x in alts:
        if x not in pu["close"].columns:
            continue
        first = pu["close"][x].dropna().index[0]
        o = Light(pu, ens_set(R.ENS_LENGTHS, [BTC, x]), [{}], [BTC, x]).run(first_test="2018-03-24")
        note(f"dual_ens BTC+{x}")
        uni[x] = summary(o, dict(alt_first=str(first.date())))
        print("BTC+", x, round(uni[x]["ret"], 2), round(uni[x]["sharpe"], 3), round(uni[x]["mdd"], 3), flush=True)
    rank = sorted(uni, key=lambda k: -uni[k]["sharpe"])
    out["dual_ens_second_sleeve"] = dict(results=uni, rank_by_sharpe=rank,
                                         median_sharpe=float(np.median([v["sharpe"] for v in uni.values()])),
                                         median_ret=float(np.median([v["ret"] for v in uni.values()])),
                                         note="universe = coins still listed today with 2017-18 history; "
                                              "delisted 2017-era coins (e.g. LTC, OMG on Upbit KRW) are missing "
                                              "-> survivorship bias favours this table")
    out["runtime_s"] = round(time.time() - t0, 1)
    save("C", out)


# ----------------------------------------------------------------- D: multiple testing
def family_sr_var():
    srs = []
    for f in sorted(HERE.glob("r[123]_R*.json")) + sorted(HERE.glob("baseline_e_*.json")):
        d = json.loads(f.read_text())
        for x in d.get("fixed_param_oos", []):
            if x.get("sr_daily") is not None:
                srs.append(float(x["sr_daily"]))
    return len(srs), float(np.var(srs, ddof=1))


def part_D():
    t0 = time.time()
    pB = json.loads((SCR / "part_B.json").read_text())
    pC = json.loads((SCR / "part_C.json").read_text())
    n_this = len(pB["variants_evaluated"]) + len(pC["variants_evaluated"])
    vr1 = json.loads((HERE / "verify_r1.json").read_text())
    n_vr1 = int(vr1["J_multiple_testing"]["variant_keys_added_by_this_file"])
    vr2 = json.loads((HERE / "verify_r2.json").read_text())
    n_vr2 = sum(len(vr2[p].get("variants_evaluated", [])) for p in ("A", "B", "C") if p in vr2)
    n_reg = int(wf.trial_total())
    n_r2rob = 416 - 383          # r2 robustness runs registered only in a copy of the log (r2_results.json)
    # r3 robustness: delay1 runs added (436-428)+(440-428)+(443-428)+(433-428)+(433-428) = 45 keys in copies,
    # plus 5 slippage-0.30 configurations
    n_r3rob = sum(REP[n]["robustness_not_in_criteria"]["delay1"]["n_trials"] - REPORTED["trials_total"]
                  for n in REP) + len(REP)
    Ns = {"registered (reported)": n_reg,
          "+ r2/r3 robustness copies": n_reg + n_r2rob + n_r3rob,
          "+ verify_r1 + verify_r2 variants": n_reg + n_r2rob + n_r3rob + n_vr1 + n_vr2,
          "+ this file (honest)": n_reg + n_r2rob + n_r3rob + n_vr1 + n_vr2 + n_this}
    nfam, var_fam = family_sr_var()
    out = dict(counts=dict(registered=n_reg, r2_robust_copies=n_r2rob, r3_robust_copies=n_r3rob,
                           verify_r1=n_vr1, verify_r2=n_vr2, this_file=n_this), N=Ns,
               sr_var_family=dict(n_fixed_runs=nfam, var=var_fam))
    for name in CANDS:
        df = pd.read_pickle(SCR / f"base_r_{name}.pkl")
        r, rb, rt = df["r"].to_numpy(), df["btc"].to_numpy(), df["bot50"].to_numpy()
        T = len(r)
        sr_var_rep = REP[name]["stats"]["sr_var_across_grid"]
        # SR dispersion over the hidden-choice variants of part C (ensemble sets) for the ensembles
        ens_srs = [v["sharpe"] / math.sqrt(365) for k, v in pC["ensemble_length_sets"].items()
                   if k.startswith("btc_eth" if name == "R3_dual_ens" else "btc ")]
        var_sets = float(np.var(ens_srs, ddof=1)) if name in ("R3_dual_ens", "R3_btc_ens") else None
        boot = {}
        for blk in (5, 20, 60):
            for seed in (12345, 777):
                boot[f"block{blk}_seed{seed}"] = wf.stationary_bootstrap_p(r, 40000, blk, seed)
        boot["vs_btc_hold_block20"] = wf.stationary_bootstrap_p(r - rb, 20000, 20, 12346)
        boot["vs_bot_btc50_block20"] = wf.stationary_bootstrap_p(r - rt, 20000, 20, 12347)
        pmin = min(v for k, v in boot.items() if k.startswith("block"))
        p20 = boot["block20_seed12345"]
        mt = {}
        for lab, N in list(Ns.items()) + [("N=1 (no correction)", 1), ("N=50", 50), ("N=189 (pre-round-2 only)", 189)]:
            row = dict(N=N)
            for vlab, V in (("var_reported", sr_var_rep), ("var_family_all_rounds", var_fam),
                            ("var_ensemble_sets", var_sets)):
                if V is None:
                    continue
                ds = wf.deflated_sharpe(r, N, V)
                row[f"dsr_{vlab}"] = ds["dsr"]
            row["p_adj_sidak_block20"] = wf.sidak(p20, N)
            row["p_adj_sidak_most_favourable"] = wf.sidak(pmin, N)
            row["c4_pass_reported_var"] = bool(row["dsr_var_reported"] > 0.95 and row["p_adj_sidak_block20"] < 0.05)
            row["c4_pass_family_var"] = bool(row["dsr_var_family_all_rounds"] > 0.95 and row["p_adj_sidak_block20"] < 0.05)
            row["c4_pass_most_lenient"] = bool(max(v for k, v in row.items() if k.startswith("dsr_")) > 0.95
                                               and row["p_adj_sidak_most_favourable"] < 0.05)
            mt[lab] = row
        out[name] = dict(T=T, sr_annual=sharpe_of(r), bootstrap_raw_p=boot, multiple_testing=mt,
                         sr_var_reported=sr_var_rep, sr_var_ensemble_sets=var_sets)
        print(name, json.dumps(out[name], default=float)[:900], f"({time.time()-t0:.0f}s)", flush=True)
    out["runtime_s"] = round(time.time() - t0, 1)
    save("D", out)


def merge():
    res = {"candidates": CANDS, "reported": {n: dict(
        rule=REP[n]["rule"], oos_return=REP[n]["oos"]["total_return"], sharpe=REP[n]["oos"]["sharpe"],
        mdd=REP[n]["oos"]["max_drawdown"], stress_return=REP[n]["oos_stress"]["total_return"],
        criteria_passed=REP[n]["criteria_passed"], n_trials=REP[n]["stats"]["n_trials"]) for n in CANDS}}
    for part in ("repro", "B", "C", "D"):
        f = SCR / f"part_{part}.json"
        if f.exists():
            res[part] = json.loads(f.read_text())
    (HERE / "verify_r3.json").write_text(json.dumps(res, indent=1, default=float, ensure_ascii=False))
    print("wrote", HERE / "verify_r3.json")


if __name__ == "__main__":
    {"repro": part_repro, "B": part_B, "C": part_C, "D": part_D, "merge": merge}[sys.argv[1]]()
