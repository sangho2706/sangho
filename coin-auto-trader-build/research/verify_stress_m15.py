#!/usr/bin/env python3
"""Adversarial stress test of the two 15-minute families
(cand_intraday_breakout.py and cand_mean_reversion.py).

Run:  python3 -B verify_stress_m15.py

Nothing here selects parameters: the first row of every block is the setting
frozen in-sample by the candidate script; the other rows shift one parameter by
about +-20-30 % and are reported only as sensitivity.

For each stressed variant: out-of-sample return at slippage 0.05/0.15/0.30 %
per side, halves of the out-of-sample window, result without the best trade and
without the best coin, t-stat and bootstrap of trade returns, and naive
alternatives over the same window.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness as hz  # noqa: E402
import cand_intraday_breakout as ib  # noqa: E402
import cand_mean_reversion as mr  # noqa: E402
import cand_daily_trend as cd  # noqa: E402
from verify_stress_daily import boot_mean_ci, halves, pct, sma_timing_plain, tstat  # noqa: E402

SLIPS = (0.0005, 0.0015, 0.0030)


def detail(res, bench_eq=None):
    tr = res.trades
    x = tr["ret"].to_numpy()
    h1, h2, _ = halves(res.equity)
    lo, hi, ppos = boot_mean_ci(x)
    by = tr.groupby("market")["pnl_krw"].sum().sort_values(ascending=False)
    pnl = tr["pnl_krw"].sum()
    # day-clustered t-stat: trades entered on the same UTC day are not independent
    dday = tr.groupby(tr["entry_time"].dt.floor("1D"))["ret"].mean()
    s = (f"      halves {pct(h1)} / {pct(h2)} | trades n={len(x)} mean {x.mean()*100:+.2f}% median {np.median(x)*100:+.2f}% "
         f"t={tstat(x):.2f} (by entry-day means: n={len(dday)}, t={tstat(dday):.2f}) | bootstrap 95% CI of mean "
         f"[{lo*100:+.2f}%, {hi*100:+.2f}%], P(mean>0)={ppos:.3f}\n"
         f"      pnl {pnl/1e4:+.1f}% of start equity; without best trade {(pnl-tr.pnl_krw.max())/1e4:+.1f}%; "
         f"without best coin ({by.index[0][4:]} {by.iloc[0]/1e4:+.1f}%) {(pnl-by.iloc[0])/1e4:+.1f}%; "
         f"without best 3 coins {(pnl-by.iloc[:3].sum())/1e4:+.1f}%; coins with positive pnl {int((by>0).sum())}/{len(by)}; "
         f"avg invested {res.metrics['avg_invested']:.0%}")
    return s


def block(title, runner, settings, frozen_detail=True):
    print(f"\n{title}")
    print(f"  {'setting':46s} " + " ".join(f"slip{s*100:.2f}%" for s in SLIPS) + "   maxDD  trades")
    for i, (label, kw) in enumerate(settings):
        rs = [runner(slip=s, **kw) for s in SLIPS]
        m = rs[0].metrics
        print(f"  {label:46s} " + " ".join(f"{pct(r.metrics['total_return']):>9}" for r in rs)
              + f"  {pct(m['max_drawdown'])} {m['n_trades']:5d}" + ("   <- frozen in-sample" if i == 0 else ""))
        if i == 0 and frozen_detail:
            print(detail(rs[0]))


def main():
    p15 = ib.load_panels()
    p1h = ib.resample_panels(p15, "1h")
    p1h_mr = mr.resample(p15, "1h")
    p4h_mr = mr.resample(p15, "4h")
    in15, out15 = hz.split_in_out(p15["close"].index)
    in1h, out1h = hz.split_in_out(p1h["close"].index)
    oos15, oos1h = out15[0], out1h[0]
    print(f"m15 OOS {oos15} .. {out15[-1]}  ({(out15[-1]-oos15).days} days), markets {p15['close'].shape[1]}")

    # ---------------- naive alternatives over the same window ----------------
    bm = hz.benchmarks(p15, start=oos15)
    b1, b2, mid = halves(bm["btc"].equity)
    e1, e2, _ = halves(bm["equal_weight"].equity)
    print(f"\nNaive alternatives, OOS: cash 0.0% | BTC hold {pct(bm['btc'].metrics['total_return'])} "
          f"(halves {pct(b1)} / {pct(b2)}, split {mid}) | equal-weight hold "
          f"{pct(bm['equal_weight'].metrics['total_return'])} (halves {pct(e1)} / {pct(e2)})")
    dpan = cd.load()
    o, c = dpan["open"]["KRW-BTC"], dpan["close"]["KRW-BTC"]
    s, e = oos15.floor("1D"), dpan["close"].index[-1]
    for n in (50, 100):
        eq, tr = sma_timing_plain(o, c, n, hz.FEE, 0.0005, s, e)
        print(f"  BTC only while daily close > SMA{n} ({s.date()}..{e.date()}): {pct(eq.iloc[-1]-1)}, trades {len(tr)}")

    # ---------------- intraday breakout B (best OOS of the family) -------------
    def run_ibB(slip, n=72, k=5, trail=0.05, hold=72):
        ent, rk = ib.surge_breakout(p1h, n, k)
        return ib.run(p1h, ent, rk, trail=trail, hold=hold, liq=ib.LIQ_1H, liq_window=24, cooldown=4,
                      start=oos1h, slippage=slip)
    block("INTRADAY BREAKOUT B (1h volume surge + breakout) - OOS", run_ibB, [
        ("N=72 k=5 trail=5% hold=72", {}),
        ("N=54", dict(n=54)), ("N=90", dict(n=90)),
        ("k=4", dict(k=4)), ("k=6", dict(k=6)),
        ("trail=4%", dict(trail=0.04)), ("trail=6%", dict(trail=0.06)),
        ("hold=54", dict(hold=54)), ("hold=90", dict(hold=90))])

    # ---------------- intraday breakout C (the only in-sample plateau) --------
    def run_ibC(slip, q=0.35, k=0, trail=0.10, hold=72, bb=20, look=240):
        ent, rk = ib.squeeze_breakout(p1h, q, k, bb=bb, look=look)
        return ib.run(p1h, ent, rk, trail=trail, hold=hold, liq=ib.LIQ_1H, liq_window=24, cooldown=4,
                      start=oos1h, slippage=slip)
    block("INTRADAY BREAKOUT C (1h squeeze breakout) - OOS", run_ibC, [
        ("q=0.35 volk=0 trail=10% hold=72 bb=20 look=240", {}),
        ("q=0.25", dict(q=0.25)), ("q=0.45", dict(q=0.45)),
        ("trail=7.5%", dict(trail=0.075)), ("trail=12.5%", dict(trail=0.125)),
        ("bb=15", dict(bb=15)), ("bb=25", dict(bb=25)),
        ("look=180", dict(look=180)), ("look=300", dict(look=300)),
        ("hold=54", dict(hold=54)), ("hold=90", dict(hold=90))])

    # ---------------- intraday A and D: frozen only ----------------------------
    def run_ibA(slip, gate=None):
        ent, rk = ib.surge_breakout(p15, 96, 10)
        if gate:
            ent = ent & ib.btc_gate(p15, gate).to_numpy()[:, None]
        return ib.run(p15, ent, rk, trail=0.06, hold=96, liq=ib.LIQ_15M, liq_window=96, cooldown=16,
                      start=oos15, slippage=slip)
    block("INTRADAY BREAKOUT A (15m surge breakout) - OOS, frozen only", run_ibA, [("N=96 k=10 trail=6%", {})])
    block("INTRADAY BREAKOUT D (A + BTC gate 96) - OOS, frozen only", run_ibA, [("gate=96", dict(gate=96))])

    # ---------------- mean reversion B (best OOS of the family) ----------------
    def sig_B(panels, k, hold, stop, ma=20, trend=200):
        cc, has = mr.prep(panels)
        mid_ = cc.rolling(ma).mean()
        sd = cc.rolling(ma).std(ddof=0)
        up = cc > cc.rolling(trend).mean()
        ent = has & up & (cc < mid_ - k * sd)
        return ent, cc >= mid_, (mid_ - cc) / sd.replace(0, np.nan), dict(stop_loss=stop, max_hold_bars=hold)

    def run_mrB(slip, k=1.5, hold=24, stop=None, ma=20, trend=200, fee=hz.FEE, start=oos1h, end=None):
        return mr.run(p1h_mr, "1h", sig_B(p1h_mr, k, hold, stop, ma, trend), fee=fee, slip=slip, start=start, end=end)
    chk = mr.run(p1h_mr, "1h", mr.sig_B(p1h_mr, 1.5, 24, None), start=oos1h)
    print(f"\n(check: my parametrised copy of MR-B {pct(run_mrB(0.0005).metrics['total_return'])} vs "
          f"candidate code {pct(chk.metrics['total_return'])})")
    block("MEAN REVERSION B (1h Bollinger dip in uptrend) - OOS", run_mrB, [
        ("k=1.5 hold=24 no stop, SMA20, trend SMA200", {}),
        ("k=1.2", dict(k=1.2)), ("k=1.8", dict(k=1.8)),
        ("hold=18", dict(hold=18)), ("hold=30", dict(hold=30)),
        ("SMA15", dict(ma=15)), ("SMA25", dict(ma=25)),
        ("trend SMA150", dict(trend=150)), ("trend SMA250", dict(trend=250)),
        ("with 5% stop", dict(stop=0.05))])
    g = run_mrB(0.0, fee=0.0)
    print(f"      zero-cost OOS: {pct(g.metrics['total_return'])}, avg trade {g.metrics['avg_trade']*100:+.2f}%, "
          f"t={tstat(g.trades['ret']):.2f}")
    ris = run_mrB(0.0005, start=None, end=in1h[-1])
    x = ris.trades["ret"].to_numpy()
    lo, hi, _ = boot_mean_ci(x)
    h1, h2, _ = halves(ris.equity)
    print(f"      for contrast, IN-SAMPLE frozen: {pct(ris.metrics['total_return'])}, n={len(x)}, mean {x.mean()*100:+.2f}%, "
          f"t={tstat(x):.2f}, CI [{lo*100:+.2f}%, {hi*100:+.2f}%], halves {pct(h1)} / {pct(h2)} "
          f"-> an in-sample t of this size did not carry over")
    # exposure-matched market: what would the same average exposure in the equal-weight basket have returned?
    inv = run_mrB(0.0005).metrics["avg_invested"]
    ew = bm["equal_weight"].metrics["total_return"]
    print(f"      exposure-matched yardstick: {inv:.0%} of equity in the equal-weight basket ~ {pct(inv*ew)}; "
          f"in BTC ~ {pct(inv*bm['btc'].metrics['total_return'])}")

    # ---------------- mean reversion D and E: frozen only ----------------------
    def run_mrD(slip, short=10, long_=30):
        return mr.run(p4h_mr, "4h", mr.sig_D(p4h_mr, short, long_, False), slip=slip, start=oos1h)
    block("MEAN REVERSION D (4h SMA cross, repaired bot rule) - OOS", run_mrD, [
        ("4h SMA 10/30", {}), ("8/24", dict(short=8, long_=24)), ("12/36", dict(short=12, long_=36)),
        ("10/24", dict(long_=24)), ("10/38", dict(long_=38))])

    def run_mrE(slip):
        return mr.run(p1h_mr, "1h", mr.sig_C(p1h_mr, 3, 15, 100, btc_gate=True), slip=slip, start=oos1h)
    block("MEAN REVERSION E (1h RSI dip + BTC gate) - OOS, frozen only", run_mrE, [("p=3 thr=15 trend=100 gate", {})])

    def run_mrC(slip):
        return mr.run(p1h_mr, "1h", mr.sig_C(p1h_mr, 3, 15, 100), slip=slip, start=oos1h)
    block("MEAN REVERSION C (1h RSI dip) - OOS, frozen only", run_mrC, [("p=3 thr=15 trend=100", {})])

    def run_mrA(slip):
        return mr.run(p15, "15min", mr.sig_A(p15, 4, 5, 48), slip=slip, start=oos15)
    block("MEAN REVERSION A (15m RSI dip) - OOS, frozen only", run_mrA, [("p=4 thr=5 hold=48", {})])


if __name__ == "__main__":
    main()
