"""업비트 공개 시세(캔들)를 받아 csv.gz 로 저장한다. 전략 검증용.

사용: python3 download_upbit.py <저장폴더> [15분봉 종목 수=40] [15분봉 일수=180]
"""
import json, sys, time
from pathlib import Path
import pandas as pd
import requests

BASE = "https://api.upbit.com/v1"
S = requests.Session()


def get(path, **params):
    for attempt in range(8):
        try:
            r = S.get(BASE + path, params=params, timeout=15)
        except requests.RequestException:
            time.sleep(1 + attempt)
            continue
        if r.status_code == 429:
            time.sleep(0.5 + attempt * 0.5)
            continue
        r.raise_for_status()
        rem = r.headers.get("Remaining-Req", "")
        if "sec=0" in rem or "sec=1;" in rem + ";":
            time.sleep(0.35)
        return r.json()
    raise RuntimeError(f"요청 실패: {path} {params}")


def candles(path, market, total):
    rows, to = [], None
    while len(rows) < total:
        p = {"market": market, "count": 200}
        if to:
            p["to"] = to
        chunk = get(path, **p)
        if not chunk:
            break
        rows.extend(chunk)
        to = chunk[-1]["candle_date_time_utc"] + "Z"
        if len(chunk) < 200:
            break
        time.sleep(0.11)
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)[["candle_date_time_utc", "opening_price", "high_price", "low_price",
                             "trade_price", "candle_acc_trade_volume", "candle_acc_trade_price"]]
    df.columns = ["ts", "open", "high", "low", "close", "volume", "value_krw"]
    return df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)


def main():
    out = Path(sys.argv[1]); n15 = int(sys.argv[2]) if len(sys.argv) > 2 else 40
    days15 = int(sys.argv[3]) if len(sys.argv) > 3 else 180
    (out / "m15").mkdir(parents=True, exist_ok=True); (out / "d1").mkdir(exist_ok=True)
    markets = [m for m in get("/market/all", isDetails="false") if m["market"].startswith("KRW-")]
    (out / "markets.json").write_text(json.dumps(markets, ensure_ascii=False))
    codes = [m["market"] for m in markets]
    tick = []
    for i in range(0, len(codes), 100):
        tick += get("/ticker", markets=",".join(codes[i:i + 100]))
    tick.sort(key=lambda t: -t["acc_trade_price_24h"])
    (out / "ticker_snapshot.json").write_text(json.dumps(tick))
    for i, c in enumerate(codes):
        f = out / "d1" / f"{c}.csv.gz"
        if not f.exists():
            candles("/candles/days", c, 1400).to_csv(f, index=False)
        if i % 25 == 0:
            print("d1", i, len(codes), flush=True)
    top = [t["market"] for t in tick[:n15]]
    for i, c in enumerate(top):
        f = out / "m15" / f"{c}.csv.gz"
        if not f.exists():
            candles("/candles/minutes/15", c, days15 * 96).to_csv(f, index=False)
        print("m15", i + 1, len(top), c, flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
