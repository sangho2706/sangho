#!/usr/bin/env python3
"""Candidate family: DAILY trend following / momentum on the Upbit KRW universe.

Run:  python3 -B cand_daily_trend.py            (in-sample grids + one-shot OOS)
      python3 -B cand_daily_trend.py --is-only  (in-sample grids only)

Protocol
- Daily candles (00:00 UTC = 09:00 KST roll). Signal at bar t close, fill at
  bar t+1 open (harness.simulate_weights). Fee 0.05%/side, slippage 0.05%/side
  (base) and 0.15%/side (stress) on every fill.
- Universe is point-in-time: top TOP_IN coins by trailing 30-day mean KRW
  turnover (known at bar t close), kept while still in the top TOP_KEEP.
  USD stablecoins are excluded. The last (partial) daily candle is dropped.
- Parameters are chosen ONLY in-sample (first 65% of the time span), by the
  pre-registered rule "highest in-sample Sharpe at base costs". The chosen
  combination of each variant is then run ONCE out-of-sample (fresh 1,000,000
  KRW start at the first OOS bar; indicators are warmed up on earlier history).
- Known biases: only currently listed coins are in the data (survivorship;
  delisted coins are missing, which flatters every long-only result).

Variants (grid sizes: 12 + 12 + 12 + 9 + 5 = 50 combinations in total)
  A  ma_trend     per-coin close > SMA(N), equal weight, optional BTC gate
  B  donchian     N-day breakout entry / N/2-day low exit, optional BTC gate
  C  xs_momentum  weekly top-K by R-day return (skip 1 day), optional BTC gate
  D  vol_ensemble SMA 20/50/100 vote x inverse-volatility sizing, optional gate
  E  btc_timing   BTC only: hold while close > SMA(N), else cash
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness as hz  # noqa: E402

STABLES = ["KRW-USDT", "KRW-USDC", "KRW-USD1", "KRW-USDE", "KRW-USDG",
           "KRW-USDS", "KRW-RLUSD", "KRW-PYUSD"]
TOP_IN, TOP_KEEP = 20, 30      # enter universe in top 20, stay while in top 30
LIQ_WINDOW = 30                # days of trailing turnover
MIN_TRADE = 0.01               # no-trade band: skip adjustments < 1% of equity
WARMUP = 200                   # bars skipped at the start of in-sample (SMA200)
BTC = "KRW-BTC"


# ---------------------------------------------------------------- building blocks
def load():
    data = hz.load_daily(min_days=0)
    panels = hz.build_panels(data, freq="1D")
    last = panels["close"].index[-1]
    panels = hz.slice_panels(panels, end=last - pd.Timedelta(days=1))  # drop partial day
    return panels


def universe(panels) -> pd.DataFrame:
    """Point-in-time membership (bool time x market) with hysteresis."""
    liq = hz.trailing_liquidity(panels["value_krw"], LIQ_WINDOW)
    liq = liq.where(panels["close"].notna())          # must have a candle today
    liq.loc[:, [c for c in STABLES if c in liq.columns]] = np.nan
    rk = liq.rank(axis=1, ascending=False, method="first").to_numpy()
    mem = np.zeros(rk.shape, dtype=bool)
    prev = np.zeros(rk.shape[1], dtype=bool)
    for t in range(rk.shape[0]):
        prev = (rk[t] <= TOP_IN) | (prev & (rk[t] <= TOP_KEEP))
        mem[t] = prev
    return pd.DataFrame(mem, index=liq.index, columns=liq.columns)


def btc_gate(panels, g):
    """Series of bool: BTC close > SMA(g). g=None -> always True."""
    c = panels["close"][BTC]
    if g is None:
        return pd.Series(True, index=c.index)
    return (c > c.rolling(g, min_periods=g).mean()).fillna(False)


def _eq_weights(hold: pd.DataFrame, mem: pd.DataFrame, gate: pd.Series) -> pd.DataFrame:
    n = np.maximum(mem.sum(axis=1), TOP_IN)
    w = (hold & mem).astype(float).div(n, axis=0)
    return w.mul(gate.astype(float), axis=0)


def w_ma_trend(panels, mem, N, G):
    c = panels["close"]
    hold = c > c.rolling(N, min_periods=N).mean()
    return _eq_weights(hold, mem, btc_gate(panels, G))


def w_donchian(panels, mem, N, G):
    c = panels["close"]
    up = c.shift(1).rolling(N, min_periods=N).max()            # prior N closes
    dn = c.shift(1).rolling(max(N // 2, 5), min_periods=max(N // 2, 5)).min()
    ent = (c > up).to_numpy()
    ext = (c < dn).to_numpy()
    st = np.zeros(c.shape, dtype=bool)
    prev = np.zeros(c.shape[1], dtype=bool)
    for t in range(c.shape[0]):
        prev = (prev | ent[t]) & ~ext[t]
        st[t] = prev
    hold = pd.DataFrame(st, index=c.index, columns=c.columns)
    return _eq_weights(hold, mem, btc_gate(panels, G))


def w_xs_momentum(panels, mem, R, K, G, H=7):
    c = panels["close"]
    mom = c.shift(1) / c.shift(1 + R) - 1                      # skip most recent day
    mom = mom.where(mem & (mom > 0))                           # absolute filter too
    rk = mom.rank(axis=1, ascending=False, method="first")
    picks = (rk <= K).astype(float) / K
    reb = np.arange(len(c)) % H == 0
    picks = picks.where(pd.Series(reb, index=c.index), np.nan, axis=0).ffill().fillna(0.0)
    return picks.mul(btc_gate(panels, G).astype(float), axis=0)


def w_vol_ensemble(panels, mem, TGT, G):
    c = panels["close"]
    score = sum((c > c.rolling(n, min_periods=n).mean()).astype(float) for n in (20, 50, 100)) / 3
    vol = c.pct_change(fill_method=None).rolling(30, min_periods=20).std()
    scale = (TGT / vol).clip(upper=1.0).fillna(0.0)
    n = np.maximum(mem.sum(axis=1), TOP_IN)
    w = (score * scale).where(mem, 0.0).div(n, axis=0)
    return w.mul(btc_gate(panels, G).astype(float), axis=0)


def w_btc_timing(panels, mem, N):
    c = panels["close"]
    w = pd.DataFrame(0.0, index=c.index, columns=c.columns)
    w[BTC] = btc_gate(panels, N).astype(float)
    return w


def only_changes(w: pd.DataFrame, start) -> pd.DataFrame:
    """Rows equal to the previous row become NaN (= no rebalance), except the
    first row of the simulated window, so a fresh start buys the current target."""
    same = (w == w.shift(1)).all(axis=1)
    if start is not None:
        same.loc[w.loc[start:].index[0]] = False
    return w.where(~same, np.nan)


VARIANTS = {
    "A_ma_trend": dict(
        fn=w_ma_trend, drift=True,
        grid=[dict(N=n, G=g) for n in (20, 50, 100) for g in (None, 50, 100, 200)]),
    "B_donchian": dict(
        fn=w_donchian, drift=True,
        grid=[dict(N=n, G=g) for n in (20, 40, 60, 120) for g in (None, 100, 200)]),
    "C_xs_momentum": dict(
        fn=w_xs_momentum, drift=False,
        grid=[dict(R=r, K=k, G=g) for r in (14, 28, 56) for k in (3, 5) for g in (None, 100)]),
    "D_vol_ensemble": dict(
        fn=w_vol_ensemble, drift=True,
        grid=[dict(TGT=v, G=g) for v in (0.02, 0.04, 0.06) for g in (None, 100, 200)]),
    "E_btc_timing": dict(
        fn=w_btc_timing, drift=False,
        grid=[dict(N=n) for n in (20, 50, 100, 150, 200)]),
}


def run(panels, mem, name, params, start, end, slippage=hz.SLIPPAGE):
    v = VARIANTS[name]
    w = v["fn"](panels, mem, **params)
    if v["drift"]:
        return hz.simulate_weights(panels, w, slippage=slippage, min_trade_frac=MIN_TRADE,
                                   start=start, end=end)
    return hz.simulate_weights(panels, only_changes(w, start), slippage=slippage,
                               start=start, end=end)


def ew_universe(panels, mem, start, end, slippage=hz.SLIPPAGE):
    """Benchmark: equal weight of the same point-in-time universe, no trend rule."""
    w = _eq_weights(mem, mem, btc_gate(panels, None))
    return hz.simulate_weights(panels, w, slippage=slippage, min_trade_frac=MIN_TRADE,
                               start=start, end=end)


def pstr(p):
    return ",".join(f"{k}={v}" for k, v in p.items())


def row(m):
    return (f"ret {m['total_return']*100:+8.1f}%  CAGR {m['cagr']*100:+7.1f}%  "
            f"maxDD {m['max_drawdown']*100:6.1f}%  Sharpe {m['sharpe']:5.2f}  "
            f"trades {m['n_trades']:4d}  win {m['win_rate']*100:4.0f}%  "
            f"avgTrade {m['avg_trade']*100:+6.2f}%  invested {m['avg_invested']*100:4.0f}%")


def yearly(eq: pd.Series) -> dict:
    out = {}
    for y, s in eq.groupby(eq.index.year):
        prev = eq.loc[:s.index[0]].iloc[-2] if len(eq.loc[:s.index[0]]) > 1 else s.iloc[0]
        out[int(y)] = float(round((s.iloc[-1] / prev - 1) * 100, 1))
    return out


def main():
    is_only = "--is-only" in sys.argv
    panels = load()
    idx = panels["close"].index
    in_idx, out_idx = hz.split_in_out(idx)
    is_start, is_end, oos_start, oos_end = in_idx[WARMUP], in_idx[-1], out_idx[0], out_idx[-1]
    mem = universe(panels)
    print(f"daily panel {idx[0].date()}..{idx[-1].date()}  markets {panels['close'].shape[1]}")
    print(f"in-sample  {is_start.date()}..{is_end.date()} (after {WARMUP}-bar warm-up)")
    print(f"out-sample {oos_start.date()}..{oos_end.date()}")
    print(f"universe size: median {int(mem.loc[is_start:].sum(axis=1).median())}, "
          f"distinct coins ever in universe {int(mem.any().sum())}")

    def bench(start, end, slip):
        b = hz.benchmarks(panels, start=start, end=end, slippage=slip)
        top = mem.loc[start].pipe(lambda s: list(s[s].index))
        return {"btc_bh": b["btc"].metrics, "ew_all_bh": b["equal_weight"].metrics,
                "ew_top_at_start_bh": hz.buy_and_hold(panels, top, start=start, end=end,
                                                      slippage=slip).metrics,
                "ew_universe_rebalanced": ew_universe(panels, mem, start, end, slip).metrics}

    print("\n=== IN-SAMPLE benchmarks (base costs) ===")
    for k, m in bench(is_start, is_end, hz.SLIPPAGE).items():
        print(f"  {k:24s} ret {m['total_return']*100:+8.1f}%  maxDD {m['max_drawdown']*100:6.1f}%  "
              f"Sharpe {m['sharpe']:5.2f}")

    chosen, grid_rows, n_tried = {}, [], 0
    print("\n=== IN-SAMPLE grids (base costs). Selection rule: highest Sharpe ===")
    for name, v in VARIANTS.items():
        print(f"\n[{name}]")
        best = None
        for p in v["grid"]:
            m = run(panels, mem, name, p, is_start, is_end).metrics
            n_tried += 1
            grid_rows.append({"variant": name, "params": pstr(p), **{
                k: m[k] for k in ("total_return", "cagr", "max_drawdown", "sharpe", "n_trades",
                                  "win_rate", "avg_trade", "avg_invested")}})
            print(f"  {pstr(p):22s} {row(m)}")
            if best is None or m["sharpe"] > best[1]["sharpe"]:
                best = (p, m)
        chosen[name] = best
        print(f"  -> chosen: {pstr(best[0])}")
    print(f"\ntotal parameter combinations tried in-sample: {n_tried}")
    pd.DataFrame(grid_rows).to_csv(HERE / "cand_daily_trend_is_grid.csv", index=False)
    if is_only:
        return

    print("\n=== OUT-OF-SAMPLE benchmarks ===")
    ob, obs = bench(oos_start, oos_end, hz.SLIPPAGE), bench(oos_start, oos_end, hz.SLIPPAGE_STRESS)
    for k in ob:
        print(f"  {k:24s} ret {ob[k]['total_return']*100:+8.1f}%  maxDD {ob[k]['max_drawdown']*100:6.1f}%  "
              f"Sharpe {ob[k]['sharpe']:5.2f}   | stress ret {obs[k]['total_return']*100:+8.1f}%")

    print("\n=== OUT-OF-SAMPLE, chosen parameters, ONE run each ===")
    out = {"windows": {"is": [str(is_start.date()), str(is_end.date())],
                       "oos": [str(oos_start.date()), str(oos_end.date())]},
           "n_combinations_tried": n_tried,
           "benchmarks_oos_base": {k: {"ret": v["total_return"], "maxdd": v["max_drawdown"]}
                                   for k, v in ob.items()},
           "variants": {}}
    for name, (p, mis) in chosen.items():
        r = run(panels, mem, name, p, oos_start, oos_end)
        rs = run(panels, mem, name, p, oos_start, oos_end, hz.SLIPPAGE_STRESS)
        iss = run(panels, mem, name, p, is_start, is_end, hz.SLIPPAGE_STRESS).metrics
        m, ms = r.metrics, rs.metrics
        tr = r.trades
        by = tr.groupby("market")["pnl_krw"].sum().sort_values(ascending=False)
        pnl = float(tr["pnl_krw"].sum())
        top_m, top_v = (by.index[0], float(by.iloc[0])) if len(by) else ("-", 0.0)
        full = run(panels, mem, name, p, is_start, oos_end)
        print(f"\n[{name}] {pstr(p)}")
        print(f"  IS  base  : {row(mis)}")
        print(f"  IS  stress: ret {iss['total_return']*100:+.1f}%  Sharpe {iss['sharpe']:.2f}")
        print(f"  OOS base  : {row(m)}")
        print(f"  OOS stress: {row(ms)}")
        print(f"  OOS pnl {pnl:+,.0f} KRW; best coin {top_m} {top_v:+,.0f}; "
              f"pnl without it {pnl - top_v:+,.0f}; median trade {tr['ret'].median()*100 if len(tr) else 0:+.2f}%; "
              f"median hold {tr['bars_held'].median() if len(tr) else 0:.0f}d")
        print(f"  calendar years (continuous IS+OOS run, base): {yearly(full.equity)}")
        out["variants"][name] = {
            "params": p,
            "is": {k: mis[k] for k in ("total_return", "cagr", "max_drawdown", "sharpe", "n_trades")},
            "is_stress_return": iss["total_return"],
            "oos": {k: m[k] for k in ("total_return", "cagr", "max_drawdown", "sharpe", "n_trades",
                                      "win_rate", "avg_trade", "profit_factor", "avg_invested")},
            "oos_stress": {k: ms[k] for k in ("total_return", "max_drawdown", "sharpe")},
            "oos_pnl_krw": pnl, "oos_top_coin": top_m, "oos_top_coin_pnl": top_v,
            "yearly_full_run_pct": yearly(full.equity)}
    (HERE / "cand_daily_trend_results.json").write_text(json.dumps(out, indent=1, default=float))
    print("\nwrote cand_daily_trend_is_grid.csv, cand_daily_trend_results.json")


if __name__ == "__main__":
    main()
