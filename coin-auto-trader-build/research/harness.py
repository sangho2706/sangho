"""
Shared backtest harness for Upbit KRW spot research (long-only, no leverage).

RULES EVERY USER OF THIS MODULE MUST FOLLOW
-------------------------------------------
1. Signals at bar t may use data up to and including bar t's CLOSE.
   The simulator fills the resulting order at bar t+1's OPEN. Never earlier.
2. Parameters may ONLY be chosen on the in-sample window (first 65% of time,
   see split_in_out). The out-of-sample window (last 35%) is looked at once,
   with parameters frozen. Tuning on out-of-sample data invalidates the result.
3. Known biases of the data set (state them in every report):
   - survivorship: only currently listed KRW markets are in the data;
   - the 15-minute universe was picked by TODAY's 24h turnover (look-ahead in
     universe selection) - coins that are hot now are over-represented.

Costs: every fill pays `fee` (Upbit KRW market 0.05% per side) plus `slippage`
(base 0.05% per side, sensitivity 0.15%). Round trip base = ~0.20%.

Pure pandas / numpy. Python 3.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple

import numpy as np
import pandas as pd

DATA_DIR = Path(os.environ.get(
    "UPBIT_DATA_DIR", "/tmp/claude-0/s/949277283019/scratchpad/data"))

FEE = 0.0005            # Upbit KRW market, per side
SLIPPAGE = 0.0005       # base-case assumption, per side (large caps)
SLIPPAGE_STRESS = 0.0015
INITIAL_CAPITAL = 1_000_000.0
FIELDS = ("open", "high", "low", "close", "value_krw")


# --------------------------------------------------------------------------
# Data loading
# --------------------------------------------------------------------------

def _load_one(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    df = (df.drop_duplicates("ts", keep="last").sort_values("ts").set_index("ts"))
    df = df[["open", "high", "low", "close", "volume", "value_krw"]].astype(float)
    return df[df["close"] > 0]


def _load_dir(sub: str, min_rows: int = 0, markets: Optional[Iterable[str]] = None,
              data_dir: Optional[Path] = None) -> Dict[str, pd.DataFrame]:
    d = Path(data_dir or DATA_DIR) / sub
    want = set(markets) if markets is not None else None
    out = {}
    for p in sorted(d.glob("KRW-*.csv.gz")):
        m = p.name[:-len(".csv.gz")]
        if want is not None and m not in want:
            continue
        try:
            df = _load_one(p)
        except Exception:
            continue
        if len(df) >= max(min_rows, 1):
            out[m] = df
    return out


def load_daily(min_days: int = 0, markets: Optional[Iterable[str]] = None,
               data_dir: Optional[Path] = None) -> Dict[str, pd.DataFrame]:
    """dict market -> daily OHLCV DataFrame (UTC DatetimeIndex, sorted, deduped).
    Markets with fewer than `min_days` candles are dropped."""
    return _load_dir("d1", min_days, markets, data_dir)


def load_m15(min_bars: int = 0, markets: Optional[Iterable[str]] = None,
             data_dir: Optional[Path] = None, align_start: bool = True
             ) -> Dict[str, pd.DataFrame]:
    """dict market -> 15-minute OHLCV DataFrame (UTC DatetimeIndex, sorted,
    deduped). Intervals with no trades have NO row (they become NaN in panels).

    The download fetched a fixed NUMBER of candles per market, so thinly traded
    coins reach further back in time than KRW-BTC. With align_start=True (the
    default) every market is cut to start at KRW-BTC's first candle, giving one
    common ~180-day window. `min_bars` is applied after the cut."""
    out = _load_dir("m15", 0, None, data_dir)
    if align_start and "KRW-BTC" in out:
        t0 = out["KRW-BTC"].index[0]
        out = {m: df[df.index >= t0] for m, df in out.items()}
    want = set(markets) if markets is not None else None
    return {m: df for m, df in out.items()
            if len(df) >= max(min_bars, 1) and (want is None or m in want)}


def build_panels(data: Dict[str, pd.DataFrame], freq: Optional[str] = None,
                 fields: Iterable[str] = FIELDS) -> Dict[str, pd.DataFrame]:
    """Aligned wide panels: dict field -> DataFrame[time x market], NaN where a
    candle is missing. If `freq` is given ('1D', '15min') the index is the
    complete regular grid from first to last timestamp; otherwise it is the
    union of the timestamps that exist."""
    if not data:
        raise ValueError("no data")
    idx = None
    for df in data.values():
        idx = df.index if idx is None else idx.union(df.index)
    if freq is not None:
        idx = pd.date_range(idx[0], idx[-1], freq=freq, tz="UTC")
    return {f: pd.DataFrame({m: df[f] for m, df in data.items()}).reindex(idx)
            for f in fields}


def slice_panels(panels: Dict[str, pd.DataFrame], start=None, end=None,
                 markets: Optional[Iterable[str]] = None) -> Dict[str, pd.DataFrame]:
    """Cut every panel to [start, end] (inclusive) and/or a subset of markets."""
    out = {}
    for k, v in panels.items():
        v = v.loc[start:end]
        if markets is not None:
            v = v[list(markets)]
        out[k] = v
    return out


def trailing_liquidity(value_krw: pd.DataFrame, window: int = 20) -> pd.DataFrame:
    """Trailing mean KRW turnover over the last `window` bars INCLUDING bar t
    (known at bar t's close, so usable for an order filled at t+1 open).
    Missing candles after a market's first candle count as zero turnover;
    bars before the first candle (and the first window-1 bars) are NaN."""
    started = value_krw.notna().cummax()
    v = value_krw.fillna(0.0).where(started)
    return v.rolling(window, min_periods=window).mean()


def split_in_out(index: pd.Index, frac: float = 0.65
                 ) -> Tuple[pd.Index, pd.Index]:
    """Split a time index: in-sample = first `frac` of the TIME SPAN,
    out-of-sample = the rest. Returns (in_index, out_index).

    Parameters may only be chosen using in_index. Compute indicators on the full
    history (so they are warmed up) and pass start=out_index[0] to simulate()
    for the one-shot out-of-sample evaluation."""
    index = pd.DatetimeIndex(index).sort_values()
    cut = index[0] + (index[-1] - index[0]) * frac
    return index[index <= cut], index[index > cut]


# --------------------------------------------------------------------------
# Results / metrics
# --------------------------------------------------------------------------

TRADE_COLS = ["market", "entry_time", "entry_price", "exit_time", "exit_price",
              "cost_krw", "proceeds_krw", "pnl_krw", "ret", "bars_held", "reason"]


def _periods_per_year(index: pd.DatetimeIndex) -> float:
    if len(index) < 2:
        return 365.0
    step = pd.Series(index).diff().median()
    return pd.Timedelta(days=365) / step


def compute_metrics(equity: pd.Series, trades: Optional[pd.DataFrame] = None,
                    invested_frac: Optional[pd.Series] = None,
                    initial_capital: Optional[float] = None) -> dict:
    """Metrics from an equity curve (indexed by bar time, value at bar close).

    total_return, cagr (calendar time, 365d year), max_drawdown (negative
    fraction, bar closes), sharpe (DAILY UTC equity returns, mean/std*sqrt(365),
    risk-free 0; if the curve is shorter than 3 days, bar returns annualized by
    bars/year), n_trades, win_rate, avg_win, avg_loss (per-trade net return
    fractions), profit_factor (gross KRW win / gross KRW loss), exposure
    (fraction of bars with any position), avg_invested (mean fraction of equity
    in coins)."""
    equity = equity.dropna()
    init = float(initial_capital if initial_capital is not None else equity.iloc[0])
    final = float(equity.iloc[-1])
    days = max((equity.index[-1] - equity.index[0]) / pd.Timedelta(days=1), 1e-9)
    total = final / init - 1
    cagr = (final / init) ** (365.0 / days) - 1 if final > 0 else -1.0
    curve = pd.concat([pd.Series([init]), equity.reset_index(drop=True)])
    dd = float((curve / curve.cummax() - 1).min())
    daily = equity.resample("1D").last().dropna()
    if len(daily) >= 4:
        r = daily.pct_change().dropna()
        ann = 365.0
    else:
        r = equity.pct_change().dropna()
        ann = _periods_per_year(equity.index)
    sharpe = float(r.mean() / r.std() * np.sqrt(ann)) if len(r) > 1 and r.std() > 0 else 0.0
    m = {"total_return": total, "cagr": cagr, "max_drawdown": dd, "sharpe": sharpe,
         "sharpe_annualization": "daily returns x sqrt(365), rf=0",
         "final_equity": final, "days": days}
    if trades is not None:
        n = len(trades)
        wins = trades[trades["pnl_krw"] > 0] if n else trades
        losses = trades[trades["pnl_krw"] <= 0] if n else trades
        gl = -losses["pnl_krw"].sum() if n else 0.0
        m.update({
            "n_trades": n,
            "win_rate": len(wins) / n if n else float("nan"),
            "avg_win": float(wins["ret"].mean()) if len(wins) else 0.0,
            "avg_loss": float(losses["ret"].mean()) if len(losses) else 0.0,
            "avg_trade": float(trades["ret"].mean()) if n else 0.0,
            "profit_factor": float(wins["pnl_krw"].sum() / gl) if gl > 0 else float("inf") if len(wins) else float("nan"),
        })
    if invested_frac is not None:
        m["exposure"] = float((invested_frac > 0).mean())
        m["avg_invested"] = float(invested_frac.mean())
    return m


@dataclass
class Result:
    equity: pd.Series                 # portfolio value at each bar close
    trades: pd.DataFrame              # one row per closed round trip (TRADE_COLS)
    invested: pd.Series               # fraction of equity held in coins per bar
    metrics: dict = field(default_factory=dict)

    def summary(self) -> str:
        m = self.metrics
        return ("ret {total_return:+.1%} | CAGR {cagr:+.1%} | maxDD {max_drawdown:.1%} | "
                "Sharpe {sharpe:.2f} | trades {n_trades} | win {win_rate:.0%} | "
                "avgW {avg_win:+.2%} avgL {avg_loss:+.2%} | PF {profit_factor:.2f} | "
                "exposure {exposure:.0%}").format(**m)


def _np(panels, key, index, columns):
    return panels[key].reindex(index=index, columns=columns).to_numpy(dtype=float)


def _sig(df, index, columns, dtype):
    if df is None:
        return None
    a = df.reindex(index=index, columns=columns)
    if dtype is bool:
        return a.fillna(False).to_numpy(dtype=bool)
    return a.to_numpy(dtype=float)


# --------------------------------------------------------------------------
# Signal-driven simulator (entries / exits / stops)
# --------------------------------------------------------------------------

def simulate(panels: Dict[str, pd.DataFrame],
             entries: pd.DataFrame,
             exits: Optional[pd.DataFrame] = None,
             *,
             rank: Optional[pd.DataFrame] = None,
             weights: Optional[pd.DataFrame] = None,
             max_positions: int = 5,
             fee: float = FEE,
             slippage: float = SLIPPAGE,
             stop_loss: Optional[float] = None,
             trailing_stop: Optional[float] = None,
             trail_activate: float = 0.0,
             take_profit: Optional[float] = None,
             max_hold_bars: Optional[int] = None,
             min_liquidity_krw: Optional[float] = None,
             liq_window: int = 20,
             cooldown_bars: int = 0,
             initial_capital: float = INITIAL_CAPITAL,
             start=None, end=None) -> Result:
    """Long-only portfolio simulation, signal at bar t close -> fill at t+1 open.

    panels   : dict from build_panels (needs open/high/low/close; value_krw if
               min_liquidity_krw is used).
    entries  : bool DataFrame[time x market]; True at bar t = buy at t+1 open.
    exits    : bool DataFrame; True at bar t = sell at t+1 open (optional).
    rank     : float DataFrame; when there are more entry candidates than free
               slots, higher rank at bar t wins (default: column order).
    weights  : float DataFrame; fraction of equity to put into a position
               entered from the signal at bar t. Default = 1/max_positions
               (equal weight). Always capped by available cash; no leverage.
    max_positions : max concurrent positions.
    fee, slippage : per side, applied to EVERY fill
               (buy price = px*(1+slippage), sell price = px*(1-slippage),
               fee charged on the traded notional).
    stop_loss     : e.g. 0.05 = exit when price <= entry_fill*(1-0.05).
    trailing_stop : e.g. 0.03 = exit when price <= high_water*(1-0.03), active
               once high_water >= entry_fill*(1+trail_activate). The high water
               used inside bar t is the one known at the END of bar t-1
               (bar t's own high only counts from bar t+1 on).
    take_profit   : e.g. 0.10 = limit exit at entry_fill*(1+0.10).
    max_hold_bars : after this many bars in the position, sell at next open.
    Intrabar rules (conservative): stops are checked before targets, so if both
    could be hit in one bar the stop is assumed first. A bar that OPENS below
    the stop fills at the open (not the stop price). A target is filled at the
    target price even if the bar gaps above it. Stops/targets are active from
    the entry bar itself.
    min_liquidity_krw : entry allowed only if trailing mean value_krw over
               `liq_window` bars up to and including the signal bar is >= this.
    cooldown_bars : after any exit, ignore entry signals of that market for
               this many bars.
    start, end : restrict the simulated window (signals before `start` are
               ignored; the first possible fill is the 2nd bar of the window).
    Missing candles: an entry whose fill bar has no candle is cancelled; an exit
    waits for the next existing candle; positions are marked at the last known
    close. Positions still open at the last bar are liquidated at that bar's
    CLOSE with costs (reason 'end_of_data') so final equity is realizable.
    """
    close_df = panels["close"].loc[start:end]
    index, cols = close_df.index, close_df.columns
    T, N = close_df.shape
    O = _np(panels, "open", index, cols)
    H = _np(panels, "high", index, cols)
    L = _np(panels, "low", index, cols)
    C = close_df.to_numpy(dtype=float)
    E = _sig(entries, index, cols, bool)
    X = _sig(exits, index, cols, bool)
    R = _sig(rank, index, cols, float)
    W = _sig(weights, index, cols, float)
    if min_liquidity_krw is not None:
        # computed on the FULL history so the window start has warmed-up values
        liq = trailing_liquidity(panels["value_krw"], liq_window)
        LIQ = liq.reindex(index=index, columns=cols).to_numpy(dtype=float) >= min_liquidity_krw
    else:
        LIQ = None

    cash = float(initial_capital)
    units = np.zeros(N)
    entry_px = np.zeros(N)       # fill price incl. slippage
    cost = np.zeros(N)           # KRW spent incl. fee
    hw = np.zeros(N)             # high water (through previous bar)
    ebar = np.full(N, -1)
    last_px = np.full(N, np.nan)  # last known close
    cool_until = np.full(N, -1)
    held = np.zeros(N, dtype=bool)
    pend_exit: Dict[int, str] = {}
    pend_entry: list = []        # [(market idx, weight)]
    trades = []
    eq = np.empty(T)
    inv = np.empty(T)

    def sell(j, t, px, reason, when=None):
        nonlocal cash
        fill = px * (1 - slippage)
        proceeds = units[j] * fill * (1 - fee)
        cash += proceeds
        trades.append((cols[j], index[ebar[j]], entry_px[j], index[t], fill,
                       cost[j], proceeds, proceeds - cost[j], proceeds / cost[j] - 1,
                       t - ebar[j], reason))
        units[j] = 0.0
        held[j] = False
        cool_until[j] = t + cooldown_bars
        pend_exit.pop(j, None)

    for t in range(T):
        o, h, l, c = O[t], H[t], L[t], C[t]
        # ---- 1. pending orders fill at this bar's open (exits first) -------
        if pend_exit:
            for j in list(pend_exit):
                if o[j] == o[j]:
                    sell(j, t, o[j], pend_exit[j])
        if pend_entry:
            if held.any():
                hj = np.flatnonzero(held)
                mark = np.where(o[hj] == o[hj], o[hj], last_px[hj])
                equity_open = cash + float((units[hj] * mark).sum())
            else:
                equity_open = cash
            for j, w in pend_entry:
                if held[j] or o[j] != o[j] or held.sum() >= max_positions:
                    continue                       # no candle -> order cancelled
                notional = min(equity_open * w, cash)
                if notional <= 0:
                    continue
                fill = o[j] * (1 + slippage)
                units[j] = notional * (1 - fee) / fill
                cash -= notional
                entry_px[j], cost[j], hw[j], ebar[j] = fill, notional, fill, t
                held[j] = True
            pend_entry = []
        # ---- 2. intrabar stops / targets ----------------------------------
        if held.any():
            for j in np.flatnonzero(held):
                if o[j] != o[j]:
                    continue                       # no candle this bar
                stop = -np.inf
                reason = ""
                if stop_loss is not None:
                    stop, reason = entry_px[j] * (1 - stop_loss), "stop_loss"
                if trailing_stop is not None and hw[j] >= entry_px[j] * (1 + trail_activate):
                    ts_ = hw[j] * (1 - trailing_stop)
                    if ts_ > stop:
                        stop, reason = ts_, "trailing_stop"
                if ebar[j] != t and o[j] <= stop:
                    sell(j, t, o[j], reason + "_gap")   # gapped through: fill at open
                    continue
                if l[j] <= stop:
                    sell(j, t, stop, reason)
                    continue
                if take_profit is not None:
                    tp = entry_px[j] * (1 + take_profit)
                    if h[j] >= tp:
                        sell(j, t, tp, "take_profit")
                        continue
                if h[j] > hw[j]:
                    hw[j] = h[j]
        # ---- 3. bar close: mark, then read signals of bar t ---------------
        valid = c == c
        last_px[valid] = c[valid]
        if held.any():
            hj = np.flatnonzero(held)
            pos_val = float((units[hj] * last_px[hj]).sum())
        else:
            pos_val = 0.0
        eq[t] = cash + pos_val
        inv[t] = pos_val / eq[t] if eq[t] > 0 else 0.0
        if t == T - 1:
            break
        if held.any():
            for j in np.flatnonzero(held):
                if j in pend_exit:
                    continue
                if X is not None and X[t, j]:
                    pend_exit[j] = "signal"
                elif max_hold_bars is not None and t - ebar[j] + 1 >= max_hold_bars:
                    pend_exit[j] = "time"
        cand = np.flatnonzero(E[t])
        if len(cand):
            # held markets (even ones exiting next bar) cannot be (re)entered
            cand = [j for j in cand
                    if not held[j] and c[j] == c[j] and t >= cool_until[j]
                    and (LIQ is None or LIQ[t, j])]
            if cand:
                if R is not None:
                    cand.sort(key=lambda j: -(R[t, j] if R[t, j] == R[t, j] else -np.inf))
                free = max_positions - int(held.sum()) + len(pend_exit)
                for j in cand[:max(free, 0)]:
                    w = 1.0 / max_positions
                    if W is not None and W[t, j] == W[t, j]:
                        w = float(W[t, j])
                    pend_entry.append((j, w))

    # liquidate what is left at the final close (with costs)
    if held.any():
        for j in np.flatnonzero(held):
            sell(j, T - 1, last_px[j], "end_of_data")
        eq[T - 1] = cash
    equity = pd.Series(eq, index=index, name="equity")
    invested = pd.Series(inv, index=index, name="invested")
    tr = pd.DataFrame(trades, columns=TRADE_COLS)
    return Result(equity, tr, invested,
                  compute_metrics(equity, tr, invested, initial_capital))


# --------------------------------------------------------------------------
# Target-weight simulator (rotation / rebalancing strategies)
# --------------------------------------------------------------------------

def simulate_weights(panels: Dict[str, pd.DataFrame],
                     target_weights: pd.DataFrame,
                     *,
                     fee: float = FEE,
                     slippage: float = SLIPPAGE,
                     min_trade_frac: float = 0.0,
                     initial_capital: float = INITIAL_CAPITAL,
                     start=None, end=None) -> Result:
    """Long-only target-weight rebalancing, weights at bar t close -> trades at
    t+1 open.

    target_weights : float DataFrame[time x market]. A row that is entirely NaN
        means "no rebalance at this bar" (hold). In any other row NaN = 0.
        Weights are fractions of equity; negative values are clipped to 0 and
        rows summing above 1 are scaled down to 1 (no leverage). Remainder is cash.
    min_trade_frac : skip individual adjustments smaller than this fraction of
        equity (avoids paying costs for dust rebalances; full exits always trade).
    Costs: fee + slippage per side on the traded notional only.
    Markets without a candle at the fill bar are not traded at that rebalance
    (the position is kept and marked at its last known close).
    No stops in this simulator - express exits through the weights.
    A "trade" in the trade list is a full round trip (0 -> position -> 0) with
    all intermediate buys/sells aggregated; `ret` = proceeds/cost - 1.
    """
    close_df = panels["close"].loc[start:end]
    index, cols = close_df.index, close_df.columns
    T, N = close_df.shape
    O = _np(panels, "open", index, cols)
    C = close_df.to_numpy(dtype=float)
    tw = target_weights.reindex(index=index, columns=cols)
    has_row = tw.notna().any(axis=1).to_numpy()
    TW = tw.fillna(0.0).clip(lower=0.0).to_numpy(dtype=float)
    s = TW.sum(axis=1)
    TW = np.where(s[:, None] > 1.0, TW / np.maximum(s[:, None], 1e-12), TW)

    cash = float(initial_capital)
    units = np.zeros(N)
    last_px = np.full(N, np.nan)
    spent = np.zeros(N)
    got = np.zeros(N)
    ebar = np.full(N, -1)
    epx = np.zeros(N)
    trades = []
    eq = np.empty(T)
    inv = np.empty(T)
    pending = None

    def close_trade(j, t, fill):
        trades.append((cols[j], index[ebar[j]], epx[j], index[t], fill, spent[j], got[j],
                       got[j] - spent[j], got[j] / spent[j] - 1, t - ebar[j], "rebalance"))
        spent[j] = got[j] = 0.0
        ebar[j] = -1

    for t in range(T):
        o, c = O[t], C[t]
        if pending is not None:
            mark = np.where(o == o, o, last_px)
            mark0 = np.where(mark == mark, mark, 0.0)
            equity_open = cash + float((units * mark0).sum())
            target_val = pending * equity_open
            cur_val = units * mark0
            delta = target_val - cur_val
            tradable = o == o
            # sells first
            for j in np.flatnonzero((delta < 0) & tradable & (units > 0)):
                full = pending[j] <= 0
                if not full and -delta[j] < min_trade_frac * equity_open:
                    continue
                fill = o[j] * (1 - slippage)
                u = units[j] if full else min(units[j], -delta[j] / o[j])
                proceeds = u * fill * (1 - fee)
                cash += proceeds
                got[j] += proceeds
                units[j] -= u
                if full or units[j] <= 1e-12:
                    units[j] = 0.0
                    close_trade(j, t, fill)
            buys = np.flatnonzero((delta > 0) & tradable)
            buys = [j for j in buys if delta[j] >= min_trade_frac * equity_open]
            want = float(sum(delta[j] for j in buys))
            scale = min(1.0, cash / want) if want > 0 else 0.0
            for j in buys:
                notional = delta[j] * scale
                if notional <= 0:
                    continue
                fill = o[j] * (1 + slippage)
                if units[j] <= 0:
                    ebar[j], epx[j] = t, fill
                units[j] += notional * (1 - fee) / fill
                cash -= notional
                spent[j] += notional
            cash = max(cash, 0.0)
            pending = None
        valid = c == c
        last_px[valid] = c[valid]
        pos_val = float((units * np.where(last_px == last_px, last_px, 0.0)).sum())
        eq[t] = cash + pos_val
        inv[t] = pos_val / eq[t] if eq[t] > 0 else 0.0
        if t < T - 1 and has_row[t]:
            pending = TW[t]

    for j in np.flatnonzero(units > 0):
        fill = last_px[j] * (1 - slippage)
        proceeds = units[j] * fill * (1 - fee)
        cash += proceeds
        got[j] += proceeds
        units[j] = 0.0
        trades.append((cols[j], index[ebar[j]], epx[j], index[T - 1], fill, spent[j], got[j],
                       got[j] - spent[j], got[j] / spent[j] - 1, T - 1 - ebar[j], "end_of_data"))
    eq[T - 1] = cash + 0.0 if not (units > 0).any() else eq[T - 1]
    equity = pd.Series(eq, index=index, name="equity")
    invested = pd.Series(inv, index=index, name="invested")
    tr = pd.DataFrame(trades, columns=TRADE_COLS)
    return Result(equity, tr, invested,
                  compute_metrics(equity, tr, invested, initial_capital))


# --------------------------------------------------------------------------
# Benchmarks
# --------------------------------------------------------------------------

def buy_and_hold(panels: Dict[str, pd.DataFrame], markets: Iterable[str], *,
                 fee: float = FEE, slippage: float = SLIPPAGE,
                 initial_capital: float = INITIAL_CAPITAL,
                 start=None, end=None, grace_frac: float = 0.01) -> Result:
    """Equal-weight buy & hold, never rebalanced, liquidated at the last close;
    costs applied on both sides. Capital is split equally over the eligible
    markets and each is bought at its FIRST available open in the window.
    Eligible = has a candle within the first `grace_frac` of the window's bars
    (tolerates a missing first candle; coins listed later are excluded because
    they could not have been bought at the start)."""
    close = panels["close"].loc[start:end]
    markets = [m for m in markets if m in close.columns]
    opens = panels["open"].reindex(index=close.index, columns=markets)
    grace = max(1, int(np.ceil(len(close) * grace_frac)))
    first = opens.iloc[:grace].bfill().iloc[0]
    markets = [m for m in markets if first[m] == first[m]]
    if not markets:
        raise ValueError("no market has a candle at the start of the window")
    per = initial_capital / len(markets)
    units = per * (1 - fee) / (first[markets] * (1 + slippage))
    bought = opens[markets].notna().cummax()
    px = close[markets].ffill().where(bought)
    # before its first candle a market's share is still cash
    equity = (px * units).where(bought, per).sum(axis=1)
    final = float((px.iloc[-1] * units).where(bought.iloc[-1], per / ((1 - slippage) * (1 - fee))).sum()
                  * (1 - slippage) * (1 - fee))
    equity.iloc[-1] = final
    equity.name = "equity"
    invested = bought.mean(axis=1).astype(float)
    res = Result(equity, pd.DataFrame(columns=TRADE_COLS), invested,
                 compute_metrics(equity, None, invested, initial_capital))
    res.metrics["n_markets"] = len(markets)
    return res


def benchmarks(panels: Dict[str, pd.DataFrame],
               universe: Optional[Iterable[str]] = None, *,
               fee: float = FEE, slippage: float = SLIPPAGE,
               initial_capital: float = INITIAL_CAPITAL,
               start=None, end=None) -> Dict[str, Result]:
    """Benchmarks over the same window: {'btc': buy&hold KRW-BTC,
    'equal_weight': equal-weight buy&hold of `universe` (default: every market
    in the panels with a candle at the start of the window), 'cash': flat}."""
    close = panels["close"].loc[start:end]
    universe = list(universe) if universe is not None else list(close.columns)
    kw = dict(fee=fee, slippage=slippage, initial_capital=initial_capital,
              start=start, end=end)
    out = {}
    if "KRW-BTC" in close.columns:
        out["btc"] = buy_and_hold(panels, ["KRW-BTC"], **kw)
    out["equal_weight"] = buy_and_hold(panels, universe, **kw)
    cash = pd.Series(float(initial_capital), index=close.index, name="equity")
    zero = pd.Series(0.0, index=close.index)
    out["cash"] = Result(cash, pd.DataFrame(columns=TRADE_COLS), zero,
                         compute_metrics(cash, None, zero, initial_capital))
    return out


def metrics_table(results: Dict[str, Result]) -> pd.DataFrame:
    """One row per named Result with the headline metrics (for printing)."""
    keys = ["total_return", "cagr", "max_drawdown", "sharpe", "n_trades", "win_rate",
            "avg_win", "avg_loss", "profit_factor", "exposure", "avg_invested"]
    return pd.DataFrame({k: {x: r.metrics.get(x, np.nan) for x in keys}
                         for k, r in results.items()}).T
