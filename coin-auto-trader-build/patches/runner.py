"""
메인 실행 루프.

설정된 주기(TRADE_LOOP_INTERVAL_MIN)마다 대상 마켓들을 순회하며:
  1. 최근 캔들을 가져와 전략에 판단을 맡기고
  2. ledger.py 규칙 안에서만 매수/매도 크기를 정하고
  3. exchange.py 로 주문(모의 또는 실제)을 실행하고
  4. db.py 에 시세/매매/잔고 스냅샷을 기록한다.

동시에 REPORT_INTERVAL_HOURS 주기로 report.py 를 호출해 리포트를 생성한다.

안전장치:
- .env 의 LIVE_TRADING 이 true 이고, config.validate_for_live() 를 통과해야만
  실주문을 시도한다. 기본값(false)에서는 항상 모의매매.
- 하루 손실 한도(DAILY_LOSS_LIMIT_RATIO)를 넘으면 그날은 매수를 중단한다
  (보유 포지션 매도/리스크 관리는 계속 동작).

매매 방식 (STRATEGY_MODE)
------------------------
- btc_trend (기본): BTC 추세 모드. KRW-BTC 하나만 보고, 완성된 일봉 종가가
  N일 평균 위면 전액 보유 / 아니면 전액 현금. 종목 선정, 패턴 학습, 빠른 위험
  점검(손절/트레일링), 일일 손실 한도는 이 모드에서 전부 건너뛴다 - 그런 장치를
  섞으면 실제 데이터로 검증한 규칙과 다른 것이 되기 때문이다.
  수익 전략이 아니라 비트코인을 들고 갈 때 손실을 줄이는 규칙이다.
- rsi_ma: 예전 방식. 위 설명 그대로 동작한다.

BTC 추세 모드의 실거래 안전장치 (실제 계좌와 장부가 어긋나지 않게)
------------------------------------------------------------------
- 매 주기 먼저 업비트 잔고를 읽는다. 읽지 못하면 그 주기에는 매매하지 않는다.
- 업비트가 받지 않은 주문(거부/네트워크 오류)은 장부에 적지 않고 다음 주기에
  다시 시도한다. 주문이 나갔는지 알 수 없으면 잔고로 확인될 때까지 새 주문을
  내지 않는다 (같은 주문이 두 번 나가는 일을 막는다).
- 매수 금액은 장부 현금과 실제 원화 잔고 중 작은 쪽으로 잡고, 장부에는 추정값이
  아니라 업비트의 실제 체결 값(체결 수량, 체결 금액 + 수수료)을 적는다.
- 장부에 있는 수량이 실제 계좌에 없으면(사용자가 앱에서 직접 판 경우 등) 한 번
  경고하고 장부를 실제 잔고에 맞춘다. 그래야 다음 매수/매도 판단이 이어진다.
"""
from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from datetime import datetime, timedelta
from typing import Callable, Optional

from config import Settings, load_settings
from db import Database
from exchange import ExchangeClient, OrderError, UPBIT_FEE_RATE
from ledger import AutoLedger, LedgerError
from market_screener import scan_top_candidates
from strategy import DEFAULT_STRATEGY, BtcTrendStrategy
import patterns as pattern_mod
import report as report_mod

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("runner")

MODE_BTC_TREND = "btc_trend"
MODE_RSI_MA = "rsi_ma"
BTC_MARKET = "KRW-BTC"
MIN_ORDER_KRW = 5000   # 업비트 원화마켓 최소 주문 금액
LEGACY_CLEANUP_REASON = "BTC 추세 모드 전환 - 기존 보유 정리"
OUTSIDE_SALE_REASON = "봇 밖에서 처분된 수량을 장부에서 정리 (실제 주문 아님, 금액은 현재가 추정)"
DUST_WRITE_OFF_REASON = "5,000원 미만이라 업비트에서 팔 수 없어 장부에서 제외 (실제 주문 아님)"


def ledger_state_path(settings: Settings):
    """자동매매 장부 파일의 위치. 화면(app.py)이 시작 전에 파일이 있는지 볼 때도 쓴다."""
    return settings.db_path.parent / "ledger_state.json"


class SettingsError(Exception):
    """실거래 전환에 필요한 설정이 미비할 때 발생 (GUI/CLI가 각자의 방식으로 처리)."""


