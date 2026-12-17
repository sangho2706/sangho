"""이 PC의 Claude Code 작업 기록(Claude 앱 왼쪽 목록의 작업 항목들)을 읽는다.
기록은 ~/.claude/projects/<폴더>/<세션id>.jsonl 에 있고, 앱이 보여 주는 제목은 그 안의 ai-title/custom-title 이다.
클라우드(☁)에서 돈 세션은 이 PC에 기록이 없어 읽을 수 없다."""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path

_cache: dict[str, tuple[float, int, dict]] = {}


def roots() -> list[Path]:
    """세션 기록 폴더 후보(기본 ~/.claude/projects, CLAUDE_CONFIG_DIR, Claude 데스크톱 앱 데이터 폴더 안의 projects)."""
    out = [Path.home() / ".claude" / "projects"]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        out.append(Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects")
    for env in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if not base:
            continue
        for app in Path(base).glob("Claude*"):
            for depth in ("projects", "*/projects", "*/*/projects", "*/*/*/projects"):
                out.extend(p for p in app.glob(depth) if p.is_dir())
    seen, res = set(), []
    for r in out:
        k = os.path.normcase(str(r))
        if k not in seen and r.is_dir():
            seen.add(k)
            res.append(r)
    return res


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                parts.append(b.get("text", ""))
            elif b.get("type") == "tool_use":
                inp = b.get("input") or {}
                arg = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description") or ""
                parts.append(f"[도구 {b.get('name')}: {str(arg)[:120]}]")
        return "\n".join(p for p in parts if p)
    return ""


def _clean_user(t: str) -> str:
    t = re.sub(r"<(system-reminder|command-[a-z-]+|local-command-[a-z-]+)>.*?</\1>", " ", t, flags=re.S)
    t = re.sub(r"<[^>]+>", " ", t).strip()
    return "" if t.startswith(("Caveat:", "[Request interrupted")) else t


def meta(f: Path) -> dict | None:
    """세션 파일 하나의 요약(제목, 폴더, 마지막 시각, 대화 수, 첫/마지막 요청). 크기·시각이 같으면 캐시 사용."""
    try:
        st = f.stat()
    except OSError:
        return None
    c = _cache.get(str(f))
    if c and c[0] == st.st_mtime and c[1] == st.st_size:
        return c[2]
    m = {"id": f.stem, "file": str(f), "title": "", "ai_title": "", "custom_title": "", "summary": "", "cwd": "",
         "first": "", "last_prompt": "", "turns": 0, "mtime": st.st_mtime, "branch": ""}
    try:
        with f.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"ai-title"' in line or '"custom-title"' in line or '"summary"' in line[:40] or '"last-prompt"' in line:
                    try:
                        o = json.loads(line)
                    except ValueError:
                        continue
                    t = o.get("type")
                    if t == "ai-title":
                        m["ai_title"] = o.get("aiTitle") or m["ai_title"]
                    elif t == "custom-title":
                        m["custom_title"] = o.get("customTitle") or o.get("title") or m["custom_title"]
                    elif t == "summary":
                        m["summary"] = o.get("summary") or m["summary"]
                    elif t == "last-prompt":
                        m["last_prompt"] = (o.get("lastPrompt") or "")[:200]
                    if t != "user":
                        continue
                if '"user"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if o.get("type") != "user" or o.get("isMeta") or o.get("isSidechain"):
                    continue
                m["cwd"] = m["cwd"] or o.get("cwd") or ""
                m["branch"] = o.get("gitBranch") or m["branch"]
                txt = _clean_user(_text((o.get("message") or {}).get("content")))
                if txt:
                    m["turns"] += 1
                    if not m["first"]:
                        m["first"] = txt[:200]
    except OSError:
        return None
    m["title"] = (m["custom_title"] or m["ai_title"] or m["summary"] or m["first"][:60]).strip()
    m["folder"] = Path(m["cwd"]).name if m["cwd"] else ""
    _cache[str(f)] = (st.st_mtime, st.st_size, m)
    return m


def _skip_dirs() -> set[str]:
    from .config import HOME
    return {os.path.normcase(os.path.realpath(str(x))) for x in (tempfile.gettempdir(), HOME, HOME / "sandbox")}


def list_sessions(limit: int = 300) -> list[dict]:
    """모든 Claude Code 작업 항목(최근순). Jarvis 내부 호출/임시 폴더/작업 브랜치 폴더는 제외."""
    skip = _skip_dirs()
    files = []
    for r in roots():
        files.extend(p for p in r.glob("*/*.jsonl") if not p.name.startswith("agent-"))
    files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    out = []
    for f in files[: limit * 2]:
        m = meta(f)
        if not m or not m["turns"]:
            continue
        cwd = os.path.normcase(os.path.realpath(m["cwd"])) if m["cwd"] else ""
        if cwd in skip or "worktrees" in m["cwd"] or ".jarvis" in m["cwd"]:
            continue
        out.append(m)
        if len(out) >= limit:
            break
    return out


def find(session: str) -> dict | None:
    """세션 id(앞부분만 줘도 됨) 또는 제목 일부로 찾기."""
    s = session.strip().lower()
    if not s:
        return None
    ss = list_sessions(1000)
    return (next((m for m in ss if m["id"].lower().startswith(s)), None)
            or next((m for m in ss if s == m["title"].lower()), None)
            or next((m for m in ss if s in m["title"].lower()), None)
            or next((m for m in ss if s in (m["first"] + " " + m["last_prompt"]).lower()), None))


def read(session: str, max_chars: int = 15000, query: str = "") -> str:
    """작업 항목의 대화 내용(사용자 요청 + Claude 답, 도구 사용은 한 줄 요약). 길면 뒤쪽(최근)을 보여 준다.
    query 를 주면 그 단어가 나오는 대목 위주로."""
    m = find(session)
    if not m:
        raise ValueError(f"'{session}' 에 해당하는 작업 항목을 찾지 못했습니다. claude_sessions 로 목록을 확인하세요.")
    turns = []
    with open(m["file"], encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"user"' not in line and '"assistant"' not in line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") not in ("user", "assistant") or o.get("isMeta") or o.get("isSidechain"):
                continue
            msg = o.get("message") or {}
            if o.get("type") == "user":
                t = _clean_user(_text(msg.get("content")))
                if t:
                    turns.append("👤 " + t[:3000])
            else:
                t = _text(msg.get("content")).strip()
                if t:
                    if turns and turns[-1].startswith("🤖 "):
                        turns[-1] += "\n" + t[:3000]
                    else:
                        turns.append("🤖 " + t[:3000])
    if query:
        q = query.lower()
        idx = [i for i, t in enumerate(turns) if q in t.lower()]
        if idx:
            keep = sorted({j for i in idx for j in (i - 1, i, i + 1) if 0 <= j < len(turns)})
            turns = [turns[j] for j in keep]
    body = "\n\n".join(turns)
    if len(body) > max_chars:
        body = "…(앞부분 생략)…\n\n" + body[-max_chars:]
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(m["mtime"]))
    return (f"[작업 항목] {m['title']}\n폴더: {m['cwd'] or '(폴더 없음)'}  브랜치: {m['branch'] or '-'}  마지막: {when}  "
            f"사용자 요청 {m['turns']}회  id: {m['id']}\n\n{body}")


def overview(limit: int = 25) -> str:
    """시스템 맥락에 넣을 짧은 목록(폴더별로 묶음, 앱 왼쪽 목록과 비슷하게)."""
    ss = list_sessions(limit)
    if not ss:
        return ""
    groups: dict[str, list[dict]] = {}
    for m in ss:
        groups.setdefault(m["folder"] or "(폴더 없음)", []).append(m)
    lines = []
    for g, ms in groups.items():
        lines.append(f"- {g}" + (f" ({ms[0]['cwd']})" if ms[0]["cwd"] else ""))
        for m in ms:
            lines.append(f"    · {m['title']} [id {m['id'][:8]}, {time.strftime('%m-%d %H:%M', time.localtime(m['mtime']))}]")
    return "\n".join(lines)
