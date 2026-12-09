"""
BTC 추세 모드(STRATEGY_MODE=btc_trend) 검증 테스트.

실행:  python3 tests_btc_trend.py
네트워크와 pyupbit 를 쓰지 않는다. 가짜 거래소 객체와 임시 폴더(DB/장부)만 쓴다.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "patches"))

# 테스트가 사용자의 실제 환경변수에 영향받지 않게 관련 값을 비운다.
for _k in ("STRATEGY_MODE", "BTC_TREND_SMA_DAYS", "LIVE_TRADING", "UPBIT_ACCESS_KEY",
           "UPBIT_SECRET_KEY", "AUTO_TRADING_BUDGET_KRW"):
    os.environ.pop(_k, None)

# report.py 는 사용자 프로젝트에 있고 이 폴더(patches)에는 없다. 가짜로 대신한다.
_report_calls = []
_fake_report = types.ModuleType("report")
_fake_report.generate_report = lambda *a, **k: (_report_calls.append(1) or "fake_report.html")
sys.modules.setdefault("report", _fake_report)

import numpy as np
import pandas as pd

import config
import exchange as exchange_mod
import runner
from config import Settings
from exchange import ExchangeClient, OrderResult, UPBIT_FEE_RATE
from ledger import AutoLedger
from runner import TraderApp, SettingsError, LEGACY_CLEANUP_REASON
from strategy import (BtcTrendStrategy, PositionState, RsiMaCrossStrategy,
                      DEFAULT_STRATEGY)

UTC = timezone.utc
BTC = "KRW-BTC"


# ---------------------------------------------------------------------------
# 도구
# ---------------------------------------------------------------------------

def daily_df(closes, last_utc_date, style="kst"):
    """일봉 DataFrame. 마지막 줄의 UTC 날짜가 last_utc_date 가 되게 만든다.

    style="kst"  : pyupbit 처럼 시간대 없는 한국시간 09:00 인덱스
    style="utc"  : 시간대 없는 00:00 (UTC 날짜 표기)
    style="aware": 시간대가 붙은 UTC
    """
    n = len(closes)
    last = pd.Timestamp(last_utc_date)
    days = pd.date_range(end=last, periods=n, freq="D")
    if style == "kst":
        idx = days + pd.Timedelta(hours=9)
    elif style == "utc":
        idx = days
    else:
        idx = days.tz_localize("UTC")
    c = np.asarray(closes, dtype=float)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c,
                         "volume": 1.0, "value": c}, index=idx)


def m15_df(n=156, base=1000.0):
    """15분봉. n=156 에서 끊으면 예전 전략이 '상승 추세 강화' 매수를 낸다."""
    idx = pd.date_range("2026-12-01 00:00", periods=n, freq="15min")
    i = np.arange(n)
    c = base + np.sin(i / 8.0) * 30 + i * 0.2
    return pd.DataFrame({"open": c, "high": c + 1, "low": c - 1, "close": c,
                         "volume": 10.0, "value": c * 10}, index=idx)


class FakeExchange:
    """네트워크 없이 도는 가짜 거래소. 체결 계산은 exchange.py 의 모의매매와 같다."""

    def __init__(self, ohlcv=None, prices=None, balances=None, live=False):
        self.ohlcv = ohlcv or {}          # (market, interval) -> df
        self.prices = prices or {}
        self.balances = balances or []
        self.live_trading = live
        self.orders = []                  # (side, market, 금액 또는 수량, 가격)
        self.ohlcv_calls = []
        self.ticker_calls = 0
        self.snapshot_calls = 0

    def get_current_price(self, market):
        if market not in self.prices:
            raise RuntimeError(f"{market} 현재가 조회 실패 (가짜)")
        return float(self.prices[market])

    def get_ohlcv(self, market, interval="minute15", count=200):
        self.ohlcv_calls.append((market, interval, count))
        return self.ohlcv.get((market, interval))

    def get_krw_tickers(self):
        self.ticker_calls += 1
        return list(self.prices)

    def get_ticker_snapshot(self, markets):
        self.snapshot_calls += 1
        return [{"market": m, "acc_trade_price_24h": 9e12, "signed_change_rate": 0.05}
                for m in markets]

    def get_account_balances(self):
        return list(self.balances)

    def fetch_balances(self):
        return list(self.balances), ""

    def confirm_fill(self, order):
        return order

    def get_account_summary(self):
        return {"available": False, "reason": "가짜 거래소", "krw": 0.0,
                "coin_value": 0.0, "total": 0.0, "items": []}

    def buy_market(self, market, krw_amount, current_price):
        fee = krw_amount * UPBIT_FEE_RATE
        volume = (krw_amount - fee) / current_price
        self.orders.append(("buy", market, krw_amount, current_price))
        return OrderResult(market, "buy", current_price, volume, krw_amount, fee, "paper")

    def sell_market(self, market, volume, current_price):
        krw = volume * current_price
        fee = krw * UPBIT_FEE_RATE
        self.orders.append(("sell", market, volume, current_price))
        return OrderResult(market, "sell", current_price, volume, krw - fee, fee, "paper")


def make_settings(tmp, **kw):
    base = dict(db_path=Path(tmp) / "data" / "trader.db", live_trading=False,
                auto_trading_budget_krw=1_000_000, strategy_mode="btc_trend",
                btc_trend_sma_days=50, upbit_access_key="", upbit_secret_key="")
    base.update(kw)
    s = Settings(**base)
    s.db_path.parent.mkdir(parents=True, exist_ok=True)
    return s


def make_app(tmp, fake, now, **kw):
    snaps = []
    app = TraderApp(make_settings(tmp, **kw), on_tick=snaps.append)
    app.exchange = fake
    if isinstance(app.strategy, BtcTrendStrategy):
        app.strategy.now_fn = lambda: now[0]
    return app, snaps


# 기준 데이터: 완성 일봉 60개(12/08 까지) + 진행 중인 12/09 일봉 1개.
# 완성 구간은 100 근처에서 마지막에 120 으로 올라 평균 위(상승 추세).
UP_COMPLETED = [100.0] * 59 + [120.0]          # 마지막 완성 종가 120 > 평균
DOWN_COMPLETED = [100.0] * 59 + [80.0]         # 마지막 완성 종가 80 <= 평균
LAST_DONE = "2026-12-08"
FORMING = "2026-12-09"
BEFORE_9KST = datetime(2026, 12, 9, 23, 59, tzinfo=UTC)   # 12/10 08:59 KST - 12/09 일봉 진행 중
AFTER_9KST = datetime(2026, 12, 10, 0, 1, tzinfo=UTC)     # 12/10 09:01 KST - 12/09 일봉 마감 직후

PASSED = []


def test(fn):
    fn()
    PASSED.append(fn.__name__)
    print(f"[통과] {fn.__name__} - {fn.__doc__.strip().splitlines()[0]}")
    return fn


# ---------------------------------------------------------------------------
# (a) 진행 중인 일봉은 무시한다 - 오전 9시(KST) 직전/직후 모두
# ---------------------------------------------------------------------------

@test
def test_a_in_progress_candle_ignored():
    """(a) 진행 중인 일봉은 09:00 KST 직전에도 직후에도 쓰지 않는다"""
    strat = BtcTrendStrategy(sma_days=50)
    for style in ("kst", "utc", "aware"):
        # 진행 중인 12/09 일봉이 폭락(10) 중이다. 이걸 쓰면 '평균 아래' 로 뒤집힌다.
        df = daily_df(UP_COMPLETED + [10.0], FORMING, style)

        # 09:00 KST 직전: 12/09 일봉은 아직 진행 중 -> 12/08 종가(120)로 판단
        st = strat.evaluate(df, now=BEFORE_9KST)
        assert st.above is True and st.close == 120.0, (style, st)
        assert str(st.candle_date) == LAST_DONE, (style, st)
        assert len(strat.completed_closes(df, BEFORE_9KST)) == 60
        assert strat.decide(df, PositionState(), now=BEFORE_9KST).signal == "buy"

        # 09:00 KST 직후인데 새 일봉이 아직 안 보이는 응답: 시계로는 12/09 일봉이
        # 마감됐지만 서버 쪽 증거(그 뒤의 새 일봉)가 없다. PC 시계가 빠른 것일 수도
        # 있으므로 12/09 일봉을 쓰지 않고 이번 주기는 판단을 미룬다 (사지도 팔지도 않음).
        st = strat.evaluate(df, now=AFTER_9KST)
        assert st.above is None and "새 일봉" in st.reason, (style, st)
        assert len(strat.completed_closes(df, AFTER_9KST)) == 60
        for pos in (PositionState(), PositionState(entry_price=100.0)):
            assert strat.decide(df, pos, now=AFTER_9KST).signal == "hold"

        # 09:00 KST 직후, 새 12/10 일봉(진행 중, 급등 999)이 생긴 응답 -> 12/10 은 무시
        df2 = daily_df(UP_COMPLETED + [10.0, 999.0], "2026-12-10", style)
        st = strat.evaluate(df2, now=AFTER_9KST)
        assert st.above is False and st.close == 10.0, (style, st)
        assert str(st.candle_date) == FORMING, (style, st)
        assert strat.decide(df2, PositionState(entry_price=100.0), now=AFTER_9KST).signal == "sell"

    # 반대 방향: 진행 중인 일봉이 급등해도 완성 일봉이 평균 아래면 사지 않는다
    df = daily_df(DOWN_COMPLETED + [999.0], FORMING)
    assert strat.decide(df, PositionState(), now=BEFORE_9KST).signal == "hold"

    # 평균은 '완성된' 최근 N개만으로 계산한다 (진행 중인 값이 섞이지 않는다)
    closes = [float(x) for x in range(1, 61)]
    st = strat.evaluate(daily_df(closes + [100000.0], FORMING), now=BEFORE_9KST)
    assert abs(st.sma - np.mean(closes[-50:])) < 1e-9 and st.close == 60.0

    # now_fn 주입, 시간대 없는 now(UTC 로 간주)도 같은 결과
    s2 = BtcTrendStrategy(50, now_fn=lambda: BEFORE_9KST.replace(tzinfo=None))
    assert s2.evaluate(daily_df(UP_COMPLETED + [10.0], FORMING)).close == 120.0


# ---------------------------------------------------------------------------
# (b) 매수/매도/대기 판단
# ---------------------------------------------------------------------------

@test
def test_b_decisions():
    """(b) 미보유+종가>평균=매수, 보유+종가<=평균=매도, 그 밖은 대기, 일봉 부족은 대기"""
    strat = BtcTrendStrategy(sma_days=50)
    flat, held = PositionState(), PositionState(entry_price=100.0)
    up = daily_df(UP_COMPLETED + [1.0], FORMING)
    down = daily_df(DOWN_COMPLETED + [999.0], FORMING)

    d = strat.decide(up, flat, now=BEFORE_9KST)
    assert d.signal == "buy"
    assert "120" in d.reason and "100" in d.reason and "50일" in d.reason, d.reason
    assert strat.decide(up, held, now=BEFORE_9KST).signal == "hold"

    d = strat.decide(down, held, now=BEFORE_9KST)
    assert d.signal == "sell"
    assert "80" in d.reason and "50일" in d.reason, d.reason
    assert strat.decide(down, flat, now=BEFORE_9KST).signal == "hold"

    # 종가 == 평균 이면 '위' 가 아니다 -> 보유 중이면 매도, 미보유면 대기
    same = daily_df([100.0] * 60 + [500.0], FORMING)
    assert strat.decide(same, held, now=BEFORE_9KST).signal == "sell"
    assert strat.decide(same, flat, now=BEFORE_9KST).signal == "hold"

    # 완성 일봉이 N개 미만 (49개 + 진행 중 1개) -> 대기, 이유가 분명해야 한다
    few = daily_df([100.0] * 48 + [200.0, 300.0], FORMING)
    for pos in (flat, held):
        d = strat.decide(few, pos, now=BEFORE_9KST)
        assert d.signal == "hold" and "49개" in d.reason and "50일" in d.reason, d.reason
    # 정확히 N개면 판단한다
    exact = daily_df([100.0] * 49 + [200.0, 1.0], FORMING)
    assert strat.decide(exact, flat, now=BEFORE_9KST).signal == "buy"
    # 빈 데이터/None 도 죽지 않고 대기
    assert strat.decide(None, flat, now=BEFORE_9KST).signal == "hold"
    assert strat.decide(up.iloc[0:0], flat, now=BEFORE_9KST).signal == "hold"

    # 최신 완성 일봉(어제)이 빠진 낡은 데이터로는 매매하지 않는다
    stale = daily_df(UP_COMPLETED, "2026-12-05")
    d = strat.decide(stale, flat, now=BEFORE_9KST)
    assert d.signal == "hold" and "수신" in d.reason, d.reason

    # 다른 N
    s20 = BtcTrendStrategy(sma_days=20)
    assert s20.decide(up, flat, now=BEFORE_9KST).signal == "buy"
    assert "20일" in s20.decide(up, flat, now=BEFORE_9KST).reason

    # 예전 전략은 그대로다
    assert DEFAULT_STRATEGY is RsiMaCrossStrategy
    assert RsiMaCrossStrategy.name == "rsi_ma_cross_v2" and BtcTrendStrategy.name == "btc_trend"


# ---------------------------------------------------------------------------
# (c)(d)(f)(h) 실행 루프 - 한 번만 주문, 전액 매수, 우회 확인, 스냅샷 키
# ---------------------------------------------------------------------------

LEGACY_SNAPSHOT_KEYS = {
    "ts", "cash_krw", "holdings_value_krw", "total_value_krw", "budget_krw", "pnl_krw",
    "pnl_pct", "watchlist", "holdings", "live_trading", "uptime_sec", "uptime_text",
    "session_id", "session_realized_pnl_krw", "session_trades", "pattern", "account",
    "skip_summary",
}
PATTERN_KEYS = {
    "total", "rising", "target", "trained_at", "accuracy", "n_samples", "filter_on",
    "entry_mode", "rise_threshold_pct", "horizon_bars", "is_useful", "applying",
    "val_precision", "val_base_rate", "val_signals", "val_samples", "edge", "z_score",
    "threshold",
}


def _forbid(name, calls):
    def _fn(*a, **k):
        calls.append(name)
        raise AssertionError(f"BTC 추세 모드에서 호출되면 안 되는 함수가 호출됨: {name}")
    return _fn


@test
def test_cdfh_loop_buy_once_all_cash_and_bypass():
    """(c)(d)(f)(h) 같은 데이터로 반복해도 주문 1건, 현금 전액 매수, 종목선정/패턴/빠른점검 미호출, 스냅샷 키"""
    forbidden_calls = []
    saved = {}
    patches = {
        (runner, "scan_top_candidates"): _forbid("scan_top_candidates", forbidden_calls),
        (runner.pattern_mod, "ensure_trained"): _forbid("patterns.ensure_trained", forbidden_calls),
        (runner.pattern_mod, "train"): _forbid("patterns.train", forbidden_calls),
        (runner.pattern_mod, "extract_samples"): _forbid("patterns.extract_samples", forbidden_calls),
        (runner.pattern_mod, "latest_features"): _forbid("patterns.latest_features", forbidden_calls),
        (runner.pattern_mod.PatternModel, "load"): _forbid("PatternModel.load", forbidden_calls),
        (AutoLedger, "daily_loss_exceeded"): _forbid("daily_loss_exceeded", forbidden_calls),
        (AutoLedger, "max_buyable_krw"): _forbid("max_buyable_krw", forbidden_calls),
        (RsiMaCrossStrategy, "_risk_exit"): _forbid("_risk_exit", forbidden_calls),
        (RsiMaCrossStrategy, "decide"): _forbid("RsiMaCrossStrategy.decide", forbidden_calls),
    }
    for (obj, name), fn in patches.items():
        saved[(obj, name)] = obj.__dict__[name]
        setattr(obj, name, fn)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            now = [BEFORE_9KST]
            fake = FakeExchange(
                ohlcv={(BTC, "day"): daily_df(UP_COMPLETED + [10.0], FORMING)},
                prices={BTC: 100_000_000.0},
            )
            # 종목당 비중 10%, 자동 선정/패턴 전부 켜 둔 상태에서도 무시되어야 한다.
            app, snaps = make_app(tmp, fake, now, max_position_ratio=0.1,
                                  auto_select_markets=True, pattern_learning_enabled=True,
                                  daily_loss_limit_ratio=0.0000001)
            assert app.strategy.name == "btc_trend" and app.pattern_model is None
            assert app.prepare_patterns() == {}           # GUI 가 시작할 때 부른다
            app.begin_session()

            for _ in range(6):
                app.trade_loop_once()
                app._fast_risk_check()                    # 불려도 아무 일도 하지 않아야 한다

            # (c) 주문은 정확히 1건
            assert len(fake.orders) == 1, fake.orders
            side, market, amount, price = fake.orders[0]
            assert (side, market) == ("buy", BTC)

            # (d) 현금 거의 전부, 수수료 포함해도 현금을 넘지 않는다
            budget = 1_000_000.0
            assert amount * (1 + UPBIT_FEE_RATE) <= budget + 1e-6, amount
            assert amount >= budget * 0.999, amount          # 비중 10% 제한(10만원)이 아님
            assert 0 <= app.ledger.cash_krw < budget * 0.001, app.ledger.cash_krw
            bought_volume = app.ledger.get_position(BTC).volume
            assert abs(bought_volume - (amount - amount * UPBIT_FEE_RATE) / price) < 1e-12
            trades = app.db.all_trades()
            assert len(trades) == 1 and trades[0]["side"] == "buy"
            assert trades[0]["strategy"] == "btc_trend" and "50일" in trades[0]["reason"]

            # 일봉을 요청했고(N+10개 이상), 15분봉/종목 스캔은 없었다
            assert fake.ohlcv_calls and all(
                c == (BTC, "day", c[2]) and c[2] >= 60 for c in fake.ohlcv_calls), fake.ohlcv_calls
            assert fake.ticker_calls == 0 and fake.snapshot_calls == 0

            # (f) 우회 대상이 한 번도 불리지 않았다
            assert forbidden_calls == [], forbidden_calls

            # (h) 스냅샷: 예전 키 전부 + strategy_mode + trend_status
            assert len(snaps) == 6
            snap = snaps[-1]
            assert snap is app.last_snapshot
            assert LEGACY_SNAPSHOT_KEYS <= set(snap), LEGACY_SNAPSHOT_KEYS - set(snap)
            assert snap["strategy_mode"] == "btc_trend"
            ts = snap["trend_status"]
            assert ts == "BTC 종가 120원 > 50일 평균 100원 → 보유 (2026-12-08 일봉 기준)", ts
            assert snap["skip_summary"] == ts and app.last_skip_summary == ts
            assert snap["watchlist"] == [BTC] and list(snap["holdings"]) == [BTC]
            assert snap["session_trades"] == 1
            assert abs(snap["total_value_krw"] - (snap["cash_krw"] + snap["holdings_value_krw"])) < 1e-6
            # 패턴 요약: 죽지 않고, 키는 그대로이며, '반영 중' 으로 보이지 않는다
            ps = snap["pattern"]
            assert PATTERN_KEYS <= set(ps), PATTERN_KEYS - set(ps)
            assert ps["applying"] is False and ps["filter_on"] is False and ps["entry_mode"] == "off"

            # 다음 날: 12/09 일봉이 평균 아래로 마감 -> 전량 매도 1건, 반복해도 추가 주문 없음
            now[0] = AFTER_9KST
            fake.ohlcv[(BTC, "day")] = daily_df(UP_COMPLETED + [90.0, 95.0], "2026-12-10")
            fake.prices[BTC] = 90_000_000.0
            for _ in range(5):
                app.trade_loop_once()
            assert len(fake.orders) == 2, fake.orders
            assert fake.orders[1][0] == "sell" and abs(fake.orders[1][2] - bought_volume) < 1e-12
            assert app.ledger.get_position(BTC).volume == 0.0
            assert "→ 현금 대기 (2026-12-09 일봉 기준)" in app.last_snapshot["trend_status"]
            assert app.last_snapshot["holdings"] == {}
            assert forbidden_calls == [], forbidden_calls

            # 그 다음 날: 다시 평균 위 -> 다시 1건만 매수 (하루에 주문 1건을 넘지 않는다)
            now[0] = datetime(2026, 12, 11, 0, 5, tzinfo=UTC)
            fake.ohlcv[(BTC, "day")] = daily_df(UP_COMPLETED + [90.0, 130.0, 1.0], "2026-12-11")
            cash_before = app.ledger.cash_krw
            for _ in range(5):
                app.trade_loop_once()
            assert len(fake.orders) == 3 and fake.orders[2][0] == "buy"
            assert fake.orders[2][2] * (1 + UPBIT_FEE_RATE) <= cash_before + 1e-6
            assert fake.orders[2][2] >= cash_before * 0.999
            app.finish_session()
    finally:
        for (obj, name), fn in saved.items():
            setattr(obj, name, fn)


@test
def test_c2_no_trade_cases():
    """(c) 추세 아래+미보유, 일봉 부족, 조회 실패, 최소 주문 미만에서는 주문이 없다"""
    with tempfile.TemporaryDirectory() as tmp:
        now = [BEFORE_9KST]
        fake = FakeExchange(ohlcv={(BTC, "day"): daily_df(DOWN_COMPLETED + [999.0], FORMING)},
                            prices={BTC: 100.0})
        app, snaps = make_app(tmp, fake, now)
        for _ in range(3):
            app.trade_loop_once()
        assert fake.orders == []
        assert snaps[-1]["trend_status"] == \
            "BTC 종가 80원 ≤ 50일 평균 100원 → 현금 대기 (2026-12-08 일봉 기준)"

        # 일봉 부족 -> 보류
        fake.ohlcv[(BTC, "day")] = daily_df([100.0] * 10 + [999.0], FORMING)
        app.trade_loop_once()
        assert fake.orders == [] and "판단 보류" in snaps[-1]["trend_status"]
        assert "10개" in snaps[-1]["trend_status"]

        # 캔들 조회 실패(None) -> 보류, 스냅샷은 계속 나온다
        fake.ohlcv[(BTC, "day")] = None
        n = len(snaps)
        app.trade_loop_once()
        assert fake.orders == [] and len(snaps) == n + 1
        assert "판단 보류" in snaps[-1]["trend_status"]
        assert "받지 못했습니다" in snaps[-1]["trend_status"]

    # 현금이 업비트 최소 주문(5,000원) 미만이면 사지 않는다
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeExchange(ohlcv={(BTC, "day"): daily_df(UP_COMPLETED + [1.0], FORMING)},
                            prices={BTC: 100.0})
        app, _ = make_app(tmp, fake, [BEFORE_9KST], auto_trading_budget_krw=5001)
        app.trade_loop_once()
        assert fake.orders == [], fake.orders       # 5001/(1.0005) = 4998원 < 5000원
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeExchange(ohlcv={(BTC, "day"): daily_df(UP_COMPLETED + [1.0], FORMING)},
                            prices={BTC: 100.0})
        app, _ = make_app(tmp, fake, [BEFORE_9KST], auto_trading_budget_krw=5003)
        app.trade_loop_once()
        assert len(fake.orders) == 1 and fake.orders[0][2] == 5000.0, fake.orders


# ---------------------------------------------------------------------------
# (e) 예전 방식에서 남은 다른 코인 정리
# ---------------------------------------------------------------------------

@test
def test_e_legacy_leftovers_sold_first_loop():
    """(e) 예전 방식에서 남은 알트코인은 첫 주기에 정리하고, 장부 수량까지만 판다"""
    # --- 모의매매: 알트 2종 정리 후 그 대금까지 BTC 매수 ---
    with tempfile.TemporaryDirectory() as tmp:
        s = make_settings(tmp)
        led = AutoLedger(s.db_path.parent / "ledger_state.json", s.auto_trading_budget_krw)
        led.record_buy("KRW-ETH", 300_000, 0.1, 150)
        led.record_buy("KRW-XRP", 200_000, 200.0, 100)
        del led

        fake = FakeExchange(ohlcv={(BTC, "day"): daily_df(UP_COMPLETED + [1.0], FORMING)},
                            prices={BTC: 100_000_000.0, "KRW-ETH": 3_100_000.0, "KRW-XRP": 900.0})
        snaps = []
        app = TraderApp(s, on_tick=snaps.append)
        app.exchange = fake
        app.strategy.now_fn = lambda: BEFORE_9KST
        assert app._watchlist == [BTC]
        app.trade_loop_once()

        sells = [o for o in fake.orders if o[0] == "sell"]
        buys = [o for o in fake.orders if o[0] == "buy"]
        assert sorted(o[1] for o in sells) == ["KRW-ETH", "KRW-XRP"], fake.orders
        assert {o[1]: o[2] for o in sells} == {"KRW-ETH": 0.1, "KRW-XRP": 200.0}
        # 정리 매도가 BTC 매수보다 먼저다
        assert [o[0] for o in fake.orders] == ["sell", "sell", "buy"], fake.orders
        expected_cash = 500_000 + 0.1 * 3_100_000 * (1 - UPBIT_FEE_RATE) \
            + 200 * 900 * (1 - UPBIT_FEE_RATE)
        assert len(buys) == 1 and buys[0][1] == BTC
        assert buys[0][2] * (1 + UPBIT_FEE_RATE) <= expected_cash + 1e-6
        assert buys[0][2] >= expected_cash * 0.999
        rows = [t for t in app.db.all_trades() if t["side"] == "sell"]
        assert len(rows) == 2 and all(t["reason"] == LEGACY_CLEANUP_REASON for t in rows)
        assert LEGACY_CLEANUP_REASON == "BTC 추세 모드 전환 - 기존 보유 정리"
        assert list(snaps[-1]["holdings"]) == [BTC] and snaps[-1]["watchlist"] == [BTC]

        for _ in range(3):
            app.trade_loop_once()
        assert len(fake.orders) == 3, fake.orders       # 이후 추가 주문 없음

    # --- 추세 아래일 때도 알트는 정리하고 BTC 는 사지 않는다 (전액 현금) ---
    with tempfile.TemporaryDirectory() as tmp:
        s = make_settings(tmp)
        led = AutoLedger(s.db_path.parent / "ledger_state.json", s.auto_trading_budget_krw)
        led.record_buy("KRW-ETH", 300_000, 0.1, 150)
        del led
        fake = FakeExchange(ohlcv={(BTC, "day"): daily_df(DOWN_COMPLETED + [999.0], FORMING)},
                            prices={BTC: 100.0, "KRW-ETH": 3_000_000.0})
        app = TraderApp(s)
        app.exchange = fake
        app.strategy.now_fn = lambda: BEFORE_9KST
        app.trade_loop_once()
        app.trade_loop_once()
        assert [(o[0], o[1]) for o in fake.orders] == [("sell", "KRW-ETH")], fake.orders
        assert app.last_snapshot["holdings"] == {}

    # --- 실거래 경로: 장부 수량까지만 팔고 수동 보유분은 건드리지 않는다 ---
    with tempfile.TemporaryDirectory() as tmp:
        s = make_settings(tmp)
        led = AutoLedger(s.db_path.parent / "ledger_state.json", s.auto_trading_budget_krw)
        led.record_buy("KRW-ETH", 300_000, 0.1, 150)     # 장부(자동매매) 보유 0.1
        led.record_buy("KRW-XRP", 200_000, 200.0, 100)   # 장부 200, 실제 계좌에는 50 뿐
        del led
        fake = FakeExchange(
            ohlcv={(BTC, "day"): daily_df(DOWN_COMPLETED + [999.0], FORMING)},
            prices={BTC: 100.0, "KRW-ETH": 3_000_000.0, "KRW-XRP": 900.0,
                    "KRW-DOGE": 300.0, "KRW-SOL": 200_000.0},
            balances=[
                {"currency": "ETH", "balance": "0.6"},     # 0.5 는 사용자가 직접 산 것
                {"currency": "XRP", "balance": "50"},      # 사용자가 앱에서 일부 판 상태
                {"currency": "DOGE", "balance": "10000"},  # 전부 수동 보유 (장부에 없음)
                {"currency": "BTC", "balance": "2"},       # 전부 수동 보유 (장부에 없음)
            ],
            live=True,
        )
        app = TraderApp(s)                # 모의로 만든 뒤 실거래 매도 경로만 켠다
        app.exchange = fake
        app.settings.live_trading = True
        app.strategy.now_fn = lambda: BEFORE_9KST
        app.trade_loop_once()
        sold = {o[1]: o[2] for o in fake.orders if o[0] == "sell"}
        assert sold == {"KRW-ETH": 0.1, "KRW-XRP": 50.0}, fake.orders
        assert all(o[1] not in ("KRW-DOGE", BTC) for o in fake.orders), fake.orders
        # 수동 보유 BTC 2개가 있어도 장부에 없으니 '미보유' 로 보고 팔지 않는다
        assert app.ledger.get_position(BTC).volume == 0.0

    # --- 현재가 조회가 실패한 종목은 건너뛰고 다음 주기에 다시 시도, 루프는 계속 ---
    with tempfile.TemporaryDirectory() as tmp:
        s = make_settings(tmp)
        led = AutoLedger(s.db_path.parent / "ledger_state.json", s.auto_trading_budget_krw)
        led.record_buy("KRW-ETH", 300_000, 0.1, 150)
        del led
        fake = FakeExchange(ohlcv={(BTC, "day"): daily_df(DOWN_COMPLETED + [999.0], FORMING)},
                            prices={BTC: 100.0})             # ETH 가격 없음 -> 조회 실패
        snaps = []
        app = TraderApp(s, on_tick=snaps.append)
        app.exchange = fake
        app.strategy.now_fn = lambda: BEFORE_9KST
        import logging
        logging.disable(logging.CRITICAL)
        try:
            app.trade_loop_once()
        finally:
            logging.disable(logging.NOTSET)
        assert fake.orders == [] and len(snaps) == 1 and "KRW-ETH" in snaps[0]["holdings"]
        fake.prices["KRW-ETH"] = 3_000_000.0
        app.trade_loop_once()
        assert [(o[0], o[1]) for o in fake.orders] == [("sell", "KRW-ETH")]


@test
def test_e2_partial_legacy_btc_topped_up_once():
    """(e) 예전 방식으로 일부만 사 둔 BTC 는 추세 위일 때 남은 현금을 한 번만 더 넣는다"""
    with tempfile.TemporaryDirectory() as tmp:
        s = make_settings(tmp)
        led = AutoLedger(s.db_path.parent / "ledger_state.json", s.auto_trading_budget_krw)
        led.record_buy(BTC, 300_000, 0.003, 150)          # 예산의 30% 만 BTC
        del led
        fake = FakeExchange(ohlcv={(BTC, "day"): daily_df(UP_COMPLETED + [1.0], FORMING)},
                            prices={BTC: 100_000_000.0})
        app = TraderApp(s)
        app.exchange = fake
        app.strategy.now_fn = lambda: BEFORE_9KST
        for _ in range(5):
            app.trade_loop_once()
        assert len(fake.orders) == 1 and fake.orders[0][0] == "buy", fake.orders
        assert fake.orders[0][2] * (1 + UPBIT_FEE_RATE) <= 700_000 + 1e-6
        assert fake.orders[0][2] >= 700_000 * 0.999
        assert app.ledger.cash_krw < 1000


# ---------------------------------------------------------------------------
# (g) 예전 방식(rsi_ma)은 그대로 동작한다
# ---------------------------------------------------------------------------

@test
def test_g_legacy_mode_still_runs():
    """(g) STRATEGY_MODE=rsi_ma 는 예전처럼 만들어지고 15분봉으로 한 주기를 돈다"""
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeExchange(
            ohlcv={(BTC, "minute15"): m15_df(156, 1000.0),
                   ("KRW-ETH", "minute15"): m15_df(156, 2000.0)},
            prices={BTC: 1200.0, "KRW-ETH": 600.0},
        )
        snaps = []
        s = make_settings(tmp, strategy_mode="rsi_ma", auto_select_markets=True,
                          pattern_learning_enabled=True)
        app = TraderApp(s, on_tick=snaps.append)
        app.exchange = fake
        assert isinstance(app.strategy, RsiMaCrossStrategy)
        assert app.strategy.name == "rsi_ma_cross_v2"
        assert app.strategy.stop_loss_pct == s.stop_loss_pct
        assert app._watchlist == list(s.target_markets)
        app.begin_session()
        app.trade_loop_once()

        # 예전 경로를 탔다: 종목 스캔 + 15분봉 200개 요청
        assert fake.ticker_calls == 1 and fake.snapshot_calls == 1
        assert sorted(fake.ohlcv_calls) == [(BTC, "minute15", 200), ("KRW-ETH", "minute15", 200)]
        assert sorted(app._watchlist) == [BTC, "KRW-ETH"]

        assert len(snaps) == 1
        snap = snaps[0]
        assert LEGACY_SNAPSHOT_KEYS <= set(snap), LEGACY_SNAPSHOT_KEYS - set(snap)
        assert snap["strategy_mode"] == "rsi_ma" and snap["trend_status"] == ""
        assert PATTERN_KEYS <= set(snap["pattern"])
        assert snap["pattern"]["filter_on"] == s.use_pattern_filter
        assert snap["pattern"]["entry_mode"] == s.pattern_entry_mode

        # 오름세가 강해지는 15분봉 -> 예전 '상승 추세 강화' 경로로 매수, 종목당 비중(30%) 적용
        buys = [o for o in fake.orders if o[0] == "buy"]
        assert buys, "예전 방식 매수가 나가야 한다"
        assert all(abs(o[2] - 1_000_000 * s.max_position_ratio) < 1e-6 for o in buys), buys
        assert all(t["strategy"] == "rsi_ma_cross_v2" for t in app.db.all_trades())

        # 예전 방식의 빠른 위험 점검(손절)은 계속 동작한다
        held = app._held_markets()
        assert held
        for h in held:                                   # 나머지는 본전 근처로 둔다
            fake.prices[h] = app.ledger.get_position(h).avg_price
        m = held[0]
        fake.prices[m] = app.ledger.get_position(m).avg_price * 0.5     # -50%
        app._fast_risk_check()
        assert app.ledger.get_position(m).volume == 0.0
        assert app._held_markets() == held[1:]
        sell_rows = [t for t in app.db.all_trades() if t["side"] == "sell"]
        assert len(sell_rows) == 1 and "손절" in sell_rows[0]["reason"]
        app.finish_session()


# ---------------------------------------------------------------------------
# (i) 설정 검증
# ---------------------------------------------------------------------------

@test
def test_i_config_validation():
    """(i) 잘못된 STRATEGY_MODE / BTC_TREND_SMA_DAYS 는 검증에서 한국어로 알려 준다"""
    with tempfile.TemporaryDirectory() as tmp:
        dbp = Path(tmp) / "data" / "trader.db"
        dbp.parent.mkdir(parents=True)
        keys = dict(db_path=dbp, upbit_access_key="AK", upbit_secret_key="SK")

        # 기본값: btc_trend / 50
        d = Settings(**keys)
        assert d.strategy_mode == "btc_trend" and d.btc_trend_sma_days == 50
        assert d.validate_strategy() == [] and d.validate_for_live() == []

        def with_env(**env):
            old = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            try:
                return Settings(**keys)
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

        # 환경변수 이름과 대소문자/공백 처리
        s = with_env(STRATEGY_MODE="  RSI_MA ", BTC_TREND_SMA_DAYS="100")
        assert s.strategy_mode == "rsi_ma" and s.btc_trend_sma_days == 100
        assert s.validate_for_live() == []
        assert with_env(STRATEGY_MODE="").strategy_mode == "btc_trend"

        # 알 수 없는 방식
        s = with_env(STRATEGY_MODE="turbo")
        probs = s.validate_for_live()
        assert any("STRATEGY_MODE" in p and "turbo" in p and "btc_trend" in p for p in probs), probs
        assert s.validate_strategy()

        # 범위 밖/숫자가 아닌 평균 기간
        for bad in ("19", "201", "0", "-5", "abc", "50일", "50.5"):
            s = with_env(BTC_TREND_SMA_DAYS=bad)
            probs = s.validate_for_live()
            assert any("BTC_TREND_SMA_DAYS" in p and "20~200" in p for p in probs), (bad, probs)
        for ok in ("20", "50", "200"):
            assert with_env(BTC_TREND_SMA_DAYS=ok).validate_for_live() == [], ok
        # rsi_ma 에서는 쓰지 않는 값이므로 문제 삼지 않는다
        assert with_env(STRATEGY_MODE="rsi_ma", BTC_TREND_SMA_DAYS="5").validate_for_live() == []

        # btc_trend 에서는 예전 방식 전용 검증이 실거래 시작을 막지 않는다
        legacy_bad = dict(strong_entry_rsi_max=90.0, stop_loss_pct=0.0, max_position_ratio=5.0,
                          pattern_entry_mode="???", auto_select_markets=False, target_markets=[],
                          risk_check_interval_sec=-1)
        assert Settings(**keys, **legacy_bad).validate_for_live() == []
        # 같은 값이 rsi_ma 에서는 예전처럼 걸린다
        probs = Settings(**keys, strategy_mode="rsi_ma", **legacy_bad).validate_for_live()
        for word in ("STRONG_ENTRY_RSI_MAX", "STOP_LOSS_PCT", "MAX_POSITION_RATIO",
                     "PATTERN_ENTRY_MODE", "TARGET_MARKETS", "RISK_CHECK_INTERVAL_SEC"):
            assert any(word in p for p in probs), (word, probs)
        # 공통 검증(API 키, 예산)은 btc_trend 에서도 그대로
        probs = Settings(db_path=dbp, upbit_access_key="", upbit_secret_key="",
                         auto_trading_budget_krw=0).validate_for_live()
        assert len(probs) == 3, probs

        # 실행기는 모의매매에서도 잘못된 방식/기간이면 시작하지 않는다
        import logging
        logging.disable(logging.CRITICAL)
        try:
            for kw in (dict(strategy_mode="turbo"), dict(btc_trend_sma_days=5),
                       dict(btc_trend_sma_days=500)):
                try:
                    TraderApp(make_settings(tmp, **kw))
                except SettingsError as e:
                    assert "STRATEGY_MODE" in str(e) or "BTC_TREND_SMA_DAYS" in str(e)
                else:
                    raise AssertionError(f"SettingsError 가 나야 한다: {kw}")
        finally:
            logging.disable(logging.NOTSET)
        assert config.STRATEGY_MODES == ("btc_trend", "rsi_ma")


# ---------------------------------------------------------------------------
# 실거래(LIVE) 회귀 테스트 - 검토에서 나온 문제들
#
# 진짜 ExchangeClient(실거래 모드)를 그대로 쓰고, 그 아래의 pyupbit 만 가짜로
# 바꾼다. 가짜 계좌는 업비트의 실제 규칙을 흉내 낸다.
#   - 시장가 매수: 주문 금액만큼 코인을 사고 수수료(0.05%)는 그 '위에' 따로 뗀다.
#     원화가 (주문 금액 + 수수료)보다 적으면 주문 전체가 거부된다.
#   - 5,000원 미만 주문은 거부된다.
#   - 실패하면 pyupbit 0.2.34 처럼 오류 이름만 print 하고 None 을 돌려준다.
# ---------------------------------------------------------------------------

class FakeUpbitAccount:
    """pyupbit.Upbit 자리에 끼우는 가짜 업비트 계좌."""

    def __init__(self, krw, coins=None, prices=None, buy_slip=0.0):
        self.krw = float(krw)
        self.coins = dict(coins or {})        # 통화 -> 수량 (사용자의 수동 보유분 포함)
        self.prices = dict(prices or {})      # 마켓 -> 현재가
        self.buy_slip = buy_slip              # 매수 체결가가 시세보다 비싼 정도
        self.order_log = []                   # (ACCEPTED|REJECTED|NOT_SENT, bid|ask, 마켓, 금액/수량, 메모)
        self.details = {}                     # uuid -> 주문 내역
        self.next_post = []                   # 다음 주문들의 사고: network_down | response_lost
        self.no_trade_scope = False           # 주문 권한 없는 API 키
        self.balance_failures = 0             # 남은 잔고 조회 실패 횟수 (-1 = 계속 실패)
        self.fail_balances_after_order = False
        self.detail_available = True

    # --- 조회 ---
    def get_balances(self):
        if self.balance_failures:
            if self.balance_failures > 0:
                self.balance_failures -= 1
            raise ConnectionError("network down (가짜)")
        out = [{"currency": "KRW", "balance": repr(self.krw), "locked": "0"}]
        out += [{"currency": c, "balance": repr(v), "locked": "0"} for c, v in self.coins.items()]
        return out

    def get_order(self, uuid, **_):
        if not self.detail_available or uuid not in self.details:
            print("ConnectionError")
            return None
        return dict(self.details[uuid])

    # --- 주문 ---
    def _fail(self, name):
        print(name)        # pyupbit 은 실패하면 오류 이름만 찍고 None 을 돌려준다
        return None

    def _accident(self):
        acc = self.next_post.pop(0) if self.next_post else "ok"
        if self.fail_balances_after_order:
            self.balance_failures = -1
        return acc

    def _accepted(self, side, market, amount, volume, funds, state):
        uuid = "00000000-0000-4000-8000-%012d" % (len(self.details) + 1)
        self.details[uuid] = {
            "uuid": uuid, "side": side, "market": market, "state": state,
            "executed_volume": repr(volume), "paid_fee": repr(funds * UPBIT_FEE_RATE),
            "trades_count": 1,
            "trades": [{"market": market, "volume": repr(volume), "funds": repr(funds)}],
        }
        self.order_log.append(("ACCEPTED", side, market, amount, ""))
        return {"uuid": uuid, "side": side, "market": market, "state": "wait"}

    def buy_market_order(self, ticker, price, **_):
        accident = self._accident()
        amount = float(price)
        if accident == "network_down":
            self.order_log.append(("NOT_SENT", "bid", ticker, amount, "network_down"))
            return self._fail("ConnectionError")
        if self.no_trade_scope:
            self.order_log.append(("REJECTED", "bid", ticker, amount, "out_of_scope"))
            return self._fail("OutOfScope")
        if amount < 5000:
            self.order_log.append(("REJECTED", "bid", ticker, amount, "under_min_total_bid"))
            return self._fail("UnderMinTotalBid")
        need = amount * (1 + UPBIT_FEE_RATE)
        if need > self.krw + 1e-9:
            self.order_log.append(("REJECTED", "bid", ticker, amount, "insufficient_funds_bid"))
            return self._fail("InsufficientFundsBid")
        fill = self.prices[ticker] * (1 + self.buy_slip)
        cur = ticker.split("-")[1]
        self.krw -= need
        self.coins[cur] = self.coins.get(cur, 0.0) + amount / fill
        resp = self._accepted("bid", ticker, amount, amount / fill, amount, "cancel")
        return self._fail("ReadTimeout") if accident == "response_lost" else resp

    def sell_market_order(self, ticker, volume, **_):
        accident = self._accident()
        vol = float(volume)
        cur = ticker.split("-")[1]
        if accident == "network_down":
            self.order_log.append(("NOT_SENT", "ask", ticker, vol, "network_down"))
            return self._fail("ConnectionError")
        if self.no_trade_scope:
            self.order_log.append(("REJECTED", "ask", ticker, vol, "out_of_scope"))
            return self._fail("OutOfScope")
        have = self.coins.get(cur, 0.0)
        if vol > have + 1e-12:
            self.order_log.append(("REJECTED", "ask", ticker, vol, "insufficient_funds_ask"))
            return self._fail("InsufficientFundsAsk")
        funds = vol * self.prices[ticker]
        if funds < 5000:
            self.order_log.append(("REJECTED", "ask", ticker, vol, "under_min_total_ask"))
            return self._fail("UnderMinTotalAsk")
        self.coins[cur] = have - vol
        self.krw += funds * (1 - UPBIT_FEE_RATE)
        resp = self._accepted("ask", ticker, vol, vol, funds, "done")
        return self._fail("ReadTimeout") if accident == "response_lost" else resp

    # --- 테스트용 요약 ---
    def accepted(self, side=None):
        return [o for o in self.order_log if o[0] == "ACCEPTED" and side in (None, o[1])]

    def rejected(self):
        return [o for o in self.order_log if o[0] == "REJECTED"]


class LiveWorld:
    """가짜 계좌 + 일봉 + '지금' 을 함께 굴린다 (가짜 pyupbit 모듈 역할도 한다)."""

    def __init__(self, account, completed=None, last_done="2026-12-07", m15=None):
        self.account = account
        self.completed = list(completed if completed is not None else [100_000_000.0] * 59)
        self.last_done = pd.Timestamp(last_done)
        self.now = [self.last_done.to_pydatetime().replace(tzinfo=UTC) + timedelta(days=1, minutes=2)]
        self.m15 = m15 or {}
        account.prices.setdefault(BTC, self.completed[-1])

    def new_day(self, close, price=None):
        """진행 중이던 일봉이 close 로 마감되고 새 일봉이 시작된다 (지금 = 09:02 KST)."""
        self.completed.append(float(close))
        self.last_done += pd.Timedelta(days=1)
        self.now[0] = self.last_done.to_pydatetime().replace(tzinfo=UTC) + timedelta(days=1, minutes=2)
        self.account.prices[BTC] = float(price if price is not None else close)

    # --- pyupbit 모듈 흉내 ---
    def Upbit(self, access, secret):
        return self.account

    def get_current_price(self, market, verbose=False):
        return self.account.prices.get(market)

    def get_ohlcv(self, market, interval="minute15", count=200):
        if (market, interval) == (BTC, "day"):
            forming = self.last_done + pd.Timedelta(days=1)
            return daily_df(self.completed + [self.account.prices[BTC]], forming)
        return self.m15.get((market, interval))

    def get_tickers(self, fiat="KRW"):
        return list(self.account.prices)

    @contextlib.contextmanager
    def installed(self):
        saved = exchange_mod.pyupbit
        exchange_mod.pyupbit = self
        try:
            yield self
        finally:
            exchange_mod.pyupbit = saved

    def start(self, tmp, **kw):
        """실거래 TraderApp 을 만든다 (재시작 흉내에도 쓴다). installed() 안에서 부른다."""
        snaps = []
        app = TraderApp(make_settings(tmp, live_trading=True, upbit_access_key="AK",
                                      upbit_secret_key="SK", **kw), on_tick=snaps.append)
        assert isinstance(app.exchange, ExchangeClient) and app.exchange.live_trading
        app.exchange._sleep = lambda sec: None          # 확인 대기를 기다리지 않는다
        if isinstance(app.strategy, BtcTrendStrategy):
            app.strategy.now_fn = lambda: self.now[0]
        return app, snaps


@contextlib.contextmanager
def captured_logs():
    rows = []

    class _H(logging.Handler):
        def emit(self, record):
            rows.append((record.levelname, record.getMessage()))

    h = _H()
    lg = logging.getLogger("runner")
    lg.addHandler(h)
    try:
        yield rows
    finally:
        lg.removeHandler(h)


def seed_ledger(tmp, budget, cash, positions, **extra):
    p = Path(tmp) / "data" / "ledger_state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {"budget_krw": budget, "cash_krw": cash, "realized_pnl_krw": 0.0,
            "positions": positions}
    data.update(extra)
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def ledger_matches_account(app, account, manual_btc=0.0):
    """장부의 BTC 수량 = 계좌 BTC - 수동 보유분, 장부 현금 <= 실제 원화."""
    led_btc = app.ledger.get_position(BTC).volume
    assert abs(led_btc - (account.coins.get("BTC", 0.0) - manual_btc)) < 1e-9, \
        (led_btc, account.coins.get("BTC", 0.0), manual_btc)
    assert app.ledger.cash_krw <= account.krw + 1e-6, (app.ledger.cash_krw, account.krw)


@test
def test_j_live_failed_orders_are_not_booked():
    """(j) [실거래] 업비트가 받지 않은 주문은 장부에 적지 않고 다음 주기에 다시 시도한다"""
    # (1) 추세 이탈 매도가 네트워크 오류로 한 번 실패 -> 장부는 그대로, 다음 주기에 매도
    acct = FakeUpbitAccount(krw=2_000_000)
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed(), captured_logs() as logs:
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        app.trade_loop_once()
        bought = app.ledger.get_position(BTC).volume
        assert len(acct.accepted("bid")) == 1 and bought > 0
        ledger_matches_account(app, acct)

        world.new_day(80_000_000)
        cash_before = app.ledger.cash_krw
        acct.next_post = ["network_down"]
        app.trade_loop_once()
        assert app.ledger.get_position(BTC).volume == bought, "실패한 매도를 장부에 적으면 안 된다"
        assert app.ledger.cash_krw == cash_before and acct.coins["BTC"] == bought
        assert app.ledger.pending_order is None      # 잔고로 '체결 안 됨' 을 확인했다
        ts = snaps[-1]["trend_status"]
        assert "→ 현금 대기" in ts and "실제로는 아직 보유 중" in ts and "ConnectionError" in ts, ts
        assert snaps[-1]["skip_summary"] == ts and list(snaps[-1]["holdings"]) == [BTC]
        assert any(lv == "ERROR" and "매도 주문 실패" in m for lv, m in logs), logs
        assert len(app.db.all_trades()) == 1

        app.trade_loop_once()                         # 네트워크 복구 -> 다시 시도해서 판다
        assert len(acct.accepted("ask")) == 1 and app.ledger.get_position(BTC).volume == 0.0
        assert abs(acct.coins["BTC"]) < 1e-12
        assert "주의" not in snaps[-1]["trend_status"]
        ledger_matches_account(app, acct)
        for _ in range(3):
            app.trade_loop_once()
        assert len(acct.order_log) == 3, acct.order_log    # 매수 1 + 실패 1 + 매도 1, 그 뒤 없음

    # (2) 주문 권한이 없는 API 키 -> 유령 포지션이 생기지 않고, 화면에 이유가 보인다
    acct = FakeUpbitAccount(krw=2_000_000)
    acct.no_trade_scope = True
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed(), captured_logs() as logs:
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        for _ in range(3):
            app.trade_loop_once()
        assert app.ledger.get_position(BTC).volume == 0.0 and app.ledger.cash_krw == 1_000_000
        assert acct.krw == 2_000_000 and snaps[-1]["holdings"] == {}
        ts = snaps[-1]["trend_status"]
        assert "→ 보유" in ts and "실제로는 아직 미보유" in ts and "OutOfScope" in ts, ts
        errors = [m for lv, m in logs if lv == "ERROR"]
        assert len(errors) == 1 and "주문하기" in errors[0], errors   # 같은 오류는 한 번만
        assert app.db.all_trades() == [] and snaps[-1]["session_trades"] == 0
        acct.no_trade_scope = False                   # 권한을 켜면 다음 주기에 산다
        app.trade_loop_once()
        assert len(acct.accepted("bid")) == 1 and "주의" not in snaps[-1]["trend_status"]
        ledger_matches_account(app, acct)

    # (3) 주문은 체결됐는데 응답만 못 받은 경우 -> 잔고 변화로 확인해 한 번만 기록, 재주문 없음
    acct = FakeUpbitAccount(krw=5_000_000)            # 원화가 넉넉해 재주문이 '가능한' 상황
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed():
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        acct.next_post = ["response_lost"]
        for _ in range(5):
            app.trade_loop_once()
        assert len(acct.accepted("bid")) == 1, acct.order_log
        ledger_matches_account(app, acct)
        assert abs(app.ledger.cash_krw - (1_000_000 - 999_500 * (1 + UPBIT_FEE_RATE))) < 1e-6
        assert len(app.db.all_trades()) == 1 and "주의" not in snaps[-1]["trend_status"]

    # (4) 응답도 못 받고 잔고 확인도 실패 -> '확인 대기' 로 두고 새 주문을 내지 않는다.
    #     프로그램을 껐다 켜도 유지되고, 잔고가 읽히면 체결을 확인해 한 번만 기록한다.
    acct = FakeUpbitAccount(krw=5_000_000)
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed(), captured_logs() as logs:
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        acct.next_post = ["response_lost"]
        acct.fail_balances_after_order = True
        app.trade_loop_once()
        acct.fail_balances_after_order = False
        assert len(acct.accepted("bid")) == 1
        assert app.ledger.get_position(BTC).volume == 0.0          # 아직 모른다 -> 적지 않음
        pending = app.ledger.pending_order
        assert pending and pending["market"] == BTC and pending["side"] == "buy", pending
        saved = json.loads((Path(tmp) / "data" / "ledger_state.json").read_text(encoding="utf-8"))
        assert saved["pending_order"]["request_amount"] == 999_500.0
        assert any(lv == "ERROR" and "주문 확인 대기" in m for lv, m in logs)

        app.trade_loop_once()                          # 잔고 조회가 계속 실패 -> 아무 주문도 없음
        assert len(acct.order_log) == 1 and app.ledger.pending_order
        assert "잔고 조회 실패" in snaps[-1]["trend_status"], snaps[-1]["trend_status"]

        app2, snaps2 = world.start(tmp)                # 재시작해도 확인 대기가 남아 있다
        assert app2.ledger.pending_order
        acct.balance_failures = 0                      # 네트워크 복구
        for _ in range(3):
            app2.trade_loop_once()
        assert app2.ledger.pending_order is None
        assert len(acct.accepted("bid")) == 1, acct.order_log      # 두 번 사지 않았다
        ledger_matches_account(app2, acct)
        rows = app2.db.all_trades()
        assert len(rows) == 1 and "잔고 변화로 체결을 확인" in rows[0]["reason"]

    # (5) 같은 상황인데 실제로는 주문이 도착하지 못한 경우 -> 확인 후 그 주기에 다시 주문
    acct = FakeUpbitAccount(krw=5_000_000)
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed():
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        acct.next_post = ["network_down"]
        acct.fail_balances_after_order = True
        app.trade_loop_once()
        acct.fail_balances_after_order = False
        assert app.ledger.pending_order and acct.accepted() == []
        acct.balance_failures = 0
        app.trade_loop_once()
        assert app.ledger.pending_order is None and len(acct.accepted("bid")) == 1
        ledger_matches_account(app, acct)

    # (6) 주문 내역 조회가 안 되면 잔고 변화로 실제 체결 값을 구한다 (추정값으로 적지 않는다)
    acct = FakeUpbitAccount(krw=3_000_000, coins={"BTC": 0.05}, buy_slip=0.002)
    acct.detail_available = False
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed():
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        app.trade_loop_once()
        ledger_matches_account(app, acct, manual_btc=0.05)

    # (7) 예전 방식(rsi_ma) 실거래도 거부된 주문을 체결로 적지 않는다
    acct = FakeUpbitAccount(krw=2_000_000, prices={BTC: 1200.0})
    acct.no_trade_scope = True
    world = LiveWorld(acct, m15={(BTC, "minute15"): m15_df(156, 1000.0)})
    with tempfile.TemporaryDirectory() as tmp, world.installed():
        logging.disable(logging.CRITICAL)
        try:
            app, snaps = world.start(tmp, strategy_mode="rsi_ma", auto_select_markets=False,
                                     target_markets=[BTC], pattern_learning_enabled=False)
            app.trade_loop_once()
            assert len(acct.rejected()) == 1 and app.ledger.get_position(BTC).volume == 0.0
            assert app.ledger.cash_krw == 1_000_000 and app.db.all_trades() == []
            acct.no_trade_scope = False
            app.trade_loop_once()
        finally:
            logging.disable(logging.NOTSET)
        # 받아들여진 주문은 예전과 똑같이(시세 기준 추정, 종목당 비중 30%) 기록된다
        assert len(acct.accepted("bid")) == 1 and acct.accepted("bid")[0][3] == 300_000.0
        price = float(m15_df(156, 1000.0)["close"].iloc[-1])
        pos = app.ledger.get_position(BTC)
        assert abs(pos.volume - 300_000 * (1 - UPBIT_FEE_RATE) / price) < 1e-9
        assert abs(app.ledger.cash_krw - 700_000) < 1e-6

    # (8) 예전 방식 실거래: 5,000원 미만 자투리는 (거부될) 주문을 보내지 않고 장부에서만 뺀다
    acct = FakeUpbitAccount(krw=2_000_000, coins={"BTC": 2.5}, prices={BTC: 1200.0})
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed():
        seed_ledger(tmp, 1_000_000, 995_000, {BTC: {"volume": 2.5, "cost_basis_krw": 5_000}})
        logging.disable(logging.CRITICAL)
        try:
            app, snaps = world.start(tmp, strategy_mode="rsi_ma", auto_select_markets=False,
                                     target_markets=[BTC], pattern_learning_enabled=False)
            assert app._execute_sell(BTC, 1200.0, "손절 (테스트)") is True      # 2.5개 = 3,000원
        finally:
            logging.disable(logging.NOTSET)
        assert acct.order_log == [] and acct.coins["BTC"] == 2.5
        assert app.ledger.get_position(BTC).volume == 0.0 and app.ledger.cash_krw == 995_000

    # (9) 주문은 접수됐지만 한 개도 체결되지 않고 취소된 경우 -> 장부에 적지 않는다
    acct = FakeUpbitAccount(krw=2_000_000)
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed():
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        real_buy = acct.buy_market_order

        def accepted_but_cancelled(ticker, price, **_):
            uuid = "00000000-0000-4000-8000-999999999999"
            acct.details[uuid] = {"uuid": uuid, "side": "bid", "state": "cancel",
                                  "executed_volume": "0", "paid_fee": "0", "trades": []}
            return {"uuid": uuid, "side": "bid", "state": "wait"}
        acct.buy_market_order = accepted_but_cancelled
        logging.disable(logging.CRITICAL)
        try:
            app.trade_loop_once()
        finally:
            logging.disable(logging.NOTSET)
        assert app.ledger.get_position(BTC).volume == 0.0 and app.ledger.cash_krw == 1_000_000
        assert "실제로는 아직 미보유" in snaps[-1]["trend_status"] and app.db.all_trades() == []
        acct.buy_market_order = real_buy
        app.trade_loop_once()
        assert len(acct.accepted("bid")) == 1
        ledger_matches_account(app, acct)


@test
def test_k_live_fee_on_top_sizing_and_manual_coins_untouched():
    """(k) [실거래] 수수료는 주문 금액 위에 붙는다 - 두 번째 매수도 통과하고 수동 보유 BTC 는 그대로"""
    MANUAL = 0.05
    acct = FakeUpbitAccount(krw=1_000_000, coins={"BTC": MANUAL})   # 원화 = 예산과 정확히 같음
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed():
        world.new_day(120_000_000)                                  # 위 -> 매수
        app, snaps = world.start(tmp)
        for _ in range(3):
            app.trade_loop_once()
        first = acct.accepted("bid")
        assert len(first) == 1 and first[0][3] == 999_500.0, acct.order_log
        ledger_matches_account(app, acct, MANUAL)
        # 장부에는 추정값이 아니라 실제 체결 값(체결 금액 + 수수료)이 적힌다
        assert abs(app.ledger.cash_krw - (1_000_000 - 999_500 * (1 + UPBIT_FEE_RATE))) < 1e-6
        assert abs(app.ledger.cash_krw - acct.krw) < 1e-6
        t = app.db.all_trades()[0]
        assert abs(t["krw_amount"] - 999_500 * (1 + UPBIT_FEE_RATE)) < 1e-6
        assert abs(t["fee_krw"] - 999_500 * UPBIT_FEE_RATE) < 1e-6 and t["mode"] == "live"

        world.new_day(80_000_000)                                   # 아래 -> 매도
        for _ in range(3):
            app.trade_loop_once()
        assert len(acct.accepted("ask")) == 1
        assert abs(acct.coins["BTC"] - MANUAL) < 1e-12, acct.coins
        ledger_matches_account(app, acct, MANUAL)
        assert abs(app.ledger.cash_krw - acct.krw) < 1e-6           # 장부 현금 = 실제 원화

        world.new_day(125_000_000)                                  # 다시 위 -> 두 번째 매수
        for _ in range(3):
            app.trade_loop_once()
        assert acct.rejected() == [], acct.order_log                # 잔고 부족으로 거부되지 않는다
        assert len(acct.accepted("bid")) == 2
        ledger_matches_account(app, acct, MANUAL)
        assert "→ 보유" in snaps[-1]["trend_status"] and "주의" not in snaps[-1]["trend_status"]

        world.new_day(80_000_000)                                   # 다시 아래 -> 매도
        for _ in range(20):
            app.trade_loop_once()
        assert [o[:2] for o in acct.order_log] == [("ACCEPTED", "bid"), ("ACCEPTED", "ask")] * 2
        assert abs(acct.coins["BTC"] - MANUAL) < 1e-12, "사용자가 직접 산 BTC 를 건드리면 안 된다"
        assert app.ledger.get_position(BTC).volume == 0.0
        assert snaps[-1]["session_trades"] == 4 and len(app.db.all_trades()) == 4

    # 체결가가 시세보다 0.2% 비싸도(슬리피지) 장부 수량 = 실제로 산 수량
    acct = FakeUpbitAccount(krw=3_000_000, coins={"BTC": MANUAL}, buy_slip=0.002)
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed():
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        app.trade_loop_once()
        ledger_matches_account(app, acct, MANUAL)
        assert app.ledger.get_position(BTC).volume < 999_500 / 120_000_000    # 추정보다 적게 샀다
        world.new_day(80_000_000)
        app.trade_loop_once()
        assert abs(acct.coins["BTC"] - MANUAL) < 1e-12, acct.coins

    # 예산은 100만원인데 업비트 원화는 60만원뿐 -> 있는 만큼만 사고, 거부/유령 포지션 없음
    acct = FakeUpbitAccount(krw=600_000)
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed(), captured_logs() as logs:
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        for _ in range(4):
            app.trade_loop_once()
        assert acct.rejected() == [] and len(acct.accepted("bid")) == 1, acct.order_log
        assert acct.accepted("bid")[0][3] == float(int(600_000 / (1 + UPBIT_FEE_RATE)))
        # 장부 BTC = 실제로 산 BTC. 못 쓴 예산 40만원은 장부 현금으로 남는다(유령 포지션 아님).
        assert abs(app.ledger.get_position(BTC).volume - acct.coins["BTC"]) < 1e-12
        assert abs(app.ledger.cash_krw - (1_000_000 - 599_700 * (1 + UPBIT_FEE_RATE))) < 1e-6
        assert sum(1 for lv, m in logs if lv == "WARNING" and "주문 가능 원화" in m) <= 2

    # 원화가 5,000원도 없으면 주문을 보내지 않고 화면에 이유를 적는다
    acct = FakeUpbitAccount(krw=3_000)
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed():
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        for _ in range(3):
            app.trade_loop_once()
        assert acct.order_log == [] and app.ledger.get_position(BTC).volume == 0.0
        assert "실제로는 아직 미보유" in snaps[-1]["trend_status"]
        assert "원화 잔고" in snaps[-1]["trend_status"], snaps[-1]["trend_status"]

    # 5,000원 미만 자투리(예전 방식에서 남은 XRP 3개 = 3,000원)는 주문을 보내지 않고
    # 장부에서만 뺀다. 판 것으로 적어 현금을 늘리지 않는다.
    acct = FakeUpbitAccount(krw=3_000_000, coins={"XRP": 3.0},
                            prices={"KRW-XRP": 1000.0})
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed(), captured_logs() as logs:
        seed_ledger(tmp, 1_000_000, 997_000,
                    {"KRW-XRP": {"volume": 3.0, "cost_basis_krw": 3_000}})
        world.new_day(80_000_000)                                   # 추세 아래 (BTC 매수 없음)
        app, snaps = world.start(tmp)
        for _ in range(5):
            app.trade_loop_once()
        assert acct.order_log == [], acct.order_log
        assert app.ledger.get_position("KRW-XRP").volume == 0.0
        assert app.ledger.cash_krw == 997_000 and acct.coins["XRP"] == 3.0
        assert sum(1 for lv, m in logs if lv == "WARNING" and "장부에서 뺐습니다" in m) == 1
        assert snaps[-1]["holdings"] == {}


@test
def test_l_live_ledger_reconciled_with_account():
    """(l) [실거래] 장부에 있는 수량이 계좌에 없으면 한 번 경고하고 장부를 실제 잔고에 맞춘다"""
    # (1) 봇이 BTC 보유 중인데 사용자가 업비트 앱에서 그 BTC 를 직접 팔았다
    acct = FakeUpbitAccount(krw=3_000_000)
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed(), captured_logs() as logs:
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        app.trade_loop_once()
        bought = app.ledger.get_position(BTC).volume
        cash0 = app.ledger.cash_krw
        acct.krw += acct.coins["BTC"] * 120_000_000                 # 앱에서 수동 매도
        acct.coins["BTC"] = 0.0

        world.new_day(80_000_000)
        del logs[:]
        for _ in range(10):
            app.trade_loop_once()
        warns = [m for lv, m in logs if lv in ("WARNING", "ERROR")]
        assert len(warns) == 1 and "장부 대조" in warns[0] and "봇 밖" in warns[0], warns
        assert app.ledger.get_position(BTC).volume == 0.0
        # 판 금액은 알 수 없으므로 현재가 기준 추정 금액을 현금으로 적는다
        assert abs(app.ledger.cash_krw - (cash0 + bought * 80_000_000 * (1 - UPBIT_FEE_RATE))) < 1e-3
        assert len(acct.order_log) == 1                             # 주문은 처음 매수뿐
        assert snaps[-1]["holdings"] == {} and "주의" not in snaps[-1]["trend_status"]
        row = app.db.all_trades()[-1]
        assert row["side"] == "sell" and "실제 주문 아님" in row["reason"]
        assert snaps[-1]["session_trades"] == 1                     # 봇이 낸 주문 수에는 안 들어간다

        world.new_day(130_000_000)                                  # 다시 추세 위 -> 다시 산다
        for _ in range(5):
            app.trade_loop_once()
        assert len(acct.accepted("bid")) == 2, acct.order_log
        ts = snaps[-1]["trend_status"]
        assert "→ 보유" in ts and "주의" not in ts and list(snaps[-1]["holdings"]) == [BTC]
        ledger_matches_account(app, acct)

    # (2) 정리 대상 알트(XRP 300개)를 사용자가 이미 직접 팔았다 -> 경고 1번, 주문 0건
    acct = FakeUpbitAccount(krw=3_000_000, prices={"KRW-XRP": 1000.0})
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed(), captured_logs() as logs:
        seed_ledger(tmp, 1_000_000, 700_000,
                    {"KRW-XRP": {"volume": 300.0, "cost_basis_krw": 300_000}})
        world.new_day(80_000_000)
        app, snaps = world.start(tmp)
        del logs[:]
        for _ in range(10):
            app.trade_loop_once()
        warns = [m for lv, m in logs if lv in ("WARNING", "ERROR")]
        assert len(warns) == 1 and "KRW-XRP" in warns[0] and "장부 대조" in warns[0], warns
        assert acct.order_log == [] and app.ledger.get_position("KRW-XRP").volume == 0.0
        assert snaps[-1]["holdings"] == {} and snaps[-1]["holdings_value_krw"] == 0.0

    # (3) 사용자가 같은 코인을 따로 들고 있으면 장부 수량까지만 팔고 나머지는 그대로
    acct = FakeUpbitAccount(krw=3_000_000, coins={"XRP": 1300.0, "BTC": 0.05, "ETH": 2.0},
                            prices={"KRW-XRP": 1000.0, "KRW-ETH": 5_000_000.0})
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed():
        seed_ledger(tmp, 1_000_000, 700_000,
                    {"KRW-XRP": {"volume": 300.0, "cost_basis_krw": 300_000}})
        world.new_day(80_000_000)
        app, snaps = world.start(tmp)
        for _ in range(3):
            app.trade_loop_once()
        assert [o[:4] for o in acct.order_log] == [("ACCEPTED", "ask", "KRW-XRP", 300.0)]
        assert acct.coins == {"XRP": 1000.0, "BTC": 0.05, "ETH": 2.0}
        rows = app.db.all_trades()
        assert len(rows) == 1 and rows[0]["reason"] == LEGACY_CLEANUP_REASON

    # (4) 잔고 조회 '실패' 는 '잔고 0' 이 아니다 -> 장부를 고치지 않고 주문도 내지 않는다
    acct = FakeUpbitAccount(krw=3_000_000)
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed(), captured_logs() as logs:
        world.new_day(120_000_000)
        app, snaps = world.start(tmp)
        app.trade_loop_once()
        bought = app.ledger.get_position(BTC).volume
        world.new_day(80_000_000)
        acct.balance_failures = -1
        del logs[:]
        for _ in range(4):
            app.trade_loop_once()
        assert app.ledger.get_position(BTC).volume == bought and len(acct.order_log) == 1
        ts = snaps[-1]["trend_status"]
        assert "실제로는 아직 보유 중" in ts and "잔고 조회 실패" in ts, ts
        assert sum(1 for lv, m in logs if lv == "WARNING" and "잔고를 조회하지 못했습니다" in m) == 1
        acct.balance_failures = 0
        app.trade_loop_once()
        assert len(acct.accepted("ask")) == 1 and app.ledger.get_position(BTC).volume == 0.0

    # (5) 예전 방식이 추정으로 적어 둔 수량이 실제보다 아주 조금 많으면 조용히 바로잡는다
    acct = FakeUpbitAccount(krw=3_000_000, coins={"BTC": 0.00831254})
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed(), captured_logs() as logs:
        seed_ledger(tmp, 1_000_000, 500.0,
                    {BTC: {"volume": 0.008325, "cost_basis_krw": 999_500}})
        world.new_day(80_000_000)
        app, snaps = world.start(tmp)
        del logs[:]
        app.trade_loop_once()
        assert [lv for lv, m in logs if lv in ("WARNING", "ERROR")] == []
        assert [o[:2] for o in acct.order_log] == [("ACCEPTED", "ask")]
        assert abs(acct.order_log[0][3] - 0.00831254) < 1e-12 and abs(acct.coins["BTC"]) < 1e-12
        rows = app.db.all_trades()
        assert len(rows) == 1 and abs(rows[0]["realized_pnl_krw"]
                                      - (0.00831254 * 80_000_000 * (1 - UPBIT_FEE_RATE) - 999_500)) < 1e-3


@test
def test_m_ledger_file_is_never_silently_reset():
    """(m) 장부 파일: 원자적 저장 + 백업, 읽지 못하면 실거래를 시작하지 않는다"""
    # 저장은 임시 파일 -> 바꿔치기, 직전 내용은 .bak
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "data" / "ledger_state.json"
        led = AutoLedger(path, 1_000_000)
        assert led.created_new and led.load_error == "" and path.exists()
        led.record_buy(BTC, 400_000, 0.004, 200)
        led.record_buy("KRW-ETH", 100_000, 0.02, 50)
        bak = json.loads(led.backup_path.read_text(encoding="utf-8"))
        cur = json.loads(path.read_text(encoding="utf-8"))
        assert list(bak["positions"]) == [BTC] and sorted(cur["positions"]) == [BTC, "KRW-ETH"]
        assert not list(path.parent.glob("*.tmp"))
        led.set_pending_order({"market": BTC, "side": "buy"})
        again = AutoLedger(path, 1_000_000)
        assert not again.created_new and again.load_error == ""
        assert again.cash_krw == 500_000 and again.get_position(BTC).volume == 0.004
        assert again.pending_order == {"market": BTC, "side": "buy"}
        again.set_pending_order(None)
        assert AutoLedger(path, 1_000_000).pending_order is None
        assert "pending_order" not in json.loads(path.read_text(encoding="utf-8"))

    # 실거래로 BTC 보유 중 장부가 반쯤 쓰인 채 깨졌다 -> 재시작을 거부한다 (두 번 사지 않는다)
    acct = FakeUpbitAccount(krw=2_000_000)
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed():
        world.new_day(120_000_000)
        app, _ = world.start(tmp)
        app.trade_loop_once()
        assert len(acct.accepted("bid")) == 1
        path = Path(tmp) / "data" / "ledger_state.json"
        good = path.read_text(encoding="utf-8")
        path.write_text(good[: len(good) // 2], encoding="utf-8")      # 깨진 파일
        broken = path.read_text(encoding="utf-8")

        led = AutoLedger(path, 1_000_000)
        assert led.load_error and not led.created_new
        assert path.read_text(encoding="utf-8") == broken, "깨진 파일을 덮어쓰면 안 된다"

        logging.disable(logging.CRITICAL)
        try:
            try:
                world.start(tmp)
            except SettingsError as e:
                assert "장부" in str(e) and "ledger_state.json.bak" in str(e), str(e)
            else:
                raise AssertionError("깨진 장부로 실거래를 시작하면 안 된다")
        finally:
            logging.disable(logging.NOTSET)
        assert len(acct.order_log) == 1                               # 두 번째 매수 없음
        assert path.read_text(encoding="utf-8") == broken

        # 본 파일이 없고 백업만 남은 경우도 새 장부로 시작하지 않는다
        path.unlink()
        assert AutoLedger(path, 1_000_000).load_error and not path.exists()
        try:
            world.start(tmp)
        except SettingsError as e:
            assert "백업" in str(e)
        else:
            raise AssertionError("백업만 남은 상태로 실거래를 시작하면 안 된다")

        # 사용자가 백업을 복구하면 다시 이어서 돈다 (추가 매수 없음)
        path.write_text(good, encoding="utf-8")
        app3, _ = world.start(tmp)
        app3.trade_loop_once()
        assert len(acct.order_log) == 1
        ledger_matches_account(app3, acct)

    # 모의매매는 깨진 장부여도 시작하되(실제 돈과 무관) 경고하고, 깨진 파일은 따로 보관한다
    with tempfile.TemporaryDirectory() as tmp, captured_logs() as logs:
        path = seed_ledger(tmp, 1_000_000, 1_000_000, {})
        path.write_text("{ 깨진", encoding="utf-8")
        fake = FakeExchange(ohlcv={(BTC, "day"): daily_df(UP_COMPLETED + [1.0], FORMING)},
                            prices={BTC: 100.0})
        app, _ = make_app(tmp, fake, [BEFORE_9KST])
        assert any(lv == "WARNING" and "장부 파일을 읽을 수 없어" in m for lv, m in logs)
        app.trade_loop_once()
        assert len(fake.orders) == 1
        assert path.with_name("ledger_state.json.corrupt").read_text(encoding="utf-8") == "{ 깨진"
        json.loads(path.read_text(encoding="utf-8"))

    # 실거래인데 장부 파일이 아예 없으면(새 폴더) 눈에 띄게 경고한다
    acct = FakeUpbitAccount(krw=2_000_000)
    world = LiveWorld(acct)
    with tempfile.TemporaryDirectory() as tmp, world.installed(), captured_logs() as logs:
        world.new_day(80_000_000)
        assert not runner.ledger_state_path(make_settings(tmp)).exists()
        app, _ = world.start(tmp)
        assert app.ledger.created_new
        assert any(lv == "WARNING" and "장부 파일이 없어 새 장부로 시작" in m for lv, m in logs)
        assert runner.ledger_state_path(app.settings) == app.ledger.state_path
        del logs[:]
        world.start(tmp)                                               # 두 번째부터는 경고 없음
        assert not any("장부 파일이 없어" in m for lv, m in logs)


@test
def test_n_fast_pc_clock_never_uses_forming_candle():
    """(n) PC 시계가 빨라도 진행 중인 일봉으로 매매하지 않는다"""
    strat = BtcTrendStrategy(sma_days=50)
    # 진짜 시각은 12/09 23:58 UTC (12/09 일봉 진행 중, 130 으로 급등 중).
    df = daily_df(DOWN_COMPLETED + [130.0], FORMING)
    true_now = datetime(2026, 12, 9, 23, 58, tzinfo=UTC)
    assert strat.decide(df, PositionState(), now=true_now).signal == "hold"   # 12/08 은 평균 아래
    for skew in (timedelta(seconds=130), timedelta(minutes=3), timedelta(hours=3),
                 timedelta(hours=9), timedelta(days=2)):
        st = strat.evaluate(df, now=true_now + skew)
        assert st.above is None, (skew, st)                # 12/09 일봉(130)을 쓰지 않는다
        assert strat.decide(df, PositionState(), now=true_now + skew).signal == "hold"
        assert strat.decide(df, PositionState(entry_price=100.0),
                            now=true_now + skew).signal == "hold"
    assert "PC 시계" in strat.evaluate(df, now=true_now + timedelta(minutes=3)).reason
    # 시계가 느린 경우는 판단이 늦어질 뿐이다 (하루 전 일봉으로도 매매하지 않는다)
    df2 = daily_df(DOWN_COMPLETED + [130.0, 1.0], "2026-12-10")
    slow = datetime(2026, 12, 9, 23, 30, tzinfo=UTC)       # 진짜는 12/10 00:30
    st = strat.evaluate(df2, now=slow)
    assert st.above is False and str(st.candle_date) == LAST_DONE, st

    # 실행 루프에서도 주문이 나가지 않는다 (검토에서 재현한 상황: 3분 빠른 시계)
    with tempfile.TemporaryDirectory() as tmp:
        now = [true_now + timedelta(minutes=3)]
        fake = FakeExchange(ohlcv={(BTC, "day"): df}, prices={BTC: 130.0})
        app, snaps = make_app(tmp, fake, now)
        for _ in range(3):
            app.trade_loop_once()
        assert fake.orders == [] and "판단 보류" in snaps[-1]["trend_status"]
        # 진짜로 마감되고(95, 평균 아래) 새 일봉이 생긴 뒤에야 판단한다
        fake.ohlcv[(BTC, "day")] = daily_df(DOWN_COMPLETED + [95.0, 96.0], "2026-12-10")
        now[0] = datetime(2026, 12, 10, 0, 5, tzinfo=UTC)
        app.trade_loop_once()
        assert fake.orders == [] and "→ 현금 대기 (2026-12-09 일봉 기준)" in snaps[-1]["trend_status"]


if __name__ == "__main__":
    print(f"\n모든 테스트 통과: {len(PASSED)}개")
