#!/usr/bin/env python3
"""Self-tests of the walk-forward framework (wf.py).

Run:  python3 -B test_wf.py
Uses a TEMPORARY trial log (copy of the initial count), so the real
trial_log.json is not changed by these synthetic strategies.

 1 BTC hold through the framework == the BTC hold benchmark (exactly), and close
   to harness.buy_and_hold (which fills one bar earlier).
 2 a look-ahead strategy (uses tomorrow's close) is caught by c7.
 3 random-signal strategies (grid of 10 seeds each, 5 independent families)
   all fail c4.
 4 power check: on a synthetic series with strong positive drift, holding it
   passes c4 (so c4 is not impossible to pass).
 5 the stationary bootstrap p-value is roughly uniform under the null.
 6 E_btc_timing passes the truncation (no-leak) test.
 7 windows: train ends the day before test starts, tests are contiguous.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import wf  # noqa: E402
import harness as hz  # noqa: E402
from run_baseline_e import e_btc_timing  # noqa: E402

TMP = Path(tempfile.mkdtemp()) / "trial_log_test.json"
FAST = dict(boot_B=4000, trial_log=TMP, register=True, verbose=False)
RESULTS = []


def check(name, cond, info=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {info}", flush=True)


def btc_hold(panels):
    return pd.DataFrame({wf.BTC: 1.0}, index=panels["close"].index)


def leaky(panels, k):
    c = panels["close"][wf.BTC]
    return pd.DataFrame({wf.BTC: (c.shift(-1) > c * (1 + k)).astype(float)}, index=c.index)


_BITS = {}


def random_signal(panels, seed, block=10):
    """Random 0/1 BTC position per `block`-day block. Depends only on the date
    (not on how much data is passed in), so it is causal."""
    if seed not in _BITS:
        _BITS[seed] = np.random.default_rng(seed).integers(0, 2, 2000)
    idx = panels["close"].index
    day = ((idx - pd.Timestamp("2017-01-01", tz="UTC")) // pd.Timedelta(days=1)).to_numpy()
    return pd.DataFrame({wf.BTC: _BITS[seed][day // block].astype(float)}, index=idx)


def synthetic_panels(n=3200, mu=0.004, sd=0.02, seed=7):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2017-09-25", periods=n, freq="1D", tz="UTC")
    c = 1e6 * np.exp(np.cumsum(rng.normal(mu, sd, n)))
    o = np.r_[1e6, c[:-1]]
    df = pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.001, "low": np.minimum(o, c) * 0.999,
                       "close": c, "volume": 1.0, "value_krw": 1e10}, index=idx)
    return {f: df[[f]].rename(columns={f: wf.BTC}) for f in wf.PANEL_FIELDS}


def main():
    wf.load_trial_log(TMP)
    print("temp trial log:", TMP, "initial count", wf.trial_total(TMP))
    panels = wf.load_daily_panels(markets=[wf.BTC])
    print("data", panels["close"].index[0].date(), "..", panels["close"].index[-1].date())

    # 7 windows
    wins = wf.make_windows(panels["close"].index)
    ok = all(w["train_end"] + wf.DAY == w["test_start"] for w in wins) and \
        all(a["test_end"] + wf.DAY == b["test_start"] for a, b in zip(wins, wins[1:])) and \
        all(w["train_start"] <= w["train_end"] for w in wins)
    check("windows contiguous, train strictly before test", ok, f"{len(wins)} windows")

    # 1 BTC hold
    s = wf.Strategy("T_btc_hold", btc_hold, [{}], markets=[wf.BTC])
    r = wf.run_walk_forward(s, panels, **FAST)
    d = abs(r["oos"]["total_return"] - r["btc_hold"]["total_return"])
    check("BTC hold == BTC benchmark", d < 1e-12 and abs(r["oos"]["max_drawdown"] - r["btc_hold"]["max_drawdown"]) < 1e-12,
          f"strategy {r['oos']['total_return']:+.4%} vs bench {r['btc_hold']['total_return']:+.4%}")
    bh = hz.buy_and_hold(panels, [wf.BTC], start=r["oos_span"][0], end=r["oos_span"][1])
    print(f"      harness.buy_and_hold (fills 1 bar earlier): {bh.metrics['total_return']:+.4%}")
    check("BTC hold fails c2 (cannot beat itself)", not r["criteria"]["c2_beats_cash_and_btc"])
    check("BTC hold passes c7", r["criteria"]["c7_no_leak"])

    # 2 leak
    s = wf.Strategy("T_leaky", leaky, [dict(k=k) for k in (0.0, 0.005, 0.01)], markets=[wf.BTC])
    r = wf.run_walk_forward(s, panels, **FAST)
    check("leaky strategy caught by c7", not r["criteria"]["c7_no_leak"],
          f"(OOS ret {r['oos']['total_return']:+.3g}, leak fails {r['leak_test']['n_fail']}/{r['leak_test']['n_checks']}, "
          f"all_pass={r['criteria']['all_pass']})")
    check("leaky strategy => all_pass False", not r["criteria"]["all_pass"])

    # 3 random
    fails = []
    for fam in range(5):
        s = wf.Strategy(f"T_random_{fam}", random_signal, [dict(seed=fam * 100 + i) for i in range(10)],
                        markets=[wf.BTC])
        r = wf.run_walk_forward(s, panels, **FAST)
        fails.append(not r["criteria"]["c4_multiple_testing"])
        print(f"      random family {fam}: OOS {r['oos']['total_return']:+.1%} DSR {r['stats']['dsr']:.3f} "
              f"p_adj {r['stats']['p_boot_adj']:.3f} p_raw {r['stats']['p_boot_raw']:.3f} all_pass={r['criteria']['all_pass']}")
    check("random signals fail c4 (5/5 families)", all(fails), f"{sum(fails)}/5")

    # 4 power
    sp = synthetic_panels()
    s = wf.Strategy("T_synthetic_drift_hold", btc_hold, [{}], markets=[wf.BTC])
    r = wf.run_walk_forward(s, sp, **FAST)
    check("strong synthetic drift passes c4", r["criteria"]["c4_multiple_testing"],
          f"DSR {r['stats']['dsr']:.3f} p_adj {r['stats']['p_boot_adj']:.4f} N={r['stats']['n_trials']}")

    # 5 bootstrap calibration under the null
    rng = np.random.default_rng(1)
    ps = np.array([wf.stationary_bootstrap_p(rng.standard_t(4, 600) * 0.02, B=400, seed=i) for i in range(200)])
    frac = float((ps < 0.05).mean())
    check("bootstrap p roughly uniform under null", 0.01 <= frac <= 0.10 and 0.4 <= ps.mean() <= 0.6,
          f"P(p<0.05)={frac:.3f}, mean p={ps.mean():.3f}")

    # 6 E no leak
    s = wf.Strategy("T_E", e_btc_timing, [dict(N=n) for n in (20, 50, 200)], markets=[wf.BTC])
    cuts = list(panels["close"].index[[300, 1000, 2000, 3000, -2]])
    lt = wf.truncation_test(s, panels, s.grid, cuts)
    check("E_btc_timing passes truncation test", lt["passed"], f"{lt['n_checks']} checks")

    print(f"\n{sum(ok for _, ok in RESULTS)}/{len(RESULTS)} checks passed")
    return 0 if all(ok for _, ok in RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
