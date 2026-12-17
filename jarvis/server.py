import asyncio
import functools
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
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
from . import updater
from . import peers as peersmod
from .assistant import Assistant, JTool, dump, is_protected_path
from .config import CHAT_MODELS, EFFORTS, HOME, IMPL_MODELS, get_token, os_info
from .db import DB
from .tasks import Orchestrator

WEB = Path(__file__).parent / "web"


UPLOAD_NAME = re.compile(r"[0-9a-f]{16}\.(png|jpg|gif|webp|bmp)")
IMG_SIGS = [(b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"), (b"RIFF", "webp"), (b"BM", "bmp")]


def create_app(db_path=None, chat=None, agent=None, token=None, pc=None, assistant=None, port=None, peers_transport=None, pc_name=None) -> FastAPI:
    import contextlib

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        beacon = await peersmod.start_beacon(port) if port else None  # 같은 네트워크의 다른 Jarvis가 이 PC를 찾을 수 있게
        for t in await orch.resume_interrupted():  # 꺼지기 전에 하던 작업을 이어서
            if t.get("conv_id") and db.one("SELECT id FROM conversations WHERE id=?", (t["conv_id"],)):
                post_note(t["conv_id"], f"⏯ Jarvis가 다시 켜져서, 중단됐던 작업 #{t['id']} '{t['title']}' 을(를) 이어서 진행합니다.")
        try:
            yield
        finally:
            if beacon:
                beacon.close()

    app = FastAPI(title="Jarvis", lifespan=lifespan)
    from . import config as _cfg
    UPLOADS = _cfg.HOME / "uploads"  # 첨부 이미지 저장 폴더
    db = DB(db_path or HOME / "jarvis.db")
    bus = Bus()
    chat = chat or default_chat()
    orch = Orchestrator(db, bus, agent or SDKAgent())
    assistant = assistant or pc or Assistant()  # 'Jarvis' 본체(도구를 쓰는 에이전트)
    approvals: dict[str, dict] = {}
    trusted: dict[int, float] = {}  # conv_id -> 묻지 않고 허용할 만료 시각
    tok = token or get_token()
    streaming: dict[int, asyncio.Task] = {}
    peers = peersmod.Peers(db, peers_transport)
    whoiam = lambda: dict(peersmod.me(), **({"host": pc_name} if pc_name else {}))  # noqa: E731
    asking: set[tuple[int, int]] = set()          # (대화, PC) — 다른 PC의 답을 기다리는 중
    watchers: dict[tuple[int, int], asyncio.Task] = {}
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
        if "autonomy" in body and body["autonomy"] not in ("suggest", "auto", "full"):
            raise HTTPException(400, "잘못된 자율 수준")
        db.set_settings(body)
        return db.settings()

    # ---------------- projects
    class NewProject(BaseModel):
        name: str
        path: str | None = None
        create: bool = False

    ready_cache: dict[str, float] = {}  # path -> 확인 시각 (준비됨만 캐시; 프로젝트가 많아도 목록이 빨리 뜨게)

    async def git_ready(path) -> bool:
        if not Path(path).is_dir():
            return False
        if time.time() - ready_cache.get(path, 0) < 60:
            return True
        try:
            ok = await asyncio.wait_for(gitops.ready(path), 10)
        except Exception:  # noqa: BLE001 - 느린/깨진 저장소 하나가 전체 목록을 막지 않게
            ok = False
        if ok:
            ready_cache[path] = time.time()
        return ok

    @app.get("/api/projects", dependencies=[api])
    async def projects():
        rows = db.q("SELECT * FROM projects ORDER BY id DESC")
        flags = await asyncio.gather(*(git_ready(p["path"]) for p in rows))
        for p, ok in zip(rows, flags):
            p["git_ready"] = ok
            p["exists"] = Path(p["path"]).is_dir()
            p["active_tasks"] = db.one("SELECT COUNT(*) n FROM tasks WHERE project_id=? AND status NOT IN "
                                       "('merged','discarded','cancelled','failed')", (p["id"],))["n"]
        return rows

    async def register_project(name: str, path: str | None = None, create: bool = False) -> dict:
        name = (name or "").strip() or (Path(path).name if path else "")
        if not name:
            raise ValueError("이름이 필요합니다.")
        if create:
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
            if not path or not Path(path).expanduser().is_dir():
                raise ValueError("존재하는 폴더 경로가 필요합니다.")
            path = Path(path).expanduser().resolve()
        why = is_protected_path(path)
        if why:
            raise ValueError(f"이 폴더는 프로젝트로 등록할 수 없습니다: {why} — {path}")
        if db.one("SELECT id FROM projects WHERE path=?", (str(path),)):
            raise ValueError("이미 등록된 프로젝트입니다.")
        pid = db.x("INSERT INTO projects(name,path,created) VALUES(?,?,?)", (name, str(path), db.now()))
        return project_or_404(pid)

    @app.post("/api/projects", dependencies=[api])
    @guarded
    async def add_project(b: NewProject):
        return await register_project(b.name, b.path, b.create)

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
        db.x("UPDATE conversations SET project_id=NULL, locked=0, guess_reason='' WHERE project_id=?", (pid,))
        db.x("DELETE FROM projects WHERE id=?", (pid,))  # 폴더/파일은 건드리지 않고 등록만 해제
        bus.publish({"type": "project.deleted", "project_id": pid})
        return {"ok": True}

    def scan_recent():
        """이 PC에서 Claude Code로 작업했던 폴더 전체(가장 최근 작업 항목 제목 포함)."""
        from . import sessions
        found: dict[str, dict] = {}
        for m in sessions.list_sessions(500):
            cwd = m["cwd"]
            if not cwd or not Path(cwd).is_dir():
                continue
            e = found.setdefault(cwd, {"path": cwd, "name": Path(cwd).name or cwd, "mtime": 0, "title": "", "sessions": 0, "titles": []})
            e["sessions"] += 1
            if len(e["titles"]) < 8:
                e["titles"].append(m["title"])
            if m["mtime"] > e["mtime"]:
                e["mtime"], e["title"] = m["mtime"], m["title"]
        known = {p["path"]: p["id"] for p in db.q("SELECT id,path FROM projects")}
        skip = {os.path.normcase(os.path.realpath(str(x))) for x in (Path.home(), tempfile.gettempdir(), HOME)}
        out = []
        for k, e in found.items():
            if os.path.normcase(os.path.realpath(k)) in skip:
                continue
            e["project_id"] = known.get(k)
            out.append(e)
        return sorted(out, key=lambda x: -x["mtime"])[:200]

    @app.get("/api/recent-folders", dependencies=[api])
    async def recent_folders():
        import socket
        return {"host": socket.gethostname(), "folders": await asyncio.to_thread(scan_recent)}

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
        cid = db.x("INSERT INTO conversations(project_id,title,created,locked) VALUES(?,?,?,1)", (pid, "새 대화", db.now()))
        return db.one("SELECT * FROM conversations WHERE id=?", (cid,))

    @app.get("/api/conversations", dependencies=[api])
    async def all_convs():
        return db.q("SELECT c.*, p.name AS project_name FROM conversations c LEFT JOIN projects p ON p.id=c.project_id ORDER BY c.id DESC LIMIT 100")

    @app.post("/api/conversations", dependencies=[api])
    async def new_global_conv():
        cid = db.x("INSERT INTO conversations(project_id,title,created,locked) VALUES(NULL,?,?,0)", ("새 대화", db.now()))
        return db.one("SELECT * FROM conversations WHERE id=?", (cid,))

    class ConvPatch(BaseModel):
        project_id: int | None = None
        locked: bool = True

    @app.patch("/api/conversations/{cid}", dependencies=[api])
    async def patch_conv(cid: int, b: ConvPatch):
        """사용자가 프로젝트를 직접 지정/해제. locked=True면 자동 추측을 멈추고, False면 다시 자동 추측."""
        if not db.one("SELECT id FROM conversations WHERE id=?", (cid,)):
            raise HTTPException(404, "대화 없음")
        if b.project_id is not None:
            project_or_404(b.project_id)
        reason = "사용자가 직접 지정" if b.locked and b.project_id is not None else ("프로젝트 없음(일반 대화)으로 지정" if b.locked else "자동 추측으로 되돌림")
        db.update("conversations", cid, project_id=b.project_id, locked=int(b.locked), guess_reason=reason)
        bus.publish({"type": "conv.project", "conv_id": cid, "project_id": b.project_id, "locked": b.locked, "reason": reason})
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
        pr = db.one("SELECT name FROM projects WHERE id=?", (c["project_id"],)) if c["project_id"] else None
        c["project_name"] = pr["name"] if pr else None
        return c

    class Msg(BaseModel):
        content: str = ""
        images: list[str] = []  # /api/uploads 로 올린 파일 이름
        mode: str = "auto"  # auto(=pc)=자비스 에이전트(도구 사용) / chat=도구 없는 가벼운 대화
        voice: bool = False  # 음성 인식으로 들어온 말(오인식 보정 필요)
        speak: bool = False  # 답을 소리로 읽어 줌(대화 모드) → 말하듯 짧게

    async def overview_ctx():
        ps = db.q("SELECT * FROM projects ORDER BY id DESC")
        rt = {p["id"]: [t["title"] for t in db.q("SELECT title FROM tasks WHERE project_id=? ORDER BY id DESC LIMIT 4", (p["id"],))] for p in ps}
        from .chat import projects_text
        return (f"[PC OS: {os_info()}]\n[현재 특정 프로젝트가 정해지지 않은 일반 대화입니다. 사용자의 PC에 등록된 프로젝트 목록:]\n" + projects_text(ps, rt) +
                "\n(대화가 어떤 프로젝트와 관련되면 그 프로젝트를 언급해 맥락을 맞추세요. 화면 오른쪽에 'Claude 추측 프로젝트'가 자동 표시됩니다.)")

    async def build_ctx(pid):
        if pid is None:
            return await overview_ctx()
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
                f"PC OS: {os_info()} — 테스트 명령(test_command) 등은 이 OS에서 바로 실행되는 형태로 쓰세요. "
                f"구현은 격리된 브랜치에서 이루어지고 사용자가 diff를 승인해야 반영됩니다. "
                f"당신이 볼 수 있는 것은 이 앱에 연결된 프로젝트 폴더 정보와 이 대화뿐이며, 사용자가 Claude 앱/웹에서 나눈 다른 대화는 볼 수 없습니다. "
                f"'이 프로그램'이 Jarvis 앱을 뜻할 때는 위 정보를 근거로 답하세요.\n\n")
        return info + await context.build(p, recent, branch)

    async def ask_user(cid, tool, summary) -> bool:
        if trusted.get(cid, 0) > time.time():  # 사용자가 "잠시 묻지 않기"를 고른 대화 (위험 명령은 classify 단계에서 이미 차단)
            bus.publish({"type": "chat.status", "conv_id": cid, "text": f"자동 허용: {summary[:80]}"})
            return True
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

    async def infer_project(cid, model):
        """대화 맥락으로 (1) 어떤 프로젝트 얘기인지 (2) 의도(대화/수정/PC작업)를 판별.
        프로젝트는 사용자가 고정(locked)했으면 바꾸지 않는다. 실패해도 대화는 막지 않는다."""
        c = db.one("SELECT * FROM conversations WHERE id=?", (cid,))
        res = {"project_id": c["project_id"] if c else None, "intent": "chat", "ready": False, "reason": ""}
        if not c:
            return res
        ps = db.q("SELECT * FROM projects ORDER BY id DESC")
        rows = to_api_messages(db.q("SELECT * FROM messages WHERE conv_id=? AND status!='streaming' ORDER BY id", (cid,)))[-8:]
        convo = "\n".join(("사용자: " if m["role"] == "user" else "Jarvis: ") + m["content"][:400] for m in rows)
        from .chat import projects_text
        rt = {p["id"]: [t["title"] for t in db.q("SELECT title FROM tasks WHERE project_id=? ORDER BY id DESC LIMIT 4", (p["id"],))] for p in ps}
        cur = next((p["name"] for p in ps if p["id"] == c["project_id"]), "없음")
        try:
            r = await chat.pick_project("claude-haiku-5-5", projects_text(ps, rt), cur, convo, {p["id"] for p in ps})  # 판별은 가벼운 모델로(사용량 절약)
        except Exception as e:  # noqa: BLE001
            logging.getLogger("jarvis").warning("프로젝트 추측 실패: %s", e)
            return res
        res.update(intent=r.get("intent", "chat"), ready=r.get("ready", False))
        if c["locked"]:
            return res
        res["project_id"] = r["project_id"]
        if r["project_id"] != c["project_id"] or r["reason"] != c["guess_reason"]:
            db.update("conversations", cid, project_id=r["project_id"], guess_reason=r["reason"])
            bus.publish({"type": "conv.project", "conv_id": cid, "project_id": r["project_id"], "locked": False, "reason": r["reason"]})
        return res

    def jtools(cid) -> list[JTool]:
        host = whoiam()["host"]
        """대화 하나에 묶인 Jarvis 전용 도구들(에이전트가 스스로 프로젝트를 찾고·등록하고·작업을 시작/확인)."""
        def conv():
            return db.one("SELECT * FROM conversations WHERE id=?", (cid,))

        def proj(pid):
            p = db.one("SELECT * FROM projects WHERE id=?", (int(pid),))
            if not p:
                raise ValueError(f"프로젝트 id={pid} 없음 — list_projects 로 확인하세요.")
            return p

        def point(pid, reason):
            c = conv()
            if c["locked"] and c["project_id"] != pid:
                cur = db.one("SELECT name FROM projects WHERE id=?", (c["project_id"],)) if c["project_id"] else None
                raise ValueError(f"사용자가 이 대화를 '{cur['name'] if cur else '없음'}'(으)로 고정해 두었습니다. 다른 프로젝트로 바꾸려면 사용자에게 확인하세요.")
            db.update("conversations", cid, project_id=pid, guess_reason=reason)
            bus.publish({"type": "conv.project", "conv_id": cid, "project_id": pid, "locked": bool(c["locked"]), "reason": reason})

        async def list_projects(a):
            out = []
            for p in db.q("SELECT * FROM projects ORDER BY id DESC"):
                ts = db.q("SELECT id,title,status FROM tasks WHERE project_id=? ORDER BY id DESC LIMIT 5", (p["id"],))
                out.append({"id": p["id"], "name": p["name"], "path": p["path"], "folder_exists": Path(p["path"]).is_dir(),
                            "git_ready": await git_ready(p["path"]), "memory": (p.get("memory") or "")[:400], "recent_tasks": ts})
            c = conv()
            return dump({"current_project_id": c["project_id"], "locked_by_user": bool(c["locked"]), "projects": out})

        async def find_folders(a):
            fs = await asyncio.to_thread(scan_recent)
            q = str(a.get("query") or "").lower().strip()
            hit = [f for f in fs if q in (f["path"] + " " + f["title"]).lower()] if q else fs
            return dump({"matched": bool(q and hit), "folders": [{k: f[k] for k in ("path", "title", "sessions", "project_id")} for f in (hit or fs)[:40]]})

        async def register(a):
            path = str(a.get("path") or "").strip()
            pth = Path(path).expanduser()
            p = db.one("SELECT * FROM projects WHERE path=?", (str(pth.resolve()),)) if path and pth.is_dir() else None
            p = p or await register_project(str(a.get("name") or ""), path)
            note = ""
            if not await gitops.ready(p["path"]):
                ok = await ask_user(cid, "git 초기화", f"'{p['name']}' 폴더를 git 저장소로 초기화할까요?\n{p['path']}\n"
                                    "기존 파일은 바뀌지 않고(.gitignore 만 추가), 앞으로의 수정을 검토·되돌릴 수 있게 됩니다.")
                if ok:
                    await gitops.init_repo(p["path"])
                else:
                    note = " (사용자가 git 초기화를 거부해서 아직 start_task 는 못 합니다)"
            point(p["id"], "Claude가 대화 중 지정")
            return f"등록/지정 완료: id={p['id']} 이름={p['name']} 경로={p['path']}{note}"

        async def create(a):
            p = await register_project(str(a.get("name") or ""), create=True)
            point(p["id"], "새로 만든 프로젝트")
            return f"새 프로젝트 생성: id={p['id']} 경로={p['path']} (git 준비됨)"

        async def set_project(a):
            pid = a.get("project_id")
            if not pid:
                point(None, "특정 프로젝트와 무관")
                return "프로젝트 지정 해제"
            p = proj(pid)
            point(p["id"], str(a.get("reason") or "Claude가 대화 중 지정"))
            return f"지정: {p['name']} ({p['path']})"

        async def start_task(a):
            p = proj(a.get("project_id") or conv()["project_id"] or 0)
            if not await gitops.ready(p["path"]):
                raise ValueError("git 저장소가 아니라 작업을 시작할 수 없습니다. register_project 로 다시 등록(초기화 승인)하세요.")
            lst = lambda k: [str(x) for x in (a.get(k) or [])] if isinstance(a.get(k), list) else ([str(a[k])] if a.get(k) else [])
            spec = {"title": str(a.get("title") or "작업")[:80], "goal": str(a.get("goal") or ""), "scope": lst("scope"),
                    "steps": lst("steps"), "acceptance": lst("acceptance"), "out_of_scope": lst("out_of_scope"),
                    "test_command": str(a.get("test_command") or p.get("test_command") or ""), "open_questions": []}
            if not spec["goal"]:
                raise ValueError("goal(목표)이 필요합니다.")
            s = db.settings()
            if conv()["project_id"] != p["id"]:
                point(p["id"], "작업을 시작한 프로젝트")
            t = await orch.create(p, spec, cid, s["impl_model"], s["effort"], s["autonomy"] == "suggest", s["autonomy"] == "full")
            nxt = {"suggest": "계획이 나오면 사용자가 승인해야 구현합니다", "full": "검증을 통과하면 자동 병합됩니다"}.get(
                s["autonomy"], "구현·검증이 끝나면 사용자가 변경 내용을 확인 후 병합합니다")
            return f"작업 #{t['id']} 시작 ({p['name']}, 모델 {s['impl_model']}/{s['effort']}). {nxt}. 진행 알림은 대화에 자동으로 옵니다."

        async def task_status(a):
            if a.get("task_id"):
                t = orch.task(int(a["task_id"]))
                if not t:
                    raise ValueError("그런 작업 없음")
                ev = db.q("SELECT kind,text FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 12", (t["id"],))[::-1]
                return dump({k: (t[k][:1500] if isinstance(t[k], str) else t[k]) for k in
                             ("id", "project_id", "title", "status", "spec", "plan", "summary", "test_result", "error", "branch")} | {"recent_log": ev})
            rows = db.q("SELECT t.id,t.title,t.status,p.name project FROM tasks t LEFT JOIN projects p ON p.id=t.project_id "
                        "ORDER BY t.id DESC LIMIT 12")
            return dump(rows)

        async def task_action(a):
            tid, act_ = int(a.get("task_id") or 0), str(a.get("action") or "")
            fb = str(a.get("feedback") or "")
            fn = {"approve_plan": lambda: orch.approve_plan(tid), "revise_plan": lambda: orch.revise_plan(tid, fb),
                  "request_changes": lambda: orch.request_changes(tid, fb), "merge": lambda: orch.merge(tid),
                  "discard": lambda: orch.discard(tid), "retry": lambda: orch.retry(tid), "cancel": lambda: orch.cancel(tid)}.get(act_)
            if not fn:
                raise ValueError("action 은 approve_plan/revise_plan/request_changes/merge/discard/retry/cancel 중 하나")
            r = await fn()
            if r == "syncing":
                return (f"작업 #{tid}: 그 사이 프로젝트에 먼저 반영된 다른 변경과 겹쳐서 바로 병합하지 못했습니다. 지금 자동으로 최신 내용에 맞춰 "
                        "정리하고 있고, 테스트를 통과하면 병합까지 이어서 진행합니다. 끝나면 이 대화에 알림이 옵니다.")
            return f"작업 #{tid}: {act_} 처리됨"

        def is_me(name):
            n = str(name or "").strip().lower()
            return n in ("", "이 pc", "this", "local", "여기") or n == host.lower()

        async def gather_sessions(q, want):
            out, pcs = [], [{"pc": host, "this_pc": True}]
            if is_me(want) or not want:
                out += [dict(m, pc=host) for m in await asyncio.to_thread(local_sessions, q)]
            for p in peers.all():
                if want and not is_me(want) and peers.find(want) != p:
                    continue
                if want and is_me(want):
                    continue
                try:
                    rs = await peers.call(p, "GET", "/sessions", params={"query": q}, timeout=8)
                    out += [dict(m, pc=p["name"]) for m in rs]
                    pcs.append({"pc": p["name"], "online": True})
                except Exception as e:  # noqa: BLE001
                    pcs.append({"pc": p["name"], "online": False, "note": str(e)[:120]})
            if want and not is_me(want) and not peers.find(want):
                pcs.append({"pc": want, "online": False, "note": "연결된 PC 목록에 없는 이름"})
            return sorted(out, key=lambda m: m["updated"], reverse=True)[:80], pcs

        async def claude_sessions(a):
            q, want = str(a.get("query") or "").strip(), str(a.get("pc") or "").strip()
            ss, pcs = await gather_sessions(q, want)
            note = ""
            if q and not ss:
                ss, pcs = await gather_sessions("", want)
                note = f"'{q}' 와 맞는 항목이 없어 최근 목록 전체를 보여 줍니다. 제목이 다를 수 있으니 내용으로 판단하세요."
            return dump({"pcs": pcs, "note": note, "sessions": ss} if (len(pcs) > 1 or note) else {"pc": host, "sessions": ss})

        async def read_session(a):
            from . import sessions
            sid, q, n = str(a.get("session") or ""), str(a.get("query") or ""), int(a.get("max_chars") or 15000)
            want = str(a.get("pc") or "").strip()
            if is_me(want):
                try:
                    return await asyncio.to_thread(sessions.read, sid, n, q)
                except ValueError:
                    if want or not peers.all():
                        raise
            for p in ([peers.find(want)] if want and not is_me(want) else peers.all()):
                if not p:
                    raise ValueError(f"'{want}' 라는 연결된 PC가 없습니다. 연결된 PC: {[x['name'] for x in peers.all()] or '없음'}")
                try:
                    r = await peers.call(p, "GET", "/sessions/read", params={"session": sid, "query": q, "max_chars": n}, timeout=20)
                    return f"[{p['name']} PC에 있는 작업 항목]\n" + r["text"]
                except RuntimeError:
                    continue  # 그 PC에는 없는 항목
            raise ValueError(f"'{sid}' 에 해당하는 작업 항목을 찾지 못했습니다. claude_sessions 로 목록을 확인하세요.")

        async def ask_pc(a):
            p = peers.find(a.get("pc"))
            if not p:
                return (f"'{a.get('pc')}' 라는 연결된 PC가 없습니다. 연결된 PC: {[x['name'] for x in peers.all()] or '없음'}. "
                        "없다면 사용자에게 설정(⚙) → '다른 PC 연결'에서 그 PC의 Jarvis 주소와 토큰을 한 번 등록하라고 안내하세요.")
            req = str(a.get("request") or "").strip()
            if not req:
                raise ValueError("request(그 PC에서 할 일)를 적어 주세요")
            try:
                return await remote_ask(cid, p, req)
            except (ConnectionError, PermissionError) as e:
                return str(e)

        async def self_project(a):
            from . import selfdev
            path = await asyncio.to_thread(selfdev.ensure_clone)
            p = db.one("SELECT * FROM projects WHERE path=?", (str(Path(path).resolve()),))
            if not p:
                p = await register_project(selfdev.NAME, str(path))
            db.update("projects", p["id"], test_command=selfdev.test_command(), memory=p.get("memory") or selfdev.NOTE)
            point(p["id"], "Jarvis 앱 자체 수정")
            return (f"Jarvis 소스 프로젝트 준비됨: id={p['id']} 경로={path}\n{selfdev.NOTE}\n테스트 명령: {selfdev.test_command()}")

        S = lambda **p: {"type": "object", "properties": p, "required": []}
        st, it, arr = {"type": "string"}, {"type": "integer"}, {"type": "array", "items": {"type": "string"}}
        return [
            JTool("list_projects", "Jarvis에 등록된 프로젝트 목록(id, 이름, 경로, git 상태, 최근 작업)과 이 대화에 지정된 프로젝트.", S(), list_projects),
            JTool("find_folders", "이 PC에서 사용자가 Claude Code로 작업했던 폴더들과 대화 제목. 사용자가 말하는 프로젝트의 위치를 찾을 때 먼저 사용. query로 이름/제목 검색.",
                  S(query=st), find_folders),
            JTool("claude_sessions", "Claude Code 작업 항목 목록(Claude 앱 왼쪽 목록에 보이는 대화들: 제목, 폴더, 마지막 시각, 첫/마지막 요청). "
                  "이 PC와 연결된 다른 PC의 항목을 함께 보여 주며 각 항목의 pc 가 그 작업을 한 PC다. "
                  "사용자가 '그 작업/그 채팅/~하던 거' 를 말하면 먼저 사용. query 로 제목·폴더·요청 검색, pc 로 특정 PC만.", S(query=st, pc=st), claude_sessions),
            JTool("read_claude_session", "작업 항목 하나의 실제 대화 내용(사용자 요청과 Claude 답, 도구 사용 요약)을 읽는다. session 은 id(앞 8자 가능) 또는 제목 일부. "
                  "길면 최근 부분 위주, query 를 주면 그 단어가 나온 대목 위주. 다른 PC의 항목이면 pc 에 그 PC 이름.",
                  {"type": "object", "properties": {"session": st, "query": st, "max_chars": it, "pc": st}, "required": ["session"]}, read_session),
            JTool("ask_pc", "연결된 다른 PC의 Jarvis에게 일을 맡긴다(그 PC에 있는 폴더·프로젝트·작업 항목을 다루는 일). request 에는 그 PC의 Jarvis가 "
                  "혼자 이해할 수 있게 무엇을 어디서(작업 항목 제목/폴더) 어떻게 할지 구체적으로 적는다. 그 PC에서 필요한 승인은 여기 사용자에게 대신 묻고, "
                  "작업이 끝나면 이 대화로 알림이 온다. 같은 PC에 이어서 물으면 같은 대화가 이어진다.",
                  {"type": "object", "properties": {"pc": st, "request": st}, "required": ["pc", "request"]}, ask_pc),
            JTool("jarvis_self_project", "Jarvis 앱 자신을 고칠 때: Jarvis 소스 저장소를 준비(처음이면 GitHub에서 받음)하고 이 대화의 프로젝트로 지정. "
                  "이후 소스를 읽고 start_task 로 작업. 병합되면 Jarvis 에 자동 반영·재시작.", S(), self_project),
            JTool("register_project", "PC의 기존 폴더를 프로젝트로 등록하고 이 대화의 프로젝트로 지정(이미 등록돼 있으면 지정만). git이 아니면 사용자 승인 후 초기화.",
                  {"type": "object", "properties": {"path": st, "name": st}, "required": ["path"]}, register),
            JTool("create_project", "작업 폴더에 새 빈 프로젝트(git 포함)를 만들고 지정.", {"type": "object", "properties": {"name": st}, "required": ["name"]}, create),
            JTool("set_project", "이 대화가 어떤 프로젝트 얘기인지 지정(project_id 0 이면 해제). 화면 오른쪽 'Claude 추측 프로젝트'에 표시됨.",
                  S(project_id=it, reason=st), set_project),
            JTool("start_task", "등록된 프로젝트의 코드를 바꾸는 작업을 시작(격리된 브랜치에서 구현 모델이 계획→구현→테스트). "
                  "코드를 먼저 읽고 정확한 명세를 넘길 것. test_command 는 이 PC(OS)에서 그대로 실행되는 명령.",
                  {"type": "object", "properties": {"project_id": it, "title": st, "goal": st, "scope": arr, "steps": arr, "acceptance": arr,
                                                    "out_of_scope": arr, "test_command": st}, "required": ["title", "goal"]}, start_task),
            JTool("task_status", "작업 상태 확인. task_id 를 주면 상세(계획/요약/테스트 결과/로그), 없으면 최근 작업 목록.", S(task_id=it), task_status),
            JTool("task_action", "사용자가 명시적으로 요청했을 때만: 작업 계획 승인/수정, 추가 수정 요청, 병합, 폐기, 재시도, 취소.",
                  {"type": "object", "properties": {"task_id": it, "action": {"type": "string", "enum": [
                      "approve_plan", "revise_plan", "request_changes", "merge", "discard", "retry", "cancel"]}, "feedback": st},
                   "required": ["task_id", "action"]}, task_action),
        ]

    VOICE_HINT = ("\n\n[음성 입력] 사용자의 방금 메시지는 음성 인식 결과입니다. 억양(물음표) 정보가 없고, 비슷한 발음으로 잘못 적혔을 수 있습니다"
                  "(예: '일번'→'일본', '이 번'→'이번', 영어·이름·숫자 오인식). 글자 그대로 받아들이지 말고 직전 대화 맥락에 가장 맞는 뜻으로 해석하세요. "
                  "직전에 번호 붙은 항목을 제시했다면 번호 선택으로, 문맥상 질문이면 질문으로 받아들이세요. 해석이 크게 갈릴 때만 짧게 확인하세요.")
    SPEAK_HINT = ("\n\n[대화 모드] 이 답변은 소리로 읽힙니다. 마주 보고 말하듯 자연스러운 구어체로, 먼저 핵심을 1~3문장으로 말하세요. "
                  "말하는 부분에는 목록·표·코드·경로·기호·이모지를 쓰지 않습니다. 화면으로만 보여 줄 자세한 내용(코드, 경로, 긴 목록)이 꼭 필요할 때만 "
                  "그 뒤에 '---' 한 줄을 넣고 그 아래에 적으세요(그 아래는 읽지 않습니다). 잡담이나 가벼운 질문에는 사람처럼 편하게 대화하세요.")

    async def run_chat(cid, mid, pid, model, mode="auto", voice=False, speak=False):
        buf, last = "", time.time()
        try:
            pick = await infer_project(cid, model)  # 오른쪽 'Claude 추측 프로젝트' 표시 + 작업 폴더 결정(가벼운 모델)
            pid = pick["project_id"]
            ctx = await build_ctx(pid) + (VOICE_HINT if voice else "") + (SPEAK_HINT if speak else "")
            try:
                from . import sessions
                ov = await asyncio.to_thread(sessions.overview, 25)
            except Exception:  # noqa: BLE001
                ov = ""
            who = whoiam()
            others = await peers.status()
            ctx += (f"\n\n[이 PC: {who['host']} (사용자 {who['user']})] "
                    + ("연결된 다른 PC: " + ", ".join(f"{o['name']}({'켜짐' if o['online'] else '꺼져 있음'})" for o in others)
                       + " — 그 PC들의 작업 항목은 claude_sessions 로 함께 볼 수 있고, 그 PC에서 할 일은 ask_pc 로 맡깁니다."
                       if others else "연결된 다른 PC 없음(다른 PC에서 한 작업은 그 PC의 Jarvis를 설정 → '다른 PC 연결'로 연결해야 보임)."))
            if ov:
                ctx += (f"\n\n[이 PC({who['host']})의 Claude Code 작업 항목(Claude 앱 왼쪽 목록, 최근순). 내용은 read_claude_session 으로 읽을 수 있음. "
                        "클라우드(☁)에서 한 작업은 PC에 기록이 없어 여기 안 나옴]\n" + ov)
            msgs = to_api_messages(db.q("SELECT * FROM messages WHERE conv_id=? AND id<? ORDER BY id", (cid, mid)))
            if mode == "chat":  # 가벼운 대화 전용(도구 없음)
                stream = chat.stream(model, ctx, msgs)
            else:  # 기본: Jarvis 본체 — Claude Code 처럼 직접 조사·실행
                p = db.one("SELECT * FROM projects WHERE id=?", (pid,)) if pid else None
                cwd = Path(p["path"]) if p and Path(p["path"]).is_dir() else Path.home()
                recent = [dict(m, content=m["content"] if len(m["content"]) < 4000 else m["content"][:4000] + " …(생략)") for m in msgs[-30:]]
                stream = assistant.stream(model, transcript(recent), cwd, lambda t, s: ask_user(cid, t, s), context=ctx,
                                          tools=jtools(cid), protect=[x["path"] for x in db.q("SELECT path FROM projects")])
            async for delta in stream:
                buf += delta
                bus.publish({"type": "chat.delta", "conv_id": cid, "msg_id": mid, "text": delta})
                if time.time() - last > 1:
                    db.update("messages", mid, content=buf)
                    last = time.time()
            db.update("messages", mid, content=buf, status="done")
            bus.publish({"type": "chat.done", "conv_id": cid, "msg_id": mid})
        except asyncio.CancelledError:
            db.update("messages", mid, content=(buf.rstrip() + "\n\n" if buf.strip() else "") + "⏹ 여기서 중단했어요.", status="done")
            bus.publish({"type": "chat.done", "conv_id": cid, "msg_id": mid})
            raise
        except Exception as e:  # noqa: BLE001
            msg = str(e) if isinstance(e, ChatError) else f"{type(e).__name__}: {e}"
            logging.getLogger("jarvis").exception("chat 오류")
            if "not logged in" in msg.lower():
                from .doctor import MARK
                MARK.unlink(missing_ok=True)  # 다음 실행 때 로그인 점검을 다시 하도록
            low = msg.lower()
            if "weekly limit" in low or "usage limit" in low or "rate limit" in low or "hit your" in low:
                msg += ("\n\nClaude 구독 사용 한도에 도달했어요. 한도는 Claude 앱·Claude Code·Jarvis가 함께 씁니다. 초기화 시각 이후에 다시 시도하거나, "
                        "PC에 ANTHROPIC_API_KEY를 설정해 API(사용량만큼 과금)로 쓸 수 있어요.")
            print(f"[Jarvis 대화 오류] {msg}", flush=True)
            db.update("messages", mid, content=(buf + "\n\n" if buf else "") + "⚠ " + msg, status="error")
            bus.publish({"type": "chat.error", "conv_id": cid, "msg_id": mid, "error": msg})
        finally:
            streaming.pop(cid, None)

    def notify_task(t):
        """작업 상태가 사람의 확인이 필요하거나 끝났을 때, 시작한 대화에 알림 메시지를 남긴다."""
        if not t.get("conv_id") or not db.one("SELECT id FROM conversations WHERE id=?", (t["conv_id"],)):
            return
        if t["status"] == "merged" and t["conv_id"] in streaming:
            return  # 이 대화에서 방금 병합을 시킨 것이라 Jarvis의 답이 곧 알려 줌(같은 말을 두 번 하지 않게)
        if t["status"] == "review" and t["id"] in orch.syncing:
            return  # 병합 충돌을 자동 정리하는 중간 단계 — 곧 병합 결과로 알린다
        tr = t.get("test_result") or ""
        review = (f"⚠ 작업 #{t['id']} '{t['title']}': {t['error'][:200]}" if t.get("error") else
                  f"⚠ 작업 #{t['id']} '{t['title']}' 구현은 끝났지만 검증이 실패했어요. 내용을 확인해 주세요." if tr.startswith("실패") else
                  f"✅ 작업 #{t['id']} '{t['title']}' 구현이 끝났어요. 다만 이 작업과 상관없이 원래부터 실패하던 테스트가 있어요. 확인하고 병합해 주세요."
                  if tr.startswith("기존 실패만") else
                  f"✅ 작업 #{t['id']} '{t['title']}' 구현이 끝났어요. 변경 내용을 확인하고 병합해 주세요.")
        txt = {"plan_review": f"📝 작업 #{t['id']} '{t['title']}' 계획이 나왔어요. 확인하고 승인해 주세요.",
               "review": review,
               "merged": f"🎉 작업 #{t['id']} '{t['title']}' 이(가) 프로젝트에 반영(병합)됐어요.",
               "failed": f"⚠ 작업 #{t['id']} '{t['title']}' 이(가) 실패했어요: {(t.get('error') or '')[:150]}"}[t["status"]]
        mid = db.x("INSERT INTO messages(conv_id,role,content,status,created) VALUES(?,?,?,?,?)", (t["conv_id"], "assistant", txt, "done", db.now()))
        bus.publish({"type": "chat.done", "conv_id": t["conv_id"], "msg_id": mid, "text": txt})

    def restart_when_idle(delay=3.0):
        loop = asyncio.get_event_loop()

        def go():
            if orch.running or streaming:
                loop.call_later(10, go)  # 진행 중인 작업/대답이 끝난 뒤 재시작
                return
            os._exit(updater.RESTART_CODE)
        loop.call_later(delay, go)

    def on_status(t):
        notify_task(t)
        p = db.one("SELECT path FROM projects WHERE id=?", (t["project_id"],))
        from . import selfdev
        if t["status"] != "merged" or not p or not selfdev.is_self(p["path"]):
            return
        if updater.is_dev_checkout():
            txt = "ℹ 개발용 설치라 자동 반영은 건너뛰었어요."
        else:
            try:
                selfdev.deploy()
                txt = "🔄 Jarvis 앱에 반영했어요. 잠시 뒤 자동으로 다시 시작합니다(화면은 자동으로 다시 연결돼요)."
                restart_when_idle()
            except Exception as e:  # noqa: BLE001
                txt = f"⚠ Jarvis 앱 반영 실패: {e}"
        if t.get("conv_id"):
            mid = db.x("INSERT INTO messages(conv_id,role,content,status,created) VALUES(?,?,?,?,?)", (t["conv_id"], "assistant", txt, "done", db.now()))
            bus.publish({"type": "chat.done", "conv_id": t["conv_id"], "msg_id": mid, "text": txt})

    orch.on_status = on_status

    @app.post("/api/conversations/{cid}/messages", dependencies=[api])
    async def send(cid: int, m: Msg):
        c = db.one("SELECT * FROM conversations WHERE id=?", (cid,))
        if not c:
            raise HTTPException(404, "대화 없음")
        if cid in streaming:
            raise HTTPException(409, "아직 답변 중입니다.")
        imgs = [UPLOADS / n for n in m.images if UPLOAD_NAME.fullmatch(n) and (UPLOADS / n).is_file()]
        if not m.content.strip() and not imgs:
            raise HTTPException(400, "내용이 없습니다.")
        content = (m.content.strip() or "(이미지)") + "".join(f"\n\n[첨부 이미지: {p}]" for p in imgs)
        mode = m.mode if m.mode in ("auto", "chat", "pc") else "auto"
        if imgs and mode == "chat":
            mode = "auto"  # 이미지를 보려면 도구(Read)가 필요
        now = db.now()
        uid = db.x("INSERT INTO messages(conv_id,role,content,created) VALUES(?,?,?,?)", (cid, "user", content, now))
        if c["title"] == "새 대화":
            db.update("conversations", cid, title=(m.content.strip() or "이미지").replace("\n", " ")[:40])
        mid = db.x("INSERT INTO messages(conv_id,role,content,status,created) VALUES(?,?,?,?,?)",
                   (cid, "assistant", "", "streaming", now))
        model = db.settings()["chat_model"]
        streaming[cid] = asyncio.create_task(run_chat(cid, mid, c["project_id"], model, mode, m.voice, m.speak))
        return {"user_id": uid, "assistant_id": mid}

    # ---------------- 다른 PC의 Jarvis 연결
    def local_sessions(query: str = "", limit: int = 60) -> list[dict]:
        from . import sessions
        ss = sessions.list_sessions(400)
        q = (query or "").lower().strip()
        if q:
            ss = [m for m in ss if q in " ".join((m["title"], m["cwd"], m["first"], m["last_prompt"])).lower()]
        return [{"id": m["id"], "title": m["title"], "folder": m["cwd"] or "(폴더 없음)", "branch": m["branch"],
                 "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime(m["mtime"])), "user_turns": m["turns"],
                 "first_request": m["first"][:150], "last_request": m["last_prompt"][:150]} for m in ss[:limit]]

    @app.get("/api/whoami", dependencies=[api])
    async def whoami():
        return whoiam()

    @app.get("/api/sessions", dependencies=[api])
    async def api_sessions(query: str = ""):
        return await asyncio.to_thread(local_sessions, query)

    @app.get("/api/sessions/read", dependencies=[api])
    @guarded
    async def api_session_read(session: str, query: str = "", max_chars: int = 15000):
        from . import sessions
        return {"text": await asyncio.to_thread(sessions.read, session, min(max_chars, 60000), query)}

    class NewPeer(BaseModel):
        url: str = ""
        token: str
        mutual: bool = True   # 상대 PC에도 이 PC를 자동 등록(양쪽에서 서로 쓸 수 있게)
        back_port: int = 0    # (상대가 보낸 자동 등록) 요청을 보낸 PC의 Jarvis 포트

    @app.get("/api/peers", dependencies=[api])
    async def list_peers(request: Request):
        url = f"http://{peersmod.lan_ip()}:{port or request.url.port or peersmod.PORT}"
        return {"me": dict(whoiam(), url=url), "peers": await peers.status()}

    @app.get("/api/peers/discover", dependencies=[api])
    async def discover_peers():
        known = {p["url"] for p in peers.all()}
        return [d for d in await asyncio.to_thread(peersmod.discover) if d["url"] not in known]

    @app.post("/api/peers", dependencies=[api])
    async def add_peer(b: NewPeer, request: Request):
        url = b.url
        if b.back_port and request.client:  # 상대가 실제로 접속해 온 주소로 등록
            url = f"http://{request.client.host}:{b.back_port}"
        try:
            p = await peers.add(url, b.token, whoiam()["host"])
        except (ValueError, ConnectionError, PermissionError, RuntimeError) as e:
            raise HTTPException(400, str(e))
        back = None
        if b.mutual and not b.back_port:
            try:
                await peers.call(p, "POST", "/peers", {"token": tok, "mutual": False, "back_port": port or request.url.port or peersmod.PORT})
                back = True
            except Exception as e:  # noqa: BLE001 — 한쪽 방향만으로도 이 PC에서는 쓸 수 있음
                back = str(e)
        return {"id": p["id"], "name": p["name"], "url": p["url"], "mutual": back}

    @app.delete("/api/peers/{peer_id}", dependencies=[api])
    async def del_peer(peer_id: int):
        peers.remove(peer_id)
        for k in [k for k in watchers if k[1] == peer_id]:
            watchers.pop(k).cancel()
        return {"ok": True}

    def post_note(cid, txt):
        mid = db.x("INSERT INTO messages(conv_id,role,content,status,created) VALUES(?,?,?,?,?)", (cid, "assistant", txt, "done", db.now()))
        bus.publish({"type": "chat.done", "conv_id": cid, "msg_id": mid, "text": txt})

    async def watch_remote(cid, peer):
        """다른 PC에 맡긴 일의 뒷소식(작업 완료·검토 요청 알림)을 이 대화로 가져온다."""
        fails, end = 0, time.time() + 6 * 3600
        while time.time() < end and fails < 20:
            await asyncio.sleep(peersmod.WATCH_EVERY)
            link = db.one("SELECT * FROM peer_convs WHERE conv_id=? AND peer_id=?", (cid, peer["id"]))
            if not link or not db.one("SELECT id FROM conversations WHERE id=?", (cid,)):
                return
            if (cid, peer["id"]) in asking:
                continue
            try:
                conv = await peers.call(peer, "GET", f"/conversations/{link['remote_conv']}", timeout=8)
                fails = 0
            except RuntimeError:
                return  # 그 PC에서 대화가 지워짐
            except Exception:  # noqa: BLE001
                fails += 1
                continue
            new = [m for m in conv["messages"] if m["id"] > link["seen"] and m["role"] == "assistant" and m["status"] != "streaming"]
            if new and (cid, peer["id"]) not in asking:
                db.x("UPDATE peer_convs SET seen=? WHERE conv_id=? AND peer_id=?", (max(m["id"] for m in new), cid, peer["id"]))
                for m in new:
                    if m["content"].strip():
                        post_note(cid, f"🖥 {peer['name']} PC: {m['content'][:3000]}")

    async def remote_ask(cid, peer, req, wait=900) -> str:
        """다른 PC의 Jarvis에게 요청을 전달하고 답을 받아 온다. 그 PC에서 생긴 승인 요청은 이 대화의 사용자에게 대신 묻는다."""
        key = (cid, peer["id"])
        link = db.one("SELECT * FROM peer_convs WHERE conv_id=? AND peer_id=?", key)
        rcid = link["remote_conv"] if link else None
        if rcid:
            try:
                await peers.call(peer, "GET", f"/conversations/{rcid}", timeout=8)
            except RuntimeError:
                rcid = None  # 그 PC에서 대화가 지워졌으면 새로 만든다
        if not rcid:
            rcid = (await peers.call(peer, "POST", "/conversations"))["id"]
            db.x("INSERT OR REPLACE INTO peer_convs(conv_id,peer_id,remote_conv,seen) VALUES(?,?,?,0)", (cid, peer["id"], rcid))
        text = (f"{req}\n\n[{whoiam()['host']} PC의 Jarvis가 사용자를 대신해 전달한 요청입니다. 사용자는 지금 이 PC 앞에 없으니 "
                f"되묻지 말고 이 PC에서 직접 처리한 뒤 결과를 간단히 알려 주세요.]")
        asking.add(key)
        try:
            for _ in range(30):  # 그 PC가 앞선 요청에 아직 답하는 중이면 잠깐 기다린다
                try:
                    r = await peers.call(peer, "POST", f"/conversations/{rcid}/messages", {"content": text, "mode": "auto"})
                    break
                except RuntimeError as e:
                    if "답변 중" not in str(e):
                        raise
                    await asyncio.sleep(2)
            else:
                return f"{peer['name']} PC가 앞선 요청을 아직 처리 중입니다. 잠시 후 다시 시도하세요."
            mid = r["assistant_id"]
            bus.publish({"type": "chat.status", "conv_id": cid, "text": f"🖥 {peer['name']} PC에 전달했어요"})
            end, fails = time.time() + wait, 0
            while time.time() < end:
                await asyncio.sleep(peersmod.POLL_EVERY)
                try:
                    for ap in await peers.call(peer, "GET", "/approvals", timeout=8):
                        if ap["conv_id"] == rcid:
                            ok = await ask_user(cid, f"{peer['name']} PC · {ap['tool']}", ap["summary"])
                            try:
                                await peers.call(peer, "POST", f"/approvals/{ap['id']}", {"allow": ok}, timeout=8)
                            except RuntimeError:
                                pass  # 그 사이 만료/처리됨
                    conv = await peers.call(peer, "GET", f"/conversations/{rcid}", timeout=8)
                    fails = 0
                except ConnectionError:
                    fails += 1
                    if fails >= 8:
                        raise
                    continue
                m = next((x for x in conv["messages"] if x["id"] == mid), None)
                if m and m["status"] != "streaming":
                    db.x("UPDATE peer_convs SET seen=? WHERE conv_id=? AND peer_id=?", (max(x["id"] for x in conv["messages"]), cid, peer["id"]))
                    if key not in watchers or watchers[key].done():
                        watchers[key] = asyncio.create_task(watch_remote(cid, peer))
                    return (f"[{peer['name']} PC의 Jarvis가 한 답]\n" + (m["content"] or "(내용 없음)")[:8000]
                            + ("" if m["status"] == "done" else "\n(그 PC에서 오류로 끝났습니다)"))
            return f"{peer['name']} PC에서 아직 처리 중입니다(시간이 오래 걸림). 끝나면 이 대화에 알림이 옵니다."
        except asyncio.CancelledError:  # 사용자가 중단하면 그 PC의 처리도 멈춘다
            with contextlib.suppress(Exception):
                await asyncio.shield(peers.call(peer, "POST", f"/conversations/{rcid}/stop", timeout=5))
            raise
        finally:
            asking.discard(key)

    # ---------------- 이미지 첨부(붙여넣기/끌어놓기/사진 선택)
    class Upload(BaseModel):
        name: str = ""
        data: str  # base64 또는 data URL

    @app.post("/api/uploads", dependencies=[api])
    async def upload(u: Upload):
        import base64
        raw = u.data.split(",", 1)[1] if u.data.startswith("data:") else u.data
        try:
            b = base64.b64decode(raw, validate=False)
        except ValueError:
            raise HTTPException(400, "이미지 데이터를 읽지 못했습니다.")
        if len(b) > 20 * 1024 * 1024:
            raise HTTPException(400, "이미지가 너무 큽니다(20MB 이하).")
        ext = next((e for sig, e in IMG_SIGS if b.startswith(sig)), None)
        if ext == "webp" and b[8:12] != b"WEBP":
            ext = None
        if not ext:
            raise HTTPException(400, "이미지 파일(PNG/JPG/GIF/WEBP/BMP)만 첨부할 수 있습니다.")
        UPLOADS.mkdir(parents=True, exist_ok=True)
        name = f"{secrets.token_hex(8)}.{ext}"
        (UPLOADS / name).write_bytes(b)
        return {"file": name, "path": str(UPLOADS / name), "size": len(b)}

    @app.get("/api/uploads/{name}", dependencies=[api])
    async def get_upload(name: str):
        if not UPLOAD_NAME.fullmatch(name) or not (UPLOADS / name).is_file():
            raise HTTPException(404, "없음")
        return FileResponse(UPLOADS / name, headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/api/approvals", dependencies=[api])
    async def pending_approvals():
        return [{k: v for k, v in a.items() if k != "fut"} for a in approvals.values()]

    class Decision(BaseModel):
        allow: bool
        trust_minutes: int = 0  # >0 이면 이 대화에서 그 시간 동안 다시 묻지 않음

    @app.post("/api/approvals/{aid}", dependencies=[api])
    async def decide(aid: str, d: Decision):
        a = approvals.get(aid)
        if not a:
            raise HTTPException(404, "이미 처리되었거나 만료됨")
        if d.allow and d.trust_minutes > 0:
            trusted[a["conv_id"]] = time.time() + min(d.trust_minutes, 120) * 60
            for o in list(approvals.values()):  # 같은 대화에서 대기 중인 다른 요청도 함께 허용
                if o["conv_id"] == a["conv_id"] and not o["fut"].done():
                    o["fut"].set_result(True)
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
        if not c["project_id"]:
            raise ValueError("어떤 프로젝트의 작업인지 정해지지 않았습니다. 오른쪽 '프로젝트'에서 선택해 주세요.")
        try:
            return await chat.spec(db.settings()["chat_model"], await build_ctx(c["project_id"]), msgs)
        except ChatError as e:
            raise ValueError(str(e))

    @app.post("/api/conversations/{cid}/memory", dependencies=[api])
    @guarded
    async def make_memory(cid: int):
        c, msgs = await conv_msgs(cid)
        if not c["project_id"]:
            raise ValueError("어떤 프로젝트인지 정해지지 않았습니다. 오른쪽 '프로젝트'에서 선택해 주세요.")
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
        return {"ok": True, "syncing": await orch.merge(tid) == "syncing"}

    @app.post("/api/tasks/{tid}/discard", dependencies=[api])
    @guarded
    async def discard(tid: int):
        await orch.discard(tid); return {"ok": True}

    # ---------------- 업데이트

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
        if orch.running:  # 실제로 돌고 있는 작업만 확인(DB에만 남은 유령 '대기' 작업은 무시)
            raise ValueError("지금 실행 중인 작업이 끝난 뒤 업데이트하세요. (작업 목록에서 취소/삭제도 가능)")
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

    class NoCacheStatic(StaticFiles):  # 자동 업데이트 후 휴대폰/브라우저가 옛 화면을 계속 쓰지 않게(ETag로 재검증)
        async def get_response(self, path, scope):
            r = await super().get_response(path, scope)
            r.headers["Cache-Control"] = "no-cache"
            return r

    app.mount("/", NoCacheStatic(directory=WEB), name="web")
    return app
