"""
Candidate family: MEAN REVERSION / dip-buying inside an uptrend, and a
"repaired" slower RSI + MA-cross, on Upbit 15-minute data (resampled to 1h/4h).

Run:  python3 -B cand_mean_reversion.py
      (writes cand_mean_reversion_results.json and cand_mean_reversion_is_grid.csv
       next to this file; takes a few minutes)

Variants (parameters chosen on the in-sample window only = first 65% of time,
by ONE fixed rule: highest in-sample net total return among combinations with
at least MIN_TRADES_IS trades; then ONE out-of-sample run each):
  A  15m RSI dip in uptrend      : close > SMA(800) on 15m (=200 hours), RSI(p) < thr
                                   exit: close > SMA(10) or time stop, 5% stop
  B  1h Bollinger dip in uptrend : close < SMA20 - k*std20 and close > SMA200 (1h)
                                   exit: close >= SMA20 or time stop, optional 5% stop
  C  1h short-RSI dip in uptrend : close > SMA(trend), RSI(p) < thr (Connors style)
                                   exit: close > SMA5 or 24h time stop, 5% stop
  D  repaired RSI + MA cross     : 1h or 4h bars, golden cross + RSI14 < 70,
                                   exit dead cross, 5% stop, optional trailing
  E  variant C's chosen setting + BTC regime gate (BTC 1h close > its SMA200)
Combinations tried in-sample: A 12 + B 12 + C 12 + D 12 + E 1 = 49.

Rules: signal at bar t close, fill at bar t+1 open, fee 0.05% + slippage 0.05%
per side (stress: slippage 0.15%; "gross" = same rules with zero costs).
Long only, max 5 positions of 20% equity each.

RSI is the bot's own definition (simple rolling mean of gains / losses), so the
rules can be dropped into patches/strategy.py unchanged.

Known biases: only currently listed coins (survivorship); the 15m universe was
chosen by TODAY's 24h turnover (look-ahead in universe selection). Both flatter
any long signal. In-sample is ~4 months, out-of-sample ~2 months: one regime each.
"""
from __future__ import annotations

import itertools
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness as hz  # noqa: E402

pd.set_option("display.width", 250)
pd.set_option("display.max_columns", 40)
pd.set_option("display.max_rows", 200)
pd.set_option("display.float_format", lambda x: f"{x:,.4f}")

MAX_POS = 5
MIN_BARS = 1000
EXCLUDE = {"KRW-USDT", "KRW-USDC"}
# trailing mean turnover floor, fixed a priori (~2.9bn KRW/day), same in every timeframe
LIQ = {"15min": (30e6, 96), "1h": (120e6, 24), "4h": (480e6, 6)}
MIN_TRADES_IS = 30
BARS_PER_WEEK = {"15min": 672, "1h": 168, "4h": 42}


# --------------------------------------------------------------------------
# data / indicators
# --------------------------------------------------------------------------

def load_panels():
    data = hz.load_m15(min_bars=MIN_BARS)
    data = {m: d for m, d in data.items() if m not in EXCLUDE}
    p15 = hz.build_panels(data, freq="15min")
    return p15


def resample(p15, rule):
    """15m panels -> 1h / 4h panels, bars labelled by their START time (UTC).
    A bar whose signal is taken at its close is filled at the next bar's open,
    i.e. the first 15m candle after the bar ended -> no look-ahead."""
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "value_krw": "sum"}
    out = {}
    for f, how in agg.items():
        r = p15[f].resample(rule, label="left", closed="left")
        if how == "sum":
            out[f] = r.sum(min_count=1)
        else:
            out[f] = getattr(r, how)()
    return out


