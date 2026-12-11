"""설정 화면(API 키가 보이는 곳)을 잠그는 앱 전용 비밀번호.

비밀번호 자체는 저장하지 않고, 무작위 소금값과 PBKDF2-SHA256 해시만
data/app_auth.json 에 저장한다.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets

from app_paths import BASE_DIR

AUTH_FILE = BASE_DIR / "data" / "app_auth.json"
_ITERATIONS = 200_000


def _hash(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def _load() -> dict | None:
    try:
        with open(AUTH_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("salt") and data.get("hash"):
            return data
    except (OSError, ValueError):
        pass
    return None


def is_password_set() -> bool:
    return _load() is not None


def set_password(password: str) -> None:
    salt = secrets.token_bytes(16)
    data = {
        "salt": salt.hex(),
        "hash": _hash(password, salt, _ITERATIONS).hex(),
        "iterations": _ITERATIONS,
    }
    AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = AUTH_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, AUTH_FILE)


def verify_password(password: str) -> bool:
    data = _load()
    if data is None:
        return False
    try:
        salt = bytes.fromhex(data["salt"])
        expected = bytes.fromhex(data["hash"])
        iterations = int(data.get("iterations", _ITERATIONS))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(_hash(password, salt, iterations), expected)


def reset_password() -> None:
    """비밀번호를 잊었을 때 data/app_auth.json 을 지우는 것과 같다."""
    try:
        AUTH_FILE.unlink()
    except FileNotFoundError:
        pass
