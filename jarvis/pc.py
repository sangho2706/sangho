"""PC 작업 모드: 대화로 시키면 Claude가 PC에서 직접 수행. 위험한 작업만 사용자 승인(허용/거부)을 받는다."""
import re
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable

from .config import NO_PERSIST, find_claude, os_info
from .guard import split_cmd

PC_SYSTEM = """당신은 사용자의 Windows PC에서 직접 작업하는 Jarvis 비서입니다.
- 사용자가 '설정해줘/열어줘/설치해줘/정리해줘'처럼 요청하면 방법을 안내하지 말고 **직접 수행**하세요(PowerShell/명령/파일 도구 사용). 사용자에게 시키지 마세요.
- 작업 전에 현재 상태를 먼저 확인(읽기)하고, 한 번에 필요한 만큼만 변경합니다.
- 되돌리기 어려운 작업(삭제, 레지스트리/시스템 설정 변경, 설치/제거)은 도구 승인 창에 맡기면 사용자가 허용/거부합니다. 거부되면 대안을 제시하거나 멈추세요.
- 끝나면 무엇을 했고 결과가 어떤지 짧게 보고하세요. 실패하면 솔직히 원인을 말하세요.
- 입력은 음성 인식 결과일 수 있어 오타·끊김이 있습니다. 문맥으로 보정해 의도를 파악하세요. 의도가 불분명하면 짧게 되물으세요. 명백히 당신에게 한 말이 아닌 잡담·주변 소리 같으면 '(명령이 아닌 것 같아 무시했어요)' 한 줄만 답하세요.
- 마이크/음성은 직접 들을 수 없고, 입력은 화면의 텍스트(음성 인식 결과 포함)로 받습니다.
- 현재 작업 폴더: {cwd}"""

READ_TOOLS = {"Read", "Glob", "Grep", "LS", "TodoWrite", "WebSearch", "WebFetch"}
SHELLS = {"Bash", "PowerShell"}
SAFE_WORDS = {"ls", "dir", "cat", "type", "echo", "where", "which", "pwd", "whoami", "hostname", "systeminfo", "ipconfig",
              "tasklist", "date", "time", "ver", "set", "path", "findstr", "find", "head", "tail", "wc", "tree", "ping",
              "nslookup", "netstat", "python", "python3", "pip", "node", "npm", "git", "claude", "winget", "reg", "wmic",
              "cd", "chdir", "grep", "rg", "sort", "uniq", "du", "df", "stat", "file", "basename", "dirname", "realpath",
              "readlink", "select-string", "sls", "test-path", "resolve-path", "split-path", "join-path", "where.exe", "gci", "gc"}
SAFE_SUBCMD = {"pip": {"list", "show", "--version", "freeze"}, "npm": {"list", "ls", "--version", "-v"},
               "git": {"status", "log", "diff", "show", "--version", "branch", "ls-files", "rev-parse", "remote", "blame", "grep", "shortlog"}, "winget": {"list", "search", "show", "--version"},
               "reg": {"query"}, "python": {"--version", "-V"}, "python3": {"--version", "-V"}, "node": {"--version", "-v"},
               "claude": {"--version", "-v"}, "wmic": {"/?"}}
DENY = [
    r"\bformat\s+[a-z]:", r"\bdiskpart\b", r"\bbcdedit\b", r"\bcipher\s+/w", r"\bmkfs\b", r"\bdd\s+if=",
    r"rm\s+-[a-z]*r[a-z]*f?[a-z]*\s+(/|~|\$home|c:[\\/]?\s*$)", r"\brd\s+/s\s+/q\s+c:[\\/]?\s*$",
    r"remove-item\b[^|;]*\s-recurse[^|;]*\s+['\"]?c:[\\/]+['\"]?\s*$", r"del\s+/[a-z]*\s+/[a-z]*\s+c:[\\/]+\*",
    r"reg\s+delete\s+hk(lm|cr)\b", r"\bclear-disk\b", r"\bformat-volume\b",
]
SPLIT = re.compile(r"&&|\|\||;|\||\n")


