#!/usr/bin/env python3
"""Round 3 (last round): loss-minimisation style holdings, compared with the
same 7 pre-registered criteria.

Why this direction (from the round-1/round-2 reviews, verify_r1.json and
verify_r2.json):
  - Nothing survived. The BTC trend filter (BTC close > SMA) kept criteria
    1,2,3,5,6,7 in every robustness variant but failed criterion 4 (multiple
    testing) once the trial count grew; alt-coin rotation/baskets made things
    worse (the satellite part of R2_core_sat lost money on its own).
  - So this round does NOT try to raise return. It tests simple rules whose aim
    is to cut losses (cash buffer, staged/DCA-style entry, averaging over
    several trend lengths instead of tuning one), with as few new parameters as
    possible. Where a trend length is needed it is fixed at N = 50 (the value
    the live bot already uses; NOT clean out of sample, it was picked by the
    earlier study on 2023-08..2025-08). N is still put in the parameter dict so
    that criterion 5 perturbs it (x0.5 .. x1.5).

All rules and grids below were fixed BEFORE any of them was run (pre-registered).
Every fn(panels, **params) returns target weights [time x market] in 0..1; row t
uses data up to bar t's close only (trailing rolling windows, a forward-only
state loop, calendar weekday / month of bar t); wf/harness execute at bar t+1's
open with fee 0.05% + slippage per side.

  R3_static_mix : constant w in KRW-BTC, rest cash, re-balanced back to w on the
                  first daily bar of every calendar month (no timing at all).
                  The pure "cash-buffer BTC holding" reference.
                  grid w in (0.3, 0.5, 0.7)                               -> 3
  R3_cash_floor : always keep a floor b in KRW-BTC; the remaining 1-b is held
                  only while BTC close > SMA(N). ("cash-ratio controlled BTC
                  holding": never fully out, never fully in during downtrends.)
                  Re-balanced to target when the trend state flips and on the
                  first bar of every month.
                  grid N = 50 fixed, b in (0.2, 0.35, 0.5)                -> 3
  R3_dca_trend  : DCA-style staged entry with a trend filter. Position level L
                  (fraction of equity in KRW-BTC) starts at 0. On every Sunday
                  (UTC) bar with BTC close > SMA(N): L = min(1, L + 1/K)
                  (one equal instalment per week, K weeks to full).
                  mode "exit" : on any bar with close <= SMA(N), L = 0 (sell
                                all; the ramp restarts on the next Sunday above).
                  mode "pause": below SMA(N) only the weekly buying stops; the
                                position is kept (classic "buy only in uptrend"
                                DCA; with fixed capital it ends fully invested).
                  grid N = 50 fixed, K in (4, 13, 26) x mode in (exit, pause) -> 6
  R3_btc_ens    : parameter-free average of trend filters: KRW-BTC weight =
                  share of L in (20, 50, 100, 200) with close > SMA(round(s*L)).
                  s = 1.0 is the only grid point (no selection); s exists only so
                  that criterion 5 scales all four lengths together.
                  grid s = 1.0                                            -> 1
  R3_dual_ens   : same ensemble on two sleeves: 0.5 x BTC ensemble weight in
                  KRW-BTC + 0.5 x ETH ensemble weight in KRW-ETH (combination of
                  the elements that held up best in round 1: two-sleeve BTC/ETH
                  and averaged trend votes). CAVEAT: ETH was the best of 11
                  BTC+X pairs in verify_r1 -> coin-choice bias is NOT removed.
                  grid s = 1.0                                            -> 1
"""
from __future__ import annotations

import numpy as np
import pandas as pd

BTC, ETH = "KRW-BTC", "KRW-ETH"
ENS_LENGTHS = (20, 50, 100, 200)


def _sma(c: pd.Series, n: int) -> pd.Series:
    n = max(1, int(n))
    return c.rolling(n, min_periods=n).mean()


def _above(c: pd.Series, n: int) -> pd.Series:
    # NaN SMA (warm-up) -> comparison False -> 0
    return (c > _sma(c, n)).astype(float)


