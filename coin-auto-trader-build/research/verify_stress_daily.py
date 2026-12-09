#!/usr/bin/env python3
"""Adversarial stress test of the DAILY family (cand_daily_trend.py).

Run:  python3 -B verify_stress_daily.py [path to a folder with long KRW-BTC/ETH daily csv.gz]

Nothing here selects parameters. Every run uses the parameters that were
frozen in-sample by cand_daily_trend.py; the neighbouring parameters are
reported only to show how fragile the frozen choice is.

Sections
  1 independent re-implementation of E (no harness) to check the arithmetic
  2 costs: slippage 0.05 / 0.15 / 0.30 % per side
  3 parameter shifts of +-20-30 %
  4 halves of the out-of-sample window
  5 concentration: best trade / best coin removed
  6 naive alternatives (BTC hold, BTC > SMA100, constant-mix with same exposure)
  7 skill vs luck: t-stat and bootstrap of trade returns, circular-shift test
  8 execution delay of one extra day
  9 E on BTC history BEFORE the in-sample window (2017-2023), never used for tuning
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness as hz  # noqa: E402
import cand_daily_trend as cd  # noqa: E402

FEE = hz.FEE
SLIPS = (0.0005, 0.0015, 0.0030)
RNG = np.random.default_rng(12345)
BTC = "KRW-BTC"


def pct(x):
    return f"{x*100:+.1f}%"


def tstat(x):
    x = np.asarray(x, float)
    return float(x.mean() / (x.std(ddof=1) / np.sqrt(len(x)))) if len(x) > 1 and x.std() > 0 else float("nan")


def boot_mean_ci(x, n=10000):
    x = np.asarray(x, float)
    if len(x) < 2:
        return (np.nan, np.nan, np.nan)
    m = RNG.choice(x, size=(n, len(x)), replace=True).mean(axis=1)
    return float(np.quantile(m, 0.025)), float(np.quantile(m, 0.975)), float((m > 0).mean())


def halves(eq: pd.Series, init=hz.INITIAL_CAPITAL):
    mid = eq.index[0] + (eq.index[-1] - eq.index[0]) / 2
    a = eq.loc[:mid]
    b = eq.loc[mid:]
    return a.iloc[-1] / init - 1, eq.iloc[-1] / a.iloc[-1] - 1, mid


def sma_timing_plain(o, c, n, fee, slip, start, end, delay=0):
    """Independent re-implementation: 100% BTC while close > SMA(n), decided at
    the close of bar t, traded at the open of bar t+1+delay."""
    sig = (c > c.rolling(n, min_periods=n).mean()).fillna(False)
    idx = c.loc[start:end].index
    cash, units, trades, eq = 1.0, 0.0, [], []
    entry = None
    pos = sig.index.get_indexer(idx)
    for k, t in zip(pos, idx):
        want = bool(sig.iloc[k - 1 - delay]) if (k - 1 - delay >= 0 and t != idx[0]) else None
        if want is not None:
            if want and units == 0.0:
                fill = o.iloc[k] * (1 + slip)
                units = cash * (1 - fee) / fill
                entry, cash = cash, 0.0
            elif not want and units > 0.0:
                cash = units * o.iloc[k] * (1 - slip) * (1 - fee)
                trades.append(cash / entry - 1)
                units = 0.0
        eq.append(cash + units * c.iloc[k])
    if units > 0:
        cash = units * c.loc[idx[-1]] * (1 - slip) * (1 - fee)
        trades.append(cash / entry - 1)
        eq[-1] = cash
    return pd.Series(eq, index=idx), np.array(trades)


def main():
    panels = cd.load()
    idx = panels["close"].index
    in_idx, out_idx = hz.split_in_out(idx)
    is_s, is_e, oos_s, oos_e = in_idx[cd.WARMUP], in_idx[-1], out_idx[0], out_idx[-1]
    mem = cd.universe(panels)
    print(f"IS {is_s.date()}..{is_e.date()}   OOS {oos_s.date()}..{oos_e.date()}  ({len(out_idx)} days)")
    o, c = panels["open"][BTC], panels["close"][BTC]

    def bh(start, end, slip=0.0005):
        return hz.buy_and_hold(panels, [BTC], start=start, end=end, slippage=slip)

    # ------------------------------------------------------------------ 1
    print("\n[1] E N=50: harness vs independent re-implementation (OOS, base costs)")
    rE = cd.run(panels, mem, "E_btc_timing", dict(N=50), oos_s, oos_e)
    eq2, tr2 = sma_timing_plain(o, c, 50, FEE, 0.0005, oos_s, oos_e)
    print(f"  harness {pct(rE.metrics['total_return'])} trades {rE.metrics['n_trades']} | "
          f"independent {pct(eq2.iloc[-1]-1)} trades {len(tr2)}")
    print("  OOS trades (harness):")
    t = rE.trades
    for _, r in t.iterrows():
        print(f"    {r.entry_time.date()} -> {r.exit_time.date()}  {r.bars_held:3d}d  {pct(r.ret)}")

    # ------------------------------------------------------------------ 2,3
    print("\n[2,3] E: OOS return by SMA length and slippage (N=50 frozen in-sample; others = sensitivity only)")
    print(f"  {'N':>4} | " + " | ".join(f"slip {s*100:.2f}%" for s in SLIPS) + " | maxDD  trades  | IS ret (base)")
    for n in (20, 35, 40, 45, 50, 55, 60, 65, 100, 150, 200):
        rs = [cd.run(panels, mem, "E_btc_timing", dict(N=n), oos_s, oos_e, s) for s in SLIPS]
        ris = cd.run(panels, mem, "E_btc_timing", dict(N=n), is_s, is_e)
        print(f"  {n:>4} | " + " | ".join(f"{pct(r.metrics['total_return']):>10}" for r in rs)
              + f" | {pct(rs[0].metrics['max_drawdown'])} {rs[0].metrics['n_trades']:4d}"
              + f"   | {pct(ris.metrics['total_return'])}" + ("   <- frozen" if n == 50 else ""))
    b = [bh(oos_s, oos_e, s).metrics for s in SLIPS]
    print(f"  BTC buy&hold OOS: {pct(b[0]['total_return'])}  maxDD {pct(b[0]['max_drawdown'])}")

    # ------------------------------------------------------------------ 4
    print("\n[4] halves of the OOS window (one continuous run, equity at the midpoint)")
    h1, h2, mid = halves(rE.equity)
    bq = bh(oos_s, oos_e).equity
    b1, b2, _ = halves(bq)
    print(f"  midpoint {mid.date()}:  E first half {pct(h1)}, second half {pct(h2)}   |  "
          f"BTC hold first {pct(b1)}, second {pct(b2)}")
    q = np.array_split(np.arange(len(rE.equity)), 4)
    eqv = np.concatenate([[hz.INITIAL_CAPITAL], rE.equity.to_numpy()])
    bqv = np.concatenate([[hz.INITIAL_CAPITAL], bq.to_numpy()])
    print("  quarters: " + ", ".join(
        f"{rE.equity.index[i[0]].date()} E {pct(eqv[i[-1]+1]/eqv[i[0]]-1)} / BTC {pct(bqv[i[-1]+1]/bqv[i[0]]-1)}" for i in q))

    # ------------------------------------------------------------------ 5
    print("\n[5] concentration (E is all-in, so trades compound)")
    r = np.sort(t["ret"].to_numpy())[::-1]
    tot = np.prod(1 + r) - 1
    print(f"  product of trade returns {pct(tot)}; without best trade {pct(np.prod(1+r[1:])-1)}; "
          f"without best two {pct(np.prod(1+r[2:])-1)}; without worst trade {pct(np.prod(1+r[:-1])-1)}")
    print(f"  winners {int((r>0).sum())}/{len(r)}; sum of winners {pct(r[r>0].sum())}, sum of losers {pct(r[r<=0].sum())}")

    # ------------------------------------------------------------------ 6
    print("\n[6] naive alternatives, OOS, base costs")
    inv = rE.metrics["avg_invested"]
    wmix = pd.DataFrame(0.0, index=idx, columns=panels["close"].columns)
    wmix[BTC] = inv
    mix = hz.simulate_weights(panels, wmix, min_trade_frac=0.01, start=oos_s, end=oos_e)
    r100 = cd.run(panels, mem, "E_btc_timing", dict(N=100), oos_s, oos_e)
    rows = [("cash", 0.0, 0.0), ("BTC buy&hold", b[0]["total_return"], b[0]["max_drawdown"]),
            ("BTC > SMA100 (naive rule named in the brief)", r100.metrics["total_return"], r100.metrics["max_drawdown"]),
            (f"constant {inv:.0%} BTC / rest cash (same average exposure)", mix.metrics["total_return"], mix.metrics["max_drawdown"]),
            ("E: BTC > SMA50 (frozen)", rE.metrics["total_return"], rE.metrics["max_drawdown"])]
    for name, a, d in rows:
        print(f"  {name:55s} {pct(a):>8}  maxDD {pct(d)}")

    # ------------------------------------------------------------------ 7
    print("\n[7] skill vs luck")
    x = t["ret"].to_numpy()
    lo, hi, ppos = boot_mean_ci(x)
    print(f"  OOS trades n={len(x)}: mean {pct(x.mean())}, median {pct(np.median(x))}, t={tstat(x):.2f}; "
          f"bootstrap 95% CI of mean [{pct(lo)}, {pct(hi)}], P(mean>0)={ppos:.2f}")
    ris = cd.run(panels, mem, "E_btc_timing", dict(N=50), is_s, is_e)
    xi = ris.trades["ret"].to_numpy()
    lo, hi, ppos = boot_mean_ci(xi)
    print(f"  IS  trades n={len(xi)}: mean {pct(xi.mean())}, t={tstat(xi):.2f}; bootstrap 95% CI [{pct(lo)}, {pct(hi)}]")
    d = rE.equity.pct_change().dropna()
    print(f"  OOS daily returns of E: n={len(d)}, mean {d.mean()*1e4:+.1f} bp/day, t={tstat(d):.2f} (vs cash)")
    bd = bq.pct_change().dropna()
    diff = (d - bd).dropna()
    print(f"  OOS daily E minus BTC hold: mean {diff.mean()*1e4:+.1f} bp/day, t={tstat(diff):.2f}")
    # circular-shift test: same in/out pattern, shifted in time -> is the timing better than a
    # randomly placed pattern with identical exposure and number of switches?
    for label, (s, e) in (("OOS", (oos_s, oos_e)), ("IS", (is_s, is_e)), ("IS+OOS", (is_s, oos_e))):
        cc, oo = c.loc[s:e], o.loc[s:e]
        sig = (c > c.rolling(50).mean()).fillna(False).loc[s:e].to_numpy()
        pos = np.r_[False, sig[:-1]]                       # position held during bar k (entered at its open)
        # open-to-open returns, cost on every switch
        oo_ret = np.r_[oo.to_numpy()[1:] / oo.to_numpy()[:-1] - 1, cc.to_numpy()[-1] / oo.to_numpy()[-1] - 1]
        def total(p):
            sw = np.abs(np.diff(np.r_[False, p].astype(int))).sum() + int(p[-1])
            return np.prod(1 + oo_ret[p]) * (1 - FEE - 0.0005) ** sw - 1
        real = total(pos)
        sims = np.array([total(np.roll(pos, k)) for k in range(20, len(pos) - 20)])
        print(f"  circular-shift test {label}: actual {pct(real)}; shifted patterns median {pct(np.median(sims))}, "
              f"5-95% [{pct(np.quantile(sims,0.05))}, {pct(np.quantile(sims,0.95))}]; "
              f"share of shifts doing at least as well = {np.mean(sims >= real):.3f}")

    # ------------------------------------------------------------------ 8
    print("\n[8] one extra day of execution delay (decide at close t, trade at open t+2), OOS")
    for n in (40, 50, 60):
        for dl in (0, 1):
            eqd, trd = sma_timing_plain(o, c, n, FEE, 0.0005, oos_s, oos_e, delay=dl)
            print(f"  N={n} delay={dl}: {pct(eqd.iloc[-1]-1)}  trades {len(trd)}")

    # ------------------------------------------------------------------ other variants
    print("\n[A/B/D] altcoin trend variants: OOS return by slippage, neighbours, halves, without best coin")
    specs = {
        "A_ma_trend": [dict(N=20, G=50), dict(N=15, G=50), dict(N=25, G=50), dict(N=20, G=40), dict(N=20, G=60)],
        "B_donchian": [dict(N=20, G=100), dict(N=16, G=100), dict(N=24, G=100), dict(N=20, G=75), dict(N=20, G=125)],
        "D_vol_ensemble": [dict(TGT=0.02, G=None), dict(TGT=0.015, G=None), dict(TGT=0.025, G=None)],
        "C_xs_momentum": [dict(R=14, K=3, G=100), dict(R=11, K=3, G=100), dict(R=17, K=3, G=100)],
    }
    for name, plist in specs.items():
        for i, p in enumerate(plist):
            rs = [cd.run(panels, mem, name, p, oos_s, oos_e, s) for s in SLIPS]
            line = f"  {name:15s} {cd.pstr(p):18s} " + " ".join(f"{pct(r.metrics['total_return']):>7}" for r in rs)
            if i == 0:
                r0 = rs[0]
                h1, h2, _ = halves(r0.equity)
                tr = r0.trades
                by = tr.groupby("market")["pnl_krw"].sum().sort_values(ascending=False)
                xx = tr["ret"].to_numpy()
                lo, hi, _ = boot_mean_ci(xx)
                line += (f" | halves {pct(h1)} / {pct(h2)} | n={len(xx)} mean trade {pct(xx.mean())} t={tstat(xx):.1f} "
                         f"CI [{pct(lo)},{pct(hi)}] | pnl w/o best coin {(tr.pnl_krw.sum()-by.iloc[0])/1e4:+.1f}%"
                         f" w/o best trade {(tr.pnl_krw.sum()-tr.pnl_krw.max())/1e4:+.1f}%  <- frozen")
            print(line)

    # ------------------------------------------------------------------ 9
    if len(sys.argv) > 1:
        ext = Path(sys.argv[1])
        print("\n[9] E on history BEFORE the in-sample window (never used for tuning). Fresh start in each window.")
        for m in ("KRW-BTC", "KRW-ETH"):
            f = ext / f"{m}.csv.gz"
            if not f.exists():
                continue
            df = hz._load_one(f)
            df = df.iloc[:-1]                                   # drop partial last day
            oo, cc = df["open"], df["close"]
            wins = [("2018-01-01", "2018-12-31"), ("2019-01-01", "2019-12-31"), ("2020-01-01", "2020-12-31"),
                    ("2021-01-01", "2021-12-31"), ("2022-01-01", "2022-12-31"),
                    ("2018-04-13", "2023-08-27"), ("2018-04-13", "2026-12-08")]
            print(f"  {m}  ({df.index[0].date()}..{df.index[-1].date()})")
            print(f"    {'window':24s} {'hold':>9} | " + " ".join(f"{'N='+str(n):>9}" for n in (35, 50, 65, 100, 200))
                  + " | N=50 @0.30% slip | N=50 maxDD / hold maxDD | N=50 trades (win%)")
            for s, e in wins:
                s, e = pd.Timestamp(s, tz="UTC"), pd.Timestamp(e, tz="UTC")
                seg = cc.loc[s:e]
                hold = seg.iloc[-1] * (1 - 0.001) / (oo.loc[s:e].iloc[0] * 1.001) - 1
                hold_dd = (seg / seg.cummax() - 1).min()
                res = {n: sma_timing_plain(oo, cc, n, FEE, 0.0005, s, e) for n in (35, 50, 65, 100, 200)}
                st, _ = sma_timing_plain(oo, cc, 50, FEE, 0.0030, s, e)
                eq50, tr50 = res[50]
                dd50 = (eq50 / eq50.cummax() - 1).min()
                print(f"    {str(s.date())+'..'+str(e.date()):24s} {pct(hold):>9} | "
                      + " ".join(f"{pct(res[n][0].iloc[-1]-1):>9}" for n in (35, 50, 65, 100, 200))
                      + f" | {pct(st.iloc[-1]-1):>9} | {pct(dd50)} / {pct(hold_dd)} | {len(tr50)} ({(tr50>0).mean()*100:.0f}%)")
            # pooled trade statistics for N=50 over everything before the in-sample start
            s, e = pd.Timestamp("2018-04-13", tz="UTC"), pd.Timestamp("2023-08-27", tz="UTC")
            _, trp = sma_timing_plain(oo, cc, 50, FEE, 0.0005, s, e)
            lo, hi, pp = boot_mean_ci(trp)
            print(f"    pre-sample N=50 trades: n={len(trp)}, mean {pct(trp.mean())}, median {pct(np.median(trp))}, "
                  f"win {np.mean(trp>0)*100:.0f}%, t={tstat(trp):.2f}, bootstrap CI [{pct(lo)}, {pct(hi)}]; "
                  f"without best trade total {pct(np.prod(1+np.sort(trp)[:-1])-1)} (with {pct(np.prod(1+trp)-1)})")


if __name__ == "__main__":
    main()