class TraderApp:
    def __init__(self, settings: Settings, on_tick: Optional[Callable[[dict], None]] = None):
        self.settings = settings
        # 매매 방식은 모의매매에서도 반드시 확인한다. 잘못 적은 값으로 엉뚱한
        # 방식이 조용히 돌면 사용자는 그 사실을 알 방법이 없다.
        strategy_problems = settings.validate_strategy()
        if strategy_problems:
            for p in strategy_problems:
                log.error("  - %s", p)
            raise SettingsError("매매 방식 설정에 문제가 있습니다: " + " / ".join(strategy_problems))
        self.mode: str = settings.strategy_mode
        self.btc_trend_mode: bool = self.mode == MODE_BTC_TREND
        self.db = Database(settings.db_path)
        self.exchange = ExchangeClient(
            settings.upbit_access_key, settings.upbit_secret_key, settings.live_trading
        )
        self.ledger = AutoLedger(ledger_state_path(settings), settings.auto_trading_budget_krw)
        self._check_ledger_file()
        if self.btc_trend_mode:
            self.strategy = BtcTrendStrategy(sma_days=settings.btc_trend_sma_days)
        else:
            self.strategy = DEFAULT_STRATEGY(
                stop_loss_pct=settings.stop_loss_pct,
                trail_start_pct=settings.trail_start_pct,
                trail_drawdown_pct=settings.trail_drawdown_pct,
                take_profit_pct=settings.take_profit_pct,
                max_hold_bars=settings.max_hold_bars,
                use_pullback_entry=settings.use_pullback_entry,
                pullback_rsi_below=settings.pullback_rsi_below,
                use_strong_trend_entry=settings.use_strong_trend_entry,
                strong_entry_rsi_max=settings.strong_entry_rsi_max,
                pullback_max_rsi_jump=settings.pullback_max_rsi_jump,
            )
        self.on_tick = on_tick  # GUI 등에서 매 루프 결과를 받아가기 위한 콜백 (선택)
        self.last_snapshot: dict = {}
        self._day_start_value: float | None = None
        self._day_start_date = None
        self._last_report_at: datetime | None = None
        self._watchlist: list[str] = (
            [BTC_MARKET] if self.btc_trend_mode else list(settings.target_markets)
        )
        # BTC 추세 모드 표시용 (화면/로그에 쓰는 한 줄 요약과 세부 값)
        self.trend_status: str = ""
        self.trend_detail: dict = {}
        self._last_trend_logged: str = ""
        # 이번 주기에 '목표(보유/현금)대로 되지 못한 이유' 와 '매매를 막은 이유'.
        # 화면의 추세 한 줄에 덧붙여, 목표와 실제가 다를 때 사용자가 알 수 있게 한다.
        self._trend_issue: str = ""
        self._trade_block: str = ""
        self._log_seen: dict[str, str] = {}   # 같은 경고를 매 주기 되풀이하지 않기 위함
        self._last_scan_at: datetime | None = None
        self._last_scan_summary: str = ""

        # 구동 세션 (구동 시간 / 구간 손익 집계용)
        self._session_id: int | None = None
        self._session_started_at: datetime | None = None
        self._session_start_realized: float = 0.0
        self._session_trade_count: int = 0

        self._last_account_error = ""

        # 이번 주기에 '왜 매수하지 않았는지' 를 세는 곳.
        # 매매가 뜸할 때 어느 관문이 막고 있는지 추측하지 않고 바로 보기 위함이다.
        self._skip_counts: dict[str, int] = {}
        self.last_skip_summary: str = ""

        # 상승 기록용 기준가 (market -> (관측시각, 기준가))
        self._rise_baseline: dict[str, tuple[datetime, float]] = {}

        # 상승 패턴 학습
        self.pattern_model_path = settings.db_path.parent / "pattern_model.json"
        # BTC 추세 모드에서는 패턴 모델을 아예 읽지 않는다 (매매에 쓰지 않음).
        self.pattern_model = (
            None if self.btc_trend_mode
            else pattern_mod.PatternModel.load(self.pattern_model_path)
        )
        self.pattern_stats: dict = {}
        self._last_train_at: datetime | None = None

        if settings.live_trading:
            problems = settings.validate_for_live()
            if problems:
                for p in problems:
                    log.error("  - %s", p)
                raise SettingsError(
                    "실거래(LIVE_TRADING=true) 설정에 문제가 있습니다: " + " / ".join(problems)
                )
            log.warning(
                "⚠️  실거래 모드로 시작합니다. 자동매매 예산: %s원, 대상: %s",
                f"{settings.auto_trading_budget_krw:,.0f}",
                BTC_MARKET if self.btc_trend_mode
                else ("자동 선정" if settings.auto_select_markets else settings.target_markets),
            )
        else:
            log.info(
                "모의매매(paper) 모드로 시작합니다. 실제 주문은 나가지 않습니다. "
                "실거래로 전환하려면 .env 의 LIVE_TRADING=true 로 바꾸세요."
            )
        if self.btc_trend_mode:
            log.info(
                "BTC 추세 모드: 비트코인(KRW-BTC)만 거래합니다. 완성된 일봉 종가가 "
                "%d일 평균보다 높으면 전액 보유, 아니면 전액 현금입니다 (판단 기준은 "
                "하루 한 번, 한국시간 오전 9시에 마감되는 일봉 / 매매는 한 달에 1~2번 정도).",
                settings.btc_trend_sma_days,
            )
            log.info(
                "이 모드는 수익 전략이 아니라 비트코인을 들고 갈 때 손실을 줄이는 "
                "규칙입니다. 하락장·횡보장에서 현금 보유를 이기지는 못하며, 이 규칙 "
                "자체도 과거에 최대 약 45~50%% 까지 밀린 적이 있습니다. 종목 선정, "
                "패턴 학습, 손절/트레일링, 일일 손실 한도는 이 모드에서 쓰지 않습니다."
            )
        elif settings.auto_select_markets:
            log.info(
                "종목 자동 선정 모드: 매 %d분마다 전체 원화마켓을 스캔해 상위 %d개를 "
                "후보로 삼고, 그 안에서 RSI+이동평균 전략이 매수 타이밍을 판단합니다.",
                settings.market_rescan_interval_min, settings.top_n_markets,
            )

    def _check_ledger_file(self) -> None:
        """장부 파일을 못 읽었거나 새로 만든 경우의 처리.

        장부를 잃은 채 실거래를 시작하면 봇이 이미 사 둔 코인을 모르고 예산만큼
        또 산다. 그래서 읽지 못한 장부로는 실거래를 시작하지 않는다.
        """
        led = self.ledger
        path = led.state_path
        if led.load_error:
            if self.settings.live_trading:
                raise SettingsError(
                    f"자동매매 장부 파일을 읽을 수 없습니다 ({path}): {led.load_error}. "
                    "실거래에서는 장부 없이 시작하면 봇이 이미 사 둔 코인을 모르고 예산만큼 "
                    "다시 살 수 있어 시작하지 않습니다. 해결 방법: (1) 같은 폴더의 "
                    f"{led.backup_path.name} 을 {path.name} 으로 복사해 복구합니다. 단, "
                    "백업은 마지막 저장 바로 전 내용이라 마지막 매매 한 건이 빠져 있을 수 "
                    "있으니, 업비트 앱의 실제 보유와 다르면 (2)로 하세요. (2) 업비트 앱에서 "
                    "자동매매로 산 코인을 직접 정리한 뒤 두 파일을 모두 지우고 다시 시작합니다."
                )
            log.warning(
                "자동매매 장부 파일을 읽을 수 없어(%s) 새 장부로 시작합니다 (모의매매라 "
                "실제 돈과는 무관). 읽지 못한 파일은 같은 폴더에 따로 보관합니다.",
                led.load_error)
        elif self.settings.live_trading and led.created_new:
            log.warning(
                "⚠️  자동매매 장부 파일이 없어 새 장부로 시작합니다 (현금 %s원, 보유 코인 "
                "없음): %s. 예전에 다른 폴더에서 이 봇으로 실거래를 했다면 그때 산 코인은 "
                "이 장부가 모릅니다 - 지금 중지하고 예전 폴더의 data 폴더를 이 프로그램 "
                "옆으로 옮긴 뒤 다시 시작하세요.",
                f"{led.cash_krw:,.0f}", path)

    def _log_changed(self, key: str, level: int, message: str) -> None:
        """같은 내용이 매 주기 되풀이될 때는 처음(그리고 내용이 바뀔 때)만 남긴다."""
        if self._log_seen.get(key) == message:
            log.debug("%s", message)
            return
        self._log_seen[key] = message
        log.log(level, "%s", message)

    def _price_lookup(self, cache: dict):
        def _fn(market: str) -> float:
            if market not in cache:
                cache[market] = self.exchange.get_current_price(market)
            return cache[market]
        return _fn

    def _maybe_reset_day(self, price_cache: dict) -> None:
        today = datetime.now().date()
        if self._day_start_date != today:
            self._day_start_date = today
            self._day_start_value = self.ledger.total_value(self._price_lookup(price_cache))
            log.info("새 거래일 시작. 기준 자산: %.0f원", self._day_start_value)

    def _held_markets(self) -> list[str]:
        return [m for m, pos in self.ledger.positions.items() if pos.volume > 0]

    def _maybe_refresh_watchlist(self) -> None:
        """AUTO_SELECT_MARKETS=true 면 주기적으로 전체 마켓을 스캔해 감시 종목을
        갱신한다. 이미 보유 중인 종목은 스캔 결과와 무관하게 항상 감시 목록에
        남겨서 (매도 판단을 계속 할 수 있도록) 절대 누락되지 않게 한다."""
        if not self.settings.auto_select_markets:
            self._watchlist = list(self.settings.target_markets)
            return

        now = datetime.now()
        interval = timedelta(minutes=self.settings.market_rescan_interval_min)
        held = self._held_markets()
        if self._last_scan_at is not None and now - self._last_scan_at < interval:
            # 재스캔 주기가 안 됐어도 보유 종목은 항상 포함되도록 보정
            self._watchlist = sorted(set(self._watchlist) | set(held))
            return

        try:
            candidates = scan_top_candidates(
                self.exchange,
                top_n=self.settings.top_n_markets,
                min_volume_krw=self.settings.min_24h_volume_krw,
                max_change_rate_for_entry=self.settings.max_24h_change_rate_for_entry,
                min_change_rate_for_entry=self.settings.min_24h_change_rate_for_entry,
                exclude_markets=self.settings.exclude_markets,
            )
        except Exception:
            log.exception("마켓 자동 스캔 실패 - 이번 주기는 기존 감시 목록으로 진행")
            self._watchlist = sorted(set(self._watchlist) | set(held))
            return

        screened = [c.market for c in candidates]
        self._watchlist = sorted(set(screened) | set(held))
        self._last_scan_at = now
        self._last_scan_summary = (
            "; ".join(f"{c.market}({c.reason})" for c in candidates) or "후보 없음"
        )
        log.info("종목 스캔 결과 (상위 %d): %s", self.settings.top_n_markets, self._last_scan_summary)
        if held:
            log.info("보유 중이라 감시 유지되는 종목: %s", held)

    # ---------- 구동 세션 ----------

    def begin_session(self) -> None:
        """봇 구동 시작을 기록한다. 구동 시간과 구간 손익의 기준점이 된다."""
        self.db.close_orphan_sessions()   # 지난번 비정상 종료 흔적 정리
        try:
            start_value = self.ledger.total_value(lambda m: self._safe_price(m))
        except Exception:
            start_value = self.ledger.cash_krw
        self._session_started_at = datetime.now()
        self._session_start_realized = self.ledger.realized_pnl_krw
        self._session_trade_count = 0
        self._session_id = self.db.start_session(
            "live" if self.settings.live_trading else "paper",
            self.ledger.budget_krw, start_value,
        )
        log.info("구동 시작 (세션 #%d). 시작 자산 %.0f원", self._session_id, start_value)

    def finish_session(self, reason: str = "정상 종료") -> None:
        if self._session_id is None:
            return
        try:
            end_value = self.ledger.total_value(lambda m: self._safe_price(m))
        except Exception:
            end_value = self.ledger.cash_krw
        realized = self.ledger.realized_pnl_krw - self._session_start_realized
        self.db.end_session(self._session_id, end_value, realized,
                            self._session_trade_count, reason)
        log.info("구동 종료 (세션 #%d). 구동 시간 %s, 이번 구간 실현손익 %.0f원, 매매 %d회",
                 self._session_id, self.uptime_text(), realized, self._session_trade_count)
        self._session_id = None
        self._session_started_at = None

    def _safe_price(self, market: str) -> float:
        """현재가 조회 실패 시 0 으로 처리 (세션 집계가 예외로 깨지지 않게)."""
        try:
            return self.exchange.get_current_price(market)
        except Exception:
            return 0.0

    def uptime_seconds(self) -> float:
        if self._session_started_at is None:
            return 0.0
        return max((datetime.now() - self._session_started_at).total_seconds(), 0.0)

    def uptime_text(self) -> str:
        sec = int(self.uptime_seconds())
        days, rem = divmod(sec, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, _ = divmod(rem, 60)
        parts = []
        if days:
            parts.append(f"{days}일")
        if hours or days:
            parts.append(f"{hours}시간")
        parts.append(f"{minutes}분")
        return " ".join(parts)

    # ---------- 상승 패턴 학습 ----------

    def prepare_patterns(self, progress=None) -> dict:
        """구동 시작 시 호출. 상승 패턴 표본이 목표치보다 적으면 과거 데이터로
        채운 뒤 학습한다. 이미 충분하면 학습만 다시 한다."""
        if self.btc_trend_mode:
            log.info("BTC 추세 모드에서는 상승 패턴 학습을 쓰지 않으므로 건너뜁니다.")
            return {}
        if not self.settings.pattern_learning_enabled:
            log.info("패턴 학습이 꺼져 있습니다 (PATTERN_LEARNING_ENABLED=false).")
            return {}
        try:
            model, stats = pattern_mod.ensure_trained(
                self.exchange, self.db, self.pattern_model_path,
                target_rising=self.settings.pattern_target_rising,
                threshold=self.settings.pattern_min_proba,
                rise_threshold_pct=self.settings.pattern_rise_threshold_pct,
                horizon=self.settings.pattern_horizon_bars,
                progress=progress,
            )
        except Exception:
            log.exception("패턴 학습 중 오류 - 매매는 그대로 계속합니다.")
            return {}
        if model is not None:
            self.pattern_model = model
            self._last_train_at = datetime.now()
        self.pattern_stats = stats or {}
        return self.pattern_stats

    def _maybe_retrain(self) -> None:
        if self.btc_trend_mode:
            return
        if not self.settings.pattern_learning_enabled:
            return
        hours = self.settings.pattern_retrain_hours
        if hours <= 0:
            return
        now = datetime.now()
        if self._last_train_at is not None and now - self._last_train_at < timedelta(hours=hours):
            return
        try:
            model = pattern_mod.train(self.db,
                                      threshold=self.settings.pattern_min_proba)
        except Exception:
            log.exception("패턴 재학습 실패 - 기존 모델을 계속 사용합니다.")
            self._last_train_at = now
            return
        if model is not None:
            model.save(self.pattern_model_path)
            self.pattern_model = model
        self._last_train_at = now

    def pattern_summary(self) -> dict:
        """GUI 표시용 학습 현황."""
        if self.btc_trend_mode:
            # 이 모드에서는 패턴 모델이 매매에 전혀 관여하지 않는다. 화면이
            # '반영 중' 으로 오해하지 않도록 꺼진 상태로 알려 준다. 키 구성은
            # 예전과 같게 유지한다 (화면 코드가 그대로 읽는다).
            return {
                "total": self.db.count_patterns(),
                "rising": self.db.count_patterns(label=1),
                "target": self.settings.pattern_target_rising,
                "trained_at": "",
                "accuracy": 0.0,
                "n_samples": 0,
                "filter_on": False,
                "entry_mode": "off",
                "rise_threshold_pct": self.settings.pattern_rise_threshold_pct,
                "horizon_bars": self.settings.pattern_horizon_bars,
                "is_useful": False,
                "applying": False,
                "val_precision": 0.0,
                "val_base_rate": 0.0,
                "val_signals": 0,
                "val_samples": 0,
                "edge": 0.0,
                "z_score": 0.0,
                "threshold": self.settings.pattern_min_proba,
                "active": False,
                "note": "BTC 추세 모드에서는 패턴 학습을 사용하지 않습니다",
            }
        m = self.pattern_model
        applying = bool(self.settings.use_pattern_filter
                        and m is not None and getattr(m, "is_useful", False))
        return {
            "total": self.db.count_patterns(),
            "rising": self.db.count_patterns(label=1),
            "target": self.settings.pattern_target_rising,
            "trained_at": m.trained_at if m else "",
            "accuracy": m.accuracy if m else 0.0,
            "n_samples": m.n_samples if m else 0,
            "filter_on": self.settings.use_pattern_filter,
            "entry_mode": self.settings.pattern_entry_mode,
            "rise_threshold_pct": self.settings.pattern_rise_threshold_pct,
            "horizon_bars": self.settings.pattern_horizon_bars,
            "is_useful": bool(getattr(m, "is_useful", False)) if m else False,
            "applying": applying,
            "val_precision": getattr(m, "val_precision", 0.0) if m else 0.0,
            "val_base_rate": getattr(m, "val_base_rate", 0.0) if m else 0.0,
            "val_signals": getattr(m, "val_signals", 0) if m else 0,
            "val_samples": getattr(m, "val_samples", 0) if m else 0,
            "edge": getattr(m, "edge", 0.0) if m else 0.0,
            "z_score": getattr(m, "z_score", 0.0) if m else 0.0,
            "threshold": getattr(m, "threshold", self.settings.pattern_min_proba) if m
                         else self.settings.pattern_min_proba,
        }

    # ---------- 상승 기록 ----------

    def _maybe_record_rise(self, market: str, price: float) -> None:
        """구동 중 감시 종목이 기준가 대비 일정 % 이상 오르면 기록한다.

        기준가는 값이 더 내려갈 때만 낮춘다. 그래야 천천히 오르는 흐름도
        누적으로 잡힌다 (매 루프마다 기준을 갱신하면 완만한 상승을 놓친다)."""
        now = datetime.now()
        base = self._rise_baseline.get(market)
        if base is None or price < base[1]:
            self._rise_baseline[market] = (now, price)
            return

        base_ts, base_price = base
        if base_price <= 0:
            return
        change_pct = (price - base_price) / base_price * 100
        if change_pct < self.settings.rise_record_threshold_pct:
            return

        window_min = max(int((now - base_ts).total_seconds() // 60), 1)
        held = self.ledger.get_position(market).volume > 0
        self.db.log_rise_event(self._session_id, market, base_price, price,
                               window_min, held)
        log.info("[상승] %s %+.2f%% (%.0f→%.0f, %d분)%s", market, change_pct,
                 base_price, price, window_min, " *보유중*" if held else "")
        self._rise_baseline[market] = (now, price)   # 기록 후 기준 갱신

    def trade_loop_once(self) -> None:
        if self.btc_trend_mode:
            self._btc_trend_loop_once()
            return
        price_cache: dict[str, float] = {}
        self._skip_counts = {}
        self._maybe_reset_day(price_cache)
        self._maybe_refresh_watchlist()

        loss_exceeded = self.ledger.daily_loss_exceeded(
            self._price_lookup(price_cache),
            self.settings.daily_loss_limit_ratio,
            self._day_start_value or self.ledger.budget_krw,
        )
        if loss_exceeded:
            log.warning("일일 손실 한도 초과 - 오늘은 신규 매수를 중단합니다 (보유분 관리만 계속).")

        for market in self._watchlist:
            try:
                self._process_market(market, allow_buy=not loss_exceeded, price_cache=price_cache)
            except Exception:
                log.exception("마켓 %s 처리 중 오류", market)

        total_value = self.ledger.total_value(self._price_lookup(price_cache))
        holdings_value = total_value - self.ledger.cash_krw
        self.db.log_ledger_snapshot(self.ledger.cash_krw, holdings_value, self.ledger.budget_krw)

        self.last_snapshot = {
            "ts": datetime.now(),
            "cash_krw": self.ledger.cash_krw,
            "holdings_value_krw": holdings_value,
            "total_value_krw": total_value,
            "budget_krw": self.ledger.budget_krw,
            "pnl_krw": total_value - self.ledger.budget_krw,
            "pnl_pct": ((total_value - self.ledger.budget_krw) / self.ledger.budget_krw * 100)
                        if self.ledger.budget_krw else 0.0,
            "watchlist": list(self._watchlist),
            "holdings": {m: p.volume for m, p in self.ledger.positions.items() if p.volume > 0},
            "live_trading": self.settings.live_trading,
            "uptime_sec": self.uptime_seconds(),
            "uptime_text": self.uptime_text(),
            "session_id": self._session_id,
            "session_realized_pnl_krw": self.ledger.realized_pnl_krw - self._session_start_realized,
            "session_trades": self._session_trade_count,
            "pattern": self.pattern_summary(),
            "account": self.account_overview(total_value),
            "skip_summary": self.last_skip_summary,
            "strategy_mode": self.mode,
            "trend_status": "",
        }
        if self.on_tick:
            try:
                self.on_tick(self.last_snapshot)
            except Exception:
                log.exception("on_tick 콜백 처리 중 오류")

        self._log_skip_summary()
        self._maybe_retrain()
        self._maybe_generate_report()

    # ---------- BTC 추세 모드 ----------

    def _btc_safe_price_lookup(self, cache: dict):
        """평가액 계산용 현재가 조회. 조회에 실패한 종목은 평균 매수가로 대신한다
        (정리 못 한 예전 종목 하나 때문에 화면 갱신 전체가 깨지지 않게)."""
        def _fn(market: str) -> float:
            if market not in cache:
                try:
                    cache[market] = self.exchange.get_current_price(market)
                except Exception:
                    log.debug("%s 현재가 조회 실패 - 평균 매수가로 평가", market, exc_info=True)
                    return self.ledger.get_position(market).avg_price
            return cache[market]
        return _fn

    def _btc_trend_loop_once(self) -> None:
        """BTC 추세 모드의 한 주기.

        종목 선정, 패턴 수집/학습/필터, 상승 기록, 일일 손실 한도는 여기서
        호출하지 않는다. 판단은 '지금 상태' 만 보고 하므로(완성된 일봉이 평균
        위인가 + 지금 들고 있는가) 매 주기 다시 계산해도 같은 일봉으로는 주문이
        한 번만 나간다.
        """
        price_cache: dict[str, float] = {}
        self._skip_counts = {}
        self._watchlist = [BTC_MARKET]
        self._trend_issue = ""
        self._trade_block = ""

        # 0) 실거래: 실제 계좌부터 확인한다 (잔고 조회, 미확인 주문, 장부 대조).
        if self.settings.live_trading:
            try:
                self._live_precheck(price_cache)
            except Exception:
                log.exception("실거래 사전 점검 중 오류 - 이번 주기는 매매하지 않습니다")
                self._trade_block = "실거래 사전 점검 오류로 이번 주기 매매 보류"

        # 1) 예전 방식에서 남은 다른 코인을 먼저 정리한다 (판 돈까지 BTC 판단에 쓴다).
        if not self._trade_block:
            self._liquidate_legacy_positions(price_cache)

        # 2) 비트코인 판단과 주문
        try:
            self._process_btc_trend(price_cache)
        except Exception:
            log.exception("BTC 추세 판단 중 오류 - 이번 주기는 아무 매매도 하지 않습니다")
            self.trend_status = "BTC 추세 판단 실패 - 다음 주기에 다시 시도합니다"
            self.trend_detail = {}

        if self.trend_status != self._last_trend_logged:
            log.info("[BTC 추세] %s", self.trend_status)
            self._last_trend_logged = self.trend_status
        else:
            log.debug("[BTC 추세] %s", self.trend_status)

        lookup = self._btc_safe_price_lookup(price_cache)
        total_value = self.ledger.total_value(lookup)
        holdings_value = total_value - self.ledger.cash_krw
        self.db.log_ledger_snapshot(self.ledger.cash_krw, holdings_value, self.ledger.budget_krw)

        # account_overview 가 last_skip_summary 를 비우므로 먼저 부르고,
        # 그 뒤에 이번 주기 요약(추세 한 줄)을 넣는다.
        account = self.account_overview(total_value)
        self.last_skip_summary = self.trend_status

        self.last_snapshot = {
            "ts": datetime.now(),
            "cash_krw": self.ledger.cash_krw,
            "holdings_value_krw": holdings_value,
            "total_value_krw": total_value,
            "budget_krw": self.ledger.budget_krw,
            "pnl_krw": total_value - self.ledger.budget_krw,
            "pnl_pct": ((total_value - self.ledger.budget_krw) / self.ledger.budget_krw * 100)
                        if self.ledger.budget_krw else 0.0,
            "watchlist": list(self._watchlist),
            "holdings": {m: p.volume for m, p in self.ledger.positions.items() if p.volume > 0},
            "live_trading": self.settings.live_trading,
            "uptime_sec": self.uptime_seconds(),
            "uptime_text": self.uptime_text(),
            "session_id": self._session_id,
            "session_realized_pnl_krw": self.ledger.realized_pnl_krw - self._session_start_realized,
            "session_trades": self._session_trade_count,
            "pattern": self.pattern_summary(),
            "account": account,
            "skip_summary": self.trend_status,
            "strategy_mode": self.mode,
            "trend_status": self.trend_status,
            "trend": dict(self.trend_detail),
        }
        if self.on_tick:
            try:
                self.on_tick(self.last_snapshot)
            except Exception:
                log.exception("on_tick 콜백 처리 중 오류")

        self._maybe_generate_report()

    def _liquidate_legacy_positions(self, price_cache: dict) -> None:
        """예전 방식(rsi_ma)에서 사 둔 다른 코인을 전부 판다.

        BTC 추세 모드는 비트코인만 들거나 전액 현금이어야 한다. 대상은 자동매매
        장부에 기록된 수량뿐이다 - _execute_sell 이 장부 수량(실거래에서는 실제
        잔고와 비교해 더 작은 쪽)까지만 팔기 때문에, 사용자가 직접 사서 들고 있는
        코인은 건드리지 않는다. 실패한 종목은 다음 주기에 다시 시도한다.
        """
        leftovers = [m for m in self._held_markets() if m != BTC_MARKET]
        if not leftovers:
            return
        log.warning("BTC 추세 모드 전환: 예전 방식에서 남은 자동매매 보유 종목 %d개를 "
                    "정리합니다 (자동매매 장부 수량만, 수동 보유분은 건드리지 않음): %s",
                    len(leftovers), leftovers)
        for market in leftovers:
            try:
                price = self.exchange.get_current_price(market)
            except Exception:
                log.exception("%s 현재가 조회 실패 - 이번 주기에는 정리하지 못했습니다 "
                              "(다음 주기에 다시 시도)", market)
                continue
            price_cache[market] = price
            if self._execute_sell(market, price, LEGACY_CLEANUP_REASON):
                self._note_skip("기존 보유 정리")
            else:
                log.warning("%s 기존 보유 정리 매도가 실행되지 않았습니다 "
                            "(다음 주기에 다시 시도)", market)

    # ---------- BTC 추세 모드: 실거래 계좌 확인 ----------

    def _live_balances(self) -> Optional[dict]:
        """실제 계좌 잔고 {통화: (주문 가능 수량, 주문에 묶인 수량)}. 조회 실패면 None.

        '조회 실패' 와 '정말 0' 을 구분해야 한다. 실패를 0 으로 착각하면 사용자가
        판 것으로 오해해 장부를 고치게 되고, 반대로 0 을 실패로 착각하면 영영
        정리되지 않는다. 그래서 사유를 함께 주는 fetch_balances 를 쓴다.
        """
        try:
            balances, error = self.exchange.fetch_balances()
        except Exception as exc:
            balances, error = [], f"{type(exc).__name__}: {exc}"
        if error:
            self._log_changed("balance", logging.WARNING,
                              f"업비트 잔고를 조회하지 못했습니다 - 확인될 때까지 매매를 "
                              f"보류합니다: {error}")
            return None
        self._log_seen.pop("balance", None)
        out: dict[str, tuple[float, float]] = {}
        for b in balances:
            try:
                out[str(b.get("currency"))] = (float(b.get("balance", 0) or 0),
                                               float(b.get("locked", 0) or 0))
            except (TypeError, ValueError):
                continue
        return out

    def _live_precheck(self, price_cache: dict) -> None:
        balances = self._live_balances()
        if balances is None:
            self._trade_block = "업비트 잔고 조회 실패로 이번 주기 매매 보류"
            return
        if self.ledger.pending_order:
            self._resolve_pending_order(balances)
        self._reconcile_ledger(balances, price_cache)

    def _remember_pending_order(self, market: str, side: str, err: OrderError,
                                request_amount: float, quote_price: float,
                                reason: str) -> None:
        """결과를 확인하지 못한 주문을 장부 파일에 적어 둔다.

        확인이 끝날 때까지(다음 주기에 잔고를 읽어 비교) 새 주문을 내지 않는다.
        프로그램을 껐다 켜도 유지된다.
        """
        before = err.before or {}
        self.ledger.set_pending_order({
            "market": market, "side": side,
            "coin_before": float(before.get("coin", 0.0)),
            "krw_before": float(before.get("krw", 0.0)),
            "request_amount": float(request_amount),
            "quote_price": float(quote_price),
            "reason": reason,
            "ts": datetime.now().isoformat(timespec="seconds"),
        })
        self._trade_block = "직전 주문의 결과를 확인하는 중이라 새 주문 보류"
        log.error("[주문 확인 대기] %s 주문이 나갔는지 확인하지 못했습니다. 다음 주기에 "
                  "업비트 잔고로 체결 여부를 확인하며, 그때까지 새 주문을 내지 않습니다.",
                  market)

    def _resolve_pending_order(self, balances: dict) -> None:
        """결과를 몰랐던 주문이 체결됐는지 잔고 변화로 가려 장부에 반영한다."""
        p = self.ledger.pending_order or {}
        try:
            market, side = str(p["market"]), str(p["side"])
            before = {"coin": float(p["coin_before"]), "krw": float(p["krw_before"])}
            request_amount = float(p["request_amount"])
            quote_price = float(p["quote_price"])
        except (KeyError, TypeError, ValueError):
            log.error("확인 대기 중이던 주문 기록을 해석할 수 없어 지웁니다: %s", p)
            self.ledger.set_pending_order(None)
            return
        currency = market.split("-")[1]
        after = {"coin": sum(balances.get(currency, (0.0, 0.0))),
                 "krw": sum(balances.get("KRW", (0.0, 0.0)))}
        fill = ExchangeClient.fill_from_balance_change(
            market, side, before, after, request_amount, quote_price)
        side_kr = "매수" if side == "buy" else "매도"
        if fill is None:
            log.warning("[주문 확인] 응답을 받지 못했던 %s %s 주문은 체결되지 않은 것으로 "
                        "확인했습니다 (잔고 변화 없음). 필요하면 이번 주기에 다시 주문합니다.",
                        market, side_kr)
        else:
            reason = (str(p.get("reason") or "") +
                      " (주문 응답을 받지 못해 잔고 변화로 체결을 확인)").strip()
            log.warning("[주문 확인] 응답을 받지 못했던 %s %s 주문이 체결된 것을 잔고로 "
                        "확인해 장부에 반영합니다.", market, side_kr)
            if side == "buy":
                self._book_buy(fill, reason)
            else:
                self._book_sell(fill, reason)
        self.ledger.set_pending_order(None)

    def _reconcile_ledger(self, balances: dict, price_cache: dict) -> None:
        """장부에 있는 수량이 실제 계좌에 없으면 장부를 실제 잔고에 맞춘다.

        사용자가 봇이 산 코인을 업비트 앱에서 직접 판 경우가 대표적이다. 그대로
        두면 봇은 '보유 중' 이라 믿고 팔지도(잔고 없음) 사지도(이미 보유) 못한 채
        멈춘다. 부족한 수량은 '봇 밖에서 처분됨' 으로 보고 장부에서 빼며, 판 돈은
        계좌에 원화로 있을 것이므로 현재가 기준 추정 금액을 자동매매 현금에 적는다
        (실제 매수는 어차피 실제 원화 잔고를 넘지 못한다). 조회에 '성공' 했을 때만
        한다 - 조회 실패를 잔고 0 으로 착각하지 않는다.
        """
        for market in self._held_markets():
            pos = self.ledger.get_position(market)
            actual = sum(balances.get(market.split("-")[1], (0.0, 0.0)))
            ledger_volume = pos.volume
            if actual >= ledger_volume * (1 - 1e-9):
                continue
            missing = ledger_volume - actual
            try:
                if market not in price_cache:
                    price_cache[market] = self.exchange.get_current_price(market)
                price = price_cache[market]
            except Exception:
                self._log_changed(
                    f"reconcile:{market}", logging.WARNING,
                    f"{market}: 장부 수량({ledger_volume:.8f})이 실제 잔고({actual:.8f})보다 많지만 "
                    "현재가를 조회하지 못해 장부 정리를 다음 주기로 미룹니다.")
                continue
            self._log_seen.pop(f"reconcile:{market}", None)
            value = missing * price
            if actual > 0 and value < MIN_ORDER_KRW:
                # 예전 방식이 시세로 추정해 적은 수량과 실제 체결 수량의 작은 차이.
                self.ledger.correct_volume(market, actual)
                log.info("[장부 대조] %s 장부 수량 %.8f → 실제 잔고 %.8f 로 바로잡았습니다 "
                         "(차이 약 %s원 - 추정 수량과 실제 체결 수량의 차이).",
                         market, ledger_volume, actual, f"{value:,.0f}")
                continue
            fee = value * UPBIT_FEE_RATE
            credit = value - fee
            realized = self.ledger.record_sell(market, missing, credit, fee)
            self.db.log_trade(market, "sell", price, missing, credit, fee,
                              OUTSIDE_SALE_REASON, "live", self.strategy.name, realized)
            log.warning(
                "[장부 대조] %s: 자동매매 장부에는 %.8f개가 있는데 실제 계좌에는 %.8f개뿐입니다. "
                "부족한 %.8f개는 봇 밖(업비트 앱 등)에서 처분된 것으로 보고 장부에서 뺐습니다. "
                "얼마에 팔렸는지는 알 수 없어 현재가(%s원) 기준 약 %s원을 자동매매 현금으로 "
                "적었습니다(추정). 실제와 다르면 자동매매 예산을 조정하세요.",
                market, ledger_volume, actual, missing, f"{price:,.0f}", f"{credit:,.0f}")

    # ---------- BTC 추세 모드: 판단과 주문 ----------

    def _process_btc_trend(self, price_cache: dict) -> None:
        n = self.settings.btc_trend_sma_days
        # 진행 중인 오늘 일봉이 섞여 와도 전략이 스스로 걸러내므로 넉넉히 받는다.
        df = self.exchange.get_ohlcv(BTC_MARKET, interval="day", count=n + 15)
        # 추세 계산은 한 번만 한다. 화면의 한 줄 요약과 주문 판단이 같은 순간의
        # 같은 계산에서 나와야 한다.
        status = self.strategy.evaluate(df)
        position = self.ledger.position_state(BTC_MARKET)
        holding = position.has_position
        self.trend_detail = {
            "above": status.above,
            "close": status.close,
            "sma": status.sma,
            "n": status.n,
            "candle_date": str(status.candle_date) if status.candle_date else "",
            "completed_candles": status.completed,
            "holding": holding,
        }
        if status.above is None:
            # 판단할 수 없으면 지금 상태를 그대로 둔다 (사지도 팔지도 않는다).
            self.trend_status = status.summary()
            self._note_skip("판단 보류")
            return

        decision = self.strategy.decide_from_status(status, position)
        self.trend_status = status.summary()

        # 주문/평가에 쓸 현재가. 실패하면 방금 받은 일봉의 마지막 값으로 대신한다.
        try:
            price = self.exchange.get_current_price(BTC_MARKET)
        except Exception:
            log.debug("BTC 현재가 조회 실패 - 일봉 마지막 값 사용", exc_info=True)
            price = float(df["close"].iloc[-1])
        price_cache[BTC_MARKET] = price
        self.db.log_price(BTC_MARKET, price)

        if self._trade_block:
            # 실제 계좌를 확인하지 못한 주기에는 주문하지 않는다 (다음 주기에 다시).
            self._trend_issue = self._trade_block
        elif decision.signal == "sell":
            if self._execute_sell(BTC_MARKET, price, decision.reason):
                self._note_skip("매도 실행")
        elif status.above:
            # 추세가 위다 = 전액 비트코인이어야 한다.
            if decision.signal == "buy":
                self._buy_btc_with_all_cash(price, decision.reason)
            elif holding:
                # 이미 들고 있는데 현금이 의미 있게 남아 있는 경우(예전 방식에서 일부만
                # 사 둔 BTC, 방금 정리한 다른 코인 대금, 예산 증액)에는 남은 현금도
                # 넣어 '전액 보유' 를 맞춘다. 수수료만큼 남는 잔돈으로 주문이 반복되지
                # 않도록 전체 자산의 2% 이상일 때만 한다.
                cash = self.ledger.cash_krw
                total = cash + self.ledger.get_position(BTC_MARKET).volume * price
                if cash >= MIN_ORDER_KRW and total > 0 and cash >= total * 0.02:
                    self._buy_btc_with_all_cash(
                        price, f"BTC 추세 유지 중 남은 현금 추가 매수 - 종가 > {status.n}일 평균 "
                               f"(종가 {status.close:,.0f}원, {status.n}일 평균 {status.sma:,.0f}원, "
                               f"{status.candle_date} 일봉 기준)")

        # 목표(보유/현금)와 실제 장부 상태가 다르면 화면의 한 줄에 그 사실을 적는다.
        # '→ 보유' 라고만 보이는데 실제로는 못 산 상태인 것을 사용자가 모르면 안 된다.
        holding_now = self.ledger.get_position(BTC_MARKET).volume > 0
        self.trend_detail["holding"] = holding_now
        if status.above and not holding_now:
            note = self._trend_issue or "아직 매수하지 못했습니다"
            self.trend_status = (f"{status.summary()} | 주의: 실제로는 아직 미보유 - {note} "
                                 "(다음 주기에 다시 시도)")
        elif not status.above and holding_now:
            note = self._trend_issue or "아직 매도하지 못했습니다"
            self.trend_status = (f"{status.summary()} | 주의: 실제로는 아직 보유 중 - {note} "
                                 "(다음 주기에 다시 시도)")
        elif self._trade_block:
            self.trend_status = f"{status.summary()} | 주의: {self._trade_block}"

    def _buy_btc_with_all_cash(self, price: float, reason: str) -> bool:
        """자동매매 현금 전부로 비트코인을 산다 (종목당 비중 제한을 쓰지 않는다).

        수수료까지 합쳐 현금을 넘지 않도록 주문 금액을 현금 / (1 + 수수료율) 로
        잡고 원 단위로 내린다. 그래서 수수료만큼(약 0.05%)의 잔돈이 현금에 남는다.

        실거래에서는 '장부 현금' 과 '실제 원화 잔고' 중 작은 쪽을 기준으로 한다.
        업비트는 시장가 매수 수수료를 주문 금액 위에 따로 떼므로, 실제 원화가
        (주문 금액 + 수수료)보다 조금이라도 적으면 주문 전체가 거부된다.
        """
        live = self.settings.live_trading
        cash = self.ledger.cash_krw
        available = cash
        if live:
            if self._trade_block:
                self._trend_issue = self._trade_block
                return False
            balances = self._live_balances()
            if balances is None:
                self._trend_issue = "업비트 잔고 조회 실패로 매수 보류"
                return False
            real_krw = balances.get("KRW", (0.0, 0.0))[0]
            if real_krw < cash:
                self._log_changed(
                    "krw_short", logging.WARNING,
                    f"업비트의 주문 가능 원화({real_krw:,.0f}원)가 자동매매 장부 현금"
                    f"({cash:,.0f}원)보다 적습니다. 실제 잔고만큼만 삽니다 (예산만큼 "
                    "사려면 업비트에 원화를 입금하세요).")
                available = real_krw
            else:
                self._log_seen.pop("krw_short", None)
        krw_amount = float(int(available / (1 + UPBIT_FEE_RATE)))
        if krw_amount < MIN_ORDER_KRW:
            if live and available < cash:
                msg = (f"BTC 매수 신호지만 업비트의 주문 가능 원화가 {available:,.0f}원뿐이라 "
                       "최소 주문 금액(5,000원)에 못 미쳐 사지 못합니다.")
                self._trend_issue = "업비트 원화 잔고가 최소 주문 금액(5,000원) 미만"
            else:
                msg = (f"BTC 매수 신호지만 자동매매 현금이 {cash:,.0f}원뿐이라 업비트 최소 주문 "
                       "금액(5,000원)에 못 미쳐 사지 못합니다.")
                self._trend_issue = "자동매매 현금이 최소 주문 금액(5,000원) 미만"
            self._log_changed("buy_skip", logging.INFO, msg)
            self._note_skip("예산 부족")
            return False
        self._log_seen.pop("buy_skip", None)
        try:
            order = self.exchange.buy_market(BTC_MARKET, krw_amount, price)
        except OrderError as e:
            self._log_changed("buy_fail", logging.ERROR, f"{BTC_MARKET} 매수 주문 실패: {e}")
            self._trend_issue = f"매수 주문 실패 ({e.code or '사유 미상'})"
            if e.uncertain:
                self._remember_pending_order(BTC_MARKET, "buy", e, krw_amount, price, reason)
            return False
        except Exception:
            log.exception("%s 매수 주문 실패", BTC_MARKET)
            self._trend_issue = "매수 주문 실패"
            return False
        self._log_seen.pop("buy_fail", None)
        if live:
            try:
                order = self._confirm_live_fill(order)
            except OrderError as e:
                log.error("%s", e)
                self._trend_issue = "매수 주문이 체결되지 않음"
                return False
        if not self._book_buy(order, reason):
            return False
        self._note_skip("매수 실행")
        return True

    def _confirm_live_fill(self, order):
        """실거래 주문의 실제 체결 값(체결 수량, 체결 금액, 수수료)으로 바꾼다.

        확인에 실패해도 주문은 이미 나갔으므로 추정값으로라도 반드시 장부에 적는다.
        체결 없이 취소된 주문이면 OrderError 가 올라온다.
        """
        try:
            confirmed = self.exchange.confirm_fill(order)
        except OrderError:
            raise
        except Exception:
            log.exception("%s 체결 내역 확인 중 오류 - 시세 기준 추정값으로 기록합니다",
                          order.market)
            return order
        if not confirmed.confirmed:
            log.warning("%s 주문의 실제 체결 값을 확인하지 못해 시세 기준 추정값으로 장부에 "
                        "적습니다. 다음 주기의 장부 대조에서 실제 잔고와 다시 맞춥니다.",
                        order.market)
        return confirmed

    def _book_buy(self, order, reason: str) -> bool:
        """체결된 매수를 장부와 DB 에 적는다."""
        mode = "live" if self.settings.live_trading else "paper"
        cost = order.krw_amount
        if self.settings.live_trading and cost > self.ledger.cash_krw:
            # 실거래에서 이미 체결된 주문은 어떤 경우에도 장부에서 빠지면 안 된다.
            log.warning("%s 매수에 든 금액(%s원)이 자동매매 장부 현금(%s원)보다 많습니다. "
                        "장부 현금을 0원으로 하고 매수는 그대로 기록합니다.",
                        order.market, f"{cost:,.0f}", f"{self.ledger.cash_krw:,.0f}")
            cost = self.ledger.cash_krw
        try:
            self.ledger.record_buy(order.market, cost, order.volume, order.fee_krw)
        except LedgerError:
            log.exception("장부 기록 실패 (매수 금액이 자동매매 현금을 넘음) - 확인 필요")
            return False
        self.db.log_trade(order.market, "buy", order.price, order.volume, cost,
                          order.fee_krw, reason, mode, self.strategy.name)
        self._session_trade_count += 1
        log.info("[매수] %s %.0f원 @ %.0f (%s)", order.market, cost, order.price, reason)
        return True

    def _book_sell(self, order, reason: str) -> bool:
        """체결된 매도를 장부와 DB 에 적는다 (BTC 추세 모드의 주문 확인용)."""
        mode = "live" if self.settings.live_trading else "paper"
        volume = min(order.volume, self.ledger.get_position(order.market).volume)
        if volume <= 0:
            log.error("%s 매도가 체결됐지만 장부에 해당 수량이 없습니다 - 확인 필요", order.market)
            return False
        realized = self.ledger.record_sell(order.market, volume, order.krw_amount, order.fee_krw)
        self.db.log_trade(order.market, "sell", order.price, volume, order.krw_amount,
                          order.fee_krw, reason, mode, self.strategy.name, realized)
        self._session_trade_count += 1
        log.info("[매도] %s %.0f원 @ %.0f 실현손익 %.0f원 (%s)", order.market,
                 order.krw_amount, order.price, realized, reason)
        return True

    def _log_skip_summary(self) -> None:
        """이번 주기에 각 종목이 어떻게 처리됐는지 한 줄로 남긴다.

        매매가 뜸하다고 느껴질 때 어느 관문이 막고 있는지 바로 알 수 있다.
        """
        if not self._skip_counts:
            self.last_skip_summary = ""
            return
        order = ["매수 실행", "이미 보유 중", "매수 신호 없음", "패턴 모델이 거부",
                 "예산 부족", "일일 손실 한도", "매도 신호 구간", "캔들 부족"]
        parts = [f"{k} {self._skip_counts[k]}" for k in order if self._skip_counts.get(k)]
        for k, v in self._skip_counts.items():
            if k not in order:
                parts.append(f"{k} {v}")
        self.last_skip_summary = " / ".join(parts)
        log.info("[이번 주기] 감시 %d종목 → %s",
                 len(self._watchlist), self.last_skip_summary)

    def _process_market(self, market: str, allow_buy: bool, price_cache: dict) -> None:
        df = self.exchange.get_ohlcv(market, interval="minute15", count=200)
        if df is None or len(df) < 30:
            log.warning("%s 캔들 데이터를 충분히 가져오지 못했습니다.", market)
            self._note_skip("캔들 부족")
            return

        price = float(df["close"].iloc[-1])
        price_cache[market] = price

        # 보유 중이면 최고가/보유기간을 갱신한 뒤, 그 상태를 전략에 넘긴다.
        # 이걸 넘겨야 전략이 손절과 트레일링 스톱을 판단할 수 있다.
        self.ledger.touch_position(market, price)
        decision = self.strategy.decide(df, self.ledger.position_state(market))
        self.db.log_price(market, price)
        self._maybe_record_rise(market, price)
        self._collect_live_patterns(market, df)

        mode = "live" if self.settings.live_trading else "paper"

        # 매수를 낼지 결정한다.
        #  - 전략(RSI/이동평균)이 매수를 내면 학습 모델이 한 번 검토한다.
        #  - signal 모드에서는 전략이 조용하더라도 학습 모델이 '급등 직전 모습'
        #    을 발견하면 스스로 매수를 낸다. 이것이 오르기 전에 미리 사는 경로다.
        buy_reason = None
        holding = self.ledger.get_position(market).volume > 0
        if not allow_buy:
            self._note_skip("일일 손실 한도")
        elif holding:
            self._note_skip("이미 보유 중")
        elif decision.signal == "buy":
            if self._pattern_allows_buy(market, df):
                buy_reason = decision.reason
            else:
                self._note_skip("패턴 모델이 거부")
        elif decision.signal == "hold":
            buy_reason = self._pattern_entry_signal(market, df)
            if buy_reason is None:
                self._note_skip("매수 신호 없음")
        else:
            self._note_skip("매도 신호 구간")

        if buy_reason:
            krw_amount = self.ledger.max_buyable_krw(market, self.settings.max_position_ratio)
            if krw_amount < 5000:
                log.info("%s 매수 신호가 나왔지만 쓸 수 있는 돈이 %.0f원뿐이라 못 삽니다. "
                          "(예산을 늘리거나 종목당 비중을 조정하세요)", market, krw_amount)
                self._note_skip("예산 부족")
                return
            try:
                order = self.exchange.buy_market(market, krw_amount, price)
            except Exception:
                log.exception("%s 매수 주문 실패", market)
                return
            self.ledger.record_buy(market, order.krw_amount, order.volume, order.fee_krw)
            self.db.log_trade(market, "buy", order.price, order.volume, order.krw_amount,
                               order.fee_krw, buy_reason, mode, self.strategy.name)
            self._session_trade_count += 1
            self._note_skip("매수 실행")
            log.info("[매수] %s %.0f원 @ %.0f (%s)", market, order.krw_amount, order.price,
                      buy_reason)

        elif decision.signal == "sell":
            self._execute_sell(market, price, decision.reason)
        else:
            log.debug("%s hold: %s", market, decision.reason)

    def _execute_sell(self, market: str, price: float, reason: str) -> bool:
        """매도를 실행한다. 메인 판단 루프와 빠른 위험 점검(아래 _fast_risk_check)
        양쪽에서 공유하는 하나의 경로다 - 매도 로직이 두 곳에 따로 있으면
        한쪽만 고치는 실수가 생기기 쉽다.

        True = 장부의 포지션이 정리됐다(팔았거나, 팔 수 없는 자투리를 장부에서 뺐다).
        """
        live = self.settings.live_trading
        btc_live = live and self.btc_trend_mode
        mode = "live" if live else "paper"
        actual_volume = None
        if btc_live:
            if self._trade_block:
                self._trend_issue = self._trade_block
                return False
            # 조회 실패(None)를 잔고 0 으로 착각하지 않는다 - 실패면 다음 주기에 다시.
            balances = self._live_balances()
            if balances is None:
                self._trend_issue = "업비트 잔고 조회 실패로 매도 보류"
                return False
            actual_volume = balances.get(market.split("-")[1], (0.0, 0.0))[0]
        elif live:
            actual_volume = self._get_actual_balance_volume(market)
        ledger_volume = self.ledger.get_position(market).volume
        volume = self.ledger.sellable_volume(market, actual_volume)
        if volume <= 0:
            if btc_live and ledger_volume > 0:
                # 장부 대조를 거쳤는데도 팔 수 있는 수량이 없다 = 미체결 주문에 묶여 있다.
                self._log_changed(
                    f"locked:{market}", logging.WARNING,
                    f"{market}: 장부에는 {ledger_volume:.8f}개가 있지만 지금 팔 수 있는 수량이 "
                    "없습니다 (업비트의 미체결 주문에 묶여 있는지 확인하세요).")
                self._trend_issue = "팔 수 있는 수량 없음 (미체결 주문 확인 필요)"
            return False
        if live and volume * price < MIN_ORDER_KRW:
            # 업비트는 5,000원 미만 주문을 받지 않는다. 보내 봐야 거부될 뿐이다.
            if ledger_volume * price < MIN_ORDER_KRW:
                return self._write_off_dust(market, price)
            self._log_changed(
                f"dust:{market}", logging.WARNING,
                f"{market}: 지금 팔 수 있는 수량({volume:.8f}개, 약 {volume * price:,.0f}원)이 "
                "업비트 최소 주문 금액(5,000원) 미만이라 매도 주문을 내지 않습니다.")
            if btc_live:
                self._trend_issue = "팔 수 있는 수량이 최소 주문 금액(5,000원) 미만"
            return False
        try:
            order = self.exchange.sell_market(market, volume, price)
        except OrderError as e:
            # 업비트가 받지 않은 주문은 장부에 적지 않는다 (다음 주기에 다시 시도).
            self._log_changed(f"sell_fail:{market}", logging.ERROR,
                              f"{market} 매도 주문 실패: {e}")
            if btc_live:
                self._trend_issue = f"매도 주문 실패 ({e.code or '사유 미상'})"
                if e.uncertain:
                    self._remember_pending_order(market, "sell", e, volume, price, reason)
            return False
        except Exception:
            log.exception("%s 매도 주문 실패", market)
            return False
        self._log_seen.pop(f"sell_fail:{market}", None)
        if btc_live:
            try:
                order = self._confirm_live_fill(order)
            except OrderError as e:
                log.error("%s", e)
                self._trend_issue = "매도 주문이 체결되지 않음"
                return False
            # 실제 체결 수량이 장부 수량을 넘을 수는 없다 (넘으면 장부 기록이 막힌다).
            if order.volume > ledger_volume:
                order.volume = ledger_volume
        try:
            realized = self.ledger.record_sell(
                market, order.volume, order.krw_amount, order.fee_krw
            )
        except LedgerError:
            log.exception("장부 불일치로 매도 기록 실패 (수동 매매와 충돌 가능성) - 확인 필요")
            return False
        self.db.log_trade(market, "sell", order.price, order.volume, order.krw_amount,
                           order.fee_krw, reason, mode, self.strategy.name, realized)
        self._session_trade_count += 1
        log.info("[매도] %s %.0f원 @ %.0f 실현손익 %.0f원 (%s)", market, order.krw_amount,
                  order.price, realized, reason)
        return True

    def _write_off_dust(self, market: str, price: float) -> bool:
        """업비트에서 팔 수 없는 자투리(5,000원 미만) 포지션을 장부에서 뺀다.

        코인은 계좌에 그대로 남는다(봇은 더 이상 자기 것으로 세지 않는다). 주문을
        보내지 않으므로 현금은 늘지 않고, 들어간 원가만큼 실현손실로 잡힌다.
        이렇게 하지 않으면 이 포지션 때문에 '보유 중' 상태가 영영 풀리지 않는다.
        """
        volume = self.ledger.get_position(market).volume
        if volume <= 0:
            return False
        realized = self.ledger.record_sell(market, volume, 0.0, 0.0)
        self.db.log_trade(market, "sell", price, volume, 0.0, 0.0, DUST_WRITE_OFF_REASON,
                          "live", self.strategy.name, realized)
        log.warning("%s: 보유 %.8f개(약 %s원)는 업비트 최소 주문 금액(5,000원) 미만이라 팔 수 "
                    "없어 자동매매 장부에서 뺐습니다. 코인은 계좌에 그대로 남아 있습니다.",
                    market, volume, f"{volume * price:,.0f}")
        return True

    def _note_skip(self, reason: str) -> None:
        self._skip_counts[reason] = self._skip_counts.get(reason, 0) + 1

    def _fast_risk_check(self) -> None:
        """손절/트레일링이 늦게 걸리는 문제를 줄이기 위한 빠른 점검.

        실거래 데이터를 보면 손절 손실(-47,734원)이 순손실(-32,147원) 전체보다
        컸고, 설정한 손절선을 넘어서 체결된 경우가 있었다(예: 기준 -5%인데
        -8.4%, 기준 -4%인데 -5.9%). 원인은 손절 판단이 전체 판단 루프
        (기본 5분)에 묶여 있어서, 그 사이에 가격이 손절선을 훌쩍 넘어가도
        다음 판단 시점까지 모른다는 것이다.

        캔들을 다시 받아 지표를 계산하는 무거운 판단(golden/dead cross, RSI)은
        그대로 5분 주기를 유지하되, '지금 들고 있는 종목이 손절/트레일링
        선을 넘었는가' 만은 현재가 조회(인증 불필요, 가벼움) 만으로 훨씬
        자주 확인한다. 보유 종목이 보통 1~3개뿐이라 호출 부담도 작다.
        """
        if self.btc_trend_mode:
            return   # BTC 추세 모드에는 손절/트레일링이 없다 (검증한 규칙 그대로)
        held = [m for m, p in self.ledger.positions.items() if p.volume > 0]
        for market in held:
            try:
                price = self.exchange.get_current_price(market)
            except Exception:
                log.debug("%s 빠른 위험 점검용 현재가 조회 실패 (무시)", market, exc_info=True)
                continue
            self.ledger.update_high_water(market, price)
            pos = self.ledger.position_state(market)
            try:
                risk = self.strategy._risk_exit(price, pos)
            except Exception:
                log.debug("%s 빠른 위험 점검 판단 실패 (무시)", market, exc_info=True)
                continue
            if risk is not None and risk.signal == "sell":
                log.info("[빠른 위험 점검] %s", market)
                self._execute_sell(market, price, risk.reason)

    def _collect_live_patterns(self, market: str, df) -> None:
        """구동 중에도 학습 표본을 계속 모은다.

        방금 받아온 캔들 중 '미래가 이미 지난' 구간은 라벨을 확정할 수 있다.
        같은 (종목, 주기, 시각) 은 DB 의 고유 인덱스가 중복을 막아 준다."""
        if not self.settings.pattern_learning_enabled:
            return
        try:
            rows = pattern_mod.extract_samples(
                market, df, source="live",
                horizon=self.settings.pattern_horizon_bars,
                rise_threshold_pct=self.settings.pattern_rise_threshold_pct)
            if rows:
                self.db.insert_patterns(rows)
        except Exception:
            log.debug("%s 실시간 패턴 수집 실패 (무시)", market, exc_info=True)

    def _pattern_entry_signal(self, market: str, df):
        """학습 모델이 '지금이 급등 직전 모습' 이라고 보면 매수 사유를 돌려준다.

        이미 오른 종목을 쫓아 사는 것이 아니라, 과거에 크게 올랐던 종목들이
        오르기 직전에 보였던 모습과 지금이 얼마나 닮았는지를 보는 것이다.

        아무 근거 없이 사지 않도록 조건을 건다.
        - PATTERN_ENTRY_MODE 가 signal 일 것
        - 모델이 '안 본 데이터' 검증에서 기준선을 의미 있게 넘었을 것(is_useful)
        - 상승 확률이 기준(PATTERN_MIN_PROBA) 이상일 것
        """
        if self.settings.pattern_entry_mode != "signal":
            return None
        model = self.pattern_model
        if model is None or not getattr(model, "is_useful", False):
            return None
        if self.ledger.get_position(market).volume > 0:
            return None   # 이미 들고 있으면 추가 매수하지 않는다

        try:
            feats = pattern_mod.latest_features(df)
            if feats is None:
                return None
            proba = model.predict_proba(feats)
        except Exception:
            log.debug("%s 급등 전조 계산 실패 (무시)", market, exc_info=True)
            return None

        # 기준은 학습할 때 '적중률이 가장 높아지는 값' 으로 모델이 직접 고른다.
        # 설정값(PATTERN_MIN_PROBA)은 그보다 더 엄격하게 하고 싶을 때의 하한이다.
        need = max(getattr(model, "threshold", 0.55), self.settings.pattern_min_proba)
        if proba < need:
            return None

        return (f"급등 전조 포착 - 상승 확률 {proba*100:.0f}% "
                f"(기준 {need*100:.0f}%, 검증 적중률 {model.val_precision*100:.0f}%)")

    def _pattern_allows_buy(self, market: str, df) -> bool:
        """학습된 패턴 모델의 의견을 매수 판단에 반영한다.

        적용 조건이 두 가지다.
        1) 사용자가 USE_PATTERN_FILTER 로 켜 두었을 것
        2) 모델이 '안 본 데이터'로 한 검증에서 기준선을 넘었을 것 (is_useful)

        2번을 두는 이유: 기준선보다 못한 모델로 매수를 걸러내면 아무 근거 없이
        기회만 날린다. 표본이 더 쌓여 성능이 올라오면 자동으로 적용되기 시작한다.
        """
        model = self.pattern_model
        if model is None:
            return True
        try:
            feats = pattern_mod.latest_features(df)
            if feats is None:
                return True
            proba = model.predict_proba(feats)
        except Exception:
            log.debug("%s 패턴 확률 계산 실패 (무시)", market, exc_info=True)
            return True

        if not self.settings.use_pattern_filter:
            log.info("%s 매수 신호 - 학습 모델 상승 확률 %.0f%% (필터 꺼짐, 매매에 미반영)",
                     market, proba * 100)
            return True

        if not getattr(model, "is_useful", False):
            log.info("%s 매수 신호 - 학습 모델 상승 확률 %.0f%%. "
                     "다만 모델이 아직 검증 기준을 못 넘어(이득 %+.1f%%p) 이번 판단에는 쓰지 않습니다.",
                     market, proba * 100, getattr(model, "edge", 0.0) * 100)
            return True

        if proba < self.settings.pattern_min_proba:
            log.info("%s 매수 신호였으나 상승 확률 %.0f%% 가 기준 %.0f%% 미만 - 건너뜁니다. "
                     "(이 필터의 검증 적중률 %.0f%%)",
                     market, proba * 100, self.settings.pattern_min_proba * 100,
                     model.val_precision * 100)
            return False

        log.info("%s 매수 신호 + 상승 확률 %.0f%% (기준 %.0f%% 통과) - 진행합니다.",
                 market, proba * 100, self.settings.pattern_min_proba * 100)
        return True

    def account_overview(self, auto_total_krw: float) -> dict:
        """업비트 계정 전체 자산과 '수동 투자 자산' 을 계산한다.

        모드에 따라 계산이 다르다 - 이걸 헷갈리면 숫자가 틀린다.

        - 실거래: 봇이 산 코인도 실제 계좌에 들어 있다.
                  따라서  수동 = 계정 전체 - 자동매매 장부 평가액
        - 모의매매: 봇의 매수는 장부상 가상이라 계좌에 없다.
                    따라서  수동 = 계정 전체 (전부가 사용자의 수동 자산)
                    자동매매 풀은 계정과 별개인 가상 금액이다.
        """
        try:
            acc = self.exchange.get_account_summary()
        except Exception as exc:
            log.debug("계좌 조회 실패", exc_info=True)
            acc = {"available": False, "reason": str(exc)}

        if not acc.get("available"):
            reason = acc.get("reason") or "API 키 미설정 또는 조회 실패"
            if reason != self._last_account_error:
                # 같은 오류로 로그를 도배하지 않도록 바뀔 때만 남긴다
                log.warning("계좌 조회 실패: %s", reason)
                self._last_account_error = reason
            return {"available": False, "reason": reason}
        self._last_account_error = ""

        # 이번 주기에 '왜 매수하지 않았는지' 를 세는 곳.
        # 매매가 뜸할 때 어느 관문이 막고 있는지 추측하지 않고 바로 보기 위함이다.
        self._skip_counts: dict[str, int] = {}
        self.last_skip_summary: str = ""

        account_total = float(acc["total"])
        if self.settings.live_trading:
            manual = max(account_total - auto_total_krw, 0.0)
            grand_total = account_total
        else:
            manual = account_total
            grand_total = account_total + auto_total_krw

        return {
            "available": True,
            "account_total_krw": account_total,   # 업비트 계정 전체
            "manual_krw": manual,                 # 수동 투자 자산
            "auto_krw": auto_total_krw,           # 자동매매 자산
            "grand_total_krw": grand_total,       # 화면에 보여줄 '내 전체 자산'
            "krw_cash": float(acc["krw"]),
            "coin_value": float(acc["coin_value"]),
            "top_items": acc["items"][:5],
            "live": self.settings.live_trading,
        }

    def _get_actual_balance_volume(self, market: str) -> float:
        currency = market.split("-")[1]
        for b in self.exchange.get_account_balances():
            if b.get("currency") == currency:
                return float(b.get("balance", 0))
        return 0.0

    def _maybe_generate_report(self) -> None:
        now = datetime.now()
        interval = timedelta(hours=self.settings.report_interval_hours)
        if self._last_report_at is None or now - self._last_report_at >= interval:
            try:
                path = report_mod.generate_report(self.settings, self.db, self.ledger,
                                                    self._price_lookup({}),
                                                    watchlist=self._watchlist,
                                                    scan_summary=self._last_scan_summary)
                log.info("리포트 생성 완료: %s", path)
            except Exception:
                log.exception("리포트 생성 실패")
            self._last_report_at = now

    def run_forever(self, stop_event: Optional[threading.Event] = None) -> None:
        """계속 실행. stop_event 가 set() 되면 최대 1초 안에 루프를 빠져나온다
        (GUI의 '중지' 버튼 등에서 사용)."""
        interval_sec = self.settings.trade_loop_interval_min * 60
        log.info("매매 루프 시작. 주기: %d분", self.settings.trade_loop_interval_min)
        if self._session_id is None:
            self.begin_session()
        try:
            self._run_loop(stop_event, interval_sec)
        finally:
            self.finish_session("정상 종료" if stop_event is None or stop_event.is_set()
                                else "루프 종료")

    def _run_loop(self, stop_event, interval_sec: float) -> None:
        risk_interval = max(self.settings.risk_check_interval_sec, 0)
        since_risk_check = 0.0
        while stop_event is None or not stop_event.is_set():
            start = time.time()
            try:
                self.trade_loop_once()
            except Exception:
                log.exception("매매 루프 실행 중 예상치 못한 오류 - 다음 주기에 재시도")
            elapsed = time.time() - start
            sleep_for = max(interval_sec - elapsed, 5)
            # 1초 단위로 나눠서 자서 stop_event 를 빠르게 감지할 수 있게 함
            slept = 0.0
            while slept < sleep_for:
                if stop_event is not None and stop_event.is_set():
                    break
                chunk = min(1.0, sleep_for - slept)
                time.sleep(chunk)
                slept += chunk

                # 판단 루프(interval_sec, 보통 5분) 사이사이에 손절/트레일링만
                # 현재가로 자주 확인한다. 0 이면 끈 것이다.
                if risk_interval > 0 and not self.btc_trend_mode:
                    since_risk_check += chunk
                    if since_risk_check >= risk_interval:
                        since_risk_check = 0.0
                        try:
                            self._fast_risk_check()
                        except Exception:
                            log.exception("빠른 위험 점검 중 오류 (다음 주기에 재시도)")
        log.info("중지 신호를 받아 매매 루프를 종료합니다.")


def main():
    parser = argparse.ArgumentParser(description="코인 자동매매 봇")
    parser.add_argument("--once", action="store_true", help="루프 한 번만 실행하고 종료 (테스트용)")
    args = parser.parse_args()

    settings = load_settings()
    try:
        app = TraderApp(settings)
    except SettingsError as e:
        log.error("%s", e)
        sys.exit(1)
    if args.once:
        app.trade_loop_once()
    else:
        app.run_forever()


if __name__ == "__main__":
    main()
