#!/usr/bin/env python3
"""Round 2 / direction 2: point-in-time liquid-universe rotation and regime
filters on daily bars (Upbit KRW spot, long only).

Why this direction (from the round-1 review, verify_r1.json):
  - R1_dual_vote's pass depended on the hand-picked ETH sleeve (ETH ranked 1st
    of 11 BTC+X pairs)  -> here the coins are chosen POINT-IN-TIME by trailing
    traded value (top-U KRW markets by 30-day mean value_krw at bar t), never
    by name.
  - Significance was too weak after the multiple-testing correction -> try
    diversification across many coins (time-series trend per coin, breadth) and
    cross-sectional momentum, which are different return sources from a single
    BTC filter.
  - High turnover sensitivity -> coin selection changes only once a week.

All rules and grids below were fixed BEFORE any of them was run (pre-registered).
Every fn(panels, **params) returns target weights [time x market] in 0..1; row t
uses data up to bar t's close only (rolling windows, shift(+k) only, calendar
weekday for the weekly schedule); wf/harness execute at bar t+1's open.

Common pieces
  universe(U)   : at bar t, the U markets with the largest 30-day mean daily
                  traded value (value_krw, 30 full days required) among markets
                  that have a candle at t. Pegged assets excluded (PEGGED).
  weekly        : selection rows are recomputed only on Sunday (UTC) bars and
                  held (forward-filled) until the next Sunday -> fills on Monday
                  open. Daily gates (trend filters) still act every day.
  BTC gate F    : KRW-BTC close > SMA(F) of KRW-BTC (F = 50 is the value the live
                  bot uses; it was chosen by the earlier study on 2023-08..2025-08,
                  i.e. it is NOT clean out of sample; criterion 5 perturbs it).

  R2_rot_btc    : weekly, among universe(U=20): coins with L-day return > 0,
                  top K by L-day return, 1/K each (empty slots = cash);
                  everything to cash on days the BTC gate (F=50) is off.
                  grid L in (14, 30, 60, 90) x K in (1, 3, 5)              -> 12
  R2_tsmom_basket : weekly members = universe(U); each member is held at 1/U
                  on days its own close > its own SMA(N) (daily check), else
                  that slot is cash. No BTC gate.
                  grid U in (5, 10, 20) x N in (20, 30, 50, 100)           -> 12
  R2_breadth    : breadth = share of universe(20) members (weekly) whose close
                  > own SMA(F) (daily). When breadth > th hold the weekly top-M
                  liquidity basket at 1/M each, else cash. No BTC gate.
                  grid F in (20, 50, 100) x th in (0.4, 0.6) x M in (3, 10) -> 12
  R2_core_sat   : on days the BTC gate (F=50) is on: c in KRW-BTC (core) plus
                  (1-c)/K in each of the top K non-BTC coins of universe(20) by
                  L-day return (return > 0 required; weekly); otherwise cash.
                  grid L in (30, 60, 90) x K in (3, 5) x c in (0.5, 0.7)   -> 12
"""
from __future__ import annotations

import numpy as np
import pandas as pd

BTC = "KRW-BTC"
LIQ_WIN = 30
# stablecoins / fiat- or gold-pegged tokens: not trend assets, excluded from every universe
PEGGED = {"KRW-USDT", "KRW-USDC", "KRW-USD1", "KRW-USDE", "KRW-USDG", "KRW-USDS", "KRW-PYUSD",
          "KRW-RLUSD", "KRW-EURC", "KRW-JPYC", "KRW-XAUT"}


def _sma(x, n: int):
    n = int(n)
    return x.rolling(n, min_periods=n).mean()


def _above(x, n: int):
    # NaN SMA (warm-up / missing candles) -> comparison False -> 0
    return (x > _sma(x, n)).astype(float)


def _cols(panels):
    return [c for c in panels["close"].columns if c not in PEGGED]


def universe(panels, U: int) -> pd.DataFrame:
    """bool [time x market]: top-U by trailing 30-day mean traded value at bar t."""
    cols = _cols(panels)
    cl, v = panels["close"][cols], panels["value_krw"][cols]
    liq = v.rolling(LIQ_WIN, min_periods=LIQ_WIN).mean().where(cl.notna())
    rk = liq.rank(axis=1, ascending=False, method="first")
    return rk <= int(U)


