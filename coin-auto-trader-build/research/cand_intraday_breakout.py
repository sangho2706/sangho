"""
Candidate family: INTRADAY momentum / breakout on Upbit 15-minute candles.

Run:  python3 -B cand_intraday_breakout.py
      (writes cand_intraday_breakout_results.csv next to this file)

What it does
------------
1. Event study ("buy before a coin rises >=15% within 6 hours"):
   - finds every historical episode where a coin rose >=15% within 24 bars (6h);
   - checks how often the volume-surge + breakout signal fired early enough to
     capture at least half of the trough-to-peak move;
   - measures the forward return, net of costs, of ALL signal firings.
2. Four strategy variants, parameters chosen on the in-sample window only
   (first 65% of time) by one fixed rule (highest in-sample total return among
   combinations with enough trades), then ONE out-of-sample run each:
   A  15m volume surge + N-bar high breakout, trailing stop + 24h time stop
   B  the same on 1-hour bars (resampled), 72h time stop
   C  1h volatility-contraction (Bollinger squeeze) breakout
   D  variant A's chosen setting plus a BTC trend gate
   Parameter combinations tried in-sample: A 12 + B 8 + C 8 + D 2 = 30.

Rules: signal at bar t close, fill at bar t+1 open, fee 0.05% + slippage 0.05%
per side (stress: slippage 0.15%). Long only, max 5 positions of 20% equity.

Known biases: only currently listed coins (survivorship); the 15m universe was
chosen by TODAY's 24h turnover (look-ahead in universe selection) - both make
long breakout signals look better than they were in real time.
"""
from __future__ import annotations

import itertools
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness as hz  # noqa: E402

pd.set_option("display.width", 220)
pd.set_option("display.max_columns", 30)
pd.set_option("display.float_format", lambda x: f"{x:,.4f}")

MAX_POS = 5
MIN_BARS = 1000                 # drop markets with almost no 15m history
EXCLUDE = {"KRW-USDT", "KRW-USDC"}
LIQ_15M = 30e6                  # trailing 96-bar mean turnover per 15m bar (~2.9bn KRW/day), fixed a priori
LIQ_1H = 120e6                  # same threshold expressed per 1h bar, 24-bar window
PUMP_PCT = 0.15
PUMP_BARS = 24                  # 6 hours of 15m bars


# --------------------------------------------------------------------------
# data
# --------------------------------------------------------------------------

def load_panels():
    data = hz.load_m15(min_bars=MIN_BARS)
    data = {m: d for m, d in data.items() if m not in EXCLUDE}
    p15 = hz.build_panels(data, freq="15min")
    return p15


def resample_panels(p, rule="1h"):
    return {
        "open": p["open"].resample(rule).first(),
        "high": p["high"].resample(rule).max(),
        "low": p["low"].resample(rule).min(),
        "close": p["close"].resample(rule).last(),
        "value_krw": p["value_krw"].resample(rule).sum(min_count=1),
    }


# --------------------------------------------------------------------------
# signals (all use data up to and including bar t)
# --------------------------------------------------------------------------

def _value_filled(p):
    v = p["value_krw"]
    return v.fillna(0.0).where(v.notna().cummax())


