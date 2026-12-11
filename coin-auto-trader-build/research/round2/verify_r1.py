#!/usr/bin/env python3
"""Refutation pass for the round-1 candidates (r1_strategies.SPECS).

Run:  python3 -B verify_r1.py            (about 15-25 min, 4 cores not needed)
Writes verify_r1.json next to this file. Does NOT touch trial_log.json: every
walk-forward run here uses a throw-away copy of the log in the scratchpad, and
criterion 4 is re-judged explicitly at the trial counts listed in the output.

Attacks (default verdict = refuted; a candidate survives only if it holds up):
  A  reproduce the reported numbers (default config)
  B  execution one day later (weights shifted by one bar -> fill at t+2 open)
  C  slippage 0.30%/side (base AND stress run)
  D  B + C together
  E  start date moved (first test window 2018-01-01 / 2018-05-01 / 2018-07-01)
  F  window borders moved (first test +30 / +60 days; test 60 / 182 days;
     train 180 / 730 days)
  G  sub-period comparison of the stitched OOS against BTC hold from later
     start dates, and each half of the OOS on its own (bootstrap p per half)
  H  universe / survivorship (dual strategies): ETH replaced by every other
     coin that traded on Upbit KRW since 2017 and is still listed; and a basket
     of all of them. LTC/OMG (delisted, API 404) cannot be tested -> the basket
     is itself survivor-biased upward.
  I  independent leak tests: (i) truncate the panels at cut dates and re-run
     the whole selection + stitching; stitched weights before the cut must be
     identical; (ii) data integrity: missing days, ext vs fresh API download.
  J  criterion 4 recomputed: high-resolution bootstrap (B=200000, 2 seeds),
     DSR / Sidak break-even trial counts, DSR with the cross-trial Sharpe
     variance of all round-2 fixed-parameter runs instead of the 1/T floor,
     and judgement at N = 271 + the variants tried in this file.
"""
from __future__ import annotations

import json
import math
import shutil
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import wf  # noqa: E402
import r1_strategies as R  # noqa: E402
import harness as hz  # noqa: E402  (wf puts research/ on sys.path)