def weekly(df: pd.DataFrame) -> pd.DataFrame:
    """keep Sunday (UTC) rows, forward-fill them; days before the first Sunday -> 0."""
    out = df.astype(float).fillna(0.0)
    out[~(out.index.dayofweek == 6)] = np.nan
    return out.ffill().fillna(0.0)


def _top_momentum(panels, uni: pd.DataFrame, L: int, K: int, exclude=()) -> pd.DataFrame:
    cols = list(uni.columns)
    cl = panels["close"][cols]
    mom = cl / cl.shift(int(L)) - 1.0
    elig = uni & (mom > 0)
    if exclude:
        elig[[c for c in exclude if c in elig.columns]] = False
    rk = mom.where(elig).rank(axis=1, ascending=False, method="first")
    return (rk <= int(K)).astype(float)


def rot_btc(panels, L, K, F=50, U=20):
    sel = weekly(_top_momentum(panels, universe(panels, U), L, K)) / int(K)
    gate = _above(panels["close"][BTC], F)
    return sel.mul(gate, axis=0)


def tsmom_basket(panels, U, N):
    mem = weekly(universe(panels, U))
    cl = panels["close"][list(mem.columns)]
    return mem * _above(cl, N) / int(U)


def breadth(panels, F, th, M, U=20):
    mem = weekly(universe(panels, U))
    cl = panels["close"][list(mem.columns)]
    n = mem.sum(axis=1)
    b = (mem * _above(cl, F)).sum(axis=1) / n.where(n > 0)
    gate = (b > float(th)).astype(float)                   # NaN breadth -> False
    basket = weekly(universe(panels, M)) / int(M)
    return basket.mul(gate, axis=0)


def core_sat(panels, L, K, c, F=50, U=20):
    c = float(min(max(c, 0.0), 1.0))
    sat = weekly(_top_momentum(panels, universe(panels, U), L, K, exclude=(BTC,))) * (1.0 - c) / int(K)
    w = sat.copy()
    w[BTC] = w[BTC] + c if BTC in w.columns else c
    gate = _above(panels["close"][BTC], F)
    return w.mul(gate, axis=0)


# name, fn, grid  (order = run order, fixed in advance); markets = all (point-in-time universe)
SPECS = [
    ("R2_rot_btc", rot_btc, [dict(L=L, K=K, F=50, U=20) for L in (14, 30, 60, 90) for K in (1, 3, 5)]),
    ("R2_tsmom_basket", tsmom_basket, [dict(U=U, N=N) for U in (5, 10, 20) for N in (20, 30, 50, 100)]),
    ("R2_breadth", breadth, [dict(F=F, th=th, M=M, U=20) for F in (20, 50, 100) for th in (0.4, 0.6)
                             for M in (3, 10)]),
    ("R2_core_sat", core_sat, [dict(L=L, K=K, c=c, F=50, U=20) for L in (30, 60, 90) for K in (3, 5)
                               for c in (0.5, 0.7)]),
]

RULES = {
    "R2_rot_btc": "weekly top-K of point-in-time top-20 liquid coins by L-day return (>0), 1/K each; "
                  "cash when BTC close <= SMA(50); L in {14,30,60,90}, K in {1,3,5}",
    "R2_tsmom_basket": "weekly top-U liquid coins, each held at 1/U while its close > own SMA(N); "
                       "U in {5,10,20}, N in {20,30,50,100}",
    "R2_breadth": "hold weekly top-M liquidity basket (1/M) when share of top-20 liquid coins above own "
                  "SMA(F) > th, else cash; F in {20,50,100}, th in {0.4,0.6}, M in {3,10}",
    "R2_core_sat": "when BTC close > SMA(50): c in BTC + (1-c)/K in each of top-K non-BTC liquid coins by "
                   "L-day return (>0, weekly), else cash; L in {30,60,90}, K in {3,5}, c in {0.5,0.7}",
}
