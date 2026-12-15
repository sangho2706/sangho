"""로그인/설치 점검. 종료코드: 0=정상, 2=로그인 필요, 3=claude 미설치, 4=확인 불가(무시하고 진행)."""
import asyncio
import os
import sys

from .config import HOME, find_claude

MARK = HOME / "login_ok"


def main() -> int:
    if os.environ.get("ANTHROPIC_API_KEY"):
        return 0
    if not find_claude():
        return 3
    from .chat import SubscriptionChat
    try:
        out = asyncio.run(asyncio.wait_for(SubscriptionChat()._text("claude-sonnet-5-5", "한 단어로만", "ok"), 120))
    except Exception as e:  # noqa: BLE001
        if "not logged in" in str(e).lower() or "/login" in str(e).lower():
            MARK.unlink(missing_ok=True)
            return 2
        print(f"[doctor] 확인 불가: {e}", flush=True)
        return 4
    if out.strip():
        MARK.write_text("ok")
        return 0
    return 4


if __name__ == "__main__":
    sys.exit(main())
