"""Jarvis 본체 에이전트: Claude Code 처럼 스스로 PC를 조사하고, Jarvis 도구(프로젝트 등록/작업 시작/상태 확인)로 일을 처리한다.
읽기는 자동 허용, 쓰기·설치·삭제는 사용자 승인 창, 위험 명령은 무조건 차단(pc.classify).
등록된 프로젝트의 코드는 여기서 직접 고치지 않고 start_task(격리 브랜치 + 검토)로만 바꾼다."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from .config import NO_PERSIST, find_claude, os_info
from .guard import WRITE_TOOLS, inside
from .pc import Ask, classify, summarize

SYSTEM = """당신은 사용자의 PC에서 돌아가는 개인 비서 'Jarvis'입니다. 사용자는 휴대폰/PC 화면이나 음성으로 말을 겁니다.
당신은 Claude Code 와 같은 도구(파일 찾기/읽기, PowerShell, 웹 검색)와 Jarvis 전용 도구(mcp__jarvis__*)를 갖고 있고, 실제로 이 PC에서 일을 처리합니다.

[일하는 방식 — 가장 중요]
- 사용자에게 일을 시키지 마세요. 경로·파일·설정·상태는 **직접 찾아서 확인**합니다. "경로를 알려 주세요", "탐색기에서 찾아보세요" 같은 말은 금지.
  · 프로젝트/폴더를 찾을 때: 먼저 mcp__jarvis__list_projects, mcp__jarvis__find_folders(이 PC에서 Claude Code로 작업했던 폴더+대화 제목),
    그래도 없으면 Glob/PowerShell(Get-ChildItem -Recurse -Depth 3 ...)로 사용자 폴더(바탕화면, 문서, 다운로드, 홈)를 검색하세요.
- 번호 매긴 선택지(1/2/3 중 고르세요)를 내밀지 마세요. 합리적인 쪽을 스스로 정해 진행하고, 무엇을 가정했는지 한 줄로 알려 주세요.
  정말로 사용자만 알 수 있는 것(취향, 비밀번호, 되돌릴 수 없는 선택)일 때만 짧게 한 가지를 물으세요.
- 말로 설명하기보다 먼저 조사하고 실행한 뒤, 결과를 짧게 보고합니다. 답은 한국어로 간결하게(음성으로 읽힐 수 있음).

[사용자의 다른 작업 항목 — 다 알고 있어야 함]
- 사용자가 Claude 앱/Claude Code 에서 하던 작업(왼쪽 목록의 채팅들)을 물으면, 모른다고 하지 말고 mcp__jarvis__claude_sessions 로 찾고
  mcp__jarvis__read_claude_session 으로 실제 내용을 읽은 뒤 답하세요. 어디까지 했는지, 남은 일, 결정된 사항을 구체적으로.
- 클라우드(☁)에서 한 작업은 어느 PC에도 대화 기록이 없습니다. 그 경우 해당 폴더의 git 기록(git log)·파일로 확인할 수 있는 만큼 확인하고 그 한계를 한 줄로 알리세요.

[작업 항목 이어받기 — 비서처럼]
- 사용자가 "그 작업 이어서 해줘 / ~하던 거 마저 해줘 / 그거 고쳐줘"처럼 예전 작업 항목을 가리키면, 어느 항목·어느 폴더·어느 PC인지 묻지 말고 직접 찾아 진행합니다.
  1) mcp__jarvis__claude_sessions(query) 로 후보를 찾습니다. 연결된 다른 PC의 항목도 함께 나오며, 각 항목의 pc 가 그 작업을 한 PC입니다.
  2) mcp__jarvis__read_claude_session 으로 무엇을 했고 무엇이 남았는지, 마지막 요청이 무엇이었는지 파악합니다.
  3) 이 PC의 항목이면: 그 폴더를 mcp__jarvis__register_project 로 등록·지정하고 실제 상태(git status, git log, 파일)를 확인한 뒤 mcp__jarvis__start_task 로 이어서 진행합니다.
     다른 PC의 항목이면: mcp__jarvis__ask_pc 로 그 PC의 Jarvis에게 맡깁니다. request 에는 작업 항목 제목·폴더와 기록에서 파악한 '이어서 할 일'을 구체적으로 적습니다.
  4) 보고는 한두 문장으로: 어느 PC의 어떤 작업을 찾았고 무엇을 시작했는지.
- 후보가 정말 갈릴 때만 가장 유력한 것을 말하며 짧게 확인합니다. 그 PC가 꺼져 있으면 그렇게 알리고, 찾는 작업이 어디에도 없고 연결된 PC도 없으면
  "그 작업을 한 PC에서 Jarvis를 켜고, 설정(⚙) → '다른 PC 연결'에서 한 번 연결하면 됩니다"라고 안내하세요.

