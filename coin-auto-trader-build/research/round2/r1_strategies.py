#!/usr/bin/env python3
"""Round 2 / direction 1: low-frequency trend + risk management on daily bars.

All rules and grids below were fixed BEFORE any of them was run (pre-registered).
Every fn(panels, **params) returns target weights [time x market] in 0..1; row t
uses data up to bar t's close only (rolling windows, no centring, no shift(-k));
wf/harness execute at bar t+1's open.

  R1_dual_trend  : 50% sleeve each in KRW-BTC and KRW-ETH; a sleeve is invested
                   when that coin's close > its own SMA(N), else cash.
                   grid N in (20, 30, 50, 75, 100, 150, 200)            -> 7
  R1_voltarget   : KRW-BTC only while close > SMA(N); size = min(1, tv / realised
                   vol), realised vol = std of daily log returns over L days x
                   sqrt(365); size floored to steps of 0.25 (so a position is not
                   re-traded every day for tiny changes).
                   grid N in (30, 50, 100) x tv in (0.4, 0.6, 0.8), L = 20 -> 9
  R1_ma_vote     : KRW-BTC weight = share of the three trend votes
                   close > SMA(N), close > SMA(2N), close > SMA(4N)  (0, 1/3, 2/3, 1).
                   grid N in (10, 15, 20, 30, 40, 50)                    -> 6
  R1_band_scale  : staged entry/exit around SMA(N) of KRW-BTC:
                   close < SMA -> 0; 0 <= close/SMA - 1 < b -> 0.5; >= b -> 1.0.
                   grid N in (30, 50, 100) x b in (0.03, 0.06, 0.10)    -> 9
  R1_dual_vote   : 50% sleeve each in BTC and ETH, each sleeve scaled by its own
                   3-length vote (N, 2N, 4N) as in R1_ma_vote.
                   grid N in (10, 20, 30, 50)                            -> 4
"""
from __future__ import annotations

import numpy as np
import pandas as pd

BTC, ETH = "KRW-BTC", "KRW-ETH"


def _sma(c: pd.Series, n: int) -> pd.Series:
    n = int(n)
    return c.rolling(n, min_periods=n).mean()


def _above(c: pd.Series, n: int) -> pd.Series:
    # NaN SMA (warm-up) -> comparison False -> 0
    return (c > _sma(c, n)).astype(float)


def _vote(c: pd.Series, N: int) -> pd.Series:
    N = int(N)
    return (_above(c, N) + _above(c, 2 * N) + _above(c, 4 * N)) / 3.0


def dual_trend(panels, N):
    cl = panels["close"]
    return pd.DataFrame({BTC: 0.5 * _above(cl[BTC], N), ETH: 0.5 * _above(cl[ETH], N)}, index=cl.index)


def vol_target(panels, N, tv, L=20):
    c = panels["close"][BTC]
    L = int(L)
    vol = np.log(c).diff().rolling(L, min_periods=L).std() * np.sqrt(365.0)
    size = (float(tv) / vol).clip(upper=1.0).fillna(0.0)
    size = np.floor(size * 4.0 + 1e-9) / 4.0
    return pd.DataFrame({BTC: _above(c, N) * size}, index=c.index)


def ma_vote(panels, N):
    c = panels["close"][BTC]
    return pd.DataFrame({BTC: _vote(c, N)}, index=c.index)


def band_scale(panels, N, b):
    c = panels["close"][BTC]
    dev = c / _sma(c, N) - 1.0
    w = pd.Series(0.0, index=c.index)
    w[dev >= 0] = 0.5
    w[dev >= float(b)] = 1.0
    return pd.DataFrame({BTC: w}, index=c.index)


def dual_vote(panels, N):
    cl = panels["close"]
    return pd.DataFrame({BTC: 0.5 * _vote(cl[BTC], N), ETH: 0.5 * _vote(cl[ETH], N)}, index=cl.index)


# name, fn, grid, markets, family  (order = run order, fixed in advance)
SPECS = [
    ("R1_dual_trend", dual_trend, [dict(N=n) for n in (20, 30, 50, 75, 100, 150, 200)], [BTC, ETH]),
    ("R1_voltarget", vol_target, [dict(N=n, tv=tv, L=20) for n in (30, 50, 100) for tv in (0.4, 0.6, 0.8)], [BTC]),
    ("R1_ma_vote", ma_vote, [dict(N=n) for n in (10, 15, 20, 30, 40, 50)], [BTC]),
    ("R1_band_scale", band_scale, [dict(N=n, b=b) for n in (30, 50, 100) for b in (0.03, 0.06, 0.10)], [BTC]),
    ("R1_dual_vote", dual_vote, [dict(N=n) for n in (10, 20, 30, 50)], [BTC, ETH]),
]

RULES = {
    "R1_dual_trend": "50% BTC if BTC close > SMA(N) + 50% ETH if ETH close > SMA(N), else cash; N in {20,30,50,75,100,150,200}",
    "R1_voltarget": "BTC while close > SMA(N), size = floor4(min(1, tv / 20d realised vol)); N in {30,50,100}, tv in {0.4,0.6,0.8}",
    "R1_ma_vote": "BTC weight = share of {close>SMA(N), close>SMA(2N), close>SMA(4N)}; N in {10,15,20,30,40,50}",
    "R1_band_scale": "BTC 0 below SMA(N), 0.5 if 0..b above, 1.0 if >= b above; N in {30,50,100}, b in {3%,6%,10%}",
    "R1_dual_vote": "50% BTC sleeve x BTC 3-length vote + 50% ETH sleeve x ETH vote (N,2N,4N); N in {10,20,30,50}",
}
