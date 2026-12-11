#!/usr/bin/env python3
"""Round 2 data: full daily history (back to listing) for every KRW market whose
d1 file was cut at the 1400-day download limit.

Usage: python3 -B r2_download_long.py [out dir]
       default out dir: /tmp/claude-0/s/949277283019/scratchpad/ext_r2

- KRW-BTC and KRW-ETH are COPIED from the existing ext dir (the files every
  earlier result used), not re-downloaded.
- Every other market with >= 1400 rows in d1 gets a fresh full download from
  api.upbit.com (/candles/days, up to 4000 candles).
- Survivorship: markets delisted before today are not served by the API and are
  therefore missing. Results on this universe are biased upward; reported as such.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import download_upbit as du  # noqa: E402

SCR = Path("/tmp/claude-0/s/949277283019/scratchpad")
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else SCR / "ext_r2"
D1 = SCR / "data" / "d1"
EXT = SCR / "ext"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for m in ("KRW-BTC", "KRW-ETH"):
        shutil.copy2(EXT / f"{m}.csv.gz", OUT / f"{m}.csv.gz")
    todo = []
    for p in sorted(D1.glob("KRW-*.csv.gz")):
        m = p.name[:-len(".csv.gz")]
        if m in ("KRW-BTC", "KRW-ETH"):
            continue
        if len(pd.read_csv(p, usecols=["ts"])) >= 1400:
            todo.append(m)
    print("markets to download:", len(todo), flush=True)
    for i, m in enumerate(todo):
        f = OUT / f"{m}.csv.gz"
        if f.exists():
            continue
        df = du.candles("/candles/days", m, 4000)
        if not df.empty:
            df.to_csv(f, index=False)
        print(i + 1, len(todo), m, len(df), df["ts"].iloc[0] if len(df) else "-", flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
