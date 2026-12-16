"""구현 에이전트 — Claude Agent SDK. 계획(plan) 단계와 실행(exec) 단계를 분리한다."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from . import guard
from .config import NO_PERSIST, find_claude, os_info

RULES = """당신은 Jarvis의 구현 에이전트입니다. 격리된 git 작업 폴더에서만 일합니다.
- 승인된 명세의 범위 안에서만 변경하고, '건드리지 말 것' 항목은 절대 수정하지 않습니다.
- 변경은 최소·정확하게, 기존 코드 스타일과 구조를 따릅니다. 요청 밖의 리팩터링·정리 금지.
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
                                      PermissionResultAllow, PermissionResultDeny, ResultMessage,
                                      TextBlock, ToolUseBlock)
        readonly = mode == "plan"
        res = AgentResult()

        async def can_use_tool(tool, inp, ctx):
            if tool == "ExitPlanMode" and readonly:
                res.plan = str(inp.get("plan", ""))
                return PermissionResultDeny(message="계획이 기록되었습니다. 여기서 종료하세요.", interrupt=True)
            why = guard.check_tool(tool, inp, cwd, readonly)
            if why:
                res.denied.append(f"{tool}: {why}")
                on_event("warn", f"차단됨 · {tool}: {why}")
                return PermissionResultDeny(message=why)
            return PermissionResultAllow()

        opts = ClaudeAgentOptions(
            model=model, effort=effort, cwd=str(cwd), max_turns=max_turns,
            permission_mode="plan" if readonly else "acceptEdits",
            can_use_tool=can_use_tool,
            system_prompt={"type": "preset", "preset": "claude_code", "append": RULES + f"\n- 이 PC의 OS: {os_info()}. 명령/테스트는 이 OS에 맞게 실행합니다."},
            cli_path=find_claude(), extra_args=dict(NO_PERSIST),
        )
        async with ClaudeSDKClient(options=opts) as client:
            await client.query(prompt)
            async for msg in client.receive_response():
                if isinstance(msg, AssistantMessage):
                    for b in msg.content:
                        if isinstance(b, TextBlock) and b.text.strip():
                            res.text = b.text
                            on_event("agent", b.text.strip()[:600])
                        elif isinstance(b, ToolUseBlock):
                            hint = b.input.get("file_path") or b.input.get("command") or b.input.get("pattern") or ""
                            on_event("tool", f"{b.name} {str(hint)[:160]}")
                elif isinstance(msg, ResultMessage):
                    res.cost = msg.total_cost_usd or 0.0
                    res.turns = msg.num_turns or 0
                    if msg.is_error:
                        res.error = (msg.result or "에이전트 오류")[:500]
                    elif msg.result:
                        res.text = msg.result
        if readonly and not res.plan:
            res.plan = res.text
        return res