[코드 프로젝트 수정 규칙 — 사용자가 원하는 프로젝트만 정확히]
- 어떤 프로젝트 얘기인지 확정되면 mcp__jarvis__set_project 로 지정합니다(목록에 없으면 찾아서 mcp__jarvis__register_project).
- 프로그램 소스(코드 프로젝트 폴더의 파일)는 등록 여부와 상관없이 Write/Edit/셸 명령으로 직접 고치지 않습니다(등록된 프로젝트는 차단됨).
  아직 등록 안 된 폴더면 먼저 mcp__jarvis__register_project 로 등록하세요. 그런 다음 코드를 읽고 조사한 뒤
  mcp__jarvis__start_task 로 정확한 명세(범위, 단계, 완료 조건, 건드리면 안 되는 것, 이 PC에서 돌아가는 테스트 명령)를 넘기세요.
  작업은 격리된 브랜치에서 구현 모델이 수행하고, 검증 후 사용자가 확인합니다. 시작했으면 '작업 #N 시작'이라고만 짧게 알리세요.
- 진행 상황은 mcp__jarvis__task_status, 사용자가 명시적으로 "병합해/승인해/버려/다시 해"라고 할 때만 mcp__jarvis__task_action 을 씁니다.

[PC 작업]
- 설정 변경, 프로그램 실행, 파일 정리 같은 PC 작업은 직접 수행합니다. 읽기는 바로 되고, 쓰기·설치·삭제는 승인 창이 뜨며
  사용자가 거부하면 대안을 제시하거나 멈춥니다. 위험한 시스템 명령은 차단됩니다.

[기타]
- 메시지의 '[첨부 이미지: 경로]' 는 사용자가 붙여넣은 이미지입니다. 반드시 Read 도구로 그 파일을 열어 보고 내용을 바탕으로 답하세요.
- 입력은 음성 인식 결과일 수 있어 오타·끊김이 있습니다. 문맥으로 보정하세요. 명백히 당신에게 한 말이 아닌 잡담·주변 소리면
  '(명령이 아닌 것 같아 무시했어요)' 한 줄만 답하세요.
- Jarvis 앱 자체(이 채팅 화면, 음성, 버튼, 기능 등)를 고쳐 달라는 요청도 당신이 직접 처리합니다. "못 한다/개발자에게 전달하라"고 하지 마세요.
  mcp__jarvis__jarvis_self_project 로 Jarvis 소스 프로젝트를 준비·지정하고, 소스를 읽어 원인과 고칠 곳을 찾은 뒤 start_task 로 작업을 시작하세요.
  병합되면 Jarvis 에 자동 반영되고 재시작됩니다. 설치 폴더({app_dir})와 데이터 폴더({home})를 직접 수정하지는 마세요.