SCR = Path("/tmp/claude-0/s/949277283019/scratchpad")
EXT2 = SCR / "ext2"            # other 2017-era coins, downloaded from api.upbit.com
FRESH = SCR / "ext_fresh"      # fresh KRW-BTC / KRW-ETH download for integrity check
TMP_LOG = SCR / "verify_r1_trial_log.json"
N_REPORTED = wf.trial_total()  # 271 when this was written; read, never written
BTC, ETH = R.BTC, R.ETH
OUT = {"n_trials_reported": N_REPORTED, "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
VARIANT_KEYS = set()           # new trial keys created by this verification


def fresh_log():
    shutil.copy(wf.TRIAL_LOG, TMP_LOG)
    return TMP_LOG


def run(strat, panels, **cfg):
    log = fresh_log()
    res = wf.run_walk_forward(strat, panels, register=True, trial_log=log, verbose=False, **cfg)
    new = json.loads(log.read_text())["entries"][len(json.loads(wf.TRIAL_LOG.read_text())["entries"]):]
    VARIANT_KEYS.update(e["key"] for e in new)
    return res


def judge(res, N, p_raw=None):
    """Re-judge criterion 4 (and all_pass) at trial count N."""
    r = wf.daily_returns(res["_equity"])
    ds = wf.deflated_sharpe(r, N, res["stats"]["sr_var_across_grid"])
    p = res["stats"]["p_boot_raw"] if p_raw is None else p_raw
    pa = wf.sidak(p, N)
    crit = {k: v for k, v in res["criteria"].items() if k != "all_pass"}
    crit["c4_multiple_testing"] = bool(ds["dsr"] > 0.95 and pa < 0.05)
    return dict(N=N, dsr=ds["dsr"], p_raw=p, p_adj=pa, criteria=crit,
                failed=[k for k, v in crit.items() if not v], all_pass=all(crit.values()))


def brief(res, N=None):
    o, s, b = res["oos"], res["oos_stress"], res["btc_hold"]
    j = judge(res, N or N_REPORTED)
    return dict(oos_span=res["oos_span"], n_windows=res["criteria_detail"]["c1"]["n_windows"],
                ret=o["total_return"], sharpe=o["sharpe"], mdd=o["max_drawdown"], trades=o["n_trades"],
                stress_ret=s["total_return"], btc_ret=b["total_return"], btc_sharpe=b["sharpe"],
                btc_mdd=b["max_drawdown"], ex_best_trade=res["concentration"]["total_ex_best_trade"],
                ex_best_month=res["concentration"]["total_ex_best_month"],
                neighbors_ok=f"{res['criteria_detail']['c5']['n_ok']}/{res['criteria_detail']['c5']['n_neighbors']}",
                p_vs_btc_raw=res["stats"]["p_boot_vs_btc_raw"], judged=j)


def strat_of(name, fn=None, grid=None, markets=None, suffix=""):
    n, f, g, mk = [s for s in R.SPECS if s[0] == name][0]
    return wf.Strategy(n + suffix, fn or f, grid or g, markets=markets or mk, family=n + suffix)


def delayed(fn, k=1):
    def g(panels, **p):
        return fn(panels, **p).shift(k).fillna(0.0)
    return g


def sub_metrics(eq, start, end=None):
    t = pd.Timestamp(start, tz="UTC")
    prev = eq.loc[:t - wf.DAY]
    base = float(prev.iloc[-1]) if len(prev) else hz.INITIAL_CAPITAL
    e = eq.loc[t:end] if end is None else eq.loc[t:pd.Timestamp(end, tz="UTC")]
    c = pd.concat([pd.Series([base]), e.reset_index(drop=True)])
    r = c.pct_change().dropna()
    return dict(ret=float(c.iloc[-1] / base - 1),
                sharpe=float(r.mean() / r.std() * math.sqrt(365)) if r.std() > 0 else 0.0,
                mdd=float((c / c.cummax() - 1).min()))


def main():
    t0 = time.time()
    panels = wf.load_daily_panels(markets=[BTC, ETH])
    OUT["data_span"] = [str(panels["close"].index[0].date()), str(panels["close"].index[-1].date())]
    print("data", OUT["data_span"], "N reported", N_REPORTED, flush=True)
    names = [s[0] for s in R.SPECS]
    reported = json.loads((HERE / "r1_results.json").read_text())
    rep = {s["name"]: s for s in reported["strategies"]}

    # ---------------- I(ii) data integrity
    integ = {}
    for m in (BTC, ETH):
        c = panels["close"][m]
        first = c.first_valid_index()
        miss = c.loc[first:][c.loc[first:].isna()].index
        integ[m] = dict(first=str(first.date()), missing_days=[str(d.date()) for d in miss],
                        max_abs_daily_ret=float(c.pct_change().abs().max()))
        fp = FRESH / f"{m}.csv.gz"
        if fp.exists():
            f = hz._load_one(fp)
            f = f[f.index <= panels["close"].index[-1]]
            j = pd.concat([c.rename("panel"), f["close"].rename("fresh")], axis=1).dropna()
            o = pd.concat([panels["open"][m].rename("panel"), f["open"].rename("fresh")], axis=1).dropna()
            integ[m].update(n_compared=len(j), n_close_diff=int((~np.isclose(j.panel, j.fresh, rtol=1e-9)).sum()),
                            n_open_diff=int((~np.isclose(o.panel, o.fresh, rtol=1e-9)).sum()),
                            fresh_rows=len(f), fresh_missing=int(len(pd.date_range(f.index[0], f.index[-1])) - len(f)))
    OUT["I_data_integrity"] = integ
    print("integrity", integ, flush=True)

    # ---------------- A reproduce + B..F robustness, all five strategies
    base_res = {}
    rob = {}
    for nm in names:
        print(f"== {nm}", flush=True)
        rows = {}
        res = run(strat_of(nm), panels)
        base_res[nm] = res
        rows["A_reproduce"] = brief(res)
        rows["A_reproduce"]["matches_report"] = bool(
            abs(res["oos"]["total_return"] * 100 - rep[nm]["oos"]["total_return"] * 100) < 0.05
            and abs(res["oos"]["sharpe"] - rep[nm]["oos"]["sharpe"]) < 1e-6)
        _, fn, _, _ = [s for s in R.SPECS if s[0] == nm][0]
        variants = {
            "B_delay1": (strat_of(nm, fn=delayed(fn), suffix="_delay1"), {}),
            "C_slip030": (strat_of(nm), dict(slippage=0.003, stress_slippage=0.003)),
            "D_delay1_slip030": (strat_of(nm, fn=delayed(fn), suffix="_delay1"),
                                 dict(slippage=0.003, stress_slippage=0.003)),
            "E_start_2018-01-01": (strat_of(nm), dict(first_test="2018-01-01")),
            "E_start_2018-05-01": (strat_of(nm), dict(first_test="2018-05-01")),
            "E_start_2018-07-01": (strat_of(nm), dict(first_test="2018-07-01")),
            "F_shift+30d": (strat_of(nm), dict(first_test="2018-04-23")),
            "F_shift+60d": (strat_of(nm), dict(first_test="2018-05-23")),
            "F_test60": (strat_of(nm), dict(test_days=60)),
            "F_test182": (strat_of(nm), dict(test_days=182)),
            "F_train180": (strat_of(nm), dict(train_days=180)),
            "F_train730": (strat_of(nm), dict(train_days=730)),
        }
        for k, (s, cfg) in variants.items():
            rv = run(s, panels, **cfg)
            rows[k] = brief(rv)
            j = rows[k]["judged"]
            print(f"  {k:22s} ret {rows[k]['ret']:+9.1%} sh {rows[k]['sharpe']:.2f} mdd {rows[k]['mdd']:.1%} "
                  f"stress {rows[k]['stress_ret']:+9.1%} BTC {rows[k]['btc_ret']:+.0%}/{rows[k]['btc_sharpe']:.2f}/"
                  f"{rows[k]['btc_mdd']:.0%} dsr {j['dsr']:.3f} p_adj {j['p_adj']:.3f} fail {j['failed']}", flush=True)
        rob[nm] = rows
        OUT["robustness"] = rob
        (HERE / "verify_r1.json").write_text(json.dumps(OUT, indent=1, default=float, ensure_ascii=False))

    # ---------------- G sub-periods + halves
    G = {}
    for nm in names:
        res = base_res[nm]
        eq, be = res["_equity"], res["_btc_equity"]
        rows = {}
        for a in ("2019-01-01", "2020-01-01", "2021-01-01", "2022-01-01", "2023-01-01", "2024-01-01",
                  "2025-01-01", "2025-08-06"):
            s, b = sub_metrics(eq, a), sub_metrics(be, a)
            rows[a] = dict(strategy=s, btc=b, beats_cash_and_btc=bool(s["ret"] > 0 and s["sharpe"] > b["sharpe"]
                                                                       and s["mdd"] > b["mdd"]))
        r = wf.daily_returns(eq)
        h = len(r) // 2
        mid = str(eq.index[h].date())
        halves = {}
        for lab, rr, a, z in (("first_half", r[:h], res["oos_span"][0], mid), ("second_half", r[h:], mid, None)):
            halves[lab] = dict(span=[a, z or res["oos_span"][1]], sr_annual=wf._sr(rr) * math.sqrt(365),
                               p_raw=wf.stationary_bootstrap_p(rr, 20000, 20, 12345),
                               strategy=sub_metrics(eq, a, z), btc=sub_metrics(be, a, z))
        G[nm] = dict(from_date=rows, halves=halves)
        print(nm, "halves", {k: (round(v['sr_annual'], 2), round(v['p_raw'], 4)) for k, v in halves.items()},
              "beats from", [a for a, v in rows.items() if v["beats_cash_and_btc"]], flush=True)
    OUT["G_subperiods"] = G

    # ---------------- H universe / survivorship
    alts = sorted(p.name[:-7] for p in EXT2.glob("KRW-*.csv.gz"))
    wf_ext_saved = wf.EXT_DIR
    comb = SCR / "verify_r1_ext_comb"
    comb.mkdir(exist_ok=True)
    for p in list(wf.EXT_DIR.glob("KRW-*.csv.gz")) + list(EXT2.glob("KRW-*.csv.gz")):
        dst = comb / p.name
        if not dst.exists():
            dst.symlink_to(p)
    wf.EXT_DIR = comb
    allm = [BTC, ETH] + alts
    pan_all = wf.load_daily_panels(markets=allm)
    wf.EXT_DIR = wf_ext_saved
    H = {"alts": alts, "note": "KRW-LTC and KRW-OMG (2017-era Upbit coins) return 404 (delisted) and are missing"}

    def pair_vote(alt):
        def f(p, N):
            cl = p["close"]
            return pd.DataFrame({BTC: 0.5 * R._vote(cl[BTC], N), alt: 0.5 * R._vote(cl[alt], N)}, index=cl.index)
        return f

    def pair_trend(alt):
        def f(p, N):
            cl = p["close"]
            return pd.DataFrame({BTC: 0.5 * R._above(cl[BTC], N), alt: 0.5 * R._above(cl[alt], N)}, index=cl.index)
        return f

    for nm, mk in (("R1_dual_vote", pair_vote), ("R1_dual_trend", pair_trend)):
        _, _, grid, _ = [s for s in R.SPECS if s[0] == nm][0]
        rows = {}
        for alt in [ETH] + alts:
            s = wf.Strategy(f"{nm}_BTC+{alt}", mk(alt), grid, markets=[BTC, alt], family=f"{nm}_BTC+{alt}")
            rv = run(s, pan_all)
            rows[alt] = brief(rv)
            print(f"  {nm} BTC+{alt:10s} ret {rows[alt]['ret']:+9.1%} sh {rows[alt]['sharpe']:.2f} "
                  f"mdd {rows[alt]['mdd']:.1%} fail {rows[alt]['judged']['failed']}", flush=True)

        def basket(p, N, _f=nm):
            cl = p["close"]
            k = len(allm)
            g = R._vote if _f == "R1_dual_vote" else R._above
            return pd.DataFrame({m: g(cl[m], N) / k for m in allm}, index=cl.index)
        rv = run(wf.Strategy(f"{nm}_basket{len(allm)}", basket, grid, markets=allm,
                             family=f"{nm}_basket{len(allm)}"), pan_all)
        rows["BASKET_all"] = brief(rv)
        print(f"  {nm} basket ret {rows['BASKET_all']['ret']:+9.1%} sh {rows['BASKET_all']['sharpe']:.2f} "
              f"mdd {rows['BASKET_all']['mdd']:.1%} fail {rows['BASKET_all']['judged']['failed']}", flush=True)
        H[nm] = rows
        sh = [v["sharpe"] for k, v in rows.items() if k not in (ETH, "BASKET_all")]
        H[nm + "_summary"] = dict(eth_sharpe=rows[ETH]["sharpe"], alt_sharpe_median=float(np.median(sh)),
                                  eth_rank_by_sharpe=int(1 + sum(x > rows[ETH]["sharpe"] for x in sh)),
                                  n_pairs=len(sh) + 1,
                                  n_pairs_all_pass=sum(v["judged"]["all_pass"] for k, v in rows.items()
                                                       if k != "BASKET_all"))
        print(nm, H[nm + "_summary"], flush=True)
    OUT["H_universe"] = H
    (HERE / "verify_r1.json").write_text(json.dumps(OUT, indent=1, default=float, ensure_ascii=False))

    # ---------------- I(i) independent truncation test of the full WF procedure
    I = {}
    for nm in names:
        s = strat_of(nm)
        idx = panels["close"].index
        cfg = dict(wf.DEFAULTS)
        wins = wf.make_windows(idx, cfg["train_days"], cfg["min_train_days"], cfg["test_days"], None)
        chosen, _ = wf._select(s, panels, wins, cfg, cfg["slippage"])
        Wf = wf._stitch(s, panels, wins, chosen)
        bad = []
        for cut in ("2019-02-14", "2020-07-01", "2021-11-30", "2022-06-18", "2023-09-09", "2025-03-03",
                    "2026-06-30"):
            ct = pd.Timestamp(cut, tz="UTC")
            pt = hz.slice_panels(panels, end=ct)
            s2 = strat_of(nm)
            wt = wf.make_windows(pt["close"].index, cfg["train_days"], cfg["min_train_days"], cfg["test_days"], None)
            ch2, _ = wf._select(s2, pt, wt, cfg, cfg["slippage"])
            W2 = wf._stitch(s2, pt, wt, ch2)
            # windows that ended at least 30 days before the cut are untouched by the stub-merge rule
            lim = ct - 31 * wf.DAY
            A, B = Wf.loc[:lim], W2.loc[:lim].reindex(index=Wf.loc[:lim].index, columns=Wf.columns)
            if not np.allclose(A.to_numpy(), B.fillna(-1).to_numpy(), atol=1e-12):
                bad.append(cut)
        I[nm] = dict(cuts=7, failures=bad, passed=not bad)
        print("trunc", nm, I[nm], flush=True)
    OUT["I_truncation_full_procedure"] = I

    # ---------------- J criterion 4 recomputed
    J = {}
    fixed_srs = []
    for f in sorted(HERE.glob("r1_R1_*.json")) + sorted(HERE.glob("baseline_e_*.json")):
        d = json.loads(f.read_text())
        fixed_srs += [x["sr_daily"] for x in d.get("fixed_param_oos", []) if x.get("sr_daily") is not None]
    sr_var_all = float(np.var(fixed_srs, ddof=1))
    n_extra = len(VARIANT_KEYS)
    J["variant_keys_added_by_this_file"] = n_extra
    J["sr_var_all_round2_fixed_runs"] = dict(n=len(fixed_srs), var=sr_var_all)
    for nm in names:
        res = base_res[nm]
        r = wf.daily_returns(res["_equity"])
        T = len(r)
        pb = [wf.stationary_bootstrap_p(r, 200000, 20, sd) for sd in (12345, 777)]
        p_hi = float(np.mean(pb))
        # break-even N: Sidak and DSR
        def n_star(fun):
            lo, hi = 1, 10 ** 6
            if not fun(lo):
                return 0
            while hi - lo > 1:
                mid = (lo + hi) // 2
                lo, hi = (mid, hi) if fun(mid) else (lo, mid)
            return lo
        sv = res["stats"]["sr_var_across_grid"]
        n_sidak = n_star(lambda n: wf.sidak(p_hi, n) < 0.05)
        n_dsr = n_star(lambda n: wf.deflated_sharpe(r, n, sv)["dsr"] > 0.95)
        n_dsr_allvar = n_star(lambda n: wf.deflated_sharpe(r, n, sr_var_all)["dsr"] > 0.95)
        J[nm] = dict(
            T=T, p_raw_B20000_seed12345=res["stats"]["p_boot_raw"], p_raw_B200000=pb, p_raw_hi=p_hi,
            at_N_reported=judge(res, N_REPORTED, p_hi),
            at_N_plus_this_file=judge(res, N_REPORTED + n_extra, p_hi),
            dsr_with_all_round2_var_at_N=wf.deflated_sharpe(r, N_REPORTED, sr_var_all)["dsr"],
            breakeven_N_sidak=n_sidak, breakeven_N_dsr=n_dsr, breakeven_N_dsr_all_round2_var=n_dsr_allvar)
        print("J", nm, {k: J[nm][k] for k in ("p_raw_hi", "breakeven_N_sidak", "breakeven_N_dsr",
                                                "breakeven_N_dsr_all_round2_var")},
              "at N", J[nm]["at_N_reported"]["dsr"], J[nm]["at_N_reported"]["p_adj"],
              "N+", J[nm]["at_N_plus_this_file"]["failed"], flush=True)
    OUT["J_multiple_testing"] = J
    OUT["runtime_s"] = round(time.time() - t0, 1)
    (HERE / "verify_r1.json").write_text(json.dumps(OUT, indent=1, default=float, ensure_ascii=False))
    print("done", OUT["runtime_s"], "s; variant keys", n_extra, flush=True)


if __name__ == "__main__":
    main()
