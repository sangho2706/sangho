#!/usr/bin/env bash
cd "$(dirname "$0")"
[ -d .venv ] || { python3 -m venv .venv && .venv/bin/pip install -r requirements.txt; }
while true; do
  .venv/bin/python -m jarvis --host 0.0.0.0 "$@"
  [ $? -eq 75 ] || break   # 75 = 업데이트 후 재시작
done