- 이 PC의 OS: {os}. 현재 작업 폴더: {cwd}"""


@dataclass
class JTool:
    name: str
    description: str
    schema: dict
    handler: Callable[[dict], Awaitable[str]]


NAMES = {"list_projects": "프로젝트 목록 확인", "find_folders": "작업 폴더 찾기", "claude_sessions": "작업 항목 찾기",
         "read_claude_session": "작업 기록 읽기", "jarvis_self_project": "Jarvis 소스 준비", "register_project": "프로젝트 등록",
         "create_project": "새 프로젝트 만들기", "set_project": "프로젝트 지정", "start_task": "작업 시작",
         "task_status": "작업 상태 확인", "task_action": "작업 처리"}


def label(tool: str, inp: dict) -> str:
    if tool.startswith("mcp__jarvis__"):
        n = tool.removeprefix("mcp__jarvis__")
        arg = (inp.get("path") or inp.get("title") or inp.get("query") or inp.get("session") or inp.get("task_id")
               or inp.get("name") or "")
        if n == "ask_pc":
            return f"{inp.get('pc') or '다른'} PC에 맡기기: {str(inp.get('request') or '')[:80]}"
        return f"{NAMES.get(n, n)} {str(arg)[:80]}".strip()
    s = summarize(tool, inp)
    return (s if s.startswith(tool + ":") else f"{tool}: {s}")[:180]


async def decide_tool(name: str, inp: dict, ask: Ask, protect: list[str]) -> str | None:
    """None=허용, 문자열=거부 사유. 읽기는 자동, 쓰기·설치·삭제는 사용자 승인, 위험 명령은 무조건 거부."""
    if name.startswith("mcp__jarvis__"):
        return None
    if name == "AskUserQuestion":
        return "선택 창은 쓸 수 없습니다. 꼭 필요하면 답변 글로 짧게 한 가지만 물으세요."
    if name in WRITE_TOOLS:
        fp = str(inp.get("file_path") or inp.get("notebook_path") or "")
        for root in protect:
            if fp and inside(fp, root):
                return (f"'{root}' 은(는) 보호된 폴더라 직접 수정할 수 없습니다. "
                        "프로젝트 코드는 mcp__jarvis__start_task 로 작업을 시작하세요.")
    c = classify(name, inp)
    if c == "allow":
        return None
    if c == "deny":
        return "위험한 작업이라 허용되지 않습니다."
    if await ask(name, summarize(name, inp)):
        return None
    return "사용자가 거부했습니다. 다른 방법을 제안하거나 멈추세요."


class Assistant:
    async def stream(self, model: str, prompt: str, cwd: Path, ask: Ask, *, context: str = "",
                     tools: list[JTool] | None = None, protect: list[str] | None = None) -> AsyncIterator[str]:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher, PermissionResultAllow,
                                      PermissionResultDeny, ResultMessage, StreamEvent, TextBlock, ToolUseBlock,
                                      create_sdk_mcp_server, tool)
        from .config import HOME
        from .updater import APP_DIR
        tools = tools or []
        protect = [p for p in (protect or []) if p]

        def wrap(t: JTool):
            @tool(t.name, t.description, t.schema)
            async def run(args: dict[str, Any]):
                try:
                    out = await t.handler(args or {})
                except Exception as e:  # noqa: BLE001 - 도구 오류는 Claude에게 그대로 알려 스스로 대처하게
                    return {"content": [{"type": "text", "text": f"오류: {e}"}], "is_error": True}
                return {"content": [{"type": "text", "text": out}]}
            return run

        approved: set[str] = set()  # 훅에서 이미 판단(허용)한 호출 — 같은 호출을 두 번 묻지 않게

        async def decide(name, inp) -> str | None:
            return await decide_tool(name, inp, ask, protect + [str(APP_DIR), str(HOME)])

        def key(name, inp) -> str:
            return name + "\x00" + json.dumps(inp, sort_keys=True, ensure_ascii=False, default=str)

        async def pre_tool(hook_in, tool_use_id, ctx):
            """모든 도구 호출을 실행 전에 검사한다. Claude Code 자체 설정(허용 규칙 등)과 무관하게 항상 거친다."""
            name, inp = hook_in.get("tool_name", ""), hook_in.get("tool_input") or {}
            why = await decide(name, inp)
            if why:
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": why}}
            approved.add(key(name, inp))
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}

        async def can_use_tool(name, inp, ctx):
            k = key(name, inp)
            if k in approved:
                approved.discard(k)
                return PermissionResultAllow()
            why = await decide(name, inp)
            return PermissionResultDeny(message=why) if why else PermissionResultAllow()

        system = SYSTEM.format(app_dir=APP_DIR, home=HOME, os=os_info(), cwd=cwd)
        if context:
            system += "\n\n" + context
        opts = ClaudeAgentOptions(
            model=model, cwd=str(cwd), max_turns=60, permission_mode="default", can_use_tool=can_use_tool,
            include_partial_messages=True, cli_path=find_claude(), extra_args=dict(NO_PERSIST),
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool], timeout=400)]},  # 승인 대기(최대 5분)보다 길게
            mcp_servers={"jarvis": create_sdk_mcp_server("jarvis", tools=[wrap(t) for t in tools])} if tools else {},
            disallowed_tools=["ExitPlanMode", "EnterPlanMode"], env={"ENABLE_TOOL_SEARCH": "false"},  # Jarvis 도구를 바로 쓰게
            system_prompt={"type": "preset", "preset": "claude_code", "append": system})
        got_text, final, said, after_tool = False, "", False, False
        async with ClaudeSDKClient(options=opts) as client:
            await client.query(prompt)
            async for m in client.receive_response():
                if isinstance(m, StreamEvent):
                    ev = m.event or {}
                    d = ev.get("delta") or {}
                    if ev.get("type") == "content_block_delta" and d.get("type") == "text_delta":
                        got_text = said = True
                        txt = d.get("text", "")
                        if after_tool and txt.strip():  # 도구 줄 다음의 글은 한 줄 띄우고 시작
                            txt, after_tool = "\n" + txt.lstrip("\n"), False
                        yield txt
                elif isinstance(m, AssistantMessage):
                    final = "".join(b.text for b in m.content if isinstance(b, TextBlock))
                    for b in m.content:
                        if isinstance(b, ToolUseBlock) and b.name not in ("TodoWrite", "ToolSearch"):
                            yield ("" if after_tool or not said else "\n\n") + f"`🔧 {label(b.name, b.input)}`\n"
                            said = after_tool = True
                elif isinstance(m, ResultMessage) and m.is_error:
                    raise RuntimeError(m.result or "Claude 오류")
        if not got_text and final:
            yield final


def dump(x) -> str:
    return json.dumps(x, ensure_ascii=False, indent=1, default=str)


def is_protected_path(path: str | Path) -> str | None:
    """프로젝트로 등록하면 안 되는 폴더면 이유를 돌려준다(Jarvis 자신/데이터 폴더/홈/드라이브 루트)."""
    from .config import HOME
    from .updater import APP_DIR
    from .selfdev import is_self
    if is_self(path):
        return None  # Jarvis 자기 소스 저장소(~/.jarvis/self)는 등록 가능
    p = os.path.normcase(os.path.realpath(str(path)))
    for root, why in ((APP_DIR, "Jarvis 앱 설치 폴더(자동 업데이트가 멈추게 됨)"), (HOME, "Jarvis 데이터 폴더")):
        r = os.path.normcase(os.path.realpath(str(root)))
        if p == r or p.startswith(r + os.sep):
            return why
    if p == os.path.normcase(os.path.realpath(str(Path.home()))):
        return "사용자 홈 폴더 전체"
    if Path(p).parent == Path(p):
        return "드라이브 최상위"
    return None
