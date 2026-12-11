#!/usr/bin/env python3
"""Walk-forward validation framework (round 2) for Upbit KRW spot strategies.

USAGE
-----
    import wf
    panels = wf.load_daily_panels()                      # d1 files + long BTC/ETH (2017-09~)
    strat = wf.Strategy(
        name="E_btc_timing_grid",                         # label of this run
        fn=my_weights_fn,                                 # fn(panels, **params) -> DataFrame
        grid=[dict(N=n) for n in (20, 50, 100)],          # parameter grid
        markets=["KRW-BTC"],                              # columns fn needs (None = all)
        family="E_btc_timing")                            # trial-count key (same rule = same family)
    res = wf.run_walk_forward(strat, panels)              # registers trials, returns dict
    print(wf.summarize(res)); wf.save_json(res, "out.json")
    res["criteria"]   -> {"c1_walk_forward": bool, ..., "c7_no_leak": bool, "all_pass": bool}

STRATEGY CONTRACT
-----------------
fn(panels, **params) returns a float DataFrame of TARGET WEIGHTS [time x market]
(fraction of equity, 0..1, rows summing to <= 1, rest is cash). The weight on
row t may use data up to and including bar t's close; it is executed at bar
t+1's open by harness.simulate_weights (fee 0.05% + slippage per side on every
traded notional). NaN is treated as 0. Long-only, no leverage (harness clips).
rebalance="changes" (default) trades only on rows that differ from the previous
row; rebalance="every_bar" re-targets every bar (use min_trade_frac to avoid
dust trades).

PROCEDURE (all pre-registered; defaults below)
---------
- Windows: first test window starts `min_train_days` after the first bar; each
  train window is the `train_days` (rolling; shorter at the start) days right
  before its test window; test windows are `test_days` long, back to back, to
  the last complete bar. A final stub shorter than 30 days is merged into the
  previous test window.
- Selection: on every train window each grid point is simulated with fresh
  capital on panels TRUNCATED at the train end (so selection cannot see later
  data even if fn leaks); the highest train Sharpe wins (ties -> first in grid).
- OOS: weights of the selected parameters are computed (panels truncated at the
  test window end) and used only inside that test window; the windows are
  stitched into ONE weight series and simulated once, continuously (no forced
  liquidation at window borders; parameter changes cost what they trade).
- Stress: the whole procedure (selection included) is repeated at slippage
  0.15%/side.
- Benchmarks over the stitched OOS span with the same execution convention
  (first fill at the 2nd bar's open, liquidated at the last close): BTC
  buy & hold (constant weight 1.0 in KRW-BTC) and cash (0%).

THE 7 CRITERIA (all must hold for "all_pass")
  c1 walk-forward: >= 4 test windows and the OOS covers >= 50% of each regime
     year in `regimes` (default 2018 bear, 2022 bear, 2024 bull).
  c2 OOS total return > 0, Sharpe > BTC hold Sharpe, maxDD smaller than BTC's.
  c3 OOS total return > 0 at slippage 0.15%/side (full re-run).
  c4 multiple testing: N = cumulative trial count from trial_log.json (after
     registering this run). Deflated Sharpe (Bailey & Lopez de Prado 2014) of
     the daily OOS returns > 0.95 AND stationary block bootstrap p-value
     (H0: mean daily return = 0, mean block 20 days), Sidak-adjusted for N
     trials, < 0.05; B = max(20000, 40 x N) resamples so the smallest attainable
     adjusted p stays below 0.025. (crit4_rule="either" accepts one of the two.)
  c5 parameter stability: every numeric parameter of the selected sets scaled
     by x0.5, x0.75, x1.25, x1.5 (one parameter at a time, ints rounded) still
     gives OOS total return > 0 and Sharpe >= 0.5 x the base Sharpe.
  c6 OOS total return > 0 after removing the best trade, and > 0 after removing
     the best calendar month.
  c7 no look-ahead: for grid points and selected sets, weights computed on
     panels truncated at 8 cut dates equal the full-data weights up to the cut.

TRIAL COUNTER: trial_log.json next to this file. Each distinct parameter
configuration (family|params), each neighbour variant and each walk-forward
procedure (name|grid|config) is counted once; re-running the same thing does
not add trials. Framework self-tests (test_wf.py) use a separate temporary log.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from statistics import NormalDist
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import harness as hz  # noqa: E402

EXT_DIR = Path(os.environ.get("UPBIT_EXT_DIR", "/tmp/claude-0/s/949277283019/scratchpad/ext"))
TRIAL_LOG = HERE / "trial_log.json"
BTC = "KRW-BTC"
DAY = pd.Timedelta(days=1)
ND = NormalDist()
EULER = 0.5772156649015329
PANEL_FIELDS = ("open", "high", "low", "close", "volume", "value_krw")

REGIMES = {"2018_bear": ("2018-01-01", "2018-12-31"),
           "2022_bear": ("2022-01-01", "2022-12-31"),
           "2024_bull": ("2024-01-01", "2024-12-31")}

DEFAULTS = dict(train_days=365, min_train_days=180, test_days=91, first_test=None,
                select_metric="sharpe", fee=hz.FEE, slippage=hz.SLIPPAGE,
                stress_slippage=hz.SLIPPAGE_STRESS, regimes=REGIMES, regime_min_frac=0.5,
                min_windows=4, nb_factors=(0.5, 0.75, 1.25, 1.5), nb_min_sharpe_ratio=0.5,
                boot_B=20000, boot_block=20, boot_seed=12345, alpha=0.05, dsr_level=0.95,
                crit4_rule="both", leak_cuts=8, leak_max_params=12)

# ---------------------------------------------------------------- trial counter
# Variants tried before round 2 (counted from the research scripts and outputs).
INITIAL_TRIALS = {
    "baseline_existing.py: existing RSI+MA 15m strategy (bot defaults)": 1,
    "cand_daily_trend.py: in-sample grid A12+B12+C12+D9+E5": 50,
    "cand_intraday_breakout.py: in-sample grid A12+B8+C8+D2": 30,
    "cand_intraday_breakout.py: event-study signal definitions (surge N x k)": 6,
    "cand_mean_reversion.py: in-sample grid A12+B12+C12+D12+E1": 49,
    "verify_stress_daily.py: E neighbours N=35,40,45,55,60,65": 6,
    "verify_stress_daily.py: E with 1-day extra delay N=40,50,60": 3,
    "verify_stress_daily.py: constant-exposure BTC mix": 1,
    "verify_stress_daily.py: A/B/C/D neighbours 4+4+2+2": 12,
    "verify_stress_m15.py: breakout B 8 + C 10 neighbours, mean-reversion B 9 + D 4 neighbours": 31,
}
# keys already contained in the count above, so a re-test of them adds nothing
INITIAL_KEYS = [f"E_btc_timing|N={n}" for n in (20, 50, 100, 150, 200, 35, 40, 45, 55, 60, 65)]


def _new_log() -> dict:
    return {"description": "Cumulative count of strategy variants tried (for multiple-testing "
                           "correction). initial = research before round 2; entries = round 2+.",
            "initial": {"count": int(sum(INITIAL_TRIALS.values())), "breakdown": INITIAL_TRIALS,
                        "keys_included": INITIAL_KEYS},
            "entries": [], "total": int(sum(INITIAL_TRIALS.values()))}


def load_trial_log(path: Path = TRIAL_LOG) -> dict:
    path = Path(path)
    if not path.exists():
        log = _new_log()
        path.write_text(json.dumps(log, indent=1, ensure_ascii=False))
        return log
    return json.loads(path.read_text())


def register_trials(keys: List[str], note: str = "", path: Path = TRIAL_LOG) -> int:
    """Add the keys not seen before; returns the cumulative total."""
    log = load_trial_log(path)
    seen = set(log["initial"]["keys_included"]) | {e["key"] for e in log["entries"]}
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for k in dict.fromkeys(keys):
        if k not in seen:
            log["entries"].append({"key": k, "note": note, "time_utc": now})
            seen.add(k)
    log["total"] = log["initial"]["count"] + len(log["entries"])
    Path(path).write_text(json.dumps(log, indent=1, ensure_ascii=False))
    return int(log["total"])


def trial_total(path: Path = TRIAL_LOG) -> int:
    return int(load_trial_log(path)["total"])


# ---------------------------------------------------------------- data
def load_daily_panels(markets=None, use_ext: bool = True, now: Optional[pd.Timestamp] = None
                      ) -> Dict[str, pd.DataFrame]:
    """Daily panels (UTC, regular 1D grid). KRW-BTC / KRW-ETH come from the long
    ext files (2017-09~) with any newer d1 rows appended. The still-forming
    candle of the current UTC day is dropped."""
    data = hz.load_daily(markets=markets)
    if use_ext:
        for p in sorted(EXT_DIR.glob("KRW-*.csv.gz")):
            m = p.name[:-len(".csv.gz")]
            if markets is not None and m not in set(markets):
                continue
            e = hz._load_one(p)
            if m in data:
                d = data[m]
                e = pd.concat([e, d[d.index > e.index[-1]]])
            data[m] = e
    panels = hz.build_panels(data, freq="1D", fields=PANEL_FIELDS)
    now = pd.Timestamp.now(tz="UTC") if now is None else now
    last = panels["close"].index[-1]
    if last + DAY > now:
        panels = hz.slice_panels(panels, end=last - DAY)
    return panels


# ---------------------------------------------------------------- strategy
@dataclass
class Strategy:
    name: str
    fn: Callable[..., pd.DataFrame]
    grid: List[dict]
    markets: Optional[List[str]] = None
    rebalance: str = "changes"          # or "every_bar"
    min_trade_frac: float = 0.0
    family: str = ""                    # trial-count family; default = name
    _sub: dict = field(default_factory=dict, repr=False)

    def fam(self) -> str:
        return self.family or self.name

    def panels_for(self, panels):
        k = id(panels)
        if k not in self._sub:
            self._sub = {k: panels if not self.markets else hz.slice_panels(panels, markets=self.markets)}
        return self._sub[k]


def pstr(p: dict) -> str:
    return ",".join(f"{k}={p[k]}" for k in sorted(p))


def _weights(strat: Strategy, panels, params: dict, end=None) -> pd.DataFrame:
    p = strat.panels_for(panels)
    if end is not None:
        p = hz.slice_panels(p, end=end)
    w = strat.fn(p, **params)
    if not isinstance(w, pd.DataFrame):
        raise TypeError(f"{strat.name}: fn must return a DataFrame of target weights")
    if strat.markets:
        extra = set(w.columns) - set(strat.markets)
        if extra:
            raise ValueError(f"{strat.name}: weights for markets not in Strategy.markets: {sorted(extra)[:5]}")
    return w.reindex(index=p["close"].index).astype(float).fillna(0.0)


def _simulate(strat: Strategy, panels, w: pd.DataFrame, start, end, slippage, fee) -> hz.Result:
    sub = strat.panels_for(panels)
    w = w.loc[start:end].copy()
    if strat.rebalance == "changes":
        same = (w == w.shift(1)).all(axis=1).to_numpy().copy()
        same[0] = False
        w.iloc[same] = np.nan
    elif strat.rebalance != "every_bar":
        raise ValueError("rebalance must be 'changes' or 'every_bar'")
    if strat.markets:
        w = w.reindex(columns=strat.markets)
    return hz.simulate_weights(sub, w, fee=fee, slippage=slippage,
                               min_trade_frac=strat.min_trade_frac, start=start, end=end)


# ---------------------------------------------------------------- windows
def make_windows(index: pd.DatetimeIndex, train_days=365, min_train_days=180, test_days=91,
                 first_test=None) -> List[dict]:
    idx0, idx1 = index[0], index[-1]
    t = pd.Timestamp(first_test, tz="UTC") if first_test is not None else idx0 + min_train_days * DAY
    wins = []
    while t <= idx1:
        te = min(t + (test_days - 1) * DAY, idx1)
        wins.append(dict(train_start=max(idx0, t - train_days * DAY), train_end=t - DAY,
                         test_start=t, test_end=te))
        t = te + DAY
    if len(wins) > 1 and (wins[-1]["test_end"] - wins[-1]["test_start"]).days + 1 < 30:
        wins[-2]["test_end"] = wins[-1]["test_end"]
        wins.pop()
    return wins


# ---------------------------------------------------------------- statistics
def daily_returns(equity: pd.Series, initial=hz.INITIAL_CAPITAL) -> np.ndarray:
    e = equity.to_numpy(dtype=float)
    return np.r_[e[0] / initial - 1, e[1:] / e[:-1] - 1]


def _sr(r) -> float:
    r = np.asarray(r, float)
    s = r.std(ddof=1) if len(r) > 1 else 0.0
    return float(r.mean() / s) if s > 0 else 0.0


def deflated_sharpe(r, n_trials: int, sr_var: float = 0.0) -> dict:
    """Bailey & Lopez de Prado (2014). r = per-period returns. SR0 = expected max
    of n_trials Sharpe estimates under the null; variance of the trial Sharpe
    estimates = max(sr_var, 1/T) (1/T = sampling variance of a null SR)."""
    r = np.asarray(r, float)
    T = len(r)
    sr = _sr(r)
    if T < 3 or r.std() == 0:
        return dict(sr=sr, sr0=float("nan"), dsr=0.0, T=T, skew=0.0, kurt=3.0, var_used=float("nan"))
    z = (r - r.mean()) / r.std()
    g3, g4 = float((z ** 3).mean()), float((z ** 4).mean())
    V = max(float(sr_var or 0.0), 1.0 / T)
    N = max(int(n_trials), 1)
    sr0 = 0.0 if N == 1 else math.sqrt(V) * ((1 - EULER) * ND.inv_cdf(1 - 1 / N)
                                              + EULER * ND.inv_cdf(1 - 1 / (N * math.e)))
    den = math.sqrt(max(1 - g3 * sr + (g4 - 1) / 4 * sr * sr, 1e-12))
    dsr = ND.cdf((sr - sr0) * math.sqrt(T - 1) / den)
    return dict(sr=sr, sr0=sr0, dsr=float(dsr), T=T, skew=g3, kurt=g4, var_used=V)


def stationary_bootstrap_p(r, B=20000, mean_block=20, seed=12345, chunk=4000) -> float:
    """One-sided p-value of H0 'mean return = 0' vs Sharpe > 0, Politis-Romano
    stationary bootstrap of the centred series. p = (1 + #{SR* >= SR}) / (B + 1)."""
    r = np.asarray(r, float)
    T = len(r)
    if T < 3 or r.std() == 0:
        return 1.0
    sr = _sr(r)
    x = r - r.mean()
    rng = np.random.default_rng(seed)
    q = 1.0 / mean_block
    hits = 0
    for b0 in range(0, B, chunk):
        nb = min(chunk, B - b0)
        idx = rng.integers(0, T, nb)
        s = np.zeros(nb)
        ss = np.zeros(nb)
        for t in range(T):
            if t:
                jump = rng.random(nb) < q
                idx = np.where(jump, rng.integers(0, T, nb), idx + 1)
                idx[idx >= T] = 0
            v = x[idx]
            s += v
            ss += v * v
        m = s / T
        sd = np.sqrt(np.maximum(ss - T * m * m, 0) / (T - 1))
        srb = np.divide(m, sd, out=np.zeros(nb), where=sd > 0)
        hits += int((srb >= sr).sum())
    return (1 + hits) / (B + 1)


def sidak(p: float, n: int) -> float:
    return float(1 - (1 - p) ** max(int(n), 1))


def _m(res: hz.Result) -> dict:
    m = res.metrics
    return {k: (float(m[k]) if k in m and m[k] == m[k] else None)
            for k in ("total_return", "cagr", "max_drawdown", "sharpe", "n_trades", "avg_invested", "days")}


def yearly_returns(equity: pd.Series, initial=hz.INITIAL_CAPITAL) -> dict:
    out, prev = {}, initial
    for y, s in equity.groupby(equity.index.year):
        out[int(y)] = float(s.iloc[-1] / prev - 1)
        prev = float(s.iloc[-1])
    return out


# ---------------------------------------------------------------- core
def _select(strat, panels, wins, cfg, slippage):
    chosen, rows = [], []
    for w in wins:
        best = None
        for p in strat.grid:
            wt = _weights(strat, panels, p, end=w["train_end"])
            r = _simulate(strat, panels, wt, w["train_start"], w["train_end"], slippage, cfg["fee"])
            sc = r.metrics.get(cfg["select_metric"], float("nan"))
            sc = sc if sc == sc and np.isfinite(sc) else -np.inf
            if best is None or sc > best[1]:
                best = (p, sc)
        chosen.append(best[0])
        rows.append(dict(train_start=str(w["train_start"].date()), train_end=str(w["train_end"].date()),
                         test_start=str(w["test_start"].date()), test_end=str(w["test_end"].date()),
                         params=pstr(best[0]), train_score=float(best[1])))
    return chosen, rows


def _stitch(strat, panels, wins, chosen) -> pd.DataFrame:
    parts = [_weights(strat, panels, p, end=w["test_end"]).loc[w["test_start"]:w["test_end"]]
             for w, p in zip(wins, chosen)]
    return pd.concat(parts).fillna(0.0)


def _oos(strat, panels, wins, chosen, slippage, fee) -> hz.Result:
    W = _stitch(strat, panels, wins, chosen)
    return _simulate(strat, panels, W, wins[0]["test_start"], wins[-1]["test_end"], slippage, fee)


def _btc_hold(panels, start, end, slippage, fee) -> hz.Result:
    bs = Strategy("BTC_hold", lambda p: pd.DataFrame({BTC: 1.0}, index=p["close"].index), [{}], markets=[BTC])
    w = _weights(bs, panels, {})
    return _simulate(bs, panels, w, start, end, slippage, fee)


def _neighbor(params: dict, key: str, f: float):
    v = params.get(key)
    if isinstance(v, (bool, np.bool_)) or not isinstance(v, (int, float, np.integer, np.floating)):
        return params
    nv = v * f
    if isinstance(v, (int, np.integer)):
        nv = max(1, int(round(nv)))
    q = dict(params)
    q[key] = nv
    return q


def _concentration(res: hz.Result, initial=hz.INITIAL_CAPITAL) -> dict:
    eq = res.equity
    total = float(eq.iloc[-1] / initial - 1)
    tr = res.trades
    if len(tr):
        b = tr.loc[tr["pnl_krw"].astype(float).idxmax()]
        before = eq.loc[:pd.Timestamp(b["entry_time"]) - DAY]
        base = float(before.iloc[-1]) if len(before) else initial
        contrib = float(b["pnl_krw"]) / base
        ex_trade = (1 + total) / (1 + contrib) - 1
        best_trade = dict(entry=str(pd.Timestamp(b["entry_time"]).date()), exit=str(pd.Timestamp(b["exit_time"]).date()),
                          market=b["market"], ret=float(b["ret"]), portfolio_contrib=contrib)
    else:
        ex_trade, best_trade = total, None
    me = eq.resample("ME").last()
    mret = me / me.shift(1).fillna(initial) - 1
    bm = mret.idxmax()
    ex_month = (1 + total) / (1 + float(mret.max())) - 1
    return dict(total=total, best_trade=best_trade, total_ex_best_trade=float(ex_trade),
                best_month=str(bm.strftime("%Y-%m")), best_month_ret=float(mret.max()),
                total_ex_best_month=float(ex_month))


def truncation_test(strat, panels, params_list, cuts) -> dict:
    bad = []
    for p in params_list:
        full = _weights(strat, panels, p)
        for t in cuts:
            tr = _weights(strat, panels, p, end=t)
            a = full.loc[:t]
            cols = a.columns.union(tr.columns)
            A = a.reindex(columns=cols).fillna(0.0).to_numpy()
            B = tr.reindex(index=a.index, columns=cols).fillna(0.0).to_numpy()
            if A.shape != B.shape or not np.allclose(A, B, atol=1e-12, rtol=0):
                diff = np.flatnonzero(~np.isclose(A, B, atol=1e-12, rtol=0).all(axis=1)) if A.shape == B.shape else []
                first = str(a.index[diff[0]].date()) if len(diff) else "shape"
                bad.append(dict(params=pstr(p), cut=str(pd.Timestamp(t).date()), first_diff=first))
    return dict(n_checks=len(params_list) * len(cuts), n_fail=len(bad), failures=bad[:10], passed=not bad)


def run_walk_forward(strat: Strategy, panels: Dict[str, pd.DataFrame], *, register: bool = True,
                     trial_log: Path = TRIAL_LOG, verbose: bool = True, **overrides) -> dict:
    cfg = dict(DEFAULTS)
    unknown = set(overrides) - set(cfg)
    if unknown:
        raise TypeError(f"unknown options {unknown}")
    cfg.update(overrides)
    t0 = time.time()
    say = (lambda *a: print(*a, flush=True)) if verbose else (lambda *a: None)
    idx = panels["close"].index
    if strat.markets:
        first_valid = panels["close"][strat.markets].dropna(how="all").index[0]
        idx = idx[idx >= first_valid]
    wins = make_windows(idx, cfg["train_days"], cfg["min_train_days"], cfg["test_days"], cfg["first_test"])
    if not wins:
        raise ValueError("data too short for one test window")
    s0, s1 = wins[0]["test_start"], wins[-1]["test_end"]
    say(f"[{strat.name}] {len(wins)} test windows {s0.date()}..{s1.date()}, grid {len(strat.grid)}")

    # base costs
    chosen, wrows = _select(strat, panels, wins, cfg, cfg["slippage"])
    res = _oos(strat, panels, wins, chosen, cfg["slippage"], cfg["fee"])
    for row, w in zip(wrows, wins):
        e = res.equity
        prev = e.loc[:w["test_start"] - DAY]
        a = float(prev.iloc[-1]) if len(prev) else hz.INITIAL_CAPITAL
        row["test_return"] = float(e.loc[:w["test_end"]].iloc[-1] / a - 1)
    btc = _btc_hold(panels, s0, s1, cfg["slippage"], cfg["fee"])
    say(f"  OOS base {res.metrics['total_return']:+.1%} | BTC {btc.metrics['total_return']:+.1%}  ({time.time()-t0:.0f}s)")

    # stress costs, whole procedure again
    chosen_s, wrows_s = _select(strat, panels, wins, cfg, cfg["stress_slippage"])
    res_s = _oos(strat, panels, wins, chosen_s, cfg["stress_slippage"], cfg["fee"])
    btc_s = _btc_hold(panels, s0, s1, cfg["stress_slippage"], cfg["fee"])

    # fixed-parameter OOS for every grid point (hindsight table; SR dispersion for DSR)
    fixed = []
    for p in strat.grid:
        rf = _oos(strat, panels, wins, [p] * len(wins), cfg["slippage"], cfg["fee"])
        fixed.append(dict(params=pstr(p), **_m(rf), sr_daily=_sr(daily_returns(rf.equity))))

    # neighbours
    base_sh = float(res.metrics["sharpe"])
    keys = sorted({k for p in chosen for k, v in p.items()
                   if isinstance(v, (int, float, np.integer, np.floating)) and not isinstance(v, (bool, np.bool_))})
    nbs, nb_keys = [], []
    fixed_choice = all(pstr(p) == pstr(chosen[0]) for p in chosen)
    for k in keys:
        for f in cfg["nb_factors"]:
            ch = [_neighbor(p, k, f) for p in chosen]
            rn = _oos(strat, panels, wins, ch, cfg["slippage"], cfg["fee"])
            mm = _m(rn)
            ok = (mm["total_return"] or 0) > 0 and (mm["sharpe"] or -9) >= cfg["nb_min_sharpe_ratio"] * base_sh
            label = pstr(ch[0]) if fixed_choice else f"selected {k} x{f}"
            nbs.append(dict(param=k, factor=f, label=label, **mm, ok=bool(ok)))
            nb_keys.append(f"{strat.fam()}|{pstr(ch[0])}" if fixed_choice
                           else f"WFNB|{strat.name}|{pstr_grid(strat.grid)}|{k}x{f}")

    # leak test
    span = idx[(idx >= s0) & (idx <= s1)]
    cuts = [span[int(i)] for i in np.linspace(0, len(span) - 2, cfg["leak_cuts"]).round()]
    grid_s = strat.grid if len(strat.grid) <= cfg["leak_max_params"] else \
        [strat.grid[int(i)] for i in np.linspace(0, len(strat.grid) - 1, cfg["leak_max_params"]).round()]
    plist = list({pstr(p): p for p in grid_s + chosen}.values())
    leak = truncation_test(strat, panels, plist, cuts)

    # trials, then multiple-testing statistics
    cfg_key = json.dumps({k: cfg[k] for k in ("train_days", "min_train_days", "test_days", "first_test",
                                             "select_metric")}, default=str, sort_keys=True)
    trial_keys = [f"{strat.fam()}|{pstr(p)}" for p in strat.grid] + nb_keys
    if len(strat.grid) > 1:
        trial_keys.append(f"WF|{strat.name}|{pstr_grid(strat.grid)}|{cfg_key}")
    n_trials = register_trials(trial_keys, note=strat.name, path=trial_log) if register else \
        trial_total(trial_log) + len(trial_keys)
    r = daily_returns(res.equity)
    rb = daily_returns(btc.equity)
    sr_var = float(np.var([f["sr_daily"] for f in fixed], ddof=1)) if len(fixed) > 1 else 0.0
    ds = deflated_sharpe(r, n_trials, sr_var)
    # enough resamples that the smallest attainable p, Sidak-adjusted, is < alpha/2
    B = int(max(cfg["boot_B"], 40 * n_trials))
    p_raw = stationary_bootstrap_p(r, B, cfg["boot_block"], cfg["boot_seed"])
    p_btc = stationary_bootstrap_p(r - rb, B, cfg["boot_block"], cfg["boot_seed"] + 1)
    stats = dict(n_trials=n_trials, **ds, sr_annual=ds["sr"] * math.sqrt(365), sr_var_across_grid=sr_var,
                 boot_B=B, p_boot_raw=p_raw, p_boot_adj=sidak(p_raw, n_trials),
                 p_boot_vs_btc_raw=p_btc, p_boot_vs_btc_adj=sidak(p_btc, n_trials))

    conc = _concentration(res)

    # criteria
    cover = {}
    oos_days = pd.date_range(s0, s1, freq="1D")
    for name, (a, b) in cfg["regimes"].items():
        rd = pd.date_range(pd.Timestamp(a, tz="UTC"), pd.Timestamp(b, tz="UTC"), freq="1D")
        cover[name] = float(rd.isin(oos_days).mean())
    m, mb = res.metrics, btc.metrics
    c4_dsr = ds["dsr"] > cfg["dsr_level"]
    c4_boot = stats["p_boot_adj"] < cfg["alpha"]
    crit = {
        "c1_walk_forward": len(wins) >= cfg["min_windows"] and all(v >= cfg["regime_min_frac"] for v in cover.values()),
        "c2_beats_cash_and_btc": m["total_return"] > 0 and m["sharpe"] > mb["sharpe"] and m["max_drawdown"] > mb["max_drawdown"],
        "c3_stress_positive": res_s.metrics["total_return"] > 0,
        "c4_multiple_testing": (c4_dsr and c4_boot) if cfg["crit4_rule"] == "both" else (c4_dsr or c4_boot),
        "c5_param_stability": all(n["ok"] for n in nbs) if nbs else True,
        "c6_concentration": conc["total_ex_best_trade"] > 0 and conc["total_ex_best_month"] > 0,
        "c7_no_leak": leak["passed"],
    }
    crit = {k: bool(v) for k, v in crit.items()}
    crit["all_pass"] = all(crit.values())
    detail = {
        "c1": dict(n_windows=len(wins), regime_coverage=cover),
        "c2": dict(oos_return=m["total_return"], oos_sharpe=m["sharpe"], oos_maxdd=m["max_drawdown"],
                   btc_return=mb["total_return"], btc_sharpe=mb["sharpe"], btc_maxdd=mb["max_drawdown"]),
        "c3": dict(stress_return=res_s.metrics["total_return"], stress_selected=[pstr(p) for p in chosen_s]),
        "c4": dict(rule=cfg["crit4_rule"], dsr=ds["dsr"], dsr_pass=bool(c4_dsr), p_boot_adj=stats["p_boot_adj"],
                   boot_pass=bool(c4_boot), n_trials=n_trials),
        "c5": dict(n_neighbors=len(nbs), n_ok=sum(n["ok"] for n in nbs), applicable=bool(nbs)),
        "c6": dict(ex_best_trade=conc["total_ex_best_trade"], ex_best_month=conc["total_ex_best_month"]),
        "c7": dict(n_checks=leak["n_checks"], n_fail=leak["n_fail"]),
    }
    out = {
        "strategy": strat.name, "family": strat.fam(), "grid": [pstr(p) for p in strat.grid],
        "config": {k: (list(v) if isinstance(v, tuple) else v) for k, v in cfg.items()},
        "data_span": [str(idx[0].date()), str(idx[-1].date())],
        "oos_span": [str(s0.date()), str(s1.date())],
        "windows": wrows, "windows_stress": wrows_s,
        "oos": _m(res), "oos_stress": _m(res_s), "btc_hold": _m(btc), "btc_hold_stress": _m(btc_s),
        "cash": {"total_return": 0.0, "sharpe": 0.0, "max_drawdown": 0.0},
        "oos_yearly": yearly_returns(res.equity), "btc_yearly": yearly_returns(btc.equity),
        "fixed_param_oos": fixed, "neighbors": nbs, "concentration": conc, "leak_test": leak,
        "stats": stats, "criteria": crit, "criteria_detail": detail,
        "runtime_s": round(time.time() - t0, 1),
        "_equity": res.equity, "_equity_stress": res_s.equity, "_btc_equity": btc.equity, "_trades": res.trades,
    }
    say(f"  criteria {crit}  ({out['runtime_s']}s)")
    return out


def pstr_grid(grid) -> str:
    s = "|".join(pstr(p) for p in grid)
    return s if len(s) < 120 else hashlib.sha1(s.encode()).hexdigest()[:12]


# ---------------------------------------------------------------- output
def save_json(res: dict, path) -> None:
    clean = {k: v for k, v in res.items() if not k.startswith("_")}
    Path(path).write_text(json.dumps(clean, indent=1, default=float, ensure_ascii=False))


def summarize(res: dict) -> str:
    o, s, b, st = res["oos"], res["oos_stress"], res["btc_hold"], res["stats"]
    L = [f"== {res['strategy']}  OOS {res['oos_span'][0]}..{res['oos_span'][1]}  "
         f"({res['criteria_detail']['c1']['n_windows']} windows)",
         f"  strategy   ret {o['total_return']:+.1%}  maxDD {o['max_drawdown']:.1%}  Sharpe {o['sharpe']:.2f}  "
         f"trades {int(o['n_trades'] or 0)}  invested {o['avg_invested'] or 0:.0%}",
         f"  stress     ret {s['total_return']:+.1%}  maxDD {s['max_drawdown']:.1%}  Sharpe {s['sharpe']:.2f}",
         f"  BTC hold   ret {b['total_return']:+.1%}  maxDD {b['max_drawdown']:.1%}  Sharpe {b['sharpe']:.2f}",
         f"  cash       ret +0.0%",
         f"  N trials {st['n_trials']}  DSR {st['dsr']:.3f}  (SR/day {st['sr']:.4f}, SR0 {st['sr0']:.4f})  "
         f"boot p raw {st['p_boot_raw']:.4f} adj {st['p_boot_adj']:.3f} | vs BTC p raw {st['p_boot_vs_btc_raw']:.3f}",
         f"  ex best trade {res['concentration']['total_ex_best_trade']:+.1%}  "
         f"ex best month ({res['concentration']['best_month']}) {res['concentration']['total_ex_best_month']:+.1%}",
         "  neighbours: " + ", ".join(f"{n['label']}: {n['total_return']:+.1%}" for n in res["neighbors"]),
         "  yearly strat/BTC: " + ", ".join(f"{y} {res['oos_yearly'][y]:+.0%}/{res['btc_yearly'].get(y, float('nan')):+.0%}"
                                           for y in res["oos_yearly"]),
         "  criteria: " + ", ".join(f"{k}={'PASS' if v else 'fail'}" for k, v in res["criteria"].items())]
    return "\n".join(L)
