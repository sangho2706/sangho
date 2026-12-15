import asyncio
import functools
import json
import logging
import os
import re
import secrets
import shutil
import time
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import context, gitops
from .agent import SDKAgent
from .bus import Bus
from .chat import ChatError, default_chat, to_api_messages, transcript
from .pc import PCAgent
from .config import CHAT_MODELS, EFFORTS, HOME, IMPL_MODELS, get_token
from .db import DB
from .tasks import Orchestrator

WEB = Path(__file__).parent / "web"


def create_app(db_path=None, chat=None, agent=None, token=None, pc=None) -> FastAPI:
    app = FastAPI(title="Jarvis")
    db = DB(db_path or HOME / "jarvis.db")
    bus = Bus()
    chat = chat or default_chat()
    orch = Orchestrator(db, bus, agent or SDKAgent())
    pc = pc or PCAgent()
    approvals: dict[str, dict] = {}
    tok = token or get_token()
    streaming: dict[int, asyncio.Task] = {}
    for m in db.q("SELECT id FROM messages WHERE status='streaming'"):
        db.update("messages", m["id"], status="error")

    def auth(authorization: str = Header(default=""), token: str = Query(default="")):
        given = authorization.removeprefix("Bearer ").strip() or token
        if not secrets.compare_digest(given.encode(), tok.encode()):
            raise HTTPException(401, "인증 실패")

    api = Depends(auth)

    def project_or_404(pid):
        p = db.one("SELECT * FROM projects WHERE id=?", (pid,))
        if not p:
            raise HTTPException(404, "프로젝트 없음")
        return p

    def guarded(fn):
        @functools.wraps(fn)
        async def w(*a, **k):
            try:
                return await fn(*a, **k)
            except (ValueError, gitops.GitError) as e:
                raise HTTPException(400, str(e))
        return w

    # ---------------- state / settings
    @app.get("/api/state", dependencies=[api])
    async def state():
        return {"settings": db.settings(), "chat_models": CHAT_MODELS, "impl_models": IMPL_MODELS, "efforts": EFFORTS,
                "has_api_key": bool(os.environ.get("ANTHROPIC_API_KEY")), "auth_mode": "api" if os.environ.get("ANTHROPIC_API_KEY") else "login"}

    @app.put("/api/settings", dependencies=[api])
    async def put_settings(body: dict):
        if "chat_model" in body and body["chat_model"] not in CHAT_MODELS:
            raise HTTPException(400, "지원하지 않는 대화 모델")
        if "impl_model" in body and body["impl_model"] not in IMPL_MODELS:
            raise HTTPException(400, "지원하지 않는 구현 모델")
        if "effort" in body and body["effort"] not in EFFORTS:
            raise HTTPException(400, "잘못된 effort")
        db.set_settings(body)
        return db.settings()

    # ---------------- projects
    class NewProject(BaseModel):
        name: str
        path: str | None = None
        create: bool = False

    @app.get("/api/projects", dependencies=[api])
    async def projects():
        rows = db.q("SELECT * FROM projects ORDER BY id DESC")
        for p in rows:
            p["git_ready"] = await gitops.ready(p["path"]) if Path(p["path"]).is_dir() else False
            p["exists"] = Path(p["path"]).is_dir()
            p["active_tasks"] = db.one("SELECT COUNT(*) n FROM tasks WHERE project_id=? AND status NOT IN "
                                       "('merged','discarded','cancelled','failed')", (p["id"],))["n"]
        return rows

    @app.post("/api/projects", dependencies=[api])
    @guarded
    async def add_project(b: NewProject):
        name = b.name.strip()
        if not name:
            raise ValueError("이름이 필요합니다.")
        if b.create:
            if not shutil.which("git"):
                raise ValueError("PC에 Git이 설치되어 있지 않습니다. https://git-scm.com/download/win 에서 설치한 뒤 Jarvis를 다시 실행하세요.")
            safe = "".join(c for c in name if c.isalnum() or c in "-_ .").strip() or "project"
            path = Path(db.settings()["workspace"]) / safe
            existed = path.exists()
            leftovers = {".git", "README.md"}
            if existed and any(e.name not in leftovers for e in path.iterdir()):
                raise ValueError(f"이미 내용이 있는 폴더입니다: {path} — 다른 이름을 쓰거나 폴더를 지우세요.")
            try:
                path.mkdir(parents=True, exist_ok=True)
                readme = path / "README.md"
                if not readme.exists():
                    readme.write_text(f"# {name}\n\nJarvis로 시작한 프로젝트입니다.\n", encoding="utf-8")
                await gitops.init_repo(path)
            except Exception:
                if not existed:
                    shutil.rmtree(path, ignore_errors=True)
                raise
        else:
            if not b.path or not Path(b.path).is_dir():
                raise ValueError("존재하는 폴더 경로가 필요합니다.")
            path = Path(b.path).resolve()
        if db.one("SELECT id FROM projects WHERE path=?", (str(path),)):
            raise ValueError("이미 등록된 프로젝트입니다.")
        pid = db.x("INSERT INTO projects(name,path,created) VALUES(?,?,?)", (name, str(path), db.now()))
        return project_or_404(pid)

    @app.post("/api/projects/{pid}/init-git", dependencies=[api])
    @guarded
    async def init_git(pid: int):
        p = project_or_404(pid)
        await gitops.init_repo(p["path"])
        return {"ok": True}

    @app.patch("/api/projects/{pid}", dependencies=[api])
    async def patch_project(pid: int, body: dict):
        project_or_404(pid)
        db.update("projects", pid, **{k: v for k, v in body.items() if k in ("name", "memory", "test_command")})
        return project_or_404(pid)

    @app.delete("/api/projects/{pid}", dependencies=[api])
    async def del_project(pid: int):
        project_or_404(pid)
        busy = db.one("SELECT COUNT(*) n FROM tasks WHERE project_id=? AND status IN ('queued','planning','executing','verifying')", (pid,))["n"]
        if busy:
            raise HTTPException(400, "실행 중인 작업이 있습니다.")
        db.x("DELETE FROM projects WHERE id=?", (pid,))  # 폴더/파일은 건드리지 않고 등록만 해제
        return {"ok": True}

    @app.get("/api/recent-folders", dependencies=[api])
    async def recent_folders():
        """이 PC에서 Claude Code로 작업했던 폴더 전체(최근 대화 제목 포함). ~/.claude/projects 기록에서 추출."""
        def title_of(obj):
            m = obj.get("message") or {}
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
            if isinstance(c, str):
                c = re.sub(r"<[^>]+>", " ", c).strip()
                return c[:60] if c and not c.startswith(("Caveat", "[Request interrupted")) else ""
            return ""

        def scan():
            base = Path.home() / ".claude" / "projects"
            found: dict[str, dict] = {}
            if not base.is_dir():
                return []
            for d in base.iterdir():
                files = sorted(d.glob("*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True) if d.is_dir() else []
                for n, f in enumerate(files[:50]):
                    cwd, title = None, ""
                    try:
                        with f.open(encoding="utf-8", errors="replace") as fh:
                            for _ in range(80):
                                line = fh.readline()
                                if not line:
                                    break
                                try:
                                    o = json.loads(line)
                                except ValueError:
                                    continue
                                cwd = cwd or o.get("cwd")
                                if not title and o.get("type") == "user":
                                    title = title_of(o)
                                if cwd and title:
                                    break
                    except OSError:
                        continue
                    if not cwd or not Path(cwd).is_dir():
                        continue
                    e = found.setdefault(cwd, {"path": cwd, "name": Path(cwd).name or cwd, "mtime": 0, "title": "", "sessions": 0})
                    e["sessions"] += 1
                    if f.stat().st_mtime > e["mtime"]:
                        e["mtime"], e["title"] = f.stat().st_mtime, title or e["title"]
            known = {p["path"]: p["id"] for p in db.q("SELECT id,path FROM projects")}
            home = str(Path.home())
            out = []
            for k, v in found.items():
                if k.rstrip("\\/") == home or "worktrees" in k or ".jarvis" in k:
                    continue
                v["project_id"] = known.get(k)
                out.append(v)
            return sorted(out, key=lambda x: -x["mtime"])[:200]
        import socket
        return {"host": socket.gethostname(), "folders": await asyncio.to_thread(scan)}

    @app.get("/api/browse", dependencies=[api])
    async def browse(path: str = ""):
        p = Path(path).expanduser() if path else Path.home()
        if not p.is_dir():
            raise HTTPException(400, "폴더가 아닙니다.")
        dirs = []
        try:
            for e in sorted(p.iterdir(), key=lambda x: x.name.lower()):
                if e.is_dir() and not e.name.startswith("."):
                    dirs.append(e.name)
        except OSError:
            pass
        return {"path": str(p.resolve()), "parent": str(p.resolve().parent), "dirs": dirs[:500]}

    # ---------------- conversations & chat
    @app.get("/api/projects/{pid}/conversations", dependencies=[api])
    async def convs(pid: int):
        return db.q("SELECT * FROM conversations WHERE project_id=? ORDER BY id DESC", (pid,))

    @app.post("/api/projects/{pid}/conversations", dependencies=[api])
    async def new_conv(pid: int):
        project_or_404(pid)
        cid = db.x("INSERT INTO conversations(project_id,title,created) VALUES(?,?,?)", (pid, "새 대화", db.now()))
        return db.one("SELECT * FROM conversations WHERE id=?", (cid,))

    @app.delete("/api/conversations/{cid}", dependencies=[api])
    async def del_conv(cid: int):
        db.x("DELETE FROM messages WHERE conv_id=?", (cid,))
        db.x("DELETE FROM conversations WHERE id=?", (cid,))
        return {"ok": True}

    @app.get("/api/conversations/{cid}", dependencies=[api])
    async def get_conv(cid: int):
        c = db.one("SELECT * FROM conversations WHERE id=?", (cid,))
        if not c:
            raise HTTPException(404, "대화 없음")
        c["messages"] = db.q("SELECT * FROM messages WHERE conv_id=? ORDER BY id", (cid,))
        return c

    class Msg(BaseModel):
        content: str
        mode: str = "chat"

    async def build_ctx(pid):
        p = project_or_404(pid)
        branch = ""
        try:
            if await gitops.ready(p["path"]):
                branch = await gitops.current_branch(p["path"])
        except Exception:  # noqa: BLE001
            pass
        recent = db.q("SELECT title,status,summary FROM tasks WHERE project_id=? ORDER BY id DESC LIMIT 6", (pid,))
        st = db.settings()
        info = (f"[Jarvis 앱 정보] 이 대화는 사용자의 PC에서 도는 Jarvis 앱 안에서 이루어집니다. "
                f"Claude 연결 방식: {'API 키(사용량만큼 별도 과금)' if os.environ.get('ANTHROPIC_API_KEY') else 'PC에 로그인된 Claude 구독(API 과금 없음, 구독 한도 사용)'}. "
                f"대화 모델 {st['chat_model']}, 구현 모델 기본 {st['impl_model']}, effort {st['effort']}. "
                f"구현은 격리된 브랜치에서 이루어지고 사용자가 diff를 승인해야 반영됩니다. "
                f"당신이 볼 수 있는 것은 이 앱에 연결된 프로젝트 폴더 정보와 이 대화뿐이며, 사용자가 Claude 앱/웹에서 나눈 다른 대화는 볼 수 없습니다. "
                f"'이 프로그램'이 Jarvis 앱을 뜻할 때는 위 정보를 근거로 답하세요.\n\n")
        return info + await context.build(p, recent, branch)

    async def ask_user(cid, tool, summary) -> bool:
        aid = secrets.token_hex(6)
        fut = asyncio.get_running_loop().create_future()
        approvals[aid] = {"id": aid, "conv_id": cid, "tool": tool, "summary": summary, "fut": fut}
        bus.publish({"type": "approval.request", "id": aid, "conv_id": cid, "tool": tool, "summary": summary})
        try:
            return await asyncio.wait_for(fut, 300)
        except asyncio.TimeoutError:
            return False
        finally:
            approvals.pop(aid, None)
            bus.publish({"type": "approval.done", "id": aid})

    async def run_chat(cid, mid, pid, model, mode="chat"):
        buf, last = "", time.time()
        try:
            ctx = await build_ctx(pid)
            rows = db.q("SELECT * FROM messages WHERE conv_id=? AND id<? ORDER BY id", (cid, mid))
            if mode == "pc":
                msgs = to_api_messages(rows)
                stream = pc.stream(model, transcript(msgs), Path(project_or_404(pid)["path"]), lambda t, s: ask_user(cid, t, s))
            else:
                stream = chat.stream(model, ctx, to_api_messages(rows))
            async for delta in stream:
                buf += delta
                bus.publish({"type": "chat.delta", "conv_id": cid, "msg_id": mid, "text": delta})
                if time.time() - last > 1:
                    db.update("messages", mid, content=buf)
                    last = time.time()
            db.update("messages", mid, content=buf, status="done")
            bus.publish({"type": "chat.done", "conv_id": cid, "msg_id": mid})
        except asyncio.CancelledError:
            db.update("messages", mid, content=buf, status="error")
            raise
        except Exception as e:  # noqa: BLE001
            msg = str(e) if isinstance(e, ChatError) else f"{type(e).__name__}: {e}"
            logging.getLogger("jarvis").exception("chat 오류")
            if "not logged in" in msg.lower():
                from .doctor import MARK
                MARK.unlink(missing_ok=True)  # 다음 실행 때 로그인 점검을 다시 하도록
            print(f"[Jarvis 대화 오류] {msg}", flush=True)
            db.update("messages", mid, content=(buf + "\n\n" if buf else "") + "⚠ " + msg, status="error")
            bus.publish({"type": "chat.error", "conv_id": cid, "msg_id": mid, "error": msg})
        finally:
            streaming.pop(cid, None)

    @app.post("/api/conversations/{cid}/messages", dependencies=[api])
    async def send(cid: int, m: Msg):
        c = db.one("SELECT * FROM conversations WHERE id=?", (cid,))
        if not c:
            raise HTTPException(404, "대화 없음")
        if cid in streaming:
            raise HTTPException(409, "아직 답변 중입니다.")
        if not m.content.strip():
            raise HTTPException(400, "내용이 없습니다.")
        now = db.now()
        uid = db.x("INSERT INTO messages(conv_id,role,content,created) VALUES(?,?,?,?)", (cid, "user", m.content, now))
        if c["title"] == "새 대화":
            db.update("conversations", cid, title=m.content.strip().replace("\n", " ")[:40])
        mid = db.x("INSERT INTO messages(conv_id,role,content,status,created) VALUES(?,?,?,?,?)",
                   (cid, "assistant", "", "streaming", now))
        model = db.settings()["chat_model"]
        streaming[cid] = asyncio.create_task(run_chat(cid, mid, c["project_id"], model, "pc" if m.mode == "pc" else "chat"))
        return {"user_id": uid, "assistant_id": mid}

    @app.get("/api/approvals", dependencies=[api])
    async def pending_approvals():
        return [{k: v for k, v in a.items() if k != "fut"} for a in approvals.values()]

    class Decision(BaseModel):
        allow: bool

    @app.post("/api/approvals/{aid}", dependencies=[api])
    async def decide(aid: str, d: Decision):
        a = approvals.get(aid)
        if not a:
            raise HTTPException(404, "이미 처리되었거나 만료됨")
        if not a["fut"].done():
            a["fut"].set_result(d.allow)
        return {"ok": True}

    @app.post("/api/conversations/{cid}/stop", dependencies=[api])
    async def stop(cid: int):
        t = streaming.get(cid)
        if t:
            t.cancel()
        return {"ok": True}

    async def conv_msgs(cid):
        c = db.one("SELECT * FROM conversations WHERE id=?", (cid,))
        if not c:
            raise HTTPException(404, "대화 없음")
        return c, to_api_messages(db.q("SELECT * FROM messages WHERE conv_id=? ORDER BY id", (cid,)))

    @app.post("/api/conversations/{cid}/spec", dependencies=[api])
    @guarded
    async def make_spec(cid: int):
        c, msgs = await conv_msgs(cid)
        if not msgs:
            raise ValueError("대화 내용이 없습니다.")
        try:
            return await chat.spec(db.settings()["chat_model"], await build_ctx(c["project_id"]), msgs)
        except ChatError as e:
            raise ValueError(str(e))

    @app.post("/api/conversations/{cid}/memory", dependencies=[api])
    @guarded
    async def make_memory(cid: int):
        c, msgs = await conv_msgs(cid)
        p = project_or_404(c["project_id"])
        try:
            return {"memory": await chat.memory(db.settings()["chat_model"], await build_ctx(p["id"]), msgs, p["memory"])}
        except ChatError as e:
            raise ValueError(str(e))

    # ---------------- tasks
    class NewTask(BaseModel):
        project_id: int
        conv_id: int | None = None
        spec: dict
        model: str | None = None
        effort: str | None = None
        require_plan: bool | None = None

    @app.get("/api/projects/{pid}/tasks", dependencies=[api])
    async def tasks(pid: int):
        return [orch.brief({**t, "spec": {}}) | {"created": t["created"]}
                for t in db.q("SELECT * FROM tasks WHERE project_id=? ORDER BY id DESC", (pid,))]

    @app.post("/api/tasks", dependencies=[api])
    @guarded
    async def create_task(b: NewTask):
        p = project_or_404(b.project_id)
        s = db.settings()
        model, effort = b.model or s["impl_model"], b.effort or s["effort"]
        if model not in IMPL_MODELS or effort not in EFFORTS:
            raise ValueError("모델/effort 값이 올바르지 않습니다.")
        if not (b.spec.get("title") and b.spec.get("goal")):
            raise ValueError("명세서에는 제목과 목표가 필요합니다.")
        rp = s["require_plan_approval"] if b.require_plan is None else b.require_plan
        t = await orch.create(p, b.spec, b.conv_id, model, effort, rp)
        return orch.brief(t)

    @app.get("/api/tasks/{tid}", dependencies=[api])
    async def get_task(tid: int):
        t = orch.task(tid)
        if not t:
            raise HTTPException(404, "작업 없음")
        t["events"] = db.q("SELECT ts,kind,text FROM task_events WHERE task_id=? ORDER BY id", (tid,))
        return t

    @app.get("/api/tasks/{tid}/diff", dependencies=[api])
    @guarded
    async def task_diff(tid: int):
        return await orch.diff(tid)

    class Text(BaseModel):
        text: str

    @app.post("/api/tasks/{tid}/approve-plan", dependencies=[api])
    @guarded
    async def approve(tid: int):
        await orch.approve_plan(tid); return {"ok": True}

    @app.post("/api/tasks/{tid}/revise-plan", dependencies=[api])
    @guarded
    async def revise(tid: int, b: Text):
        await orch.revise_plan(tid, b.text); return {"ok": True}

    @app.post("/api/tasks/{tid}/request-changes", dependencies=[api])
    @guarded
    async def changes(tid: int, b: Text):
        await orch.request_changes(tid, b.text); return {"ok": True}

    @app.post("/api/tasks/{tid}/retry", dependencies=[api])
    @guarded
    async def retry(tid: int):
        await orch.retry(tid); return {"ok": True}

    @app.post("/api/tasks/{tid}/cancel", dependencies=[api])
    @guarded
    async def cancel(tid: int):
        await orch.cancel(tid); return {"ok": True}

    @app.delete("/api/tasks/{tid}", dependencies=[api])
    @guarded
    async def delete_task(tid: int):
        await orch.delete(tid); return {"ok": True}

    @app.post("/api/projects/{pid}/tasks/clear", dependencies=[api])
    @guarded
    async def clear_tasks(pid: int):
        """끝났거나 멈춘 작업(폐기/취소/실패/병합) 일괄 삭제. 진행 중이거나 승인 대기 작업은 유지."""
        rows = db.q("SELECT id FROM tasks WHERE project_id=? AND status IN ('discarded','cancelled','failed','merged')", (pid,))
        for r in rows:
            await orch.delete(r["id"])
        return {"deleted": len(rows)}

    @app.post("/api/tasks/{tid}/merge", dependencies=[api])
    @guarded
    async def merge(tid: int):
        await orch.merge(tid); return {"ok": True}

    @app.post("/api/tasks/{tid}/discard", dependencies=[api])
    @guarded
    async def discard(tid: int):
        await orch.discard(tid); return {"ok": True}

    # ---------------- 업데이트
    from . import updater

    @app.get("/api/update", dependencies=[api])
    @guarded
    async def update_check():
        try:
            return await asyncio.to_thread(updater.check)
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"업데이트 확인 실패: {e}")

    @app.post("/api/update", dependencies=[api])
    @guarded
    async def update_apply():
        busy = db.one("SELECT COUNT(*) n FROM tasks WHERE status IN ('queued','planning','executing','verifying')")["n"]
        if busy:
            raise ValueError("실행 중인 작업이 끝난 뒤 업데이트하세요.")
        try:
            done = await asyncio.to_thread(updater.update)
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"업데이트 실패: {e}")
        if done:
            asyncio.get_running_loop().call_later(1.5, lambda: os._exit(updater.RESTART_CODE))
        return {"updated": done}

    # ---------------- realtime (SSE)
    @app.get("/api/events", dependencies=[api])
    async def events(request: Request):
        q = bus.subscribe()

        async def gen():
            try:
                yield "retry: 2000\n\n"
                while True:
                    try:
                        ev = await asyncio.wait_for(q.get(), 15)
                        yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                    if await request.is_disconnected():
                        break
            finally:
                bus.unsubscribe(q)
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ---------------- static (PWA)
    @app.get("/")
    async def index():
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/", StaticFiles(directory=WEB), name="web")
    return app
