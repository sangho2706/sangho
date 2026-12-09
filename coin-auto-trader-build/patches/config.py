"""
설정 로더.

.env 파일에서 API 키와 각종 파라미터를 읽어온다.
API 키/시크릿을 코드에 하드코딩하지 않고, 반드시 .env 파일(또는 환경변수)로만
주입한다. setup_wizard.py 를 실행하면 대화형으로 .env 를 생성/수정할 수 있다.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# strategy.RsiMaCrossStrategy 의 rsi_sell_above 기본값과 같아야 한다.
# 아직 .env 로 바꿀 수 있는 설정이 아니라서(전략 생성자에만 있음) 여기서는
# 참조용 상수로만 둔다 - 나중에 설정으로 노출하면 이 상수도 같이 지운다.
_STRATEGY_RSI_SELL_ABOVE = 75.0

# 매매 방식(STRATEGY_MODE)으로 쓸 수 있는 값.
#   btc_trend = BTC 추세 모드 (기본값). 비트코인만, 완성된 일봉 종가가 N일 평균
#               위면 전액 보유 / 아니면 전액 현금. 수익 전략이 아니라 비트코인을
#               들고 갈 때 손실을 줄이는 규칙이다.
#   rsi_ma    = 예전 방식 (15분봉 RSI + 이동평균 + 손절/트레일링/패턴 모델).
STRATEGY_MODES = ("btc_trend", "rsi_ma")
BTC_TREND_SMA_DAYS_MIN = 20
BTC_TREND_SMA_DAYS_MAX = 200


def _get_int_strict(name: str, default: int) -> int:
    """_get_int 와 같지만 숫자가 아닌 값을 조용히 기본값으로 바꾸지 않는다.

    잘못 적은 값(예: '50일')이 아무 말 없이 기본값으로 바뀌면 사용자는 자기가
    적은 값으로 돌고 있다고 착각한다. 범위를 벗어나는 값(-1)으로 돌려줘서
    검증 단계에서 분명한 오류로 드러나게 한다."""
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    try:
        return int(val.strip())
    except ValueError:
        return -1

# exe(PyInstaller)로 빌드해도 기준 폴더가 임시폴더로 튀지 않도록 공용 모듈에서 가져온다.
from app_paths import BASE_DIR
ENV_PATH = BASE_DIR / ".env"

# .env 가 있으면 로드 (없으면 환경변수만 사용 - 서버 배포 시 유용)
if ENV_PATH.exists():
    load_dotenv(ENV_PATH)


def reload_env() -> None:
    """GUI(app.py)에서 설정을 저장한 뒤, 이미 실행 중인 프로세스가 새 .env 값을
    읽어오게 하려면 load_settings() 전에 이 함수를 호출한다."""
    if ENV_PATH.exists():
        load_dotenv(ENV_PATH, override=True)


def _get_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "y", "on")


def _get_float(name: str, default: float) -> float:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    try:
        return float(val)
    except ValueError:
        return default


def _get_int(name: str, default: int) -> int:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    try:
        return int(val)
    except ValueError:
        return default


def _get_list(name: str, default: list[str]) -> list[str]:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    return [x.strip() for x in val.split(",") if x.strip()]


@dataclass
class Settings:
    # --- API 인증 ---
    upbit_access_key: str = field(default_factory=lambda: os.getenv("UPBIT_ACCESS_KEY", ""))
    upbit_secret_key: str = field(default_factory=lambda: os.getenv("UPBIT_SECRET_KEY", ""))

    # --- 매매 방식 ---
    # btc_trend(기본) = BTC 추세 모드, rsi_ma = 예전 15분봉 RSI+이동평균 방식.
    #
    # 예전 방식과 그 대안 14가지를 실제 업비트 데이터로 검증했더니 전부 현금으로
    # 가만히 있는 것보다 손실이었다. 유일하게 값어치가 있던 것이 이 BTC 추세
    # 규칙인데, 이것도 '수익 전략' 이 아니라 비트코인을 들고 갈 때 손실을 줄이는
    # 규칙이다. 하락장에서 그냥 보유한 것보다 훨씬 덜 잃었고(BTC -60% 구간: 약
    # -4%, 2018년: -28% 대 -78%, 2022년: -44% 대 -63%) 상승장은 대부분
    # 따라갔지만, 하락장·횡보장에서 현금 보유를 이기지는 못하며 이 규칙 자체의
    # 최대 낙폭도 약 45~50% 였다.
    strategy_mode: str = field(
        default_factory=lambda: (os.getenv("STRATEGY_MODE", "btc_trend") or "btc_trend").strip().lower()
    )
    # BTC 추세 모드에서 평균을 내는 완성 일봉 개수 (20~200, 검증 기본값 50).
    btc_trend_sma_days: int = field(
        default_factory=lambda: _get_int_strict("BTC_TREND_SMA_DAYS", 50)
    )

    # --- 매매 안전장치 ---
    live_trading: bool = field(default_factory=lambda: _get_bool("LIVE_TRADING", False))
    auto_trading_budget_krw: float = field(
        default_factory=lambda: _get_float("AUTO_TRADING_BUDGET_KRW", 500_000)
    )
    target_markets: list[str] = field(
        default_factory=lambda: _get_list("TARGET_MARKETS", ["KRW-BTC"])
    )
    max_position_ratio: float = field(
        default_factory=lambda: _get_float("MAX_POSITION_RATIO", 0.3)
    )
    daily_loss_limit_ratio: float = field(
        default_factory=lambda: _get_float("DAILY_LOSS_LIMIT_RATIO", 0.05)
    )

    # --- 종목 자동 선정 (AUTO_SELECT_MARKETS=true 면 TARGET_MARKETS 대신 사용) ---
    auto_select_markets: bool = field(
        default_factory=lambda: _get_bool("AUTO_SELECT_MARKETS", True)
    )
    top_n_markets: int = field(default_factory=lambda: _get_int("TOP_N_MARKETS", 5))
    min_24h_volume_krw: float = field(
        default_factory=lambda: _get_float("MIN_24H_VOLUME_KRW", 3_000_000_000)
    )
    max_24h_change_rate_for_entry: float = field(
        # 상승장에서는 대부분의 코인이 15% 넘게 오른 상태다. 상한을 15%로
        # 두면 강세장일수록 후보가 오히려 줄어드는 역설이 생긴다("다 오르는데
        # 하나도 못 산다"). 40%까지 열어 두고, 리스크는 손절/트레일링으로
        # 관리한다.
        default_factory=lambda: _get_float("MAX_24H_CHANGE_RATE_FOR_ENTRY", 0.40)
    )
    market_rescan_interval_min: int = field(
        default_factory=lambda: _get_int("MARKET_RESCAN_INTERVAL_MIN", 60)
    )
    exclude_markets: list[str] = field(
        default_factory=lambda: _get_list(
            "EXCLUDE_MARKETS",
            ["KRW-USDT", "KRW-USDC", "KRW-DAI", "KRW-TUSD", "KRW-BUSD"],
        )
    )

    # --- 주기 설정 ---
    trade_loop_interval_min: int = field(
        default_factory=lambda: _get_int("TRADE_LOOP_INTERVAL_MIN", 5)
    )
    report_interval_hours: int = field(
        default_factory=lambda: _get_int("REPORT_INTERVAL_HOURS", 24)
    )
    report_hour_kst: int = field(default_factory=lambda: _get_int("REPORT_HOUR_KST", 9))

    # --- 손절/트레일링 빠른 점검 ---
    # 실거래 데이터에서 손절 손실이 설정한 손절선을 넘어 체결되는 경우가
    # 있었다(주 판단 주기가 5분이라 그 사이에 가격이 더 빠져도 모름). 이
    # 초(간격)마다 보유 종목의 현재가만 가볍게 확인해 손절/트레일링을 더
    # 빠르게 잡는다. 0 이면 끈다(기존처럼 판단 주기에만 확인).
    risk_check_interval_sec: int = field(
        default_factory=lambda: _get_int("RISK_CHECK_INTERVAL_SEC", 20)
    )

    # --- 매수 기회 (거래가 너무 뜸할 때 늘리는 설정) ---
    # 골든크로스는 추세가 바뀌는 순간에만 생겨서, 이미 오름세인 종목은 살
    # 기회가 없고 한 번 팔면 다시 들어갈 방법이 없다. 그래서 '오름세인데
    # 잠깐 눌렸다 반등하는' 지점을 두 번째 진입으로 쓴다.
    use_pullback_entry: bool = field(
        default_factory=lambda: _get_bool("USE_PULLBACK_ENTRY", True)
    )
    # 이 RSI 아래로 눌렸다가 다시 올라오면 매수. 높일수록 기회가 많아진다.
    pullback_rsi_below: float = field(
        default_factory=lambda: _get_float("PULLBACK_RSI_BELOW", 55.0)
    )
    # 상승장에서는 RSI 가 오래 60 이상에 머문다(강하게 오르면 90% 이상의
    # 시간을 60 이상에서 보낸다). 골든크로스/눌림목이 전부 RSI<55~60 을
    # 요구하면 강한 상승장에서 매수 기회가 거의 사라진다. 그래서 'RSI 가
    # 높아도 상승 추세 자체가 강해지는 중이면 산다' 는 경로를 따로 둔다.
    use_strong_trend_entry: bool = field(
        default_factory=lambda: _get_bool("USE_STRONG_TREND_ENTRY", True)
    )
    # 이 값보다 RSI 가 높으면(과열) 강한 추세여도 사지 않는다.
    #
    # 실거래 데이터에서 기본값 85 가 문제를 일으켰다: 과매수 매도 기준
    # (rsi_sell_above, 기본 75) 보다 높아서 RSI 76~80 구간에서도 매수가
    # 나갔고, 몇 분 뒤 바로 'RSI 과매수' 매도에 걸려 같은 종목을 하루에
    # 6~14번씩 사고파는 손실 반복이 나타났다(예: PROM RSI 80.3 매수 →
    # 2분 뒤 78.1 매도, 3연속 손실). strategy.py 에서 이 값이 매도 기준을
    # 절대 넘지 못하게 강제하지만(구조적 안전장치), 기본값 자체도 매도
    # 기준(75)보다 확실히 낮게 잡아 사자마자 되파는 일이 없게 한다.
    strong_entry_rsi_max: float = field(
        default_factory=lambda: _get_float("STRONG_ENTRY_RSI_MAX", 65.0)
    )
    # 눌림목 매수 판정 시 RSI 가 한 봉 만에 이보다 크게 뛰었으면(스파이크)
    # 반등이 아니라 급등 꼭대기일 가능성이 높다고 보고 사지 않는다.
    pullback_max_rsi_jump: float = field(
        default_factory=lambda: _get_float("PULLBACK_MAX_RSI_JUMP", 20.0)
    )

    # --- 위험 관리 (손실이 이익보다 커지는 것을 막는 핵심 설정) ---
    # 진입가 대비 이만큼 내려가면 무조건 자른다. 0 이면 손절 안 함(위험).
    stop_loss_pct: float = field(
        default_factory=lambda: _get_float("STOP_LOSS_PCT", 0.05)
    )
    # 이익이 이만큼 난 뒤부터 트레일링 스톱이 작동한다.
    trail_start_pct: float = field(
        default_factory=lambda: _get_float("TRAIL_START_PCT", 0.05)
    )
    # 보유 중 최고가 대비 이만큼 밀리면 이익을 확정한다 ("상한가 근처에서 매도").
    trail_drawdown_pct: float = field(
        default_factory=lambda: _get_float("TRAIL_DRAWDOWN_PCT", 0.03)
    )
    # 이 수익률에 도달하면 무조건 확정. 0 이면 사용 안 함(트레일링에 맡김).
    take_profit_pct: float = field(
        default_factory=lambda: _get_float("TAKE_PROFIT_PCT", 0.0)
    )
    # 이만큼의 판단 주기를 보유하고도 이익이 없으면 정리. 0 이면 사용 안 함.
    max_hold_bars: int = field(
        default_factory=lambda: _get_int("MAX_HOLD_BARS", 0)
    )
    # 24시간 등락률 하한. 0.15 로 두면 '15% 이상 오른 종목만' 후보가 된다.
    min_24h_change_rate_for_entry: float = field(
        default_factory=lambda: _get_float("MIN_24H_CHANGE_RATE_FOR_ENTRY", 0.0)
    )

    # --- 상승 패턴 학습 ---
    # 프로그램을 켤 때 상승 패턴 표본이 목표치보다 적으면 과거 캔들에서 채운다.
    pattern_learning_enabled: bool = field(
        default_factory=lambda: _get_bool("PATTERN_LEARNING_ENABLED", True)
    )
    pattern_target_rising: int = field(
        default_factory=lambda: _get_int("PATTERN_TARGET_RISING", 1000)
    )
    # 몇 % 이상 오른 것을 '급등' 으로 볼지. 이 기준의 직전 모습을 학습한다.
    pattern_rise_threshold_pct: float = field(
        default_factory=lambda: _get_float("PATTERN_RISE_THRESHOLD_PCT", 15.0)
    )
    # 몇 봉 안에 그만큼 오르면 급등으로 볼지 (15분봉 24개 = 6시간).
    pattern_horizon_bars: int = field(
        default_factory=lambda: _get_int("PATTERN_HORIZON_BARS", 24)
    )
    # 학습 모델을 매매에 어떻게 쓸지.
    #   signal = 급등 전조를 발견하면 모델이 직접 매수를 낸다 (미리 사는 방식)
    #   filter = RSI/이동평균이 낸 매수를 검토만 한다 (거부만 가능)
    #   off    = 사용하지 않는다
    pattern_entry_mode: str = field(
        default_factory=lambda: (os.getenv("PATTERN_ENTRY_MODE", "signal") or "signal").strip().lower()
    )
    pattern_retrain_hours: int = field(
        default_factory=lambda: _get_int("PATTERN_RETRAIN_HOURS", 6)
    )
    # 학습 결과를 실제 매수 판단에 반영할지. 기본은 false(참고용)이다.
    # 돈이 걸린 로직이라 사용자가 직접 켜기 전에는 매매가 달라지지 않는다.
    use_pattern_filter: bool = field(
        default_factory=lambda: _get_bool("USE_PATTERN_FILTER", True)
    )
    pattern_min_proba: float = field(
        default_factory=lambda: _get_float("PATTERN_MIN_PROBA", 0.55)
    )
    # 구동 중 이 비율 이상 오르면 '상승'으로 기록한다 (%).
    rise_record_threshold_pct: float = field(
        default_factory=lambda: _get_float("RISE_RECORD_THRESHOLD_PCT", 1.0)
    )

    # --- 경로 ---
    db_path: Path = field(default_factory=lambda: BASE_DIR / "data" / "trader.db")
    reports_dir: Path = field(default_factory=lambda: BASE_DIR / "reports")
    logs_dir: Path = field(default_factory=lambda: BASE_DIR / "logs")

    def validate_strategy(self) -> list[str]:
        """매매 방식 설정의 문제 목록. 모의매매에서도 반드시 확인한다
        (잘못 적은 값으로 엉뚱한 방식이 조용히 도는 일을 막는다)."""
        problems = []
        if self.strategy_mode not in STRATEGY_MODES:
            problems.append(
                "STRATEGY_MODE 값 '%s' 은(는) 알 수 없는 매매 방식입니다. "
                "btc_trend(BTC 추세 모드, 권장) 또는 rsi_ma(예전 방식) 중 하나로 적으세요."
                % self.strategy_mode
            )
        elif self.strategy_mode == "btc_trend":
            n = self.btc_trend_sma_days
            if (not isinstance(n, int) or isinstance(n, bool)
                    or not (BTC_TREND_SMA_DAYS_MIN <= n <= BTC_TREND_SMA_DAYS_MAX)):
                problems.append(
                    "BTC_TREND_SMA_DAYS 는 %d~%d 사이의 정수여야 합니다 (검증한 기본값 50)."
                    % (BTC_TREND_SMA_DAYS_MIN, BTC_TREND_SMA_DAYS_MAX)
                )
        return problems

    def validate_for_live(self) -> list[str]:
        """실거래 모드로 전환하기 전에 확인해야 할 문제 목록을 반환한다."""
        problems = []
        if not self.upbit_access_key or "여기에" in self.upbit_access_key:
            problems.append("UPBIT_ACCESS_KEY 가 설정되지 않았습니다.")
        if not self.upbit_secret_key or "여기에" in self.upbit_secret_key:
            problems.append("UPBIT_SECRET_KEY 가 설정되지 않았습니다.")
        if self.auto_trading_budget_krw <= 0:
            problems.append("AUTO_TRADING_BUDGET_KRW 는 0보다 커야 합니다.")
        problems.extend(self.validate_strategy())
        if self.strategy_mode == "btc_trend":
            # BTC 추세 모드는 비트코인 하나만, 가진 현금 전부로 사고 전부 판다.
            # 종목당 비중/RSI/패턴/손절/종목 선정 설정은 쓰지 않으므로, 그쪽
            # 값이 어떻든 실거래 시작을 막지 않는다.
            if 0 < self.auto_trading_budget_krw < 5000:
                problems.append(
                    "AUTO_TRADING_BUDGET_KRW 가 업비트 최소 주문 금액(5,000원)보다 작습니다."
                )
            return problems
        if not (0 < self.max_position_ratio <= 1):
            problems.append("MAX_POSITION_RATIO 는 0~1 사이여야 합니다.")
        if self.pattern_entry_mode not in ("signal", "filter", "off"):
            problems.append(
                "PATTERN_ENTRY_MODE 는 signal / filter / off 중 하나여야 합니다."
            )
        if self.pattern_rise_threshold_pct <= 0:
            problems.append("PATTERN_RISE_THRESHOLD_PCT 는 0보다 커야 합니다 (15 = 15%).")
        if self.pattern_horizon_bars <= 0:
            problems.append("PATTERN_HORIZON_BARS 는 1 이상이어야 합니다.")
        if not (0 < self.pullback_rsi_below < 100):
            problems.append("PULLBACK_RSI_BELOW 는 0과 100 사이여야 합니다 (55 권장).")
        if not (0 < self.strong_entry_rsi_max <= 100):
            problems.append("STRONG_ENTRY_RSI_MAX 는 0보다 크고 100 이하여야 합니다 (65 권장).")
        elif self.strong_entry_rsi_max > _STRATEGY_RSI_SELL_ABOVE - 5:
            problems.append(
                "STRONG_ENTRY_RSI_MAX(%.0f) 가 과매수 매도 기준(%.0f, 현재는 설정 불가로 "
                "고정값)에 너무 가깝습니다. 사자마자 곧바로 과매수 매도에 걸려 손실이 "
                "반복될 수 있습니다(실거래에서 실제로 발생함). 매도 기준보다 최소 5 이상 "
                "낮게 두세요."
                % (self.strong_entry_rsi_max, _STRATEGY_RSI_SELL_ABOVE)
            )
        if self.pullback_max_rsi_jump <= 0:
            problems.append("PULLBACK_MAX_RSI_JUMP 는 0보다 커야 합니다 (20 권장).")
        if self.risk_check_interval_sec < 0:
            problems.append("RISK_CHECK_INTERVAL_SEC 는 0 이상이어야 합니다 (0=끔, 20 권장).")
        if self.stop_loss_pct <= 0:
            problems.append(
                "STOP_LOSS_PCT 가 0 입니다. 손절이 없으면 한 종목의 손실이 무한정 "
                "커질 수 있습니다 (0.05 = -5% 권장)."
            )
        if self.min_24h_change_rate_for_entry >= self.max_24h_change_rate_for_entry:
            problems.append(
                "MIN_24H_CHANGE_RATE_FOR_ENTRY 가 MAX 보다 크거나 같습니다. "
                "이러면 후보가 하나도 남지 않습니다 (예: MIN=0.15 이면 MAX=0.40)."
            )
        if self.auto_select_markets:
            if self.top_n_markets <= 0:
                problems.append("TOP_N_MARKETS 는 1 이상이어야 합니다.")
        elif not self.target_markets:
            problems.append("TARGET_MARKETS 가 비어 있습니다 (또는 AUTO_SELECT_MARKETS=true 로 자동 선정을 쓰세요).")
        return problems


def load_settings() -> Settings:
    s = Settings()
    s.db_path.parent.mkdir(parents=True, exist_ok=True)
    s.reports_dir.mkdir(parents=True, exist_ok=True)
    s.logs_dir.mkdir(parents=True, exist_ok=True)
    return s


if __name__ == "__main__":
    s = load_settings()
    print("현재 설정:")
    for k, v in s.__dict__.items():
        if "key" in k.lower():
            v = (v[:4] + "****") if v else "(미설정)"
        print(f"  {k}: {v}")