SAFE_CMDLET = re.compile(r"^(get|select|where|sort|format|measure|group|out-string|convertto-json|convertto-csv|compare|test|resolve|split|join)-?", re.I)
SAFE_STATIC = {"math", "datetime", "string", "convert", "environment", "timespan"}


def _ps_readonly(cmd: str) -> bool:
    """긴 PowerShell 조회 명령(Get-*/Select/Sort/Format + 계산식)을 읽기 전용으로 판별."""
    cmdlets = re.findall(r"\b([A-Za-z]+-[A-Za-z]+)\b", cmd)
    cmdlets = [c for c in cmdlets if c[0].isalpha() and c.split("-")[0].lower() in {
        "get", "select", "where", "sort", "format", "measure", "group", "out", "convertto", "compare", "test", "resolve", "split", "join",
        "set", "remove", "new", "start", "stop", "invoke", "add", "clear", "copy", "move", "rename", "restart", "enable", "disable",
        "install", "uninstall", "import", "export", "write", "register", "unregister", "update", "reset", "send", "push", "pop"}]
    if not cmdlets or not all(SAFE_CMDLET.match(c) or c.lower() in ("out-string", "foreach-object") for c in cmdlets):
        return False
    if any(c.lower().startswith(("out-file",)) for c in cmdlets):
        return False
    for st in re.findall(r"\[([A-Za-z.]+)\]::", cmd):
        if st.lower() not in SAFE_STATIC:
            return False
    if re.search(r"\b(iex|invoke-expression|start-process|add-type|new-object|\.invoke\(|downloadstring|-encodedcommand)\b", cmd, re.I):
        return False
    return True


def _is_test_run(toks: list[str]) -> bool:
    t = [x.lower().strip("\"'") for x in toks]
    if t[0] in ("pytest", "py.test"):
        return True
    if t[0] in ("python", "python3", "py") and t[1:3] in (["-m", "pytest"], ["-m", "unittest"]):
        return True
    if t[0] == "npm" and (t[1:2] == ["test"] or t[1:3] == ["run", "test"]):
        return True
    return t[0] in ("dotnet", "cargo", "go") and t[1:2] == ["test"]


def classify(tool: str, inp: dict) -> str:
    """'allow'(자동 허용) | 'ask'(사용자 승인) | 'deny'(무조건 거부)"""
    if tool in READ_TOOLS:
        return "allow"
    if tool in SHELLS:
        cmd = str(inp.get("command", ""))
        low = cmd.lower()
        if any(re.search(p, low) for p in DENY):
            return "deny"
        # 출력 버리기(2>/dev/null, 2>$null, >nul, |out-null)는 쓰기가 아니다
        cmd = re.sub(r"\s*\d?>{1,2}\s*(/dev/null|\$null|nul)\b|\s*\|\s*out-null\b", " ", cmd, flags=re.I)
        # 따옴표 안의 글자(grep "a; rm" 같은 검색어)는 명령이 아니므로 쓰기 판별에서 뺀다. 첫 단어 허용목록 검사는 아래에서 따로 한다.
        low = re.sub(r'"(?:\\.|[^"\\])*"|\'[^\']*\'', '""', cmd).lower()
        if re.search(r"\bfind\b[^|;&]*\s-(delete|exec|execdir|ok|okdir|fprint\w*)\b|\bsort\b[^|;&]*\s-o\b"
                     r"|\bxargs\b(?!(\s+-\S+)*\s+(wc|grep|egrep|rg|cat|head|tail|ls|file|stat|du|basename|dirname|md5sum|sha256sum)\b)", low):
            return "ask"
        if re.search(r"(^|[^-<>])>{1,2}(?!&)|\bout-file\b|\bset-content\b|\bremove-\w+|\binstall\b|\buninstall\b|\bdel\b|\brm\b|\bstart-process\b|\bset-(?!location\b)\w+", low):
            return "ask"
        if tool == "PowerShell" and _ps_readonly(cmd):
            return "allow"
        for seg in split_cmd(cmd, bs_escape=tool == "Bash"):
            toks = seg.strip().split()
            if not toks:
                continue
            w = toks[0].lower().strip("&.\\\"'")
            if w == "xargs":  # xargs 뒤의 실제 명령으로 판단 (위에서 읽기 명령만 통과시킴)
                toks = [t for t in toks[1:] if not t.startswith("-") and not t.isdigit()]
                if not toks:
                    return "ask"
                w = toks[0].lower()
            if w == "git" and len(toks) > 2 and toks[1] == "-C":  # git -C <폴더> status 같은 조회
                toks = [toks[0]] + toks[3:]
            if w.startswith("get-") or w in ("set-location", "sl", "push-location", "pop-location") or w in ("select-object", "where-object", "sort-object", "format-table", "format-list", "measure-object", "out-string"):
                continue
            if _is_test_run(toks):  # 테스트 실행은 상태 확인용(작업 검증 단계에서도 승인 없이 돌린다)
                continue
            if w in SAFE_WORDS:
                subs = SAFE_SUBCMD.get(w)
                if subs is None or (len(toks) > 1 and toks[1].lower() in subs):
                    continue
            return "ask"
        return "allow"
    return "ask"  # Write/Edit 등


