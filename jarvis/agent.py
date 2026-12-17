"""구현 에이전트 — Claude Agent SDK. 계획(plan) 단계와 실행(exec) 단계를 분리한다."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from . import guard
from .config import NO_PERSIST, find_claude, os_info

RULES = """당신은 Jarvis의 구현 에이전트입니다. 격리된 git 작업 폴더에서만 일합니다.
- 승인된 명세의 범위 안에서만 변경하고, '건드리지 말 것' 항목은 절대 수정하지 않습니다.
- 변경은 최소·정확하게, 기존 코드 스타일과 구조를 따릅니다. 요청 밖의 리팩터링·정리 금지.
- 현재 작업 폴더가 프로젝트의 격리된 작업 사본입니다. 항상 상대 경로로 이 폴더 안에서만 읽고 고치세요. 프로젝트 원본 폴더의 절대 경로는 쓰지 않습니다.
- git commit/push/브랜치 조작은 하지 않습니다(Jarvis가 처리).
- node_modules/.venv 같은 의존성 폴더는 원본과 공유될 수 있으니 패키지 설치/삭제를 하지 말고, 새 의존성이 필요하면 최종 보고에 적습니다.
- 확신이 없으면 추측해서 고치지 말고 최종 보고에 '확인 필요'로 적습니다.
- 가능하면 테스트를 추가/실행해 완료 조건을 실제로 검증하고, 결과를 솔직히 보고합니다. 실패를 숨기지 마세요."""

OnEvent = Callable[[str, str], None]


@dataclass
class AgentResult:
    text: str = ""
    plan: str = ""
    cost: float = 0.0
    turns: int = 0
    error: str = ""
    denied: list = field(default_factory=list)


class SDKAgent:
    async def run(self, *, cwd: Path, model: str, effort: str, prompt: str, mode: str,
                  max_turns: int, on_event: OnEvent) -> AgentResult:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient,
                                      HookMatcher, PermissionResultAllow, PermissionResultDeny, ResultMessage,
                                      TextBlock, ToolUseBlock)
        readonly = mode == "plan"
        res = AgentResult()

        plans_dir = Path.home() / ".claude" / "plans"  # 계획 단계에서 Claude Code 가 계획 파일을 쓰는 곳

        def check(tool, inp) -> str | None:
            if tool == "ExitPlanMode":
                return None if readonly else "지금은 구현 단계입니다."
            if tool == "AskUserQuestion":
                return "여기서는 사용자에게 물을 수 없습니다. 합리적으로 가정해 진행하고, 가정한 내용을 계획/최종 보고에 적으세요."
            if readonly and tool in guard.WRITE_TOOLS and guard.inside(str(inp.get("file_path") or ""), plans_dir):
                return None
            return guard.check_tool(tool, inp, cwd, readonly)

        async def pre_tool(inp, tool_use_id, ctx):
            """모든 도구 호출을 실행 전에 검사(권한 모드가 자동 허용하는 호출도 빠짐없이)."""
            tool, tin = inp.get("tool_name", ""), inp.get("tool_input") or {}
            why = check(tool, tin)
            if why:
                res.denied.append(f"{tool}: {why}")
                on_event("warn", f"차단됨 · {tool}: {why}")
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": why}}
            return {}

        async def can_use_tool(tool, inp, ctx):
            if tool == "ExitPlanMode" and readonly:
                res.plan = str(inp.get("plan") or "") or res.plan
                return PermissionResultDeny(message="계획이 기록되었습니다. 여기서 종료하세요.", interrupt=True)
            why = check(tool, inp)
            if why:
                return PermissionResultDeny(message=why)
            return PermissionResultAllow()

        opts = ClaudeAgentOptions(
            model=model, effort=effort, cwd=str(cwd), max_turns=max_turns,
            permission_mode="plan" if readonly else "acceptEdits",
            can_use_tool=can_use_tool, hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool])]},
            system_prompt={"type": "preset", "preset": "claude_code", "append": RULES + f"\n- 이 PC의 OS: {os_info()}. 명령/테스트는 이 OS에 맞게 실행합니다."},
            cli_path=find_claude(), extra_args=dict(NO_PERSIST), env={"ENABLE_TOOL_SEARCH": "false"},
        )
        submitted = False
        async with ClaudeSDKClient(options=opts) as client:
            await client.query(prompt)
            async for msg in client.receive_response():
                if isinstance(msg, AssistantMessage):
                    for b in msg.content:
                        if isinstance(b, TextBlock) and b.text.strip():
                            res.text = b.text
                            on_event("agent", b.text.strip()[:600])
                        elif isinstance(b, ToolUseBlock):
                            if readonly and b.name == "ExitPlanMode":
                                submitted = True
                                res.plan = str(b.input.get("plan") or "") or res.plan
                                on_event("info", "계획 제출됨")
                                continue
                            if readonly and b.name in guard.WRITE_TOOLS and guard.inside(str(b.input.get("file_path") or ""), plans_dir):
                                res.plan = str(b.input.get("content") or "") or res.plan  # 계획 파일 내용
                                continue
                            hint = b.input.get("file_path") or b.input.get("command") or b.input.get("pattern") or ""
                            on_event("tool", f"{b.name} {str(hint)[:160]}")
                elif isinstance(msg, ResultMessage):
                    res.cost = msg.total_cost_usd or 0.0
                    res.turns = msg.num_turns or 0
                    if msg.is_error and not (readonly and submitted and res.plan):  # 계획 제출 후의 중단은 정상 종료
                        res.error = (msg.result or f"에이전트 오류({msg.subtype or '원인 미상'})")[:500]
                    elif msg.result:
                        res.text = msg.result
        if readonly and not res.plan:
            res.plan = res.text
        return res
