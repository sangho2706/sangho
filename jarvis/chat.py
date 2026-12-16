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

    async def pick_project(self, model: str, ptxt: str, current: str, convo: str, valid: set) -> dict:
        c = _client()
        r = await c.messages.create(model=model, max_tokens=300, messages=[{"role": "user", "content": PICK_PROMPT.format(projects=ptxt, current=current, convo=convo)}])
        return parse_pick("".join(b.text for b in r.content if b.type == "text"), valid)

    async def memory(self, model: str, context: str, messages: list[dict], old: str) -> str:
        c = _client()
        msgs = messages + [{"role": "user", "content":
                            "이 대화에서 확정된 목표·결정사항·규칙·할 일을 기존 프로젝트 기억에 합쳐 갱신본 전체를 마크다운으로만 출력하세요(설명 없이). "
                            "확정되지 않은 추측은 넣지 마세요.\n\n[기존 기억]\n" + (old or "(없음)")}]
        r = await c.messages.create(model=model, max_tokens=4096, system=SYSTEM.format(context=context), messages=msgs)
        return "".join(b.text for b in r.content if b.type == "text").strip()


PICK_PROMPT = """당신은 대화의 주제를 보고 사용자가 지금 어떤 프로젝트를 말하는지 판별하는 분류기입니다.
[프로젝트 목록]
{projects}

[현재 선택된 프로젝트] {current}

[최근 대화]
{convo}

규칙: 대화 내용(프로젝트 이름, 기능, 파일, 기술, 폴더 경로 등)과 프로젝트 기억/작업 제목이 가장 잘 맞는 프로젝트를 고르세요.
주제가 이어지고 있으면 현재 선택을 유지하세요. 일반 잡담·PC 설정·특정 프로젝트와 무관하면 null.
확신이 낮으면 null.
또한 사용자의 '마지막 메시지'의 의도를 분류하세요:
- "change": 프로젝트의 코드/파일을 만들거나 고치거나 추가/삭제해 달라는 요청
- "pc": 이 PC에서 직접 무언가 해 달라는 요청(설정 변경, 앱 열기, 파일 정리, 프로그램 설치, 시스템 정보 확인 등 — 특정 프로젝트 코드 수정이 아닌 것)
- "chat": 질문, 의논, 아이디어 정리, 설명 요청, 잡담
"ready": intent가 change일 때 무엇을 어디까지 해야 하는지 충분히 구체적이면 true, 모호하거나 결정할 게 남았으면 false.
다른 말 없이 JSON 한 개만 출력: {{"project_id": 번호 또는 null, "reason": "한 줄 근거(한국어)", "intent": "chat|change|pc", "ready": true|false}}"""


def projects_text(projects: list[dict], recent: dict[int, list[str]]) -> str:
    out = []
    for p in projects:
        mem = (p.get("memory") or "").strip().replace("\n", " ")[:240]
        rt = ", ".join(recent.get(p["id"], [])[:4])
        out.append(f"- id={p['id']} 이름={p['name']} 경로={p['path']} | 기억: {mem or '(없음)'} | 최근 작업: {rt or '(없음)'}")
    return "\n".join(out) or "(프로젝트 없음)"


def parse_pick(txt: str, valid_ids: set[int]) -> dict:
    d = extract_json(txt)
    pid = d.get("project_id")
    pid = int(pid) if isinstance(pid, (int, float, str)) and str(pid).lstrip("-").isdigit() else None
    intent = d.get("intent") if d.get("intent") in ("chat", "change", "pc") else "chat"
    return {"project_id": pid if pid in valid_ids else None, "reason": str(d.get("reason") or "")[:200],
            "intent": intent, "ready": bool(d.get("ready"))}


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


# ---------------------------------------------------------------------------
# 구독 로그인 방식: API 키 없이 PC에 로그인된 Claude(Claude Code)로 대화한다.
# ---------------------------------------------------------------------------
NO_TOOLS = ["Bash", "Read", "Write", "Edit", "MultiEdit", "Glob", "Grep", "WebFetch", "WebSearch", "Task",
            "NotebookEdit", "TodoWrite", "LS"]


def transcript(messages: list[dict]) -> str:
    out = []
    for m in messages[:-1]:
        out.append(("사용자: " if m["role"] == "user" else "Jarvis: ") + m["content"])
    last = messages[-1]["content"] if messages else ""
    hist = "\n\n".join(out)
    return (f"[지금까지의 대화]\n{hist}\n\n[사용자의 새 메시지]\n{last}" if hist else last)


