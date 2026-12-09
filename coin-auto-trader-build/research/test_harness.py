"""Self-tests for harness.py. Run: python3 test_harness.py  (or pytest)."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as hz

F, S = 0.0005, 0.0005
CAP = 1_000_000.0


def mk(rows, market="KRW-AAA", freq="1D"):
    """rows: list of (open, high, low, close) or None for a missing candle."""
    idx = pd.date_range("2025-01-01", periods=len(rows), freq=freq, tz="UTC")
    arr = np.array([[np.nan] * 4 if r is None else list(r) for r in rows], dtype=float)
    p = {k: pd.DataFrame({market: arr[:, i]}, index=idx)
         for i, k in enumerate(["open", "high", "low", "close"])}
    p["value_krw"] = pd.DataFrame({market: np.where(np.isnan(arr[:, 3]), np.nan, 1e9)}, index=idx)
    return p


def sig(p, bars, market="KRW-AAA"):
    s = pd.DataFrame(False, index=p["close"].index, columns=p["close"].columns)
    for b in bars:
        s.iloc[b, s.columns.get_loc(market)] = True
    return s


def flat(px, n):
    return [(px, px, px, px)] * n


def random_panels(seed=0, T=600, N=6):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=T, freq="1D", tz="UTC")
    cols = [f"KRW-C{i}" for i in range(N)]
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.04, (T, N)), axis=0))
    open_ = np.vstack([close[:1], close[:-1]]) * np.exp(rng.normal(0, 0.01, (T, N)))
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.015, (T, N))))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.015, (T, N))))
    val = rng.uniform(1e8, 1e10, (T, N))
    return {k: pd.DataFrame(v, index=idx, columns=cols) for k, v in
            dict(open=open_, high=high, low=low, close=close, value_krw=val).items()}


def ma_signals(p):
    c = p["close"]
    fast, slow = c.rolling(5).mean(), c.rolling(20).mean()
    return (fast > slow) & (fast.shift(1) <= slow.shift(1)), fast < slow, c.pct_change(10)


# ---------------------------------------------------------------- fills ----

def test_fill_is_next_bar_open_not_signal_close():
    p = mk([(100, 100, 100, 100), (100, 120, 100, 120), (130, 130, 130, 130),
            (130, 150, 130, 150), (160, 160, 160, 160), (160, 160, 160, 160)])
    r = hz.simulate(p, sig(p, [1]), sig(p, [3]), max_positions=1, fee=0, slippage=0)
    t = r.trades.iloc[0]
    assert t.entry_price == 130 and t.entry_time == p["close"].index[2]   # not 120
    assert t.exit_price == 160 and t.exit_time == p["close"].index[4]     # not 150
    assert abs(r.metrics["total_return"] - (160 / 130 - 1)) < 1e-12


def test_fees_and_slippage_hand_computed():
    p = mk([(100, 100, 100, 100), (100, 100, 100, 100), (110, 110, 110, 110),
            (110, 110, 110, 110), (110, 110, 110, 110)])
    e, x = sig(p, [0]), sig(p, [1])
    r0 = hz.simulate(p, e, x, max_positions=1, fee=0, slippage=0)
    assert abs(r0.equity.iloc[-1] - CAP * 1.10) < 1e-6
    r = hz.simulate(p, e, x, max_positions=1, fee=F, slippage=S)
    # buy: 1,000,000 KRW, fee 500 -> 999,500 KRW of coin at 100*1.0005 = 100.05
    units = 999_500 / 100.05
    # sell at 110*0.9995 = 109.945, fee 0.05% of proceeds
    expected = units * 109.945 * 0.9995
    assert abs(r.equity.iloc[-1] - expected) < 1e-6
    assert abs(expected - 1097801.9239005498) < 1e-3
    # cost drag of the round trip is ~ 2*(fee+slippage) = 0.20%
    drag = 1 - r.equity.iloc[-1] / r0.equity.iloc[-1]
    assert abs(drag - (1 - (1 - F) ** 2 * (1 - S) / (1 + S))) < 1e-12
    assert 0.00199 < drag < 0.00201
    # stress slippage costs more
    r3 = hz.simulate(p, e, x, max_positions=1, fee=F, slippage=0.0015)
    assert r3.equity.iloc[-1] < r.equity.iloc[-1]
    assert abs(r.trades.iloc[0].ret - (expected / CAP - 1)) < 1e-12


def test_fees_in_weight_simulator():
    p = mk([(100, 100, 100, 100), (100, 100, 100, 100), (110, 110, 110, 110),
            (110, 110, 110, 110), (110, 110, 110, 110)])
    w = pd.DataFrame(np.nan, index=p["close"].index, columns=p["close"].columns)
    w.iloc[0, 0] = 1.0
    w.iloc[1, 0] = 0.0
    r = hz.simulate_weights(p, w, fee=F, slippage=S)
    assert abs(r.equity.iloc[-1] - 999_500 / 100.05 * 109.945 * 0.9995) < 1e-6
    assert len(r.trades) == 1


# ---------------------------------------------------------------- stops ----

def test_stop_gap_fills_at_open_not_stop_price():
    p = mk([(100, 100, 100, 100), (100, 101, 99, 100), (90, 91, 88, 89)] + flat(89, 2))
    r = hz.simulate(p, sig(p, [0]), max_positions=1, fee=0, slippage=0, stop_loss=0.05)
    t = r.trades.iloc[0]
    assert t.reason == "stop_loss_gap" and t.exit_price == 90        # not 95
    assert abs(t.ret - (-0.10)) < 1e-12


def test_stop_inside_bar_fills_at_stop_price():
    p = mk([(100, 100, 100, 100), (100, 101, 99, 100), (99, 99, 94, 97)] + flat(97, 2))
    r = hz.simulate(p, sig(p, [0]), max_positions=1, fee=0, slippage=0, stop_loss=0.05)
    t = r.trades.iloc[0]
    assert t.reason == "stop_loss" and abs(t.exit_price - 95) < 1e-12
    # with slippage the stop level sits below the (slipped) entry fill and the fill is slipped again
    r = hz.simulate(p, sig(p, [0]), max_positions=1, fee=F, slippage=S, stop_loss=0.05)
    assert abs(r.trades.iloc[0].exit_price - 100 * (1 + S) * 0.95 * (1 - S)) < 1e-9


def test_stop_on_entry_bar():
    p = mk([(100, 100, 100, 100), (100, 100, 90, 92)] + flat(92, 2))
    r = hz.simulate(p, sig(p, [0]), max_positions=1, fee=0, slippage=0, stop_loss=0.05)
    assert r.trades.iloc[0].exit_time == p["close"].index[1]
    assert abs(r.trades.iloc[0].exit_price - 95) < 1e-12


def test_stop_and_target_same_bar_assumes_stop_first():
    p = mk([(100, 100, 100, 100), (100, 100, 100, 100), (100, 115, 90, 112)] + flat(112, 2))
    r = hz.simulate(p, sig(p, [0]), max_positions=1, fee=0, slippage=0,
                    stop_loss=0.05, take_profit=0.10)
    assert r.trades.iloc[0].reason == "stop_loss"
    assert abs(r.trades.iloc[0].exit_price - 95) < 1e-12


def test_take_profit_fills_at_target_even_on_gap_up():
    p = mk([(100, 100, 100, 100), (100, 100, 100, 100), (120, 125, 119, 124)] + flat(124, 2))
    r = hz.simulate(p, sig(p, [0]), max_positions=1, fee=0, slippage=0, take_profit=0.10)
    assert r.trades.iloc[0].reason == "take_profit"
    assert abs(r.trades.iloc[0].exit_price - 110) < 1e-9


def test_trailing_stop_uses_previous_bars_high_water():
    # entry 100; bar2 high 120 (trail not hit inside bar2: stop is still 97);
    # bar3 low 115 <= 120*0.97=116.4 -> exit at 116.4
    p = mk([(100, 100, 100, 100), (100, 101, 99, 100), (100, 120, 99, 119),
            (119, 119, 115, 116)] + flat(116, 2))
    r = hz.simulate(p, sig(p, [0]), max_positions=1, fee=0, slippage=0, trailing_stop=0.03)
    t = r.trades.iloc[0]
    assert t.reason == "trailing_stop" and abs(t.exit_price - 116.4) < 1e-9
    assert t.exit_time == p["close"].index[3]
    # trail_activate: never reached +30% -> trailing stop never arms
    r = hz.simulate(p, sig(p, [0]), max_positions=1, fee=0, slippage=0,
                    trailing_stop=0.03, trail_activate=0.30)
    assert r.trades.iloc[0].reason == "end_of_data"


def test_time_exit():
    p = mk(flat(100, 10))
    r = hz.simulate(p, sig(p, [0]), max_positions=1, fee=0, slippage=0, max_hold_bars=3)
    t = r.trades.iloc[0]
    assert t.reason == "time" and t.bars_held == 3
    assert t.entry_time == p["close"].index[1] and t.exit_time == p["close"].index[4]


# ------------------------------------------------------------ look-ahead ----

def _run(p):
    e, x, rk = ma_signals(p)
    return hz.simulate(p, e, x, rank=rk, max_positions=3, stop_loss=0.08,
                       trailing_stop=0.10, trail_activate=0.05, take_profit=0.5,
                       max_hold_bars=40, min_liquidity_krw=2e9, liq_window=5)


def test_no_lookahead_future_data_does_not_change_past():
    p = random_panels()
    base = _run(p)
    assert len(base.trades) > 30
    idx = p["close"].index
    for cut in (150, 333, 480):
        q = {k: v.copy() for k, v in p.items()}
        rng = np.random.default_rng(cut)
        for k in ("open", "high", "low", "close"):          # scramble the future
            q[k].iloc[cut:] = q[k].iloc[cut:].to_numpy() * rng.uniform(0.2, 5.0, q[k].iloc[cut:].shape)
        q["value_krw"].iloc[cut:] = 0.0
        alt = _run(q)
        tcut = idx[cut]
        # equity through the last untouched bar is identical
        pd.testing.assert_series_equal(base.equity.iloc[:cut], alt.equity.iloc[:cut])
        # every trade closed before the cut is identical
        a = base.trades[base.trades.exit_time < tcut].reset_index(drop=True)
        b = alt.trades[alt.trades.exit_time < tcut].reset_index(drop=True)
        assert len(a) > 0
        pd.testing.assert_frame_equal(a, b)
        # entries made before the cut are identical too (same market/time/price)
        ea = base.trades[base.trades.entry_time < tcut][["market", "entry_time", "entry_price"]]
        eb = alt.trades[alt.trades.entry_time < tcut][["market", "entry_time", "entry_price"]]
        pd.testing.assert_frame_equal(ea.sort_values(["entry_time", "market"]).reset_index(drop=True),
                                      eb.sort_values(["entry_time", "market"]).reset_index(drop=True))


def test_no_lookahead_truncation_matches():
    """Running on data that simply ends at bar k gives the same equity up to k-1."""
    p = random_panels(seed=3)
    base = _run(p)
    k = 400
    short = _run({key: v.iloc[:k] for key, v in p.items()})
    pd.testing.assert_series_equal(base.equity.iloc[:k - 1], short.equity.iloc[:k - 1])


def test_no_lookahead_weight_simulator():
    p = random_panels(seed=5)
    def run(q):
        mom = q["close"].pct_change(20)
        w = (mom.rank(axis=1, ascending=False) <= 2).astype(float) / 2
        w[mom.isna().any(axis=1)] = np.nan
        w.iloc[np.arange(len(w)) % 7 != 0] = np.nan        # weekly rebalance
        return hz.simulate_weights(q, w)
    base = run(p)
    assert len(base.trades) > 10
    cut = 300
    q = {k: v.copy() for k, v in p.items()}
    for k in ("open", "high", "low", "close"):
        q[k].iloc[cut:] = q[k].iloc[cut:] * 3.0
    pd.testing.assert_series_equal(base.equity.iloc[:cut], run(q).equity.iloc[:cut])


def test_liquidity_filter_has_no_lookahead():
    p = mk(flat(100, 12))
    v = p["value_krw"]
    v.iloc[:6] = 1e6
    v.iloc[6:] = 1e10                  # becomes liquid from bar 6
    liq = hz.trailing_liquidity(v, 3)
    assert np.isnan(liq.iloc[1, 0]) and liq.iloc[5, 0] == 1e6
    assert abs(liq.iloc[6, 0] - (2e6 + 1e10) / 3) < 1
    e = sig(p, range(12))
    r = hz.simulate(p, e, max_positions=1, fee=0, slippage=0,
                    min_liquidity_krw=5e9, liq_window=3)
    # trailing 3-bar mean first reaches 5e9 at bar 7 -> fill at bar 8 open
    assert r.trades.iloc[0].entry_time == p["close"].index[8]


# ------------------------------------------------------------- portfolio ----

def test_max_positions_rank_and_equal_weight():
    p = random_panels(seed=1, T=30, N=5)
    e = pd.DataFrame(False, index=p["close"].index, columns=p["close"].columns)
    e.iloc[2] = True
    rk = pd.DataFrame(0.0, index=e.index, columns=e.columns)
    rk.iloc[2] = [1, 5, 3, 4, 2]
    r = hz.simulate(p, e, rank=rk, max_positions=2, fee=0, slippage=0)
    assert sorted(r.trades.market) == ["KRW-C1", "KRW-C3"]
    assert np.allclose(r.trades.cost_krw, CAP / 2)
    assert r.invested.max() <= 1 + 1e-9 and r.equity.min() > 0
    # explicit weights
    w = pd.DataFrame(0.1, index=e.index, columns=e.columns)
    r = hz.simulate(p, e, rank=rk, weights=w, max_positions=2, fee=0, slippage=0)
    assert np.allclose(r.trades.cost_krw, CAP * 0.1)


def test_missing_candles():
    # entry fill bar missing -> order cancelled; exit waits for next candle
    p = mk([(100, 100, 100, 100), None, (100, 100, 100, 100), (100, 100, 100, 100),
            (100, 100, 100, 100), None, (120, 120, 120, 120), (120, 120, 120, 120)])
    r = hz.simulate(p, sig(p, [0]), max_positions=1, fee=0, slippage=0)
    assert len(r.trades) == 0
    r = hz.simulate(p, sig(p, [2]), sig(p, [4]), max_positions=1, fee=0, slippage=0)
    t = r.trades.iloc[0]
    assert t.exit_time == p["close"].index[6] and t.exit_price == 120
    assert r.equity.iloc[5] == CAP                      # marked at last known close


def test_weight_simulator_rebalance_and_no_leverage():
    p = random_panels(seed=2, T=60, N=4)
    w = pd.DataFrame(np.nan, index=p["close"].index, columns=p["close"].columns)
    w.iloc[0] = [0.9, 0.9, 0.9, 0.9]                   # sums to 3.6 -> scaled to 1.0
    r = hz.simulate_weights(p, w, fee=0, slippage=0)
    assert r.invested.max() <= 1 + 1e-9
    o1, cN = p["open"].iloc[1], p["close"].iloc[-1]
    assert abs(r.equity.iloc[-1] - CAP * (cN / o1).mean()) < 1e-3
    bh = hz.buy_and_hold(p, list(p["close"].columns), fee=0, slippage=0,
                         start=p["close"].index[1])
    assert abs(bh.equity.iloc[-1] - r.equity.iloc[-1]) < 1e-3


# ----------------------------------------------------- metrics / helpers ----

def test_metrics():
    idx = pd.date_range("2025-01-01", periods=366, freq="1D", tz="UTC")
    eq = pd.Series(np.linspace(1e6, 2e6, 366), index=idx)
    eq.iloc[100] = eq.iloc[99] * 0.5
    m = hz.compute_metrics(eq, initial_capital=1e6)
    assert abs(m["total_return"] - 1.0) < 1e-12
    assert abs(m["cagr"] - 1.0) < 1e-9                  # exactly 365 days
    assert abs(m["max_drawdown"] - (-0.5)) < 1e-12
    r = eq.pct_change().dropna()
    assert abs(m["sharpe"] - r.mean() / r.std() * np.sqrt(365)) < 1e-9
    tr = pd.DataFrame({"pnl_krw": [100.0, -50.0, 300.0, -50.0], "ret": [0.1, -0.05, 0.3, -0.05]})
    m = hz.compute_metrics(eq, tr, pd.Series([0, 1, 1, 0.5]))
    assert m["n_trades"] == 4 and m["win_rate"] == 0.5
    assert abs(m["avg_win"] - 0.2) < 1e-12 and abs(m["avg_loss"] + 0.05) < 1e-12
    assert abs(m["profit_factor"] - 4.0) < 1e-12 and m["exposure"] == 0.75


def test_split_in_out():
    idx = pd.date_range("2025-01-01", periods=101, freq="1D", tz="UTC")
    a, b = hz.split_in_out(idx, 0.65)
    assert len(a) == 66 and len(b) == 35 and a[-1] < b[0]
    assert len(a.intersection(b)) == 0


def test_benchmarks_and_window():
    p = random_panels(seed=4, T=100, N=3)
    p = {k: v.rename(columns={"KRW-C0": "KRW-BTC"}) for k, v in p.items()}
    s = p["close"].index[40]
    b = hz.benchmarks(p, start=s)
    assert set(b) == {"btc", "equal_weight", "cash"}
    exp = CAP * (1 - F) / (p["open"]["KRW-BTC"].loc[s] * (1 + S)) * p["close"]["KRW-BTC"].iloc[-1] * (1 - S) * (1 - F)
    assert abs(b["btc"].equity.iloc[-1] - exp) < 1e-6
    assert b["cash"].metrics["total_return"] == 0 and b["equal_weight"].metrics["n_markets"] == 3
    # start= ignores earlier signals and the first fill is the 2nd bar of the window
    e, x, _ = ma_signals(p)
    r = hz.simulate(p, e | True, max_positions=3, start=s)
    assert r.equity.index[0] == s and (r.trades.entry_time == p["close"].index[41]).all()


def test_build_panels_dedup_sort(tmp_path=None):
    import tempfile
    d = Path(tempfile.mkdtemp())
    (d / "d1").mkdir()
    pd.DataFrame({"ts": ["2025-01-03T00:00:00", "2025-01-01T00:00:00", "2025-01-03T00:00:00"],
                  "open": [3, 1, 3], "high": [3, 1, 3], "low": [3, 1, 3], "close": [3, 1, 3.5],
                  "volume": [1, 1, 1], "value_krw": [9, 9, 9]}).to_csv(d / "d1" / "KRW-AAA.csv.gz", index=False)
    data = hz.load_daily(data_dir=d)
    df = data["KRW-AAA"]
    assert len(df) == 2 and df.index.is_monotonic_increasing and str(df.index.tz) == "UTC"
    assert len(hz.load_daily(min_days=3, data_dir=d)) == 0
    p = hz.build_panels(data, freq="1D")
    assert len(p["close"]) == 3 and np.isnan(p["close"].iloc[1, 0])


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f()
            print(f"PASS {n}")
        except Exception as ex:                      # noqa
            failed += 1
            import traceback
            print(f"FAIL {n}: {type(ex).__name__}: {ex}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
