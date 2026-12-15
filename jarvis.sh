#!/usr/bin/env bash
cd "$(dirname "$0")"
[ -d .venv ] || { python3 -m venv .venv && .venv/bin/pip install -r requirements.txt; }
[ -n "$ANTHROPIC_API_KEY" ] || echo "[경고] ANTHROPIC_API_KEY 를 설정하세요"
exec .venv/bin/python -m jarvis --host 0.0.0.0 "$@"
