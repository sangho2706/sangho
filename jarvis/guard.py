"""에이전트 안전장치(다층 방어의 한 층). 실제 격리는 worktree+리뷰가 담당하고,
여기서는 작업 폴더 밖 접근/위험 명령을 코드로 차단한다."""
import os
import re
import shlex
from pathlib import Path

READ_TOOLS = {"Read", "Glob", "Grep", "LS", "TodoWrite", "WebSearch", "WebFetch", "ToolSearch",
              "TaskCreate", "TaskUpdate", "TaskList", "TaskGet"}
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
EXEC_TOOLS = READ_TOOLS | WRITE_TOOLS | {"Bash", "PowerShell", "BashOutput", "KillShell", "Task", "Agent", "TaskOutput", "TaskStop"}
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
SHELLS = {"bash", "sh", "zsh", "dash"}
INTERPRETERS = {"python", "python3", "py", "node", "npm", "pip", "pip3", "pytest", "uv", "npx", "yarn", "pnpm", "go", "cargo",
                "dotnet", "make"}

# PowerShell(Windows의 Claude Code 기본 셸) 검사용
PS_DENY = {
    "invoke-expression", "iex", "start-process", "saps", "start", "stop-computer", "restart-computer", "set-executionpolicy",
    "stop-process", "spps", "kill", "new-service", "set-service", "remove-service", "register-scheduledtask",
    "unregister-scheduledtask", "format-volume", "clear-disk", "remove-partition", "initialize-disk", "invoke-command",
    "enter-pssession", "new-pssession", "start-job", "invoke-item", "ii", "set-location", "push-location", "cd", "chdir",
    "sl", "pushd", "wsl", "runas", "add-type",
} | DENY_PROGRAMS | SHELLS
PS_READ = {
    "get-childitem", "gci", "ls", "dir", "get-content", "gc", "cat", "type", "select-string", "sls", "get-location", "pwd",
    "gl", "test-path", "measure-object", "measure", "select-object", "select", "sort-object", "sort", "where-object", "where",
    "?", "format-list", "fl", "format-table", "ft", "get-item", "gi", "resolve-path", "echo", "write-output", "write-host",
    "foreach-object", "%", "group-object", "out-string", "tree", "findstr", "git", "get-filehash", "split-path", "join-path",
}
PS_SPLIT = re.compile(r"&&|\|\||;|\||\r?\n")


def split_cmd(cmd: str, bs_escape: bool = True) -> list[str]:
    """명령을 && || ; | 줄바꿈 기준으로 나누되, 따옴표 안의 기호는 나누지 않는다(grep "a|b" 같은 경우)."""
    out, cur, q, i, n = [], [], "", 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if q:
            cur.append(ch)
            if bs_escape and ch == "\\" and q == '"' and i + 1 < n:
                cur.append(cmd[i + 1]); i += 1
            elif ch == q:
                q = ""
        elif ch in "\"'":
            q = ch; cur.append(ch)
        elif bs_escape and ch == "\\" and i + 1 < n and cmd[i + 1] != "\n":
            cur.append(ch); cur.append(cmd[i + 1]); i += 1
        elif cmd.startswith(("&&", "||"), i):
            out.append("".join(cur)); cur = []; i += 1
        elif ch in ";|\n":
            out.append("".join(cur)); cur = []
        else:
            cur.append(ch)
        i += 1
    out.append("".join(cur))
    return out