def rsi_simple(close: pd.DataFrame, period: int) -> pd.DataFrame:
    """Same as patches/strategy.py::_rsi (simple rolling means)."""
    d = close.diff()
    gain = d.clip(lower=0).rolling(period).mean()
    loss = (-d.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi = 100 - 100 / (1 + rs)
    # loss == 0: all-up window -> 100 (flat window -> 50)
    rsi = rsi.where(loss != 0, np.where(gain > 0, 100.0, 50.0))
    return rsi.where(gain.notna() & loss.notna())


def prep(panels):
    """Forward-filled close for indicators (a missing candle = no trade = last
    price), plus a mask of bars that really have a candle."""
    has = panels["close"].notna()
    c = panels["close"].ffill()
    return c, has


# --------------------------------------------------------------------------
# signal builders: return (entries, exits, rank, sim_kwargs)
# --------------------------------------------------------------------------

def sig_A(panels, p, thr, hold):
    c, has = prep(panels)
    up = c > c.rolling(800).mean()
    r = rsi_simple(c, p)
    ent = has & up & (r < thr)
    ex = c > c.rolling(10).mean()
    return ent, ex, -r, dict(stop_loss=0.05, max_hold_bars=hold)


def sig_B(panels, k, hold, stop):
    c, has = prep(panels)
    mid = c.rolling(20).mean()
    sd = c.rolling(20).std(ddof=0)
    up = c > c.rolling(200).mean()
    ent = has & up & (c < mid - k * sd)
    ex = c >= mid
    rank = (mid - c) / sd.replace(0, np.nan)
    return ent, ex, rank, dict(stop_loss=stop, max_hold_bars=hold)


def sig_C(panels, p, thr, trend, btc_gate=False):
    c, has = prep(panels)
    up = c > c.rolling(trend).mean()
    r = rsi_simple(c, p)
    ent = has & up & (r < thr)
    if btc_gate:
        b = c["KRW-BTC"]
        gate = b > b.rolling(200).mean()
        ent = ent & pd.DataFrame(np.repeat(gate.to_numpy()[:, None], ent.shape[1], 1),
                                 index=ent.index, columns=ent.columns)
    ex = c > c.rolling(5).mean()
    return ent, ex, -r, dict(stop_loss=0.05, max_hold_bars=24)


def sig_D(panels, short, long_, trail):
    c, has = prep(panels)
    diff = c.rolling(short).mean() - c.rolling(long_).mean()
    prev = diff.shift(1)
    r = rsi_simple(c, 14)
    ent = has & (prev <= 0) & (diff > 0) & (r < 70)
    ex = (prev >= 0) & (diff < 0)
    kw = dict(stop_loss=0.05)
    if trail:
        kw.update(trailing_stop=0.05, trail_activate=0.05)
    liq = hz.trailing_liquidity(panels["value_krw"], 6)
    return ent, ex, liq, kw


# --------------------------------------------------------------------------
# runner
# --------------------------------------------------------------------------

def run(panels, tf, sig, fee=hz.FEE, slip=hz.SLIPPAGE, start=None, end=None):
    ent, ex, rank, kw = sig
    liq, win = LIQ[tf]
    return hz.simulate(panels, ent, ex, rank=rank, max_positions=MAX_POS, fee=fee,
                       slippage=slip, min_liquidity_krw=liq, liq_window=win,
                       start=start, end=end, **kw)


def row(res, tf, n_bars):
    m = res.metrics
    weeks = n_bars / BARS_PER_WEEK[tf]
    tr = res.trades
    return dict(ret_pct=100 * m["total_return"], maxdd_pct=100 * m["max_drawdown"],
                sharpe=m["sharpe"], n_trades=int(m["n_trades"]),
                trades_per_week=m["n_trades"] / weeks if weeks else np.nan,
                win_rate=m["win_rate"], avg_trade_pct=100 * m["avg_trade"] if m["n_trades"] else np.nan,
                median_trade_pct=100 * tr["ret"].median() if len(tr) else np.nan,
                avg_bars_held=tr["bars_held"].mean() if len(tr) else np.nan,
                profit_factor=m["profit_factor"], exposure=m["exposure"],
                avg_invested=m["avg_invested"])


def main():
    p15 = load_panels()
    p1h = resample(p15, "1h")
    p4h = resample(p15, "4h")
    P = {"15min": p15, "1h": p1h, "4h": p4h}
    in_idx, out_idx = hz.split_in_out(p15["close"].index)
    is_end, oos_start = in_idx[-1], out_idx[0]
    print(f"markets: {p15['close'].shape[1]}  15m bars: {len(p15['close'])}")
    print(f"in-sample : {in_idx[0]} .. {is_end}")
    print(f"out-sample: {oos_start} .. {out_idx[-1]}")

    def nbars(tf, start=None, end=None):
        return len(P[tf]["close"].loc[start:end])

    variants = {
        "A_15m_rsi_dip_uptrend": dict(
            grid=[dict(tf="15min", p=p, thr=t, hold=h)
                  for p, t, h in itertools.product([2, 4], [5, 10, 20], [16, 48])],
            build=lambda q: sig_A(P[q["tf"]], q["p"], q["thr"], q["hold"])),
        "B_1h_bollinger_dip_uptrend": dict(
            grid=[dict(tf="1h", k=k, hold=h, stop=s)
                  for k, h, s in itertools.product([1.5, 2.0, 2.5], [12, 24], [0.05, None])],
            build=lambda q: sig_B(P[q["tf"]], q["k"], q["hold"], q["stop"])),
        "C_1h_short_rsi_dip_uptrend": dict(
            grid=[dict(tf="1h", p=p, thr=t, trend=tr)
                  for p, t, tr in itertools.product([2, 3], [5, 10, 15], [100, 200])],
            build=lambda q: sig_C(P[q["tf"]], q["p"], q["thr"], q["trend"])),
        "D_repaired_rsi_ma_cross_slow": dict(
            grid=[dict(tf=tf, short=s, long=l, trail=tr)
                  for tf, (s, l), tr in itertools.product(
                      ["1h", "4h"], [(5, 20), (10, 30), (20, 60)], [False, True])],
            build=lambda q: sig_D(P[q["tf"]], q["short"], q["long"], q["trail"])),
    }

    grid_rows, chosen, n_tried = [], {}, 0
    for name, v in variants.items():
        best = None
        for q in v["grid"]:
            n_tried += 1
            sig = v["build"](q)
            tf = q["tf"]
            net = run(P[tf], tf, sig, end=is_end)
            gross = run(P[tf], tf, sig, fee=0.0, slip=0.0, end=is_end)
            r = row(net, tf, nbars(tf, None, is_end))
            r["gross_ret_pct"] = 100 * gross.metrics["total_return"]
            r["gross_avg_trade_pct"] = (100 * gross.metrics["avg_trade"]
                                        if gross.metrics["n_trades"] else np.nan)
            grid_rows.append(dict(variant=name, **{k: str(x) for k, x in q.items()}, **r))
            if r["n_trades"] >= MIN_TRADES_IS and (best is None or r["ret_pct"] > best[1]["ret_pct"]):
                best = (q, r)
        if best is None:   # nothing has enough trades: take the most-traded one
            q = max(v["grid"], key=lambda q: [g for g in grid_rows if g["variant"] == name][v["grid"].index(q)]["n_trades"])
            best = (q, None)
        chosen[name] = best[0]

    # E: C's chosen setting + BTC gate (one extra combination)
    qc = chosen["C_1h_short_rsi_dip_uptrend"]
    n_tried += 1
    sigE = sig_C(P["1h"], qc["p"], qc["thr"], qc["trend"], btc_gate=True)
    netE = run(P["1h"], "1h", sigE, end=is_end)
    grossE = run(P["1h"], "1h", sigE, fee=0.0, slip=0.0, end=is_end)
    rE = row(netE, "1h", nbars("1h", None, is_end))
    rE["gross_ret_pct"] = 100 * grossE.metrics["total_return"]
    rE["gross_avg_trade_pct"] = 100 * grossE.metrics["avg_trade"] if grossE.metrics["n_trades"] else np.nan
    qE = dict(qc, btc_gate=True)
    grid_rows.append(dict(variant="E_C_plus_btc_gate", **{k: str(x) for k, x in qE.items()}, **rE))
    chosen["E_C_plus_btc_gate"] = qE
    builders = {n: v["build"] for n, v in variants.items()}
    builders["E_C_plus_btc_gate"] = lambda q: sigE

    grid = pd.DataFrame(grid_rows)
    grid.to_csv(HERE / "cand_mean_reversion_is_grid.csv", index=False)
    print(f"\n=== IN-SAMPLE GRID (all {n_tried} combinations tried) ===")
    show = ["ret_pct", "gross_ret_pct", "maxdd_pct", "n_trades", "trades_per_week", "win_rate",
            "avg_trade_pct", "gross_avg_trade_pct", "avg_bars_held", "avg_invested"]
    for name in grid["variant"].unique():
        g = grid[grid["variant"] == name].dropna(axis=1, how="all")
        pc = [c for c in g.columns if c not in show
              and c not in ("variant", "sharpe", "median_trade_pct", "profit_factor", "exposure", "ret_pct", "maxdd_pct")]
        print(f"\n-- {name}   chosen: {chosen[name]}")
        print(g[pc + show].to_string(index=False))

    # in-sample benchmarks
    bis = hz.benchmarks(p15, end=is_end)
    print("\nIn-sample benchmarks: BTC %.1f%%, equal-weight %.1f%%" % (
        100 * bis["btc"].metrics["total_return"], 100 * bis["equal_weight"].metrics["total_return"]))

    # ---------------- one-shot out-of-sample ----------------
    print("\n=== OUT-OF-SAMPLE (one run per chosen variant) ===")
    out = {"in_sample": [str(in_idx[0]), str(is_end)], "out_of_sample": [str(oos_start), str(out_idx[-1])],
           "n_combinations_tried": n_tried, "markets": list(p15["close"].columns), "variants": {}}
    oos_rows = []
    for name, q in chosen.items():
        tf = q["tf"]
        sig = builders[name](q)
        bm = hz.benchmarks(P[tf], start=oos_start)
        net = run(P[tf], tf, sig, start=oos_start)
        stress = run(P[tf], tf, sig, slip=hz.SLIPPAGE_STRESS, start=oos_start)
        gross = run(P[tf], tf, sig, fee=0.0, slip=0.0, start=oos_start)
        r = row(net, tf, nbars(tf, oos_start))
        r.update(gross_ret_pct=100 * gross.metrics["total_return"],
                 gross_avg_trade_pct=100 * gross.metrics["avg_trade"] if gross.metrics["n_trades"] else np.nan,
                 stress_ret_pct=100 * stress.metrics["total_return"],
                 stress_maxdd_pct=100 * stress.metrics["max_drawdown"],
                 btc_bh_pct=100 * bm["btc"].metrics["total_return"],
                 ew_bh_pct=100 * bm["equal_weight"].metrics["total_return"])
        r["cost_drag_pct_pts"] = r["gross_ret_pct"] - r["ret_pct"]
        tr = net.trades
        if len(tr):
            r["exit_reasons"] = tr["reason"].value_counts().to_dict()
            by = tr.groupby("market")["pnl_krw"].sum().sort_values()
            r["worst_market"] = f"{by.index[0]} {by.iloc[0]:,.0f}"
            r["best_market"] = f"{by.index[-1]} {by.iloc[-1]:,.0f}"
            r["n_markets_traded"] = int(tr["market"].nunique())
            # halves of the OOS window, to see if the result is one lucky stretch
            mid = oos_start + (out_idx[-1] - oos_start) / 2
            r["pnl_first_half_krw"] = float(tr.loc[tr["entry_time"] <= mid, "pnl_krw"].sum())
            r["pnl_second_half_krw"] = float(tr.loc[tr["entry_time"] > mid, "pnl_krw"].sum())
        isr = grid[(grid["variant"] == name)]
        isr = isr[[all(str(q[k]) == str(rr.get(k)) for k in q) for _, rr in isr.iterrows()]].iloc[0]
        out["variants"][name] = dict(
            params=q,
            in_sample={k: (None if pd.isna(isr[k]) else float(isr[k])) for k in show},
            out_of_sample={k: (x if isinstance(x, (str, dict)) else (None if pd.isna(x) else float(x)))
                           for k, x in r.items()})
        oos_rows.append(dict(variant=name, **{k: x for k, x in r.items() if not isinstance(x, (dict, str))}))
        print(f"\n{name}  {q}")
        for k, x in r.items():
            print(f"   {k:22s} {x if isinstance(x, (str, dict)) else round(float(x), 3)}")

    print("\n=== OOS SUMMARY ===")
    df = pd.DataFrame(oos_rows).set_index("variant")
    print(df[["ret_pct", "gross_ret_pct", "cost_drag_pct_pts", "stress_ret_pct", "maxdd_pct", "n_trades",
              "trades_per_week", "win_rate", "avg_trade_pct", "gross_avg_trade_pct", "avg_invested",
              "btc_bh_pct", "ew_bh_pct"]].to_string())
    (HERE / "cand_mean_reversion_results.json").write_text(json.dumps(out, indent=1, default=str))
    print("\nwrote cand_mean_reversion_results.json, cand_mean_reversion_is_grid.csv")


if __name__ == "__main__":
    main()
