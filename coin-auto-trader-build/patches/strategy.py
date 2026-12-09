"""
매매 전략.

전략은 OHLCV DataFrame(시간순)과 '지금 이 종목을 얼마에 들고 있는지'를 받아
마지막 시점의 신호를 "buy" | "sell" | "hold" 로 반환한다.

왜 보유 정보까지 받는가
----------------------
예전 버전은 decide(df) 만 받아서 '내가 얼마에 샀는지'를 몰랐다. 그래서
손절도 익절도 구조적으로 불가능했고, 매도는 오직 데드크로스나 RSI 과매수일
때만 일어났다. 그 결과가 전형적인 손실 구조다.

    - 떨어지는 종목: 데드크로스가 올 때까지 계속 들고 있음 -> 손실이 무한정 커짐
    - 오르는 종목  : 고점을 찍고 한참 내려와서야 데드크로스 -> 이익을 반납

즉 "이익은 짧게 끊고 손실은 길게 끌고 가는" 모양이 된다. 손실 비율이 이익보다
높아지는 가장 흔한 원인이다. 이를 막으려면 전략이 진입가와 보유 중 최고가를
알아야 한다.

매도 우선순위 (지표보다 먼저 본다)
---------------------------------
1. 손절      : 진입가 대비 -stop_loss_pct 이하로 내려가면 무조건 자른다.
2. 트레일링  : 이익이 trail_start_pct 이상 난 뒤, 보유 중 최고가 대비
               trail_drawdown_pct 만큼 밀리면 판다.
               ("상한가에 판다" 에 가장 가까운 현실적인 방법 - 아래 설명)
3. 익절 상한 : take_profit_pct 이상 먹으면 확정 (0 이면 사용 안 함).
4. 시간 손절 : max_hold_bars 봉 이상 들고도 성과가 없으면 정리 (0 이면 사용 안 함).
5. 위 어디에도 해당 없으면 기존 RSI + 이동평균 판단.

'상한가에서 판다' 에 대하여
--------------------------
정확한 꼭대기에서 파는 것은 미래를 알아야 가능하므로 불가능하다. 현실적인
대안이 트레일링 스톱이다. 가격이 오르는 동안에는 계속 따라 올라가며 최고가를
갱신하고, 흐름이 꺾여 최고가 대비 일정 % 밀리는 순간 판다. 꼭대기를 정확히
맞히지는 못하지만 상승분의 대부분을 가져가고, 되돌림에 이익을 반납하지 않는다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Literal, Optional

import numpy as np
import pandas as pd

Signal = Literal["buy", "sell", "hold"]


@dataclass
class Decision:
    signal: Signal
    reason: str


@dataclass
class PositionState:
    """전략에게 넘기는 '지금 보유 상태'."""

    entry_price: float = 0.0      # 평균 매수가 (없으면 0)
    high_water: float = 0.0       # 보유한 뒤 기록한 최고가
    bars_held: int = 0            # 매수 후 지난 캔들 수

    @property
    def has_position(self) -> bool:
        return self.entry_price > 0


def _rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.rolling(period).mean()
    avg_loss = loss.rolling(period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    return rsi.fillna(50)


class Strategy:
    name = "base"

    def decide(self, df: pd.DataFrame,
               position: Optional[PositionState] = None) -> Decision:
        raise NotImplementedError


class RsiMaCrossStrategy(Strategy):
    """이동평균 교차 + RSI 진입 판단에, 위험 관리(손절/트레일링)를 더한 전략.

    매수: 단기 MA 가 장기 MA 를 상향 돌파(골든크로스) AND RSI < rsi_buy_below
    매도: 손절 / 트레일링 / 익절 / 시간손절 중 하나라도 걸리면 즉시,
          아니면 데드크로스 또는 RSI > rsi_sell_above

    비율 인자는 전부 소수다 (0.05 = 5%).
    """

    name = "rsi_ma_cross_v2"

    def __init__(self, short_window: int = 5, long_window: int = 20,
                 rsi_period: int = 14, rsi_buy_below: float = 60.0,
                 rsi_sell_above: float = 75.0,
                 stop_loss_pct: float = 0.05,
                 trail_start_pct: float = 0.05,
                 trail_drawdown_pct: float = 0.03,
                 take_profit_pct: float = 0.0,
                 max_hold_bars: int = 0,
                 ride_winners: bool = True,
                 use_pullback_entry: bool = True,
                 pullback_rsi_below: float = 45.0,
                 use_strong_trend_entry: bool = True,
                 strong_entry_rsi_max: float = 85.0,
                 pullback_max_rsi_jump: float = 20.0):
        self.short_window = short_window
        self.long_window = long_window
        self.rsi_period = rsi_period
        self.rsi_buy_below = rsi_buy_below
        self.rsi_sell_above = rsi_sell_above
        self.stop_loss_pct = stop_loss_pct
        self.trail_start_pct = trail_start_pct
        self.trail_drawdown_pct = trail_drawdown_pct
        self.take_profit_pct = take_profit_pct
        self.max_hold_bars = max_hold_bars
        self.ride_winners = ride_winners
        self.use_pullback_entry = use_pullback_entry
        self.pullback_rsi_below = pullback_rsi_below
        self.use_strong_trend_entry = use_strong_trend_entry
        self.strong_entry_rsi_max = strong_entry_rsi_max
        self.pullback_max_rsi_jump = pullback_max_rsi_jump

    # ---------- 위험 관리 (지표보다 우선) ----------

    def _risk_exit(self, price: float, pos: PositionState) -> Optional[Decision]:
        entry = pos.entry_price
        if entry <= 0:
            return None
        gain = (price - entry) / entry
        high = max(pos.high_water, entry, price)

        # 1) 손절 - 가장 먼저. 손실을 정해진 크기에서 끊는다.
        if self.stop_loss_pct > 0 and gain <= -self.stop_loss_pct:
            return Decision("sell", f"손절 ({gain*100:+.1f}%, 기준 -{self.stop_loss_pct*100:.0f}%)")

        # 2) 트레일링 스톱 - 이익이 난 뒤 고점 대비 밀리면 확정
        if self.trail_drawdown_pct > 0:
            peak_gain = (high - entry) / entry
            if peak_gain >= self.trail_start_pct:
                drawdown = (high - price) / high if high > 0 else 0.0
                if drawdown >= self.trail_drawdown_pct:
                    return Decision(
                        "sell",
                        f"고점 대비 -{drawdown*100:.1f}% 되돌림 - 이익 확정 "
                        f"(최고 {peak_gain*100:+.1f}% → 현재 {gain*100:+.1f}%)",
                    )

        # 3) 익절 상한 (0 이면 사용 안 함)
        if self.take_profit_pct > 0 and gain >= self.take_profit_pct:
            return Decision("sell", f"목표 수익 도달 ({gain*100:+.1f}%)")

        # 4) 시간 손절 (0 이면 사용 안 함)
        if self.max_hold_bars > 0 and pos.bars_held >= self.max_hold_bars and gain <= 0:
            return Decision("sell", f"{pos.bars_held}봉 보유했으나 성과 없음 ({gain*100:+.1f}%) - 정리")

        return None

    # ---------- 판단 ----------

    def decide(self, df: pd.DataFrame,
               position: Optional[PositionState] = None) -> Decision:
        if len(df) < self.long_window + 2:
            return Decision("hold", "데이터 부족 (아직 지표 계산 불가)")

        close = df["close"]
        price = float(close.iloc[-1])
        pos = position or PositionState()

        # 보유 중이면 위험 관리를 지표보다 먼저 확인한다.
        if pos.has_position:
            risk = self._risk_exit(price, pos)
            if risk is not None:
                return risk

        short_ma = close.rolling(self.short_window).mean()
        long_ma = close.rolling(self.long_window).mean()
        rsi = _rsi(close, self.rsi_period)

        prev_diff = short_ma.iloc[-2] - long_ma.iloc[-2]
        curr_diff = short_ma.iloc[-1] - long_ma.iloc[-1]
        curr_rsi = rsi.iloc[-1]

        golden_cross = prev_diff <= 0 and curr_diff > 0
        dead_cross = prev_diff >= 0 and curr_diff < 0

        if golden_cross and curr_rsi < self.rsi_buy_below:
            return Decision(
                "buy",
                f"골든크로스 발생 + RSI {curr_rsi:.1f} < {self.rsi_buy_below} (과매도권 이탈)",
            )

        # 세 번째 진입 경로 - 강한 상승 추세 매수.
        #
        # 상승장에서는 RSI 가 한동안 60 이상에 머문다(강하게 오르면 90% 이상의
        # 시간을 60 이상에서 보낸다). 골든크로스와 눌림목이 전부 RSI<55~60 을
        # 요구하므로, 강한 상승장에서는 두 경로 다 거의 열리지 않는다.
        # "코인들 다 오르는데 수익이 없다" 는 증상의 직접적인 원인이다.
        #
        # 그래서 RSI 자체가 아니라 '추세가 실제로 살아 있는가' 로 진입 여부를
        # 판단하는 경로를 따로 둔다. 단기 이동평균이 장기 위에서 벌어지는
        # 중이면(추세가 강해지는 중) RSI 가 높아도 진입한다. RSI 필터는 대신
        # 과열(strong_entry_rsi_max) 에서만 막는다.
        # 실거래 데이터에서 이 경로가 문제를 일으켰다: strong_entry_rsi_max
        # 기본값(85)이 과매수 매도 기준(rsi_sell_above, 기본 75)보다 높아서
        # RSI 76~80 구간에서도 매수가 나갔다. 그런데 몇 분 뒤 판단에서 RSI가
        # 조금만 더 있어도(또는 그대로여도) 곧바로 'RSI 과매수' 매도에 걸려,
        # 같은 종목을 하루에 6~14번씩 사고파는 손실 반복이 나타났다(PROM:
        # RSI 80.3 매수 → 2분 뒤 RSI 78.1 매도, 3연속 소액 손실).
        # 매수 상한이 매도 기준을 넘지 않도록, 항상 그보다 낮게 강제한다.
        effective_strong_max = min(self.strong_entry_rsi_max, self.rsi_sell_above)
        if (self.use_strong_trend_entry and not pos.has_position
                and curr_diff > 0 and prev_diff > 0
                and curr_diff > prev_diff              # 이격이 벌어지는 중 = 추세 강화
                and curr_rsi < effective_strong_max):
            return Decision(
                "buy",
                f"상승 추세 강화 중 (RSI {curr_rsi:.1f} < {effective_strong_max})",
            )

        # 두 번째 진입 경로 - 눌림목 매수.
        #
        # 골든크로스는 추세가 바뀌는 순간에만 한 번 생긴다. 그래서 이미 오름세인
        # 종목은 아무리 좋아 보여도 살 기회가 없고, 한 번 팔고 나면 다시 들어갈
        # 방법이 없다. 실제로 매수가 안 나가는 가장 큰 이유가 이것이었다.
        #
        # 그래서 '오름세는 유지되는데 잠깐 눌렸다가 다시 올라오는' 지점을
        # 두 번째 진입으로 잡는다. 조건은 세 가지다.
        #   1) 단기 이동평균이 장기 위에 있다 (오름세가 살아 있다)
        #   2) 직전 봉에서 RSI 가 기준 아래로 내려가 있었다 (눌렸다)
        #   3) 이번 봉에서 그 기준 위로 다시 올라왔다 (돌아섰다)
        if (self.use_pullback_entry and not pos.has_position
                and curr_diff > 0):
            prev_rsi = rsi.iloc[-2]
            rsi_jump = curr_rsi - prev_rsi
            # 실거래 데이터에서 '눌림목 반등'이라며 산 것 중 일부는 사실 급등
            # 스파이크의 꼭대기였다(예: RSI 53.5 → 85.1 이 한 봉 만에 발생,
            # 2분 뒤 되돌아와 손실로 매도). 진짜 눌림목-반등은 완만하게 기준선을
            # 넘는다. 한 봉 만에 너무 크게 뛰었으면(스파이크) 이미 고점일
            # 가능성이 높으므로 거른다.
            if (prev_rsi < self.pullback_rsi_below <= curr_rsi
                    and rsi_jump <= self.pullback_max_rsi_jump):
                return Decision(
                    "buy",
                    f"눌림목 반등 (오름세 유지, RSI {prev_rsi:.1f}→{curr_rsi:.1f})",
                )

        # 상승을 끝까지 타기 위한 처리.
        #
        # 강하게 오르는 구간에서는 RSI 가 매수 직후 곧바로 75 를 넘는다. 그대로
        # 두면 몇 봉 만에 아주 작은 이익만 먹고 나가게 되어, 정작 크게 오르는
        # 구간을 통째로 놓친다. 반대로 손실은 손절선까지 그대로 나므로
        # "이익은 조금, 손실은 크게" 가 되어 손익비가 나빠진다.
        #
        # 그래서 트레일링 스톱이 작동할 만큼 이익이 난 상태에서는 RSI 과매수
        # 매도를 건너뛰고, 언제 팔지는 트레일링 스톱에 맡긴다.
        # (추세가 실제로 꺾이는 신호인 데드크로스는 그대로 매도로 본다.)
        riding = False
        if self.ride_winners and pos.has_position and self.trail_drawdown_pct > 0:
            gain = (price - pos.entry_price) / pos.entry_price
            riding = gain >= self.trail_start_pct

        if dead_cross:
            return Decision("sell", "데드크로스 발생")
        if curr_rsi > self.rsi_sell_above:
            if riding:
                return Decision(
                    "hold",
                    f"RSI {curr_rsi:.1f} 과매수지만 상승 중이라 계속 보유 "
                    f"(고점 대비 -{self.trail_drawdown_pct*100:.0f}% 밀리면 매도)",
                )
            return Decision("sell", f"RSI {curr_rsi:.1f} > {self.rsi_sell_above} (과매수)")

        return Decision("hold", f"신호 없음 (RSI {curr_rsi:.1f})")


DEFAULT_STRATEGY = RsiMaCrossStrategy


# ---------------------------------------------------------------------------
# BTC 추세 모드
# ---------------------------------------------------------------------------

@dataclass
class TrendStatus:
    """BtcTrendStrategy 가 '완성된 일봉' 으로 계산한 현재 추세 상태.

    above 가 None 이면 판단할 수 없다는 뜻이다(일봉 부족/최신 일봉 미수신).
    이때는 아무 매매도 하지 않고 지금 상태를 그대로 둔다.
    """

    above: Optional[bool]              # True = 종가 > 평균(보유), False = 현금
    close: float = 0.0                 # 마지막 완성 일봉의 종가
    sma: float = 0.0                   # 최근 N개 완성 일봉 종가의 단순평균
    n: int = 0                         # 평균 기간 N
    candle_date: Optional[date] = None  # 사용한 일봉의 날짜 (UTC 기준 = 업비트 일봉 날짜)
    completed: int = 0                 # 완성된 일봉 개수
    reason: str = ""

    def summary(self) -> str:
        """화면/로그에 쓰는 한 줄 요약."""
        if self.above is None:
            return f"BTC 추세 판단 보류 - {self.reason}"
        sign = ">" if self.above else "≤"
        action = "보유" if self.above else "현금 대기"
        return (f"BTC 종가 {self.close:,.0f}원 {sign} {self.n}일 평균 "
                f"{self.sma:,.0f}원 → {action} ({self.candle_date} 일봉 기준)")


class BtcTrendStrategy(Strategy):
    """BTC 추세 모드 - 비트코인 하나만, 하루에 한 번만 판단하는 규칙.

    규칙 (실제 업비트 데이터로 검증한 그대로, 아무것도 더하지 않는다)
    -----------------------------------------------------------------
    - 업비트 일봉은 00:00 UTC(= 한국시간 오전 9시)에 마감된다.
    - '완성된' KRW-BTC 일봉만 본다. 아직 만들어지는 중인 오늘 일봉은 절대 쓰지 않는다.
    - 마지막 완성 종가 > 최근 N개 완성 종가의 단순평균  → 전액 비트코인 보유
      그렇지 않으면                                      → 전액 현금
    - 손절/트레일링/익절/RSI/패턴 모델/종목 선정은 전혀 쓰지 않는다.
      (그런 장치를 더하면 검증한 규칙과 다른 것이 되어 검증 결과가 무의미해진다.)
    - 한 달에 1~2번 정도만 매매가 일어난다.

    이것은 '수익 전략' 이 아니라 비트코인을 들고 갈 때 '손실을 줄이는 규칙' 이다.
    하락장에서 그냥 들고 있는 것보다 훨씬 덜 잃었고 상승장은 대부분 따라갔지만,
    하락장·횡보장에서 현금으로 가만히 있는 것을 이기지는 못한다.

    진행 중인 일봉을 걸러내는 방법
    -----------------------------
    호출하는 쪽이 미리 잘라 줬다고 가정하지 않는다. 아래 두 조건을 '모두' 만족하는
    일봉만 완성된 것으로 본다.

      1) 시계 기준: 일봉의 시작 시각(UTC) + 24시간이 지금(UTC) 이전일 것
      2) 서버 기준: 응답 안에 그 일봉보다 '뒤의' 일봉이 하나 더 있을 것
         (= 응답의 맨 마지막 줄은 언제나 진행 중인 일봉으로 본다)

    2)를 두는 이유는 PC 시계를 그대로 믿지 않기 위해서다. PC 시계가 빠르면 시계
    기준으로는 아직 만들어지는 중인 오늘 일봉이 '마감된' 것처럼 보인다. 업비트는
    하루가 바뀌면 곧바로 새 일봉을 만들기 시작하므로, 어떤 일봉이 정말 마감됐다면
    그 뒤에 새 일봉이 보여야 한다. 그래서 오전 9시 직전(오늘 일봉 진행 중)에는
    어제 일봉으로, 직후(새 일봉이 생긴 뒤)에는 방금 마감된 일봉으로 판단한다.
    마감 직후 1~2초 동안 새 일봉이 아직 안 보이면 그 주기는 판단을 미루고
    다음 주기에 한다 (시계가 느리거나 빠르면 판단이 늦어질 뿐 틀리지는 않는다).

    pyupbit 의 일봉 인덱스는 시간대 정보가 없는 한국시간(예: 2026-12-09 09:00:00)
    이다. 시간대 없는 인덱스는 한국시간으로 보고 9시간을 빼 UTC 로 바꾼다. 단,
    시각이 정확히 00:00 이면 이미 UTC 날짜로 표기된 것으로 본다.
    """

    name = "btc_trend"
    market = "KRW-BTC"

    def __init__(self, sma_days: int = 50,
                 now_fn: Optional[Callable[[], datetime]] = None):
        self.sma_days = int(sma_days)
        # 테스트에서 '지금' 을 바꿔 끼울 수 있게 한다. 기본은 실제 현재 UTC 시각.
        self.now_fn = now_fn

    # ---------- 시간 처리 ----------

    def _now_utc(self, now: Optional[datetime] = None) -> datetime:
        if now is None:
            now = self.now_fn() if self.now_fn is not None else datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)   # 시간대가 없으면 UTC 로 본다
        return now.astimezone(timezone.utc)

    @staticmethod
    def _candle_starts_utc(index) -> pd.DatetimeIndex:
        """각 일봉의 시작 시각을 '시간대 없는 UTC' 로 돌려준다."""
        idx = pd.DatetimeIndex(pd.to_datetime(index))
        if idx.tz is not None:
            return idx.tz_convert("UTC").tz_localize(None)
        at_midnight = (idx == idx.normalize())
        # 00:00 = 이미 UTC 날짜 표기, 그 밖(보통 09:00) = 한국시간 표기
        return pd.DatetimeIndex(np.where(at_midnight, idx, idx - pd.Timedelta(hours=9)))

    def _all_closes(self, df: Optional[pd.DataFrame]) -> pd.Series:
        """받은 일봉 전부의 종가 (UTC 시작 시각 순, 중복 제거). 진행 중인 것 포함."""
        if df is None or len(df) == 0 or "close" not in df:
            return pd.Series(dtype=float)
        starts = self._candle_starts_utc(df.index)
        closes = pd.Series(df["close"].to_numpy(dtype=float), index=starts)
        closes = closes[~closes.isna()]
        return closes[~closes.index.duplicated(keep="last")].sort_index()

    def completed_closes(self, df: Optional[pd.DataFrame],
                         now: Optional[datetime] = None) -> pd.Series:
        """완성된 일봉의 종가만 (UTC 날짜 순). 진행 중인 일봉은 여기서 빠진다.

        시계 기준(시작 + 24시간 <= 지금)과 서버 기준(뒤에 더 새로운 일봉이 있음)을
        모두 만족해야 완성으로 본다. 응답의 맨 마지막 일봉은 언제나 제외된다.
        """
        closes = self._all_closes(df)
        if len(closes) == 0:
            return closes
        now_naive = self._now_utc(now).replace(tzinfo=None)
        newest = closes.index[-1]
        by_clock = closes.index + pd.Timedelta(days=1) <= pd.Timestamp(now_naive)
        by_server = closes.index < newest
        return closes[by_clock & by_server]

    # ---------- 판단 ----------

    def evaluate(self, df: Optional[pd.DataFrame],
                 now: Optional[datetime] = None) -> TrendStatus:
        n = self.sma_days
        now_utc = self._now_utc(now)
        received = self._all_closes(df)
        closes = self.completed_closes(df, now_utc)
        if len(received) == 0:
            return TrendStatus(above=None, n=n, completed=0,
                               reason="BTC 일봉 데이터를 받지 못했습니다")
        if len(closes) < n:
            return TrendStatus(
                above=None, n=n, completed=len(closes),
                reason=f"완성된 일봉이 {len(closes)}개뿐이라 {n}일 평균을 계산할 수 없습니다",
            )

        last_start = closes.index[-1]
        candle_date = last_start.date()
        # 가장 최근에 마감된 일봉(= 어제 UTC 날짜)이 아직 안 들어왔으면 판단하지
        # 않는다. 하루 전 일봉으로 사고팔았다가 몇 분 뒤 최신 일봉이 들어와
        # 되돌리는 일을 막기 위해서다.
        expected = (now_utc - timedelta(days=1)).date()
        if candle_date != expected and received.index[-1].date() == expected:
            # 시계로는 방금 마감된 일봉이 응답의 마지막 줄인데, 그 뒤의 새 일봉이
            # 아직 안 보인다. 마감 직후 잠깐이거나 PC 시계가 빠른 경우다. 어느
            # 쪽이든 진행 중인 일봉일 수 있으므로 쓰지 않고 다음 주기에 다시 본다.
            return TrendStatus(
                above=None, n=n, completed=len(closes), candle_date=candle_date,
                reason=(f"{expected} 일봉 뒤의 새 일봉이 아직 보이지 않아 마감을 확인하는 "
                        "중입니다 (다음 주기에 다시 확인. 계속되면 PC 시계가 빠른지 확인하세요)"),
            )
        if candle_date != expected:
            return TrendStatus(
                above=None, n=n, completed=len(closes), candle_date=candle_date,
                reason=(f"최신 일봉({expected})이 아직 수신되지 않았습니다 "
                        f"(받은 마지막 완성 일봉 {candle_date}). PC 시계도 확인하세요"),
            )

        close = float(closes.iloc[-1])
        sma = float(closes.iloc[-n:].mean())
        return TrendStatus(above=close > sma, close=close, sma=sma, n=n,
                           candle_date=candle_date, completed=len(closes))

    def decide(self, df: pd.DataFrame,
               position: Optional[PositionState] = None,
               now: Optional[datetime] = None) -> Decision:
        return self.decide_from_status(self.evaluate(df, now), position)

    def decide_from_status(self, st: TrendStatus,
                           position: Optional[PositionState] = None) -> Decision:
        """이미 계산한 추세 상태로 매매 판단을 낸다.

        실행기는 evaluate 를 한 번만 부르고 그 결과를 여기에 넘긴다. 화면에 보이는
        한 줄 요약과 실제 주문이 반드시 같은 순간의 같은 계산에서 나오게 하기 위함이다.
        """
        if st.above is None:
            return Decision("hold", st.reason)

        pos = position or PositionState()
        detail = (f"종가 {st.close:,.0f}원, {st.n}일 평균 {st.sma:,.0f}원, "
                  f"{st.candle_date} 일봉 기준")
        if st.above:
            if pos.has_position:
                return Decision("hold", f"BTC 추세 유지 - 종가 > {st.n}일 평균, 계속 보유 ({detail})")
            return Decision("buy", f"BTC 추세 매수 - 종가 > {st.n}일 평균 ({detail})")
        if pos.has_position:
            return Decision("sell", f"BTC 추세 이탈 매도 - 종가 ≤ {st.n}일 평균 ({detail})")
        return Decision("hold", f"BTC 추세 아님 - 종가 ≤ {st.n}일 평균, 현금 대기 ({detail})")