def extract_json(text: str) -> dict:
    import re
    t = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    a, b = t.find("{"), t.rfind("}")
    if a < 0 or b < a:
        raise ChatError("명세서를 해석하지 못했습니다. 다시 시도하세요.")
    try:
        return json.loads(t[a:b + 1])
    except json.JSONDecodeError as e:
        raise ChatError(f"명세서 형식 오류: {e}") from e


class SubscriptionChat:
    """claude_agent_sdk(로그인된 Claude Code)를 도구 없이 대화 전용으로 사용."""

    def _opts(self, model, system):
        from claude_agent_sdk import ClaudeAgentOptions
        from .config import NO_PERSIST, SANDBOX, find_claude
        return ClaudeAgentOptions(model=model, system_prompt=system, max_turns=1, cwd=str(SANDBOX),
                                  disallowed_tools=NO_TOOLS, include_partial_messages=True,
                                  extra_args=dict(NO_PERSIST), setting_sources=[],
                                  cli_path=find_claude())  # 로그인한 그 claude를 사용(없으면 SDK 내장)

    async def _run(self, model, system, prompt) -> AsyncIterator[str]:
        try:
            from claude_agent_sdk import (AssistantMessage, CLINotFoundError, ResultMessage, StreamEvent,
                                          TextBlock, query)
        except ImportError as e:  # pragma: no cover
            raise ChatError("claude-agent-sdk 패키지가 필요합니다.") from e
        got, final = False, ""
        try:
            async for m in query(prompt=prompt, options=self._opts(model, system)):
                if isinstance(m, StreamEvent):
                    ev = m.event or {}
                    d = ev.get("delta") or {}
                    if ev.get("type") == "content_block_delta" and d.get("type") == "text_delta":
                        got = True
                        yield d.get("text", "")
                elif isinstance(m, AssistantMessage):
                    final = "".join(b.text for b in m.content if isinstance(b, TextBlock))
                elif isinstance(m, ResultMessage) and m.is_error:
                    raise ChatError((m.result or "Claude 오류") + "  (PC에서 `claude` 로그인 상태를 확인하세요)")
        except CLINotFoundError as e:
            raise ChatError("Claude Code가 설치/로그인되어 있지 않습니다. PC에서 Claude Code를 설치하고 `claude`를 실행해 로그인하세요.") from e
        if not got and final:
            yield final

    async def _text(self, model, system, prompt) -> str:
        return "".join([t async for t in self._run(model, system, prompt)])

    async def stream(self, model, context, messages):
        async for t in self._run(model, SYSTEM.format(context=context), transcript(messages)):
            yield t

    async def spec(self, model, context, messages):
        schema = json.dumps(SPEC_TOOL["input_schema"]["properties"], ensure_ascii=False)
        ask = ("\n\n---\n지금까지의 대화를 구현 작업 명세서로 정리하세요. 대화에 없는 내용은 지어내지 말고 미정은 open_questions에 넣으세요. "
               "다른 말 없이 아래 키를 가진 JSON 객체 하나만 출력하세요(배열 키는 문자열 배열, test_command는 문자열):\n" + schema)
        txt = await self._text(model, SYSTEM.format(context=context), transcript(messages) + ask)
        d = extract_json(txt)
        for k in ("title", "goal"):
            d.setdefault(k, "")
        for k in ("scope", "steps", "acceptance", "out_of_scope", "open_questions"):
            d[k] = [str(x) for x in d.get(k) or []]
        d["test_command"] = str(d.get("test_command") or "")
        return d

    async def pick_project(self, model, ptxt, current, convo, valid):
        txt = await self._text(model, "JSON만 출력하는 분류기.", PICK_PROMPT.format(projects=ptxt, current=current, convo=convo))
        return parse_pick(txt, valid)

    async def memory(self, model, context, messages, old):
        ask = ("\n\n---\n이 대화에서 확정된 목표·결정사항·규칙·할 일을 기존 프로젝트 기억에 합쳐 갱신본 전체를 마크다운으로만 출력하세요(설명 없이). "
               "확정되지 않은 추측은 넣지 마세요.\n\n[기존 기억]\n" + (old or "(없음)"))
        return (await self._text(model, SYSTEM.format(context=context), transcript(messages) + ask)).strip()


def default_chat():
    """API 키가 있으면 API, 없으면 로그인된 Claude(구독)를 사용."""
    return AnthropicChat() if os.environ.get("ANTHROPIC_API_KEY") else SubscriptionChat()
