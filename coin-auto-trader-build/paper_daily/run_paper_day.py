"""클라우드에서 하루 한 번 돌리는 모의매매 (BTC 추세 모드, 가짜 돈 50만원).

patches/ 의 최신 봇 코드를 sim/ 에 복사해서 매매 판단 1주기를 돌리고,
장부(sim/data)는 그대로 이어 쓴다. 결과를 journal.md 맨 아래에 한 줄 추가한다.
BTC 추세 모드는 완성된 일봉으로 하루 한 번만 판단이 바뀌므로, 하루 한 번
돌리는 것과 PC 에서 상시 켜 두는 것의 판단 결과는 같다(체결 시각만 다름).
"""
from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "patches"
SIM = HERE / "sim"
JOURNAL = HERE / "journal.md"
START_FILE = HERE / "start.json"


def main() -> int:
    SIM.mkdir(exist_ok=True)
    for f in SRC.glob("*.py"):
        shutil.copy2(f, SIM / f.name)
    (SIM / ".env").write_text(
        "LIVE_TRADING=false\nSTRATEGY_MODE=btc_trend\nBTC_TREND_SMA_DAYS=50\n"
        "AUTO_TRADING_BUDGET_KRW=500000\n", encoding="utf-8")
    sys.path.insert(0, str(SIM))

    import config
    from runner import TraderApp

    settings = config.load_settings()
    trader = TraderApp(settings)
    trader.begin_session()
    try:
        trader.trade_loop_once()
    finally:
        trader.finish_session("클라우드 일일 모의매매")
    snap = trader.last_snapshot or {}
    btc = trader.exchange.get_current_price("KRW-BTC")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    if not START_FILE.exists():
        START_FILE.write_text(json.dumps({"started_utc": now, "btc_price": btc,
                                          "budget": settings.auto_trading_budget_krw}), encoding="utf-8")
    start = json.loads(START_FILE.read_text(encoding="utf-8"))
    total = float(snap.get("total_value_krw") or 0)
    budget = float(start["budget"])
    hold_value = budget * btc / float(start["btc_price"])
    trades = [t for t in trader.db.all_trades()]
    last_trade = trades[-1] if trades else None

    if not JOURNAL.exists():
        JOURNAL.write_text(
            "# 클라우드 일일 모의매매 기록 (BTC 추세 모드, 시작 예산 50만원)\n\n"
            "| 시각(UTC) | BTC 가격 | 판단 | 봇 자산 | 봇 손익 | BTC 그냥 보유 시 | 누적 매매 |\n"
            "|---|---|---|---|---|---|---|\n", encoding="utf-8")
    line = (f"| {now} | {btc:,.0f} | {snap.get('trend_status', '')} | {total:,.0f} | "
            f"{(total / budget - 1) * 100:+.2f}% | {hold_value:,.0f} ({(hold_value / budget - 1) * 100:+.2f}%) | "
            f"{len(trades)}건 |\n")
    with open(JOURNAL, "a", encoding="utf-8") as fh:
        fh.write(line)
    print(line.strip())
    if last_trade is not None:
        print("마지막 매매:", dict(last_trade))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
