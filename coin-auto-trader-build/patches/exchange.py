"""
업비트 거래소 래퍼.

- LIVE_TRADING=false (기본값) 이면 실제 주문을 절대 내지 않고, 공개 시세만
  받아와 메모리 상에서 체결을 시뮬레이션한다 (모의/페이퍼 트레이딩).
- LIVE_TRADING=true 이고 API 키가 설정되어 있을 때만 실제 pyupbit 주문 함수를
  호출한다.

이 클래스는 "얼마를 살지/팔지" 는 결정하지 않는다 (그건 strategy.py + ledger.py
몫). 여기서는 순수하게 거래소와의 통신만 담당한다.
"""
from __future__ import annotations

import contextlib
import io
import json
import threading
import time
from dataclasses import dataclass
from typing import Optional

try:
    import pyupbit
except ImportError:  # pyupbit 미설치 상태에서도 백테스트 등은 동작하게
    pyupbit = None

from app_paths import BASE_DIR

UPBIT_FEE_RATE = 0.0005  # 업비트 기본 원화마켓 수수료 0.05% (변경될 수 있으니 실거래 전 확인)

_MARKET_NAMES_CACHE_FILE = BASE_DIR / "data" / "market_names_cache.json"
_MARKET_NAMES_TTL_SEC = 7 * 86400        # 성공하면 일주일은 다시 안 받아온다
_MARKET_NAMES_RETRY_SEC = 300            # 실패해도 5분 안에는 다시 시도하지 않는다
_market_names_mem: dict[str, str] = {}
_market_names_mem_ts: float = 0.0
_market_names_last_attempt: float = 0.0
_market_names_fetch_lock = threading.Lock()
_market_names_loaded_from_disk = False


def _fetch_market_names_blocking() -> dict[str, str]:
    import requests
    resp = requests.get("https://api.upbit.com/v1/market/all",
                        params={"isDetails": "false"}, timeout=5)
    resp.raise_for_status()
    data = resp.json()
    return {item["market"]: item["korean_name"] for item in data}


