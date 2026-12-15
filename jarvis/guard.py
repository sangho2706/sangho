"""에이전트 안전장치(다층 방어의 한 층). 실제 격리는 worktree+리뷰가 담당하고,
여기서는 작업 폴더 밖 접근/위험 명령을 코드로 차단한다."""
import os
import re
import shlex
from pathlib import Path

READ_TOOLS = {"Read", "Glob", "Grep", "LS", "TodoWrite", "WebSearch", "WebFetch"}
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
EXEC_TOOLS = READ_TOOLS | WRITE_TOOLS | {"Bash", "BashOutput", "KillShell", "Task"}
PATH_KEYS = ("file_path", "notebook_path", "path")

DENY_PROGRAMS = {
    "sudo", "su", "doas", "shutdown", "reboot", "halt", "poweroff", "mkfs", "dd", "fdisk", "format",
    "chown", "chmod", "ssh", "scp", "sftp", "rsync", "nc", "ncat", "telnet", "ftp", "kill", "killall",
    "pkill", "taskkill", "reg", "regedit", "schtasks", "crontab", "systemctl", "service", "mount", "umount",
    "diskpart", "bcdedit", "powershell", "pwsh", "cmd", "eval",
}
GIT_ALLOWED = {"status", "diff", "log", "show", "add", "ls-files", "grep", "blame", "rev-parse", "branch"}
RM_PROGRAMS = {"rm", "rmdir", "rd", "del", "erase", "remove-item", "mv", "move", "cp", "copy", "ln"}
PLAN_BASH_OK = {"ls", "dir", "cat", "type", "find", "grep", "head", "tail", "wc", "tree", "pwd", "echo", "git"}
SPLIT = re.compile(r"&&|\|\||;|\||\n")


def _norm(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


def inside(path: str, root: str | Path) -> bool:
    try:
        r = _norm(str(root))
        p = _norm(os.path.join(str(root), path)) if not os.path.isabs(path) else _norm(path)
    except (OSError, ValueError):
        return False
    return p == r or p.startswith(r + os.sep)


def _looks_like_path(tok: str) -> bool:
    if tok.startswith("-") and "=" not in tok:
        return False
    t = tok.split("=", 1)[1] if tok.startswith("-") else tok
    return bool(t) and (t.startswith(("/", "~", "\\", "$")) or re.match(r"^[A-Za-z]:[\\/]", t)
                        or ".." in re.split(r"[\\/]", t))


def check_bash(cmd: str, root: str | Path, readonly: bool = False) -> str | None:
    """거부 사유 문자열 또는 None(허용)."""
    if re.search(r"(curl|wget)[^|;&]*\|\s*(sudo\s+)?(ba|z|da)?sh\b", cmd):
        return "다운로드한 스크립트를 바로 실행하는 명령은 금지됩니다."
    if re.search(r"\b(\.\./){2,}", cmd):
        return "작업 폴더 밖으로 나가는 경로는 금지됩니다."
    for seg in SPLIT.split(cmd):
        seg = seg.strip()
        if not seg:
            continue
        seg = re.sub(r"(\d?>>?|<)\s*(\S+)", r" \2 ", seg)  # 리다이렉션 대상도 경로 검사
        try:
            toks = shlex.split(seg)
        except ValueError:
            return "해석할 수 없는 명령입니다."
        while toks and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]):
            toks.pop(0)
        if not toks:
            continue
        prog = os.path.basename(toks[0]).lower().removesuffix(".exe")
        args = toks[1:]
        if prog in DENY_PROGRAMS:
            return f"'{prog}' 명령은 허용되지 않습니다."
        if readonly and prog not in PLAN_BASH_OK:
            return "계획 단계에서는 읽기 전용 명령만 허용됩니다."
        if prog == "git":
            sub = next((a for a in args if not a.startswith("-")), "")
            if any(a in ("-C", "--git-dir", "--work-tree") or a.startswith("--git-dir=") for a in args):
                return "git -C/--git-dir 은 허용되지 않습니다."
            if sub not in GIT_ALLOWED:
                return f"git {sub} 는 허용되지 않습니다(커밋/푸시/브랜치 조작은 Jarvis가 담당)."
            if sub == "branch" and any(not a.startswith("-") for a in args[args.index("branch") + 1:] if a != "branch"):
                return "브랜치 생성/삭제는 허용되지 않습니다."
        for a in args:
            v = a.split("=", 1)[1] if a.startswith("-") and "=" in a else a
            if v.startswith(("~", "$")) or "`" in v:
                return f"환경변수/홈 경로/치환 '{a}' 는 사용할 수 없습니다."
        if prog in RM_PROGRAMS or prog in ("sed", "tee", "touch", "mkdir", "truncate", "install"):
            for a in args:
                if not a.startswith("-") and not inside(a, root):
                    return f"작업 폴더 밖 경로 '{a}' 는 변경할 수 없습니다."
        for a in args:
            if a == "/dev/null":
                continue
            v = a.split("=", 1)[1] if a.startswith("-") and "=" in a else a
            if _looks_like_path(a) and not inside(v, root):
                if prog in ("python", "python3", "node", "npm", "pip", "pip3", "pytest", "uv", "npx", "yarn", "pnpm", "go", "cargo", "dotnet", "make"):
                    continue
                return f"작업 폴더 밖 경로 '{a}' 는 사용할 수 없습니다."
    return None


def check_tool(tool: str, inp: dict, root: str | Path, readonly: bool) -> str | None:
    allowed = READ_TOOLS | {"Bash", "ExitPlanMode", "Task"} if readonly else EXEC_TOOLS
    if tool not in allowed:
        return f"'{tool}' 도구는 이 단계에서 허용되지 않습니다."
    for k in PATH_KEYS:
        v = inp.get(k)
        if isinstance(v, str) and v:
            if not inside(v, root):
                return f"작업 폴더 밖 경로 접근 금지: {v}"
            if tool in WRITE_TOOLS:
                rel = os.path.relpath(_norm(os.path.join(str(root), v)) if not os.path.isabs(v) else _norm(v), _norm(str(root)))
                parts = Path(rel).parts
                if ".git" in parts or (parts and parts[-1].startswith(".env")):
                    return f".git/.env 파일은 수정할 수 없습니다: {v}"
    if tool == "Bash":
        return check_bash(str(inp.get("command", "")), root, readonly)
    return None