def summarize(tool: str, inp: dict) -> str:
    if tool in SHELLS:
        return str(inp.get("command", ""))[:600]
    path = inp.get("file_path") or inp.get("notebook_path") or inp.get("path")
    if tool == "Write" and path:
        body = str(inp.get("content") or "")
        return f"{tool}: {path}\n── 쓸 내용({len(body)}자) ──\n{body[:400]}" + (" …" if len(body) > 400 else "")
    if tool in ("Edit", "MultiEdit") and path and inp.get("old_string") is not None:
        return f"{tool}: {path}\n── 바꿀 부분 ──\n{str(inp.get('old_string'))[:200]}\n── 새 내용 ──\n{str(inp.get('new_string'))[:200]}"
    return f"{tool}: " + str(path or inp)[:300]


Ask = Callable[[str, str], Awaitable[bool]]


class PCAgent:
    async def stream(self, model: str, prompt: str, cwd: Path, ask: Ask) -> AsyncIterator[str]:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, PermissionResultAllow,
                                      PermissionResultDeny, ResultMessage, StreamEvent, TextBlock, ToolUseBlock)

        async def can_use_tool(tool, inp, ctx):
            c = classify(tool, inp)
            if c == "allow":
                return PermissionResultAllow()
            if c == "deny":
                return PermissionResultDeny(message="위험한 작업이라 허용되지 않습니다.")
            if await ask(tool, summarize(tool, inp)):
                return PermissionResultAllow()
            return PermissionResultDeny(message="사용자가 거부했습니다. 다른 방법을 제안하거나 멈추세요.")

        opts = ClaudeAgentOptions(
            model=model, cwd=str(cwd), max_turns=40, permission_mode="default", can_use_tool=can_use_tool,
            include_partial_messages=True, cli_path=find_claude(), extra_args=dict(NO_PERSIST),
            system_prompt={"type": "preset", "preset": "claude_code", "append": PC_SYSTEM.format(cwd=cwd) + f"\n이 PC의 OS: {os_info()}."})
        got, final = False, ""
        async with ClaudeSDKClient(options=opts) as client:
            await client.query(prompt)
            async for m in client.receive_response():
                if isinstance(m, StreamEvent):
                    ev = m.event or {}
                    d = ev.get("delta") or {}
                    if ev.get("type") == "content_block_delta" and d.get("type") == "text_delta":
                        got = True
                        yield d.get("text", "")
                elif isinstance(m, AssistantMessage):
                    final = "".join(b.text for b in m.content if isinstance(b, TextBlock))
                    for b in m.content:
                        if isinstance(b, ToolUseBlock):
                            yield f"\n\n🔧 {b.name}: {summarize(b.name, b.input)[:200]}\n\n"
                elif isinstance(m, ResultMessage) and m.is_error:
                    raise RuntimeError(m.result or "Claude 오류")
        if not got and final:
            yield final
