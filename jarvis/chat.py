"""대화(기획) 엔진 — Anthropic Messages API 스트리밍. 기본 모델은 설정의 chat_model."""
import json
import os
from typing import AsyncIterator

SYSTEM = """당신은 'Jarvis', 사용자와 함께 소프트웨어 프로젝트를 구상·정리하는 기획 파트너입니다.
- 사용자의 언어(기본 한국어)로 대화합니다.
- 아래 [프로젝트 컨텍스트]를 이해한 상태에서 답합니다. 모르는 부분은 추측하지 말고 질문합니다.
- 목표: 모호한 요구를 '무엇을/어디까지/무엇이 되면 완료인지'가 분명한 작업 명세로 정리하는 것.
  범위(건드릴 곳과 건드리지 말 곳), 완료 조건, 위험요소, 테스트 방법을 함께 짚어 주세요.
- 당신은 직접 코드를 수정하지 않습니다. 구현은 사용자가 '명세서 만들기 → 작업 시작'을 누르면 별도 에이전트가 격리된 브랜치에서 수행하고, 사용자가 diff를 승인해야 반영됩니다. 이미 수정했다고 말하지 마세요.
- 답은 간결하게, 필요하면 번호/표를 사용합니다.

[프로젝트 컨텍스트]
{context}
"""

SPEC_TOOL = {
    "name": "submit_spec",
    "description": "대화 내용을 구현 가능한 작업 명세서로 제출한다.",
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "짧은 작업 제목"},
            "goal": {"type": "string", "description": "무엇을 왜 하는지"},
            "scope": {"type": "array", "items": {"type": "string"}, "description": "수정/추가 대상(파일·모듈·기능)"},
            "steps": {"type": "array", "items": {"type": "string"}, "description": "구현 단계"},
            "acceptance": {"type": "array", "items": {"type": "string"}, "description": "완료 조건(검증 가능하게)"},
            "out_of_scope": {"type": "array", "items": {"type": "string"}, "description": "건드리면 안 되는 것"},
            "test_command": {"type": "string", "description": "검증 명령(없으면 빈 문자열)"},
            "open_questions": {"type": "array", "items": {"type": "string"}, "description": "아직 결정되지 않은 점"},
        },
        "required": ["title", "goal", "scope", "steps", "acceptance", "out_of_scope"],
    },
}


class ChatError(Exception):
    pass


def _client():
    try:
        import anthropic
    except ImportError as e:  # pragma: no cover
        raise ChatError("anthropic 패키지가 필요합니다: pip install anthropic") from e
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise ChatError("ANTHROPIC_API_KEY 환경변수가 설정되지 않았습니다.")
    return anthropic.AsyncAnthropic()


class AnthropicChat:
    async def stream(self, model: str, context: str, messages: list[dict]) -> AsyncIterator[str]:
        c = _client()
        async with c.messages.stream(model=model, max_tokens=8192,
                                     system=SYSTEM.format(context=context), messages=messages) as s:
            async for t in s.text_stream:
                yield t

    async def spec(self, model: str, context: str, messages: list[dict]) -> dict:
        c = _client()
        msgs = messages + [{"role": "user", "content": "지금까지의 대화를 구현 작업 명세서로 정리해 submit_spec으로 제출하세요. 대화에 없는 내용을 지어내지 말고, 결정되지 않은 것은 open_questions에 넣으세요."}]
        r = await c.messages.create(model=model, max_tokens=4096, system=SYSTEM.format(context=context),
                                    messages=msgs, tools=[SPEC_TOOL], tool_choice={"type": "tool", "name": "submit_spec"})
        for b in r.content:
            if b.type == "tool_use":
                return dict(b.input)
        raise ChatError("명세서를 만들지 못했습니다.")

    async def memory(self, model: str, context: str, messages: list[dict], old: str) -> str:
        c = _client()
        msgs = messages + [{"role": "user", "content":
                            "이 대화에서 확정된 목표·결정사항·규칙·할 일을 기존 프로젝트 기억에 합쳐 갱신본 전체를 마크다운으로만 출력하세요(설명 없이). "
                            "확정되지 않은 추측은 넣지 마세요.\n\n[기존 기억]\n" + (old or "(없음)")}]
        r = await c.messages.create(model=model, max_tokens=4096, system=SYSTEM.format(context=context), messages=msgs)
        return "".join(b.text for b in r.content if b.type == "text").strip()


def to_api_messages(rows: list[dict], budget=150_000) -> list[dict]:
    """DB 메시지 → API 형식. 오류 메시지 제외, 같은 역할 연속 병합, 길이 제한."""
    out: list[dict] = []
    for r in rows:
        if r["status"] == "error" or not r["content"].strip():
            continue
        if out and out[-1]["role"] == r["role"]:
            out[-1]["content"] += "\n\n" + r["content"]
        else:
            out.append({"role": r["role"], "content": r["content"]})
    while out and out[0]["role"] != "user":
        out.pop(0)
    total = sum(len(m["content"]) for m in out)
    while total > budget and len(out) > 2:
        total -= len(out.pop(0)["content"])
        while out and out[0]["role"] != "user":
            total -= len(out.pop(0)["content"])
    return out