def surge_breakout(p, n, k):
    """True at bar t when: turnover(t) >= k * median(turnover t-n..t-1)
    AND close(t) > max(high t-n..t-1) AND close(t) > open(t).
    Returns (entries, rank) - rank is the turnover multiple."""
    v = _value_filled(p)
    med = v.shift(1).rolling(n, min_periods=n).median()
    ratio = v / med.where(med > 0)
    prior_high = p["high"].shift(1).rolling(n, min_periods=max(2, n // 2)).max()
    ent = (ratio >= k) & (p["close"] > prior_high) & (p["close"] > p["open"])
    return ent.fillna(False), ratio


def squeeze_breakout(p, q, k, bb=20, look=240):
    """Volatility-contraction breakout. Band width bw = 4*std(close,20)/mean(close,20).
    True at bar t when bw(t-1) <= its own q-quantile over the previous `look`
    bars AND close(t) > max(high t-20..t-1) AND close(t) > open(t)
    AND (k == 0 or turnover(t) >= k * median(turnover t-20..t-1))."""
    c = p["close"].ffill()
    bw = 4 * c.rolling(bb, min_periods=bb).std() / c.rolling(bb, min_periods=bb).mean()
    thr = bw.shift(1).rolling(look, min_periods=look // 2).quantile(q)
    squeezed = bw.shift(1) <= thr
    prior_high = p["high"].shift(1).rolling(bb, min_periods=bb // 2).max()
    ent = squeezed & (p["close"] > prior_high) & (p["close"] > p["open"])
    v = _value_filled(p)
    med = v.shift(1).rolling(bb, min_periods=bb).median()
    ratio = v / med.where(med > 0)
    if k > 0:
        ent = ent & (ratio >= k)
    return ent.fillna(False), ratio


def btc_gate(p, n):
    """Series: True at bar t when KRW-BTC close(t) > mean of its last n closes."""
    b = p["close"]["KRW-BTC"].ffill()
    return b > b.rolling(n, min_periods=n).mean()


# --------------------------------------------------------------------------
# event study
# --------------------------------------------------------------------------

def find_pumps(p, pct=PUMP_PCT, bars=PUMP_BARS):
    """Episodes where a coin rose >= pct within `bars` bars.
    Returns DataFrame: market, trough_bar, peak_bar, trough_px, peak_px."""
    rows = []
    H, L, C = p["high"], p["low"], p["close"]
    for m in C.columns:
        h = H[m].to_numpy(float)
        lo = L[m].to_numpy(float)
        c = C[m].to_numpy(float)
        T = len(c)
        s = 0
        while s < T - 1:
            if not c[s] == c[s]:
                s += 1
                continue
            e = min(T, s + 1 + bars)
            seg = h[s + 1:e]
            if seg.size == 0 or np.all(np.isnan(seg)):
                s += 1
                continue
            pk = s + 1 + int(np.nanargmax(seg))
            if h[pk] / c[s] >= 1 + pct:
                # trough = lowest low between s and the peak (close of s as upper bound)
                seg_l = lo[s:pk + 1].copy()
                seg_l[0] = min(c[s], lo[s]) if lo[s] == lo[s] else c[s]
                # the low of the peak bar itself is not a valid trough unless it precedes the high; skip it
                if pk > s:
                    seg_l = seg_l[:-1]
                tr = s + int(np.nanargmin(seg_l))
                rows.append((m, tr, pk, float(np.nanmin(seg_l)), float(h[pk])))
                s = pk + 1
            else:
                s += 1
    return pd.DataFrame(rows, columns=["market", "trough_bar", "peak_bar", "trough_px", "peak_px"])


def dedup(sig, gap):
    """Keep a firing only if the same market had no kept firing in the previous `gap` bars."""
    a = sig.to_numpy(bool)
    out = np.zeros_like(a)
    for j in range(a.shape[1]):
        last = -10 ** 9
        for t in np.flatnonzero(a[:, j]):
            if t - last > gap:
                out[t, j] = True
                last = t
    return pd.DataFrame(out, index=sig.index, columns=sig.columns)


def forward_stats(p, sig, horizons, fee, slip, label):
    """Net forward return of every firing: buy at open(t+1), sell at open(t+1+h)."""
    o = p["open"]
    o_fill = o.shift(-1)                     # fill needs a real candle at t+1
    o_ff = o.bfill(limit=8)                  # exit waits for the next candle (max 2h)
    hi = p["high"]
    rows = {}
    mask = sig & o_fill.notna()
    cost = (1 - slip) * (1 - fee) / ((1 + slip) * (1 + fee))
    for h in horizons:
        r = (o_ff.shift(-1 - h) / o_fill) * cost - 1
        x = r.where(mask).stack().dropna()
        rows[f"{h}bars"] = dict(n=len(x), mean=x.mean(), median=x.median(),
                                win=(x > 0).mean(), p10=x.quantile(0.1), p90=x.quantile(0.9))
    # did price reach +15% above the fill within 24 bars of the fill?
    fwd_hi = hi[::-1].rolling(PUMP_BARS, min_periods=1).max()[::-1].shift(-1)
    hit = (fwd_hi / o_fill >= 1 + PUMP_PCT).astype(float).where(mask).stack().dropna()
    out = pd.DataFrame(rows).T
    out.index.name = label
    return out, float(hit.mean()) if len(hit) else np.nan, int(mask.to_numpy().sum())


def pump_capture(p, pumps, sig, pre=8):
    """For each pump: earliest signal whose FILL bar (t+1) lies in
    [trough-pre, peak]; captured = (peak - fill_open) / (peak - trough)."""
    o = p["open"]
    idx_of = {m: j for j, m in enumerate(o.columns)}
    O = o.to_numpy(float)
    S = sig.to_numpy(bool)
    rows = []
    for m, tr, pk, lpx, ppx in pumps[["market", "trough_bar", "peak_bar", "trough_px", "peak_px"]].itertuples(index=False):
        j = idx_of[m]
        a = max(0, tr - pre - 1)
        cand = np.flatnonzero(S[a:pk, j]) + a          # signal bars t, fill bar t+1 <= pk
        cand = [t for t in cand if t + 1 < len(O) and O[t + 1, j] == O[t + 1, j]]
        if not cand:
            rows.append((False, np.nan, np.nan))
            continue
        f = O[cand[0] + 1, j]
        rows.append((True, (ppx - f) / (ppx - lpx), ppx / f - 1))
    r = pd.DataFrame(rows, columns=["fired", "captured", "upside_left"], index=pumps.index)
    return r


def event_study(p15, in_end, oos_start):
    print("\n" + "=" * 100)
    print("EVENT STUDY: coins that rose >= 15% within 6 hours (24 x 15m bars)")
    print("=" * 100)
    pumps = find_pumps(p15)
    idx = p15["close"].index
    pumps["trough_time"] = idx[pumps["trough_bar"].to_numpy()]
    pumps["bars_to_peak"] = pumps["peak_bar"] - pumps["trough_bar"]
    pumps["size"] = pumps["peak_px"] / pumps["trough_px"] - 1
    liq = hz.trailing_liquidity(p15["value_krw"], 96)
    L = liq.to_numpy(float)
    col = {m: j for j, m in enumerate(liq.columns)}
    pumps["liquid_before"] = [
        (L[max(tr - 1, 0), col[m]] >= LIQ_15M) for m, tr in zip(pumps["market"], pumps["trough_bar"])]
    n_mk = pumps["market"].nunique()
    days = (idx[-1] - idx[0]).days
    print(f"episodes: {len(pumps)} in {days} days over {p15['close'].shape[1]} markets "
          f"({n_mk} markets had at least one); {pumps['liquid_before'].sum()} started while the coin "
          f"was already liquid (>= {LIQ_15M/1e6:.0f}M KRW per 15m bar)")
    print(f"median size {pumps['size'].median():.1%}, median bars trough->peak {pumps['bars_to_peak'].median():.0f} "
          f"({pumps['bars_to_peak'].median()*15:.0f} min); 25% of episodes peak within "
          f"{pumps['bars_to_peak'].quantile(0.25):.0f} bars")
    top = pumps["market"].value_counts().head(8)
    print("episodes per market (top 8):", ", ".join(f"{m[4:]} {c}" for m, c in top.items()))

    out_rows = []
    defs = [("surge N=20 k=3", 20, 3), ("surge N=20 k=5", 20, 5), ("surge N=20 k=10", 20, 10),
            ("surge N=96 k=3", 96, 3), ("surge N=96 k=5", 96, 5), ("surge N=96 k=10", 96, 10)]
    eligible = (liq >= LIQ_15M)
    print("\nA. Does the signal fire BEFORE most of the move? (all episodes, liquidity filter NOT applied to the signal)")
    print(f"{'signal':<18}{'fired<=peak':>12}{'captured>=50%':>15}{'median capt.':>14}{'median upside left':>20}")
    for name, n, k in defs:
        ent, _ = surge_breakout(p15, n, k)
        cap = pump_capture(p15, pumps, ent)
        fired = cap["fired"].mean()
        good = (cap["captured"] >= 0.5).mean()
        print(f"{name:<18}{fired:>12.1%}{good:>15.1%}{cap['captured'].median():>14.1%}{cap['upside_left'].median():>20.1%}")
        out_rows.append(dict(section="event_capture", name=name, fired_before_peak=fired, captured_half=good,
                             median_captured=cap["captured"].median(), median_upside_left=cap["upside_left"].median(),
                             n_pumps=len(pumps)))

    print("\nB. Forward return of ALL firings (deduped: first firing per market per 16 bars; liquid coins only),")
    print("   buy next open, sell h bars later at the open, net of costs. 'hit15' = reached +15% above fill within 6h.")
    horizons = [4, 16, 24, 96]
    for seg_name, a, b in [("IN-SAMPLE", None, in_end), ("OUT-OF-SAMPLE", oos_start, None)]:
        print(f"\n   --- {seg_name} ---")
        base_mask = eligible & p15["open"].notna()
        seg = lambda df: df.loc[a:b]
        ub, ub_hit, ub_n = forward_stats(p15, seg(base_mask), horizons, hz.FEE, hz.SLIPPAGE, "all bars")
        print(f"   unconditional (every liquid bar): n={ub_n}, hit15={ub_hit:.2%}; mean net "
              + ", ".join(f"{h}b {ub.loc[f'{h}bars','mean']:+.2%}" for h in horizons))
        for name, n, k in defs:
            ent, _ = surge_breakout(p15, n, k)
            sig = seg(dedup(ent & eligible, 16))
            st, hit, nn = forward_stats(p15, sig, horizons, hz.FEE, hz.SLIPPAGE, name)
            st2, _, _ = forward_stats(p15, sig, horizons, hz.FEE, hz.SLIPPAGE_STRESS, name)
            print(f"   {name:<16} n={nn:<5} hit15={hit:6.2%} | mean net "
                  + ", ".join(f"{h}b {st.loc[f'{h}bars','mean']:+.2%}" for h in horizons)
                  + " | median " + ", ".join(f"{h}b {st.loc[f'{h}bars','median']:+.2%}" for h in horizons)
                  + f" | win@24b {st.loc['24bars','win']:.0%} | stress mean@24b {st2.loc['24bars','mean']:+.2%}")
            out_rows.append(dict(section=f"event_forward_{seg_name}", name=name, n=nn, hit15=hit,
                                 **{f"mean_{h}b": st.loc[f"{h}bars", "mean"] for h in horizons},
                                 **{f"median_{h}b": st.loc[f"{h}bars", "median"] for h in horizons},
                                 stress_mean_24b=st2.loc["24bars", "mean"]))
    return out_rows


# --------------------------------------------------------------------------
# strategy grid / selection
# --------------------------------------------------------------------------

def run(p, ent, rank, *, trail, hold, liq, liq_window, cooldown, start=None, end=None,
        slippage=hz.SLIPPAGE):
    return hz.simulate(p, ent, None, rank=rank, max_positions=MAX_POS, fee=hz.FEE, slippage=slippage,
                       stop_loss=trail, trailing_stop=trail, max_hold_bars=hold,
                       min_liquidity_krw=liq, liq_window=liq_window, cooldown_bars=cooldown,
                       start=start, end=end)


def row(name, params, res):
    m = res.metrics
    return dict(name=name, params=params, ret=m["total_return"], maxdd=m["max_drawdown"], sharpe=m["sharpe"],
                trades=m["n_trades"], win=m["win_rate"], avg_trade=m["avg_trade"], pf=m["profit_factor"],
                exposure=m["exposure"])


def show(rows):
    df = pd.DataFrame(rows)
    f = df.copy()
    for c in ("ret", "maxdd", "win", "exposure"):
        f[c] = (f[c] * 100).map(lambda x: f"{x:+.1f}%")
    f["avg_trade"] = (f["avg_trade"] * 100).map(lambda x: f"{x:+.3f}%")
    f["sharpe"] = f["sharpe"].map(lambda x: f"{x:.2f}")
    f["pf"] = f["pf"].map(lambda x: f"{x:.2f}")
    print(f.drop(columns=["name"]).to_string(index=False))
    return df


def choose(df, min_trades):
    ok = df[df["trades"] >= min_trades]
    if ok.empty:
        ok = df
    return ok.sort_values("ret", ascending=False).index[0]


def oos_report(name, p, ent, rank, kw, oos_start):
    base = run(p, ent, rank, start=oos_start, **kw)
    stress = run(p, ent, rank, start=oos_start, slippage=hz.SLIPPAGE_STRESS, **kw)
    print(f"   OOS base   : {base.summary()}")
    print(f"   OOS stress : {stress.summary()}")
    if len(base.trades):
        t = base.trades
        by = t.groupby("market")["pnl_krw"].sum().sort_values()
        print(f"   OOS exit reasons: {t['reason'].value_counts().to_dict()}")
        print(f"   OOS pnl by market: worst {by.index[0][4:]} {by.iloc[0]:+,.0f}, best {by.index[-1][4:]} {by.iloc[-1]:+,.0f} KRW; "
              f"best single trade {t['ret'].max():+.1%}, median trade {t['ret'].median():+.2%}")
    return base, stress


def main():
    p15 = load_panels()
    p1h = resample_panels(p15, "1h")
    in15, out15 = hz.split_in_out(p15["close"].index)
    in1h, out1h = hz.split_in_out(p1h["close"].index)
    print(f"markets: {p15['close'].shape[1]}  15m bars: {len(p15['close'])}  1h bars: {len(p1h['close'])}")
    print(f"in-sample  : {in15[0]} -> {in15[-1]}")
    print(f"out-sample : {out15[0]} -> {out15[-1]}")

    csv_rows = event_study(p15, in15[-1], out15[0])

    results = {}
    n_tried = 0

    # ---------------- Variant A: 15m surge breakout ----------------
    print("\n" + "=" * 100)
    print("VARIANT A: 15m volume surge + N-bar high breakout; exit trailing stop x% (also initial stop) or 96 bars")
    print("=" * 100)
    kwA = dict(hold=96, liq=LIQ_15M, liq_window=96, cooldown=16)
    gridA = list(itertools.product([20, 96], [3, 5, 10], [0.03, 0.06]))
    rows = []
    for n, k, tr in gridA:
        ent, rk = surge_breakout(p15, n, k)
        rows.append(row("A", f"N={n} k={k} trail={tr:.0%}", run(p15, ent, rk, trail=tr, end=in15[-1], **kwA)))
    n_tried += len(gridA)
    print("in-sample grid (12 combinations):")
    dfA = show(rows)
    iA = choose(dfA, 30)
    nA, kA, trA = gridA[iA]
    print(f"-> chosen in-sample: {dfA.loc[iA, 'params']}")
    entA, rkA = surge_breakout(p15, nA, kA)
    results["A"] = (dfA.loc[iA], *oos_report("A", p15, entA, rkA, dict(trail=trA, **kwA), out15[0]),
                    f"N={nA} k={kA} trail={trA:.0%} hold=96 bars")

    # ---------------- Variant B: 1h surge breakout ----------------
    print("\n" + "=" * 100)
    print("VARIANT B: 1h volume surge + N-bar high breakout; exit trailing stop x% or 72 bars")
    print("=" * 100)
    kwB = dict(hold=72, liq=LIQ_1H, liq_window=24, cooldown=4)
    gridB = list(itertools.product([24, 72], [3, 5], [0.05, 0.10]))
    rows = []
    for n, k, tr in gridB:
        ent, rk = surge_breakout(p1h, n, k)
        rows.append(row("B", f"N={n} k={k} trail={tr:.0%}", run(p1h, ent, rk, trail=tr, end=in1h[-1], **kwB)))
    n_tried += len(gridB)
    print("in-sample grid (8 combinations):")
    dfB = show(rows)
    iB = choose(dfB, 20)
    nB, kB, trB = gridB[iB]
    print(f"-> chosen in-sample: {dfB.loc[iB, 'params']}")
    entB, rkB = surge_breakout(p1h, nB, kB)
    results["B"] = (dfB.loc[iB], *oos_report("B", p1h, entB, rkB, dict(trail=trB, **kwB), out1h[0]),
                    f"N={nB} k={kB} trail={trB:.0%} hold=72 bars")

    # ---------------- Variant C: 1h squeeze breakout ----------------
    print("\n" + "=" * 100)
    print("VARIANT C: 1h volatility-contraction (Bollinger squeeze) breakout; exit trailing stop x% or 72 bars")
    print("=" * 100)
    gridC = list(itertools.product([0.2, 0.35], [0, 2], [0.05, 0.10]))
    rows = []
    for q, k, tr in gridC:
        ent, rk = squeeze_breakout(p1h, q, k)
        rows.append(row("C", f"q={q} volk={k} trail={tr:.0%}", run(p1h, ent, rk, trail=tr, end=in1h[-1], **kwB)))
    n_tried += len(gridC)
    print("in-sample grid (8 combinations):")
    dfC = show(rows)
    iC = choose(dfC, 20)
    qC, kC, trC = gridC[iC]
    print(f"-> chosen in-sample: {dfC.loc[iC, 'params']}")
    entC, rkC = squeeze_breakout(p1h, qC, kC)
    results["C"] = (dfC.loc[iC], *oos_report("C", p1h, entC, rkC, dict(trail=trC, **kwB), out1h[0]),
                    f"q={qC} volk={kC} trail={trC:.0%} hold=72 bars")

    # ---------------- Variant D: A + BTC gate ----------------
    print("\n" + "=" * 100)
    print("VARIANT D: variant A's chosen setting, entries allowed only while BTC close > its G-bar mean (15m bars)")
    print("=" * 100)
    gridD = [96, 384]
    rows = []
    for g in gridD:
        ent = entA & btc_gate(p15, g).to_numpy()[:, None]
        rows.append(row("D", f"A[{dfA.loc[iA, 'params']}] gate={g}", run(p15, ent, rkA, trail=trA, end=in15[-1], **kwA)))
    n_tried += len(gridD)
    print("in-sample grid (2 combinations):")
    dfD = show(rows)
    iD = choose(dfD, 30)
    gD = gridD[iD]
    print(f"-> chosen in-sample: {dfD.loc[iD, 'params']}")
    entD = entA & btc_gate(p15, gD).to_numpy()[:, None]
    results["D"] = (dfD.loc[iD], *oos_report("D", p15, entD, rkA, dict(trail=trA, **kwA), out15[0]),
                    f"N={nA} k={kA} trail={trA:.0%} hold=96 bars gate={gD}")

    # ---------------- benchmarks & summary ----------------
    print("\n" + "=" * 100)
    print(f"SUMMARY  (parameter combinations tried in-sample: {n_tried})")
    print("=" * 100)
    bm = hz.benchmarks(p15, start=out15[0])
    bm_in = hz.benchmarks(p15, end=in15[-1])
    print(f"benchmarks OOS : BTC {bm['btc'].metrics['total_return']:+.1%} (maxDD {bm['btc'].metrics['max_drawdown']:.1%}), "
          f"equal-weight {bm['equal_weight'].metrics['total_return']:+.1%} "
          f"({bm['equal_weight'].metrics.get('n_markets')} coins), cash 0.0%")
    print(f"benchmarks IS  : BTC {bm_in['btc'].metrics['total_return']:+.1%}, "
          f"equal-weight {bm_in['equal_weight'].metrics['total_return']:+.1%} "
          f"({bm_in['equal_weight'].metrics.get('n_markets')} coins)")
    print(f"\n{'var':<4}{'params':<46}{'IS ret':>8}{'IS n':>6}{'OOS ret':>9}{'OOS DD':>8}{'OOS n':>7}"
          f"{'OOS win':>8}{'OOS avg':>9}{'OOS stress':>11}")
    for v, (isr, base, stress, ptxt) in results.items():
        m, s = base.metrics, stress.metrics
        print(f"{v:<4}{ptxt:<46}{isr['ret']:>+8.1%}{int(isr['trades']):>6}{m['total_return']:>+9.1%}"
              f"{m['max_drawdown']:>8.1%}{m['n_trades']:>7}{m['win_rate']:>8.0%}{m['avg_trade']:>+9.2%}"
              f"{s['total_return']:>+11.1%}")
        csv_rows.append(dict(section="variant", name=v, params=ptxt, is_ret=isr["ret"], is_trades=isr["trades"],
                             is_maxdd=isr["maxdd"], oos_ret=m["total_return"], oos_maxdd=m["max_drawdown"],
                             oos_trades=m["n_trades"], oos_win=m["win_rate"], oos_avg_trade=m["avg_trade"],
                             oos_pf=m["profit_factor"], oos_ret_stress=s["total_return"],
                             oos_btc=bm["btc"].metrics["total_return"],
                             oos_equal_weight=bm["equal_weight"].metrics["total_return"]))
    for d, tag in ((dfA, "A"), (dfB, "B"), (dfC, "C"), (dfD, "D")):
        for _, r in d.iterrows():
            csv_rows.append(dict(section="in_sample_grid", name=tag, params=r["params"], is_ret=r["ret"],
                                 is_trades=r["trades"], is_maxdd=r["maxdd"]))
    out = HERE / "cand_intraday_breakout_results.csv"
    pd.DataFrame(csv_rows).to_csv(out, index=False)
    print(f"\nwrote {out}")


if __name__ == "__main__":
    main()