def _background_refresh() -> None:
    global _market_names_mem, _market_names_mem_ts
    try:
        names = _fetch_market_names_blocking()
    except Exception:
        return  # 실패 - 기존 캐시(있다면)를 그대로 쓴다
    if not names:
        return
    _market_names_mem = names
    _market_names_mem_ts = time.time()
    try:
        _MARKET_NAMES_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _MARKET_NAMES_CACHE_FILE.write_text(
            json.dumps(names, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass  # 캐시 저장 실패해도 이번 조회 결과는 메모리에 남아 있으니 괜찮다


def get_market_names() -> dict[str, str]:
    """업비트 마켓 코드 -> 한글 이름 매핑 (예: 'KRW-BTC' -> '비트코인').

    리포트 화면의 매매 이력을 종목명으로 읽기 쉽게 보여주는 데 쓰인다.
    인증이 필요 없는 공개 API 라 봇이 꺼져 있어도, API 키가 없어도 동작한다.

    리포트 탭은 5초마다 자동 새로고침되는데(REFRESH_MS), 이 함수가 매번
    네트워크 응답을 기다리면 그동안 화면 전체가 멈춘 것처럼 보인다. 그래서
    실제 조회는 항상 백그라운드 스레드에서 하고, 이 함수 자체는 즉시
    (지금까지 받아온) 캐시를 돌려준다 - 처음 몇 번은 빈 dict 일 수 있지만
    (그러면 마켓 코드를 그대로 보여줌), 곧 이름이 채워진다. 오프라인이면
    디스크에 저장해둔 지난 조회 결과를 쓰고, 그것도 없으면 계속 마켓
    코드만 보여준다 - 실패해도 화면이 멈추거나 깨지지 않는다.
    """
    global _market_names_last_attempt, _market_names_loaded_from_disk

    if not _market_names_mem and not _market_names_loaded_from_disk:
        _market_names_loaded_from_disk = True
        try:
            _load_from_disk()
        except (OSError, ValueError):
            pass

    now = time.time()
    fresh = _market_names_mem and now - _market_names_mem_ts < _MARKET_NAMES_TTL_SEC
    cooling_down = now - _market_names_last_attempt < _MARKET_NAMES_RETRY_SEC
    if not fresh and not cooling_down and _market_names_fetch_lock.acquire(blocking=False):
        _market_names_last_attempt = now
        try:
            threading.Thread(target=_background_refresh, daemon=True).start()
        finally:
            _market_names_fetch_lock.release()

    return _market_names_mem


def _load_from_disk() -> None:
    global _market_names_mem
    _market_names_mem = json.loads(_MARKET_NAMES_CACHE_FILE.read_text(encoding="utf-8"))


@dataclass
class OrderResult:
    market: str
    side: str  # buy | sell
    price: float
    volume: float
    krw_amount: float
    fee_krw: float
    mode: str  # paper | live
    raw: Optional[dict] = None
    # 실거래 주문 직전의 계좌 잔고 {"coin": 코인 수량, "krw": 원화}. 주문 응답을
    # 받지 못했을 때 '잔고가 실제로 움직였는가' 로 체결 여부를 가리는 데 쓴다.
    balance_before: Optional[dict] = None
    # True = 업비트 주문 내역(또는 잔고 변화)으로 실제 체결 값을 확인한 결과.
    # False = 주문 시점의 시세로 계산한 추정값 (모의매매는 항상 False).
    confirmed: bool = False


class OrderError(RuntimeError):
    """실거래 주문이 체결되지 않았거나, 결과를 확인하지 못했을 때 발생한다.

    pyupbit 의 주문 함수는 업비트가 거부했거나(잔고 부족, 권한 없음, 최소 금액
    미만 ...) 네트워크 오류가 나도 예외를 내지 않고 None 을 돌려준다. 그 None 을
    그대로 '체결됨' 으로 장부에 적으면 실제 계좌와 장부가 어긋난다(유령 포지션).
    그래서 주문이 접수됐다는 증거(uuid)가 없으면 이 예외를 올려 장부에 적지
    않게 한다.

    uncertain=True 는 '주문이 나갔는지조차 알 수 없다' 는 뜻이다(응답도 못 받고
    잔고 확인도 실패). 이때는 before(주문 전 잔고)와 expect_volume(예상 수량)을
    함께 담아 두어, 호출한 쪽이 나중에 잔고를 비교해 체결 여부를 가릴 수 있게 한다.
    """

    def __init__(self, message: str, code: str = "", uncertain: bool = False,
                 before: Optional[dict] = None, expect_volume: float = 0.0):
        super().__init__(message)
        self.code = code
        self.uncertain = uncertain
        self.before = before
        self.expect_volume = expect_volume


def _norm_error_name(name: str) -> str:
    """'insufficient_funds_bid' 와 'InsufficientFundsBid' 를 같은 키로 만든다."""
    return "".join(ch for ch in str(name or "").lower() if ch.isalnum())


# 업비트가 주문을 '받지 않았다' 고 분명히 답한 경우(HTTP 400/401/429)의 오류 이름과
# 사용자 안내. 여기에 있는 오류는 주문이 체결됐을 가능성이 없다.
_ORDER_REJECTIONS = {
    "insufficientfundsbid": "주문 가능한 원화가 부족합니다 (업비트 원화 잔고를 확인하세요).",
    "insufficientfundsask": "매도할 코인 수량이 부족합니다.",
    "undermintotalbid": "주문 금액이 업비트 최소 주문 금액(5,000원)보다 작습니다.",
    "undermintotalask": "매도 금액이 업비트 최소 주문 금액(5,000원)보다 작습니다.",
    "createbiderror": "업비트가 매수 주문을 받지 않았습니다.",
    "createaskerror": "업비트가 매도 주문을 받지 않았습니다.",
    "validationerror": "주문 형식이 올바르지 않다고 업비트가 거부했습니다.",
    "outofscope": "이 API 키에 '주문하기' 권한이 없습니다. 업비트 > Open API 관리 에서 "
                  "주문 권한을 켜세요.",
    "noautorizationip": "허용 IP에 등록되지 않은 곳에서 접속했습니다. 업비트 > Open API "
                        "관리 에서 지금 쓰는 PC의 공인 IP를 등록하세요.",
    "noauthorizationip": "허용 IP에 등록되지 않은 곳에서 접속했습니다. 업비트 > Open API "
                         "관리 에서 지금 쓰는 PC의 공인 IP를 등록하세요.",
    "invalidquerypayload": "요청 형식 오류입니다. API 키를 다시 발급받아 입력해 보세요.",
    "jwtverification": "Secret Key 가 올바르지 않습니다.",
    "expiredaccesskey": "API 키가 만료되었습니다. 업비트에서 새로 발급받으세요.",
    "nonceused": "같은 요청이 중복으로 전송되어 업비트가 거부했습니다.",
    "invalidaccesskey": "Access Key 가 올바르지 않습니다.",
    "toomanyrequests": "요청이 너무 잦아 업비트가 잠시 거부했습니다.",
    "upbitbadrequesterror": "업비트가 주문을 거부했습니다.",
    "upbitunauthorizederror": "업비트가 인증을 거부했습니다. API 키와 허용 IP를 확인하세요.",
}


class ExchangeClient:
    def __init__(self, access_key: str, secret_key: str, live_trading: bool):
        self.live_trading = live_trading
        self._upbit = None
        # 주문 확인 때 쓰는 대기. 테스트에서 바꿔 끼울 수 있게 속성으로 둔다.
        self._sleep = time.sleep
        self._verify_waits = (1.0, 2.0)        # 응답을 못 받은 주문의 잔고 확인 간격(초)
        self._detail_tries = 6                 # 체결 내역 조회 횟수
        self._detail_wait = 0.5                # 체결 내역 조회 간격(초)

        # .env.example 의 안내 문구("여기에_발급받은_...")를 그대로 둔 경우는 키가 없는 것으로 본다.
        if access_key and not access_key.isascii():
            access_key = ""
        if secret_key and not secret_key.isascii():
            secret_key = ""

        if live_trading:
            if pyupbit is None:
                raise RuntimeError(
                    "pyupbit 패키지가 설치되어 있지 않습니다. pip install -r requirements.txt 를 먼저 실행하세요."
                )
            if not access_key or not secret_key:
                raise RuntimeError(
                    "LIVE_TRADING=true 인데 API 키가 비어 있습니다. .env 를 확인하세요."
                )
            self._upbit = pyupbit.Upbit(access_key, secret_key)
        elif access_key and secret_key and pyupbit is not None:
            # 모의매매 모드에서도 '내 전체 자산 / 수동 투자 자산' 을 보여주려면
            # 계좌 조회가 필요하다. 주문 함수(buy_market/sell_market)는 아래에서
            # live_trading 을 따로 확인하므로, 여기서 클라이언트를 만들어도
            # 실제 주문이 나갈 일은 없다 (조회 전용).
            try:
                self._upbit = pyupbit.Upbit(access_key, secret_key)
            except Exception:
                self._upbit = None

    # ---------- 시세 조회 (인증 불필요, 항상 실주문 여부와 무관하게 실제 API 사용) ----------

    def get_current_price(self, market: str) -> float:
        if pyupbit is None:
            raise RuntimeError("pyupbit 패키지가 필요합니다.")
        price = pyupbit.get_current_price(market)
        if price is None:
            raise RuntimeError(f"{market} 현재가 조회 실패")
        return float(price)

    def get_ohlcv(self, market: str, interval: str = "minute15", count: int = 200):
        """캔들 데이터를 pandas DataFrame 으로 반환 (백테스트/전략 계산용)."""
        if pyupbit is None:
            raise RuntimeError("pyupbit 패키지가 필요합니다.")
        df = pyupbit.get_ohlcv(market, interval=interval, count=count)
        return df

    def get_krw_tickers(self) -> list[str]:
        """업비트에 상장된 모든 원화(KRW) 마켓 코드 목록 (예: ['KRW-BTC', 'KRW-ETH', ...])."""
        if pyupbit is None:
            raise RuntimeError("pyupbit 패키지가 필요합니다.")
        tickers = pyupbit.get_tickers(fiat="KRW")
        return tickers or []

    def get_ticker_snapshot(self, markets: list[str]) -> list[dict]:
        """여러 마켓의 24시간 시세 스냅샷(등락률, 거래대금 등)을 한 번에 가져온다.

        market_screener.py 에서 "지금 어떤 코인이 오르고 있고 거래가 활발한지"
        판단하는 데 쓰인다. 반환값은 업비트 공개 API(/v1/ticker) 원본 dict 리스트.
        (내부적으로 200개씩 나눠 요청하므로 마켓 전체를 한 번에 넘겨도 된다.)
        """
        if pyupbit is None:
            raise RuntimeError("pyupbit 패키지가 필요합니다.")
        if not markets:
            return []
        raw = pyupbit.get_current_price(markets, verbose=True)
        if isinstance(raw, dict):
            raw = [raw]
        return raw or []

    # ---------- 실제 계좌 잔고 (live_trading=True 일 때만 의미 있음) ----------

    # 업비트가 돌려주는 오류 코드를 사람이 읽을 수 있는 안내로 바꾼다.
    _ERROR_HINTS = [
        ("no_authorization_i_p",
         "허용 IP에 등록되지 않은 곳에서 접속했습니다. 업비트 > Open API 관리 에서 "
         "지금 쓰는 PC의 공인 IP를 등록하세요 (네이버에 '내 아이피' 검색)."),
        ("invalid_access_key",
         "Access Key 가 올바르지 않습니다. 공백이 섞이지 않았는지 확인하세요."),
        ("expired_access_key",
         "API 키가 만료되었습니다. 업비트에서 새로 발급받으세요."),
        ("jwt_verification",
         "Secret Key 가 올바르지 않습니다. 발급 시 한 번만 보이는 값이라 "
         "잘못 복사했을 수 있습니다."),
        ("out_of_scope",
         "이 키에 '자산조회' 권한이 없습니다. 업비트 > Open API 관리 에서 권한을 "
         "확인하세요."),
        ("invalid_query_payload",
         "요청 형식 오류입니다. API 키를 다시 발급받아 입력해 보세요."),
    ]

    @classmethod
    def _explain_error(cls, text: str) -> str:
        low = (text or "").lower()
        for code, hint in cls._ERROR_HINTS:
            if code in low:
                return hint
        if "401" in low or "unauthorized" in low:
            return ("인증이 거부되었습니다. 키가 정확한지, 허용 IP가 등록되어 있는지 "
                    "확인하세요.")
        if "timed out" in low or "connection" in low:
            return "업비트 서버에 연결하지 못했습니다. 인터넷 연결을 확인하세요."
        return text or "알 수 없는 오류"

    def get_account_balances(self) -> list[dict]:
        """업비트 계정 전체 잔고를 그대로 반환한다 (실패 시 빈 목록).

        주의: 이 값에는 '기존에 수동으로 보유하던 자산'도 전부 포함되어 있다.
        자동매매는 이 함수의 결과를 매매 판단에 절대 사용하지 않고, ledger.py 가
        관리하는 내부 장부만 사용한다 (그것이 수동/자동 분리의 핵심).
        """
        balances, _ = self.fetch_balances()
        return balances

    def fetch_balances(self) -> tuple[list[dict], str]:
        """잔고와 실패 사유를 함께 돌려준다.

        예전에는 실패를 조용히 삼켜서 화면에 계속 "API 키를 넣으세요" 만 뜨고
        진짜 원인(허용 IP 미등록, 권한 없음 등)을 알 길이 없었다. 그래서
        사유를 문자열로 함께 반환한다.
        """
        if pyupbit is None:
            return [], "pyupbit 패키지가 설치되어 있지 않습니다."
        if self._upbit is None:
            return [], "API 키가 입력되지 않았습니다."

        try:
            raw = self._upbit.get_balances()
        except Exception as exc:
            return [], self._explain_error(f"{type(exc).__name__}: {exc}")

        # pyupbit 버전에 따라 오류를 예외가 아니라 값으로 돌려주기도 한다.
        if raw is None:
            return [], self._explain_error("업비트가 응답을 주지 않았습니다 (키/IP 확인 필요)")
        if isinstance(raw, dict):
            err = raw.get("error") or raw
            name = str(err.get("name", "")) if isinstance(err, dict) else ""
            msg = str(err.get("message", "")) if isinstance(err, dict) else str(err)
            return [], self._explain_error(f"{name} {msg}".strip())
        if not isinstance(raw, list):
            return [], self._explain_error(f"예상과 다른 응답 형식: {type(raw).__name__}")

        return [b for b in raw if isinstance(b, dict)], ""

    def get_account_summary(self) -> dict:
        """업비트 계정 전체를 원화로 환산한 요약.

        수동으로 들고 있는 코인까지 전부 포함한 '내 전체 자산' 이다.
        자동매매 장부(ledger)와는 무관하며, 조회만 한다.

        반환: {"available": bool, "reason": 실패사유, "krw": 원화잔고,
               "coin_value": 코인평가액, "total": 합계, "items": [종목별 내역]}
        """
        balances, error = self.fetch_balances()
        if error:
            return {"available": False, "reason": error, "krw": 0.0,
                    "coin_value": 0.0, "total": 0.0, "items": []}
        if not balances:
            return {"available": True, "reason": "", "krw": 0.0, "coin_value": 0.0,
                    "total": 0.0, "items": []}

        krw = 0.0
        items: list[dict] = []
        coin_value = 0.0

        for b in balances:
            currency = b.get("currency")
            try:
                amount = float(b.get("balance", 0)) + float(b.get("locked", 0) or 0)
            except (TypeError, ValueError):
                continue
            if amount <= 0:
                continue
            if currency == "KRW":
                krw += amount
                continue

            market = f"KRW-{currency}"
            try:
                price = self.get_current_price(market)
            except Exception:
                # 원화마켓에 없는 코인(해외 전용 등)은 매수평균가로 대신 추정
                try:
                    price = float(b.get("avg_buy_price", 0) or 0)
                except (TypeError, ValueError):
                    price = 0.0
            value = amount * price
            coin_value += value
            items.append({"currency": currency, "amount": amount, "value_krw": value})

        items.sort(key=lambda x: x["value_krw"], reverse=True)
        return {"available": True, "reason": "", "krw": krw, "coin_value": coin_value,
                "total": krw + coin_value, "items": items}

    # ---------- 주문 ----------
    #
    # 실거래 주문의 원칙 (실제 돈이 걸린 부분이라 보수적으로 한다)
    #  1. 주문 전에 계좌 잔고를 읽어 둔다. 읽지 못하면 주문하지 않는다.
    #  2. 업비트가 주문을 받았다는 증거(uuid)가 있어야만 성공으로 본다.
    #  3. 분명한 거부(잔고 부족, 권한 없음, 최소 금액 미만 ...)는 바로 실패 처리.
    #  4. 응답을 못 받았으면(네트워크 오류 등) 주문이 나갔을 수도 있으므로 잔고가
    #     움직였는지 확인한다. 움직였으면 체결, 그대로면 미체결, 확인 불가면
    #     OrderError(uncertain=True) 로 알려 호출한 쪽이 다음 주문을 미루게 한다.

    def order_snapshot(self, market: str) -> Optional[dict]:
        """주문 전후 비교용 잔고 {"coin": 수량, "krw": 원화}. 조회 실패 시 None."""
        balances, error = self.fetch_balances()
        if error:
            return None
        return self.snapshot_from_balances(market, balances)

    @staticmethod
    def snapshot_from_balances(market: str, balances: list[dict]) -> dict:
        """잔고 목록에서 해당 코인과 원화의 합계(주문에 묶인 수량 포함)를 뽑는다."""
        currency = market.split("-")[1]
        coin = krw = 0.0
        for b in balances:
            try:
                amount = float(b.get("balance", 0) or 0) + float(b.get("locked", 0) or 0)
            except (TypeError, ValueError):
                continue
            if b.get("currency") == currency:
                coin = amount
            elif b.get("currency") == "KRW":
                krw = amount
        return {"coin": coin, "krw": krw}

    @staticmethod
    def _quiet_call(fn, *args):
        """pyupbit 함수를 호출하고 (결과, 오류 이름, 오류 설명) 을 돌려준다.

        pyupbit 의 주문/조회 함수는 실패하면 오류 종류(예: InsufficientFundsBid)를
        화면에 print 만 하고 None 을 돌려준다. 그 이름을 놓치지 않도록 호출하는
        동안의 표준 출력을 받아 둔다.
        """
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                raw = fn(*args)
        except Exception as exc:   # 버전에 따라 예외를 그대로 올리기도 한다
            return None, type(exc).__name__, str(exc)
        lines = buf.getvalue().strip().splitlines()
        name = lines[-1].strip() if (lines and raw is None) else ""
        return raw, name, ""

    @staticmethod
    def _order_error_text(market: str, side: str, name: str, message: str = "") -> str:
        side_kr = "매수" if side == "buy" else "매도"
        hint = _ORDER_REJECTIONS.get(_norm_error_name(name), "")
        detail = hint or message or "업비트가 주문을 받지 않았습니다."
        return f"{market} {side_kr} 주문 거부 [{name or '사유 미상'}] {detail}"

    def _verify_by_balance(self, market: str, side: str, before: dict,
                           expect_volume: float) -> Optional[bool]:
        """응답을 못 받은 주문이 실제로 체결됐는지 잔고 변화로 확인한다.

        True = 체결됨, False = 체결 안 됨(잔고 그대로), None = 확인하지 못함.
        """
        looked = False
        for wait in self._verify_waits:
            self._sleep(wait)
            after = self.order_snapshot(market)
            if after is None:
                continue
            looked = True
            if self.balance_moved(side, before, after, expect_volume):
                return True
        return False if looked else None

    @staticmethod
    def balance_moved(side: str, before: dict, after: dict, expect_volume: float) -> bool:
        """코인 잔고가 주문 방향으로 예상 수량의 절반 이상 움직였는가."""
        if side == "buy":
            moved = after["coin"] - before["coin"]
        else:
            moved = before["coin"] - after["coin"]
        return expect_volume > 0 and moved >= expect_volume * 0.5

    def _send_live_order(self, side: str, market: str, fn, amount: float,
                         expect_volume: float) -> tuple[dict, dict]:
        """실제 주문을 보내고 (업비트 응답, 주문 전 잔고) 를 돌려준다.

        체결됐다고 볼 근거가 없으면 OrderError 를 올린다 (장부에 적으면 안 된다).
        """
        before = self.order_snapshot(market)
        if before is None:
            raise OrderError(
                f"{market} 주문 전에 업비트 잔고를 확인하지 못해 주문하지 않았습니다.",
                code="balance_lookup_failed")

        raw, err_name, err_msg = self._quiet_call(fn, market, amount)

        if isinstance(raw, dict) and raw.get("error"):
            err = raw["error"]
            name = str(err.get("name", "")) if isinstance(err, dict) else str(err)
            msg = str(err.get("message", "")) if isinstance(err, dict) else ""
            raise OrderError(self._order_error_text(market, side, name, msg), code=name)
        if isinstance(raw, dict) and raw.get("uuid"):
            return raw, before
        if _norm_error_name(err_name) in _ORDER_REJECTIONS:
            raise OrderError(self._order_error_text(market, side, err_name, err_msg),
                             code=err_name)

        # 여기까지 왔으면 '응답을 받지 못한' 경우다. 주문이 업비트에 도착해
        # 체결됐을 수도 있으므로 잔고로 확인한다.
        what = err_name or "응답 없음"
        executed = self._verify_by_balance(market, side, before, expect_volume)
        if executed is True:
            return {"recovered": True, "error_name": what}, before
        side_kr = "매수" if side == "buy" else "매도"
        if executed is False:
            raise OrderError(
                f"{market} {side_kr} 주문이 업비트에 접수되지 않았습니다 [{what}] - "
                "잔고에 변화가 없는 것을 확인했습니다.", code=what)
        raise OrderError(
            f"{market} {side_kr} 주문의 결과를 확인하지 못했습니다 [{what}] - 주문 응답도, "
            "잔고 조회도 실패했습니다. 잔고를 다시 확인할 때까지 새 주문을 내지 않습니다.",
            code=what, uncertain=True, before=before, expect_volume=expect_volume)

    def buy_market(self, market: str, krw_amount: float, current_price: float) -> OrderResult:
        fee = krw_amount * UPBIT_FEE_RATE
        volume = (krw_amount - fee) / current_price

        if not self.live_trading:
            return OrderResult(market, "buy", current_price, volume, krw_amount, fee, "paper")

        raw, before = self._send_live_order(
            "buy", market, self._upbit.buy_market_order, krw_amount,
            expect_volume=krw_amount / current_price if current_price > 0 else 0.0)
        return OrderResult(market, "buy", current_price, volume, krw_amount, fee, "live", raw,
                           balance_before=before)

    def sell_market(self, market: str, volume: float, current_price: float) -> OrderResult:
        krw_amount = volume * current_price
        fee = krw_amount * UPBIT_FEE_RATE

        if not self.live_trading:
            return OrderResult(market, "sell", current_price, volume, krw_amount - fee, fee, "paper")

        raw, before = self._send_live_order(
            "sell", market, self._upbit.sell_market_order, volume, expect_volume=volume)
        return OrderResult(market, "sell", current_price, volume, krw_amount - fee, fee, "live",
                           raw, balance_before=before)

    # ---------- 실제 체결 값 확인 (BTC 추세 모드에서 사용) ----------

    def confirm_fill(self, order: OrderResult) -> OrderResult:
        """실거래 주문의 '실제 체결 값' 으로 바꾼 결과를 돌려준다.

        buy_market/sell_market 이 돌려주는 값은 주문 시점 시세로 계산한 추정이다.
        업비트는 시장가 매수에서 수수료를 주문 금액 '위에' 따로 떼고, 체결가도
        시세와 조금 다를 수 있어 추정값을 그대로 장부에 적으면 장부가 실제 계좌와
        조금씩 어긋난다. 여기서는 다음 순서로 실제 값을 구한다.

          1) 업비트 주문 내역(uuid): 체결 수량, 체결 금액, 낸 수수료
          2) 주문 전후 잔고 변화
          3) 둘 다 실패하면 추정값 (confirmed=False 로 표시)

        돌려주는 OrderResult 의 krw_amount 는 '계좌에서 실제로 움직인 원화' 다
        (매수 = 체결 금액 + 수수료, 매도 = 체결 금액 - 수수료).
        주문이 한 개도 체결되지 않고 취소된 경우에는 OrderError 를 올린다.
        """
        if order.mode != "live":
            return order

        uuid = str((order.raw or {}).get("uuid") or "")
        if uuid:
            filled = self._fill_from_order_detail(order, uuid)
            if filled is not None:
                return filled

        if order.balance_before is not None:
            for i in range(3):
                if i:
                    self._sleep(self._detail_wait)
                after = self.order_snapshot(order.market)
                if after is None:
                    continue
                filled = self.fill_from_balance_change(
                    order.market, order.side, order.balance_before, after,
                    request_amount=order.krw_amount if order.side == "buy" else order.volume,
                    quote_price=order.price, raw=order.raw)
                if filled is not None:
                    return filled

        return self._live_estimate(order)

    def _fill_from_order_detail(self, order: OrderResult, uuid: str) -> Optional[OrderResult]:
        get_order = getattr(self._upbit, "get_order", None)
        if get_order is None:
            return None
        for i in range(self._detail_tries):
            if i:
                self._sleep(self._detail_wait)
            detail, _, _ = self._quiet_call(get_order, uuid)
            if not isinstance(detail, dict) or detail.get("error"):
                continue
            if str(detail.get("uuid") or "") != uuid:
                return None   # 다른 것을 돌려줬다 - 믿지 않는다
            # 시장가 매수는 남은 자투리 금액이 취소되어 'cancel' 로 끝나는 것이 정상이다.
            if detail.get("state") not in ("done", "cancel"):
                continue
            try:
                volume = float(detail.get("executed_volume") or 0)
                trades = detail.get("trades") or []
                if trades:
                    funds = sum(float(t.get("funds") or 0) for t in trades)
                else:
                    funds = float(detail.get("executed_funds") or 0)
                fee = float(detail.get("paid_fee") or 0)
            except (TypeError, ValueError):
                return None
            if volume <= 0:
                side_kr = "매수" if order.side == "buy" else "매도"
                raise OrderError(
                    f"{order.market} {side_kr} 주문이 체결 없이 취소되었습니다 "
                    f"(업비트 주문 상태: {detail.get('state')}).", code="not_executed")
            if funds <= 0:
                return None   # 체결 금액을 알 수 없다 - 잔고 변화로 넘어간다
            krw = funds + fee if order.side == "buy" else funds - fee
            return OrderResult(order.market, order.side, funds / volume, volume, krw, fee,
                               "live", detail, balance_before=order.balance_before,
                               confirmed=True)
        return None

    @staticmethod
    def fill_from_balance_change(market: str, side: str, before: dict, after: dict,
                                 request_amount: float, quote_price: float,
                                 raw: Optional[dict] = None) -> Optional[OrderResult]:
        """주문 전후 잔고 차이로 체결 값을 구한다. 잔고가 안 움직였으면 None.

        request_amount: 매수면 주문한 원화 금액, 매도면 주문한 코인 수량.
        """
        if quote_price <= 0 or request_amount <= 0:
            return None
        rate = UPBIT_FEE_RATE
        if side == "buy":
            expect_volume = request_amount / quote_price
            if not ExchangeClient.balance_moved("buy", before, after, expect_volume):
                return None
            volume = after["coin"] - before["coin"]
            spent = before["krw"] - after["krw"]
            # 원화 변화가 주문 금액과 동떨어져 있으면(그 사이 입출금 등) 믿지 않는다.
            if not (request_amount * 0.5 <= spent <= request_amount * (1 + rate) * 1.001):
                spent = request_amount * (1 + rate)
            fee = spent * rate / (1 + rate)
            return OrderResult(market, "buy", (spent - fee) / volume, volume, spent, fee,
                               "live", raw, balance_before=before, confirmed=True)
        if not ExchangeClient.balance_moved("sell", before, after, request_amount):
            return None
        volume = min(before["coin"] - after["coin"], request_amount)
        gross_estimate = volume * quote_price
        received = after["krw"] - before["krw"]
        if not (gross_estimate * 0.5 <= received <= gross_estimate * 1.5):
            received = gross_estimate * (1 - rate)
        fee = received * rate / (1 - rate)
        return OrderResult(market, "sell", (received + fee) / volume, volume, received, fee,
                           "live", raw, balance_before=before, confirmed=True)

    @staticmethod
    def _live_estimate(order: OrderResult) -> OrderResult:
        """실제 값을 확인하지 못했을 때의 추정. 업비트 방식(매수 수수료는 주문 금액
        위에 따로)으로 계산해, 장부 현금이 실제 원화 잔고보다 많아지지 않게 한다."""
        if order.side != "buy":
            return order
        amount = order.krw_amount
        fee = amount * UPBIT_FEE_RATE
        volume = amount / order.price if order.price > 0 else order.volume
        return OrderResult(order.market, "buy", order.price, volume, amount + fee, fee,
                           "live", order.raw, balance_before=order.balance_before,
                           confirmed=False)
