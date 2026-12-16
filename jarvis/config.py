"""설정/상수. 데이터는 JARVIS_HOME(기본 ~/.jarvis)에 저장된다."""
import os
import secrets
from pathlib import Path

HOME = Path(os.environ.get("JARVIS_HOME", Path.home() / ".jarvis"))
HOME.mkdir(parents=True, exist_ok=True)
SANDBOX = HOME / "sandbox"  # 대화 전용 호출의 작업 폴더(사용자 폴더/Temp 를 건드리지 않음)
SANDBOX.mkdir(parents=True, exist_ok=True)
# Jarvis 내부 호출이 사용자의 Claude Code 대화 기록(~/.claude/projects)에 쌓이지 않게 한다
NO_PERSIST = {"no-session-persistence": None}


def os_info() -> str:
    import platform
    if os.name == "nt":
        return f"Windows {platform.release()} (명령은 PowerShell/cmd 기준, 경로 구분자 \\, bash 전용 문법 금지)"
    return f"{platform.system()} {platform.release()} (bash)"

CHAT_MODELS = ["claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2", "claude-haiku-5-5"]
IMPL_MODELS = ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5"]
EFFORTS = ["low", "medium", "high", "xhigh", "max"]

DEFAULT_SETTINGS = {
    "chat_model": "claude-sonnet-5-5",
    "impl_model": "claude-opus-5-5",
    "effort": "high",
    "workspace": str(Path.home() / "JarvisProjects"),
    "max_turns": 60,
    "require_plan_approval": True,
    "fix_rounds": 2,
    "autonomy": "auto",  # suggest=제안만 / auto=작업 자동 시작·diff 승인 후 병합 / full=테스트 통과 시 자동 병합
}


def get_token() -> str:
    env = os.environ.get("JARVIS_TOKEN")
    if env:
        return env
    f = HOME / "token"
    if f.exists():
        return f.read_text().strip()
    tok = secrets.token_urlsafe(24)
    f.write_text(tok)
    try:
        f.chmod(0o600)
    except OSError:
        pass
    return tok


def find_claude() -> str | None:
    """PATH에 없어도 기본 설치 위치(~/.local/bin)에서 claude 실행 파일을 찾는다."""
    import shutil
    p = shutil.which("claude")
    if p:
        return p
    for n in ("claude.exe", "claude"):
        f = Path.home() / ".local" / "bin" / n
        if f.is_file():
            return str(f)
    return None
