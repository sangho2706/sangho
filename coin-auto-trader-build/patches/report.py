"""주기 리포트: reports/report_YYYYMMDD_HHMM.md 로 현재 자산과 최근 매매를 정리한다."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path


def _won(x: float) -> str:
    return f"{x:,.0f}원"


def generate_report(settings, db, ledger, price_lookup, watchlist=None, scan_summary=None) -> Path:
    now = datetime.now()
    period_hours = max(1, int(getattr(settings, "report_interval_hours", 24) or 24))
    since = now - timedelta(hours=period_hours)

    budget = float(ledger.budget_krw or 0)
    cash = float(ledger.available_cash())
    rows = []
    holdings = 0.0
    for market, pos in sorted(ledger.positions.items()):
        if pos.volume <= 0:
            continue
        try:
            price = float(price_lookup(market))
        except Exception:
            price = pos.avg_price
        value = pos.volume * price
        holdings += value
        pnl_pct = (price / pos.avg_price - 1) * 100 if pos.avg_price else 0.0
        rows.append((market, pos.volume, pos.avg_price, price, value, pnl_pct))

    total = cash + holdings
    pnl = total - budget
    pnl_pct = pnl / budget * 100 if budget else 0.0

    trades = db.trades_since(since.isoformat(timespec="seconds"))
    realized = sum(float(t["realized_pnl_krw"] or 0) for t in trades)

    mode = "실거래" if getattr(settings, "live_trading", False) else "모의매매"
    strategy = getattr(settings, "strategy_mode", "")
    lines = [
        f"# 자동매매 리포트 ({now:%Y-%m-%d %H:%M})",
        "",
        f"- 모드: {mode} / 매매 방식: {strategy}",
        f"- 기간: 최근 {period_hours}시간 ({since:%m-%d %H:%M} ~ {now:%m-%d %H:%M})",
        "",
        "## 자산",
        "",
        f"- 예산: {_won(budget)}",
        f"- 현금: {_won(cash)}",
        f"- 보유 코인 평가액: {_won(holdings)}",
        f"- 합계: {_won(total)} (손익 {pnl:+,.0f}원, {pnl_pct:+.2f}%)",
        f"- 누적 실현손익(장부): {ledger.realized_pnl_krw:+,.0f}원",
        "",
        "## 보유 코인",
        "",
    ]
    if rows:
        lines += ["| 종목 | 수량 | 평균단가 | 현재가 | 평가액 | 수익률 |", "|---|---|---|---|---|---|"]
        for m, vol, avg, price, value, pp in rows:
            lines.append(f"| {m} | {vol:.8f} | {avg:,.0f} | {price:,.0f} | {value:,.0f} | {pp:+.2f}% |")
    else:
        lines.append("보유 코인 없음 (현금 대기)")

    lines += ["", f"## 이 기간 매매 ({len(trades)}건, 실현손익 {realized:+,.0f}원)", ""]
    if trades:
        lines += ["| 시각 | 종목 | 구분 | 가격 | 금액 | 실현손익 | 사유 |", "|---|---|---|---|---|---|---|"]
        for t in trades:
            side = "매수" if t["side"] == "buy" else "매도"
            rp = t["realized_pnl_krw"]
            rp_text = f"{rp:+,.0f}" if rp is not None else ""
            lines.append(f"| {t['ts']} | {t['market']} | {side} | {t['price']:,.0f} | "
                         f"{t['krw_amount']:,.0f} | {rp_text} | {t['reason'] or ''} |")
    else:
        lines.append("매매 없음")

    if watchlist:
        lines += ["", "## 감시 종목", "", ", ".join(watchlist)]
    if scan_summary:
        lines += ["", "## 참고", "", str(scan_summary)]

    out_dir = Path(getattr(settings, "reports_dir"))
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"report_{now:%Y%m%d_%H%M}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    db.log_report(since.isoformat(timespec="seconds"), now.isoformat(timespec="seconds"),
                  str(path), total, pnl, pnl_pct, len(trades))
    return path
