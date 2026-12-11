#!/usr/bin/env python3
"""Bring the daily candle files up to date from the Upbit public API.

Usage: python3 -B update_data.py [scratch data dir] [ext dir]

- For every existing KRW-*.csv.gz in <data>/d1 and <ext>: fetch the most recent
  daily candles (enough to cover the gap since the file's last row, plus a few
  days of overlap) and merge them in. Overlapping timestamps are REPLACED by the
  freshly downloaded row (the last row of the old file was a partial day).
- KRW markets listed on Upbit now but without a file get a full download
  (up to 1400 days, like download_upbit.py).
- Nothing else in the files is changed. The newest candle (today, UTC) is a
  partial day; loaders must drop it (wf.load_daily_panels does).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import download_upbit as du  # noqa: E402  (reuses its rate-limited GET + candle parser)

DATA = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/claude-0/s/949277283019/scratchpad/data")
EXT = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/tmp/claude-0/s/949277283019/scratchpad/ext")
COLS = ["ts", "open", "high", "low", "close", "volume", "value_krw"]


def update_file(f: Path, market: str, today: pd.Timestamp) -> tuple:
    old = pd.read_csv(f)
    if len(old):
        last = pd.Timestamp(old["ts"].iloc[-1])
        gap = int((today - last) / pd.Timedelta(days=1)) + 5
    else:
        gap = 1400
    new = du.candles("/candles/days", market, max(gap, 5))
    if new.empty:
        return 0, str(old["ts"].iloc[-1]) if len(old) else "-"
    merged = pd.concat([old[COLS], new[COLS]]).drop_duplicates("ts", keep="last").sort_values("ts")
    added = len(merged) - len(old)
    merged.to_csv(f, index=False)
    return added, str(merged["ts"].iloc[-1])


def main():
    today = pd.Timestamp.now("UTC").tz_localize(None).normalize()
    markets = [m["market"] for m in du.get("/market/all", isDetails="false") if m["market"].startswith("KRW-")]
    d1 = DATA / "d1"
    files = {p.name[:-len(".csv.gz")]: p for p in sorted(d1.glob("KRW-*.csv.gz"))}
    log = []
    for i, (m, f) in enumerate(files.items()):
        try:
            added, last = update_file(f, m, today)
        except Exception as e:  # delisted market etc.
            added, last = 0, f"error {type(e).__name__}"
        log.append((m, added, last))
        if i % 50 == 0:
            print("d1", i, len(files), m, added, last, flush=True)
        time.sleep(0.05)
    new_markets = [m for m in markets if m not in files]
    for m in new_markets:
        df = du.candles("/candles/days", m, 1400)
        if not df.empty:
            df.to_csv(d1 / f"{m}.csv.gz", index=False)
            log.append((m, len(df), "NEW " + str(df["ts"].iloc[-1])))
    for p in sorted(EXT.glob("KRW-*.csv.gz")):
        m = p.name[:-len(".csv.gz")]
        added, last = update_file(p, m, today)
        log.append(("ext/" + m, added, last))
        print("ext", m, added, last, flush=True)
    lasts = pd.Series([x[2] for x in log])
    print("files:", len(log), "new markets:", new_markets)
    print("last-row distribution:\n", lasts.value_counts().head(8).to_string())


if __name__ == "__main__":
    main()