def _norm(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


def inside(path: str, root: str | Path) -> bool:
    if os.name == "nt" and re.match(r"^/[A-Za-z](/|$)", path):  # Git Bash 경로 /c/Users → C:/Users
        path = path[1] + ":/" + path[3:]
    if os.name != "nt" and re.match(r"^([A-Za-z]:|\\\\)", path):  # 다른 OS의 드라이브 경로는 항상 밖
        return False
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
    # heredoc 본문(python - <<'E' ... E 등)은 셸 명령이 아니므로 떼어 내고 명령 줄만 검사한다
    cmd = re.sub(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?\n\s*\2[ \t]*(?=\n|$)", r" \3", cmd, flags=re.S)
    if re.search(r"(curl|wget)[^|;&]*\|\s*(sudo\s+)?(ba|z|da)?sh\b", cmd):
        return "다운로드한 스크립트를 바로 실행하는 명령은 금지됩니다."
    if re.search(r"\b(\.\./){2,}", cmd):
        return "작업 폴더 밖으로 나가는 경로는 금지됩니다."
    for seg in split_cmd(cmd):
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
        if prog in SHELLS:
            if "-c" in args and args.index("-c") + 1 < len(args):
                why = check_bash(args[args.index("-c") + 1], root, readonly)
                if why:
                    return why
                continue
            if readonly:
                return "계획 단계에서는 읽기 전용 명령만 허용됩니다."
        if readonly and prog not in PLAN_BASH_OK:
            return "계획 단계에서는 읽기 전용 명령만 허용됩니다."
        if prog == "git":
            why = _git_check(args)
            if why:
                return why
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
                if prog in INTERPRETERS:
                    continue
                return f"작업 폴더 밖 경로 '{a}' 는 사용할 수 없습니다."
    return None


def _git_check(args: list[str]) -> str | None:
    sub = next((a for a in args if not a.startswith("-")), "")
    if any(a.lower() in ("-c", "--git-dir", "--work-tree") or a.startswith("--git-dir=") for a in args):
        return "git -C/--git-dir 은 허용되지 않습니다."
    if sub not in GIT_ALLOWED:
        return f"git {sub} 는 허용되지 않습니다(커밋/푸시/브랜치 조작은 Jarvis가 담당)."
    if sub == "branch" and any(not a.startswith("-") for a in args[args.index("branch") + 1:]):
        return "브랜치 생성/삭제는 허용되지 않습니다."
    return None


def check_powershell(cmd: str, root: str | Path, readonly: bool = False) -> str | None:
    """구현 에이전트의 PowerShell 명령 검사. 거부 사유 또는 None."""
    from .pc import DENY, _ps_readonly  # 순환 import 방지
    low = cmd.lower()
    if any(re.search(p, low) for p in DENY):
        return "위험한 시스템 명령은 금지됩니다."
    if re.search(r"downloadstring|downloadfile|frombase64string|-encodedcommand|\b-enc\b|\[scriptblock\]::create", low):
        return "원격/인코딩된 스크립트 실행은 금지됩니다."
    if re.search(r"\$(env:|home\b|profile\b|pshome\b)|\$\{env:|\[environment\]::(set|getfolderpath)", low):
        return "환경변수/홈 경로는 사용할 수 없습니다."
    if re.search(r"\bhk(lm|cu|cr|u|cc):|registry::", low):
        return "레지스트리 접근은 허용되지 않습니다."
    if re.search(r"(\.\.[\\/]){2,}", cmd):
        return "작업 폴더 밖으로 나가는 경로는 금지됩니다."
    ro_ok = readonly and _ps_readonly(cmd)
    for seg in split_cmd(cmd, bs_escape=False):  # PowerShell 에서 \\ 는 경로 구분자
        seg = seg.strip().lstrip("&").strip()
        if not seg or seg.startswith("#"):
            continue
        toks = re.findall(r"\"[^\"]*\"|'[^']*'|\S+", seg)
        toks = [t.strip("\"'") for t in toks]
        if not toks:
            continue
        prog = os.path.basename(toks[0].replace("\\", "/")).lower().removesuffix(".exe")
        args = toks[1:]
        if prog.startswith("$") or prog.startswith("("):  # 변수 대입/식: 경로 검사만
            prog = ""
        if prog in PS_DENY:
            return f"'{prog}' 명령은 허용되지 않습니다."
        if readonly and not ro_ok and prog and prog not in PS_READ:
            return "계획 단계에서는 읽기 전용 명령만 허용됩니다."
        if prog == "git":
            why = _git_check(args)
            if why:
                return why
        for a in ([toks[0]] if not prog else []) + args:
            v = a.split(":", 1)[1] if re.match(r"^-[A-Za-z]+:", a) else a  # -Path:C:\x
            if not v or v.startswith("-"):
                continue
            pathish = (re.match(r"^[A-Za-z]:[\\/]", v) or v.startswith(("\\\\", "/", "~", "\\"))
                       or ".." in re.split(r"[\\/]", v))
            if pathish and not inside(v, root):
                if prog in INTERPRETERS and not re.match(r"^(set|new|remove|copy|move|rename|add|out|clear)-", prog):
                    continue
                return f"작업 폴더 밖 경로 '{a}' 는 사용할 수 없습니다."
    return None


def check_tool(tool: str, inp: dict, root: str | Path, readonly: bool) -> str | None:
    allowed = READ_TOOLS | {"Bash", "PowerShell", "ExitPlanMode", "Task", "Agent"} if readonly else EXEC_TOOLS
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
    if tool == "PowerShell":
        return check_powershell(str(inp.get("command", "")), root, readonly)
    return None