def _month_toggle(index: pd.DatetimeIndex) -> np.ndarray:
    """1e-9 on odd months, 0 on even months: makes the first bar of each month
    differ from the previous row so wf (rebalance='changes') re-balances the
    drift back to target there. The 1e-9 itself is economically nil."""
    m = index.year * 12 + index.month
    return np.where(m % 2 == 1, 1e-9, 0.0)


def static_mix(panels, w):
    idx = panels["close"].index
    return pd.DataFrame({BTC: float(w) + _month_toggle(idx)}, index=idx)


def cash_floor(panels, N, b):
    c = panels["close"][BTC]
    b = float(min(max(b, 0.0), 1.0))
    w = b + (1.0 - b) * _above(c, N)
    w = w.where(c.notna(), 0.0)
    return pd.DataFrame({BTC: w.to_numpy() + _month_toggle(c.index)}, index=c.index)


def dca_trend(panels, N, K, mode):
    c = panels["close"][BTC]
    up = (c > _sma(c, N)).to_numpy()
    sunday = (c.index.dayofweek == 6)
    valid = c.notna().to_numpy()
    step = 1.0 / max(1, int(K))
    L, out = 0.0, np.zeros(len(c))
    for t in range(len(c)):
        if valid[t]:
            if up[t]:
                if sunday[t]:
                    L = min(1.0, L + step)
            elif mode == "exit":
                L = 0.0
            elif mode != "pause":
                raise ValueError(mode)
        out[t] = L
    return pd.DataFrame({BTC: np.round(out, 12)}, index=c.index)


def _ens(c: pd.Series, s: float) -> pd.Series:
    lens = [max(2, int(round(float(s) * L))) for L in ENS_LENGTHS]
    return sum(_above(c, n) for n in lens) / len(lens)


def btc_ens(panels, s):
    c = panels["close"][BTC]
    return pd.DataFrame({BTC: _ens(c, s)}, index=c.index)


def dual_ens(panels, s):
    cl = panels["close"]
    return pd.DataFrame({BTC: 0.5 * _ens(cl[BTC], s), ETH: 0.5 * _ens(cl[ETH], s)}, index=cl.index)


# name, fn, grid, markets
SPECS = [
    ("R3_static_mix", static_mix, [dict(w=w) for w in (0.3, 0.5, 0.7)], [BTC]),
    ("R3_cash_floor", cash_floor, [dict(N=50, b=b) for b in (0.2, 0.35, 0.5)], [BTC]),
    ("R3_dca_trend", dca_trend, [dict(N=50, K=k, mode=m) for m in ("exit", "pause") for k in (4, 13, 26)], [BTC]),
    ("R3_btc_ens", btc_ens, [dict(s=1.0)], [BTC]),
    ("R3_dual_ens", dual_ens, [dict(s=1.0)], [BTC, ETH]),
]

RULES = {
    "R3_static_mix": "KRW-BTC 비중 w 고정, 나머지 현금, 매달 첫 봉에 w로 재조정(타이밍 없음). w in {0.3,0.5,0.7}",
    "R3_cash_floor": "KRW-BTC 최소 b 상시 보유 + BTC 종가 > SMA(50)일 때만 나머지 1-b 추가, 매달 첫 봉 재조정. b in {0.2,0.35,0.5}",
    "R3_dca_trend": "매주 일요일 BTC 종가 > SMA(50)이면 1/K씩 BTC 적립(최대 100%). exit: SMA 아래로 내려가면 전량 매도 / "
                    "pause: SMA 아래에선 매수만 멈추고 보유 유지. K in {4,13,26}주 x mode in {exit,pause}",
    "R3_btc_ens": "BTC 비중 = BTC 종가가 SMA(20), SMA(50), SMA(100), SMA(200) 중 몇 개 위에 있는지의 비율(0/0.25/.../1). 격자 없음",
    "R3_dual_ens": "BTC 절반 x BTC 4개 평균선 투표 비율 + ETH 절반 x ETH 4개 평균선 투표 비율. 격자 없음(ETH 선택 편향 남음)",
}
