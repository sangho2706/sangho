"""작업 오케스트레이터: 명세 → 계획(읽기전용) → [승인] → 실행 → 검증 → [diff 승인] → 병합."""
import asyncio
import json
import os
import re
from pathlib import Path

from . import gitops
from .agent import AgentResult
from .config import HOME

ACTIVE = ("queued", "planning", "executing", "verifying")


def spec_text(s: dict) -> str:
    def lst(k):
        return "\n".join(f"- {x}" for x in s.get(k) or []) or "- (없음)"
    return (f"# {s.get('title','')}\n\n## 목표\n{s.get('goal','')}\n\n## 대상 범위\n{lst('scope')}\n\n"
            f"## 구현 단계\n{lst('steps')}\n\n## 완료 조건\n{lst('acceptance')}\n\n"
            f"## 건드리지 말 것\n{lst('out_of_scope')}\n\n## 검증 명령\n{s.get('test_command') or '(없음)'}")


class Orchestrator:
    def __init__(self, db, bus, agent):
        self.db, self.bus, self.agent = db, bus, agent
        self.on_status = None  # 서버가 설정: 상태 변화를 대화에 알리는 콜백
        self._last_notified: dict[int, str] = {}
        self.running: dict[int, asyncio.Task] = {}
        self.locks: dict[int, asyncio.Lock] = {}
        self.user_cancelled: set[int] = set()  # 사용자가 취소를 누른 작업(서버 종료로 끊긴 것과 구분)
        self.syncing: set[int] = set()  # 병합 충돌을 자동으로 정리하는 중인 작업(중간의 '검토 대기' 알림은 생략)
        self.interrupted: list[int] = []  # 서버가 꺼지며 중단된 작업 — 켜지면 resume_interrupted 가 이어서 진행
        for t in self.db.q("SELECT id FROM tasks WHERE status IN ('queued','planning','executing','verifying')"):
            self.db.update("tasks", t["id"], status="failed", error="서버가 재시작되어 중단됨. '다시 시도'로 이어서 할 수 있습니다.")
            self.interrupted.append(t["id"])

    # ---------- helpers
    def task(self, tid):
        t = self.db.one("SELECT * FROM tasks WHERE id=?", (tid,))
        if t:
            t["spec"] = json.loads(t["spec"] or "{}")
        return t

    def _set(self, tid, **f):
        f["updated"] = self.db.now()
        self.db.update("tasks", tid, **f)
        t = self.task(tid)
        self.bus.publish({"type": "task.update", "task": self.brief(t)})
        if t["status"] not in ("plan_review", "review", "failed", "merged"):
            self._last_notified.pop(tid, None)  # 다시 진행 중 → 다음에 검토/완료가 되면 또 알린다
        if self.on_status and self._last_notified.get(tid) != t["status"] and t["status"] in ("plan_review", "review", "failed", "merged"):
            self._last_notified[tid] = t["status"]
            try:
                self.on_status(t)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def brief(t):
        return {k: t[k] for k in ("id", "project_id", "title", "status", "model", "effort", "branch", "error",
                                  "cost", "updated", "require_plan")}

    def log(self, tid, kind, text):
        ts = self.db.now()
        self.db.x("INSERT INTO task_events(task_id,ts,kind,text) VALUES(?,?,?,?)", (tid, ts, kind, text))
        self.bus.publish({"type": "task.log", "task_id": tid, "kind": kind, "text": text, "ts": ts})

    def _start(self, tid, coro):
        t = asyncio.create_task(coro)
        self.running[tid] = t
        t.add_done_callback(lambda _t: self.running.pop(tid, None))

    def _lock(self, pid):
        return self.locks.setdefault(pid, asyncio.Lock())

    # ---------- public API
    async def create(self, project, spec: dict, conv_id, model, effort, require_plan: bool, auto_merge: bool = False) -> dict:
        path = project["path"]
        if not await gitops.ready(path):
            raise ValueError("이 프로젝트는 git 저장소(커밋 1개 이상)가 아닙니다. 프로젝트 화면에서 'git 초기화'를 먼저 하세요.")
        base_branch = await gitops.current_branch(path)
        base_commit = await gitops.head(path)
        spec = localize(spec, path)
        now = self.db.now()
        tid = self.db.x(
            "INSERT INTO tasks(project_id,conv_id,title,spec,status,model,effort,require_plan,base_branch,base_commit,created,updated,auto_merge)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (project["id"], conv_id, spec.get("title") or "작업", json.dumps(spec, ensure_ascii=False), "queued",
             model, effort, int(require_plan), base_branch, base_commit, now, now, int(auto_merge)))
        branch = f"jarvis/task-{tid}"
        wt = HOME / "worktrees" / str(project["id"]) / f"task-{tid}"
        self.db.update("tasks", tid, branch=branch, worktree=str(wt))
        self.log(tid, "info", f"작업 생성 · 모델 {model} · effort {effort} · 기준 {base_branch}@{base_commit[:8]}")
        self._start(tid, self._plan_phase(tid, project, ""))
        return self.task(tid)

    async def approve_plan(self, tid):
        t = self._need(tid, "plan_review")
        self._start(tid, self._exec_phase(tid, self._project(t), "승인된 계획대로 구현하세요."))

    async def revise_plan(self, tid, feedback: str):
        t = self._need(tid, "plan_review")
        self.log(tid, "user", f"계획 수정 요청: {feedback}")
        self._start(tid, self._plan_phase(tid, self._project(t), feedback))

    async def request_changes(self, tid, text: str):
        t = self._need(tid, "review")
        self.log(tid, "user", f"추가 수정 요청: {text}")
        self._start(tid, self._exec_phase(tid, self._project(t), f"리뷰어 추가 요청(이 요청 범위만 반영):\n{text}"))

    async def retry(self, tid):
        t = self._need(tid, "failed")
        proj = self._project(t)
        if t["plan"]:
            self._start(tid, self._exec_phase(tid, proj, "이전 시도가 중단되었습니다. 현재 작업 폴더 상태를 확인하고 이어서 완료하세요."))
        else:
            self._start(tid, self._plan_phase(tid, proj, ""))

    async def resume_interrupted(self) -> list[dict]:
        """서버(PC)가 꺼지면서 중단된 작업을 다시 켜졌을 때 이어서 진행한다. 같은 작업은 두 번까지만(계속 죽는 작업의 무한 반복 방지)."""
        ids, self.interrupted, out = self.interrupted, [], []
        for tid in ids:
            try:
                t = self.task(tid)
                if not t or t["status"] != "failed" or (t.get("resumed") or 0) >= 2 or not Path(self._project(t)["path"]).is_dir():
                    continue
                self.db.update("tasks", tid, resumed=(t.get("resumed") or 0) + 1)
                self.log(tid, "info", "Jarvis가 다시 켜져서 중단된 작업을 이어서 진행합니다.")
                await self.retry(tid)
                out.append(t)
            except Exception as e:  # noqa: BLE001
                self.log(tid, "warn", f"자동으로 이어서 진행하지 못함: {str(e)[:200]}")
        return out

    def _on_cancel(self, tid):
        if tid in self.user_cancelled:
            self.user_cancelled.discard(tid)
            self._set(tid, status="cancelled", error="사용자가 취소함")
            self.log(tid, "warn", "취소됨")
        # 그 외에는 Jarvis가 꺼지면서 끊긴 것: 상태를 그대로 두어 다음에 켜질 때 이어서 진행한다

    async def cancel(self, tid):
        t = self.running.get(tid)
        if t:
            self.user_cancelled.add(tid)
            t.cancel()
            return
        task = self.task(tid)
        if task and task["status"] in ACTIVE:  # 실행 코루틴이 사라진 '유령' 작업 정리
            self._set(tid, status="cancelled", error="사용자가 취소함")
            return
        raise ValueError("실행 중인 작업이 아닙니다.")

    async def delete(self, tid):
        """작업 기록과 임시 작업 폴더/브랜치를 완전히 삭제(원본 프로젝트는 그대로)."""
        t = self.task(tid)
        if not t:
            return
        run = self.running.get(tid)
        if run:
            self.user_cancelled.add(tid)
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
        proj = self._project(t)
        if proj and t["worktree"] and t["status"] != "merged":
            try:
                await gitops.remove_worktree(proj["path"], Path(t["worktree"]), t["branch"])
            except Exception:  # noqa: BLE001
                pass
        self.db.x("DELETE FROM task_events WHERE task_id=?", (tid,))
        self.db.x("DELETE FROM tasks WHERE id=?", (tid,))
        self.bus.publish({"type": "task.deleted", "task_id": tid, "project_id": t["project_id"]})

    async def merge(self, tid) -> str:
        """병합. 그 사이 원본에 다른 변경이 먼저 반영돼 겹치면, 작업 사본을 최신 원본에 맞춰 정리한 뒤 이어서 병합한다('syncing')."""
        t = self._need(tid, "review")
        try:
            await self._merge_inner(tid, t)
            return "merged"
        except gitops.GitError as e:
            if "병합 충돌" not in str(e):
                raise
        self.log(tid, "warn", "원본에 먼저 반영된 다른 변경과 겹칩니다 — 작업 사본을 최신 원본에 맞춰 정리한 뒤 다시 병합합니다.")
        self.syncing.add(tid)
        self._set(tid, status="executing", error="")
        self._start(tid, self._sync_phase(tid, self._project(t)))
        return "syncing"

    async def _sync_phase(self, tid, proj):
        try:
            await self._acquire(tid, proj)
            try:
                t = self.task(tid)
                wt = await self._ensure_worktree(t, proj)
                head = (await gitops.git(proj["path"], "rev-parse", t["base_branch"])).strip()
                await gitops.git(wt, "merge", "--no-commit", "--no-ff", head, check=False, ident=True)  # 겹친 곳은 파일에 충돌 표시로 남는다
                files = [f for f in (await gitops.git(wt, "-c", "core.quotepath=false", "diff", "--name-only", "--diff-filter=U",
                                                      check=False)).splitlines() if f.strip()]
                self._set(tid, base_commit=head)
                inst = ("이 작업을 만드는 동안 원본 프로젝트에 다른 변경이 먼저 반영되었습니다. 지금 작업 사본에 원본의 최신 내용을 합쳤고, "
                        "겹친 파일에는 충돌 표시(<<<<<<<, =======, >>>>>>>)가 남아 있습니다: " + (", ".join(files) or "(표시 없음)") + "\n"
                        "각 파일에서 충돌 표시를 없애고 양쪽 변경이 모두 살아 있도록 정리하세요. 원본에 먼저 반영된 변경은 지우거나 바꾸지 말고, "
                        "이 작업의 명세에 해당하는 변경도 그대로 유지합니다. 그 밖의 수정은 하지 마세요. "
                        "git 명령으로 병합을 마무리하려 하지 마세요(파일만 정리하면 시스템이 마무리합니다).")
                await self._exec_phase_inner(tid, proj, inst)
                t = self.task(tid)
                if t["status"] != "review":
                    return
                left = [f for f in files if gitops.has_conflict_markers(wt / f)]
                good = (t["test_result"] or "").startswith(("통과", "(검증 명령 없음)", "기존 실패만"))
                why = ""
                if left or not good:
                    why = "다른 변경과 겹친 부분을 자동으로 정리했지만 확인이 필요해 병합하지 않았어요 (" + (
                        "충돌 표시가 남은 파일: " + ", ".join(left) if left else "정리 후 검증이 실패함") + ")"
                else:
                    try:
                        await self._merge_inner(tid, t)
                    except (gitops.GitError, ValueError) as e:
                        why = f"정리 후에도 병합하지 못했어요: {e}"
                if why:  # 사람이 봐야 하는 상태로 남기고 알린다
                    self.log(tid, "warn", why)
                    self.syncing.discard(tid)
                    self._last_notified.pop(tid, None)
                    self._set(tid, status="review", error=why[:500])
            finally:
                self._lock(proj["id"]).release()
        except asyncio.CancelledError:
            self._on_cancel(tid)
        except Exception as e:  # noqa: BLE001
            self._set(tid, status="failed", error=str(e)[:500])
            self.log(tid, "error", str(e)[:500])
        finally:
            self.syncing.discard(tid)

    async def _merge_inner(self, tid, t):
        proj = self._project(t)
        branch_now = await gitops.current_branch(proj["path"])
        if branch_now != t["base_branch"]:
            raise ValueError(f"프로젝트가 '{branch_now}' 브랜치에 있습니다. '{t['base_branch']}'로 돌아온 뒤 병합하세요.")
        await gitops.merge(proj["path"], t["branch"], f"Jarvis: {t['title']} (task-{tid})", base=t["base_commit"])
        await gitops.remove_worktree(proj["path"], Path(t["worktree"]), t["branch"])
        summ = (t["summary"] or "")[:300].replace("\n", " ")
        mem = (proj.get("memory") or "").rstrip()
        stamp = __import__("time").strftime("%Y-%m-%d")
        self.db.update("projects", proj["id"], memory=f"{mem}\n- [{stamp}] 작업 병합: {t['title']} — {summ}".strip())
        self.log(tid, "info", "병합 완료")
        self._set(tid, status="merged")

    async def discard(self, tid):
        t = self.task(tid)
        if t["status"] in ACTIVE:
            raise ValueError("실행 중인 작업은 먼저 취소하세요.")
        if t["status"] in ("merged", "discarded"):
            raise ValueError("이미 종료된 작업입니다.")
        proj = self._project(t)
        await gitops.remove_worktree(proj["path"], Path(t["worktree"]), t["branch"])
        self.log(tid, "info", "폐기됨(원본 프로젝트는 변경되지 않음)")
        self._set(tid, status="discarded")

    async def diff(self, tid) -> dict:
        t = self.task(tid)
        wt = Path(t["worktree"] or "")
        if not wt.exists():
            return {"stat": "", "diff": "", "files": []}
        base = t["base_commit"]
        if t["status"] == "review":
            await gitops.commit_all(wt, f"Jarvis: {t['title']}")
        return {"stat": await gitops.diff_stat(wt, base), "diff": await gitops.diff(wt, base),
                "files": await gitops.changed_files(wt, base)}

    # ---------- internals
    def _need(self, tid, status):
        t = self.task(tid)
        if not t:
            raise ValueError("작업을 찾을 수 없습니다.")
        if t["status"] != status:
            raise ValueError(f"현재 상태({t['status']})에서는 할 수 없는 동작입니다.")
        if tid in self.running:
            raise ValueError("이미 실행 중입니다.")
        return t

    def _project(self, t):
        return self.db.one("SELECT * FROM projects WHERE id=?", (t["project_id"],))

    def _events(self, tid):
        def cb(kind, text):
            self.log(tid, kind, text)
        return cb

    async def _ensure_worktree(self, t, proj):
        wt = Path(t["worktree"])
        if wt.exists():
            # 다른 프로젝트/이전 설치에서 남은 폴더를 재사용하지 않도록 소속 확인
            mine = (await gitops.git(proj["path"], "rev-parse", "--git-common-dir")).strip()
            theirs = (await gitops.git(wt, "rev-parse", "--git-common-dir", check=False)).strip()
            same = theirs and os.path.realpath(os.path.join(proj["path"], mine)) == os.path.realpath(os.path.join(str(wt), theirs))
            if not same:
                raise RuntimeError(f"작업 폴더가 이 프로젝트의 것이 아닙니다(이전 설치 잔여물?): {wt} — 폴더를 지운 뒤 다시 시도하세요.")
            return wt
        await gitops.git(proj["path"], "worktree", "prune", check=False)
        if await _branch_exists(proj["path"], t["branch"]):
            await gitops.git(proj["path"], "worktree", "add", str(wt), t["branch"])
        else:
            await gitops.worktree_add(proj["path"], wt, t["branch"], t["base_commit"])
        linked = gitops.link_deps(proj["path"], wt)
        if linked:
            self.log(t["id"], "info", "원본의 의존성 폴더를 연결해 테스트 가능: " + ", ".join(linked) + " (공유되므로 설치/삭제 금지)")
        return wt

    def _prefix(self, t, proj):
        mem = proj.get("memory") or ""
        note = (f"[작업 위치] 현재 폴더가 프로젝트 '{proj['name']}' 의 격리된 작업 사본입니다. 모든 경로는 이 폴더 기준 상대 경로로 다루세요"
                f"(원본 {proj['path']} 은 직접 건드리지 않음).\n\n")
        return note + (f"[프로젝트 기억]\n{mem}\n\n" if mem else "") + "[승인된 작업 명세]\n" + spec_text(t["spec"])

    async def _plan_phase(self, tid, proj, feedback):
        try:
            await self._acquire(tid, proj)
            try:
                t = self.task(tid)
                self._set(tid, status="planning", error="")
                wt = await self._ensure_worktree(t, proj)
                self.log(tid, "info", "계획 수립 중(읽기 전용) …")
                prompt = (self._prefix(t, proj) + "\n\n위 명세를 구현하기 위해 코드베이스를 조사하고, 수정할 파일·단계·위험·검증 방법을 담은 "
                          "구체적인 구현 계획을 세우세요. 파일을 수정하지 마세요. 마지막에 ExitPlanMode로 계획을 제출하세요.")
                if feedback:
                    prompt += f"\n\n[이전 계획]\n{t['plan']}\n\n[사용자 피드백 — 반영해서 계획을 다시 세우세요]\n{feedback}"
                s = self.db.settings()
                r: AgentResult = await self.agent.run(cwd=wt, model=t["model"], effort=t["effort"], prompt=prompt,
                                                      mode="plan", max_turns=min(s["max_turns"], 30), on_event=self._events(tid))
                if r.error:
                    raise RuntimeError(r.error)
                self._set(tid, plan=r.plan or r.text, cost=t["cost"] + r.cost)
                if t["require_plan"]:
                    self._set(tid, status="plan_review")
                    self.log(tid, "info", "계획 완성 — 승인을 기다립니다.")
                else:
                    await self._exec_phase_inner(tid, proj, "계획대로 구현하세요.")
            finally:
                self._lock(proj["id"]).release()
        except asyncio.CancelledError:
            self._on_cancel(tid)
        except Exception as e:  # noqa: BLE001
            self._set(tid, status="failed", error=str(e)[:500])
            self.log(tid, "error", str(e)[:500])

    async def _baseline(self, t, proj, test_cmd) -> tuple[bool, str]:
        """작업을 시작하기 전 상태(base_commit)에서 검증 명령을 돌려 본다."""
        tmp = Path(t["worktree"]).with_name(f"task-{t['id']}-base")
        try:
            await gitops.git(proj["path"], "worktree", "prune", check=False)
            await gitops.git(proj["path"], "worktree", "add", "--detach", str(tmp), t["base_commit"])
            gitops.link_deps(proj["path"], tmp)
            return await _run_test(test_cmd, tmp)
        except Exception as e:  # noqa: BLE001 — 확인을 못 하면 '원래는 통과'로 보고 평소대로 진행
            self.log(t["id"], "warn", f"작업 전 상태 검증을 확인하지 못함: {str(e)[:200]}")
            return True, ""
        finally:
            await gitops.remove_worktree(proj["path"], tmp, "", delete_branch=False)

    async def _acquire(self, tid, proj):
        lock = self._lock(proj["id"])
        if lock.locked():
            others = self.db.q("SELECT id,title FROM tasks WHERE project_id=? AND id!=? AND status IN ('planning','executing','verifying')", (proj["id"], tid))
            self.log(tid, "info", "같은 프로젝트의 앞선 작업이 끝나길 기다리는 중: " + (", ".join(f"#{o['id']} {o['title']}" for o in others) or "(확인 중)"))
        await lock.acquire()

    async def _exec_phase(self, tid, proj, instruction):
        try:
            await self._acquire(tid, proj)
            try:
                await self._exec_phase_inner(tid, proj, instruction)
            finally:
                self._lock(proj["id"]).release()
        except asyncio.CancelledError:
            self._on_cancel(tid)

    async def _exec_phase_inner(self, tid, proj, instruction):
        try:
            t = self.task(tid)
            s = self.db.settings()
            self._set(tid, status="executing", error="")
            wt = await self._ensure_worktree(t, proj)
            plan = f"\n\n[승인된 계획]\n{t['plan']}" if t["plan"] else ""
            prompt = f"{self._prefix(t, proj)}{plan}\n\n[지시]\n{instruction}\n\n끝나면 변경 내용·검증 결과·확인이 필요한 점을 요약 보고하세요."
            cost = t["cost"]
            res = AgentResult()
            base = None  # 작업 전 상태에서의 검증 결과(검증이 실패했을 때만 확인)
            for rnd in range(s["fix_rounds"] + 1):
                self.log(tid, "info", "구현 중 …" if rnd == 0 else f"검증 실패 수정 라운드 {rnd}/{s['fix_rounds']} …")
                res = await self.agent.run(cwd=wt, model=t["model"], effort=t["effort"], prompt=prompt, mode="exec",
                                           max_turns=s["max_turns"], on_event=self._events(tid))
                cost += res.cost
                if res.error:
                    raise RuntimeError(res.error)
                await gitops.commit_all(wt, f"Jarvis: {t['title']}")
                test_cmd = (t["spec"].get("test_command") or self._project(t).get("test_command") or "").strip()
                test_cmd = localize({"test_command": test_cmd}, proj["path"])["test_command"]  # 원본이 아닌 작업 사본에서 검증
                if not test_cmd:
                    self._set(tid, test_result="(검증 명령 없음)")
                    break
                self._set(tid, status="verifying")
                ok, out = await _run_test(test_cmd, wt)
                self._set(tid, test_result=f"{'통과' if ok else '실패'}: {test_cmd}\n{out[-4000:]}")
                self.log(tid, "info" if ok else "warn", f"검증 {'통과' if ok else '실패'}: {test_cmd}")
                if ok:
                    break
                # 이 작업 때문에 깨진 것인지, 원래부터 실패하던 것인지 구분한다(원래 실패는 이 작업이 손대면 안 됨)
                if base is None:
                    base = await self._baseline(t, proj, test_cmd)
                old, now = failures(base[1]), failures(out)
                if not base[0] and old and now and now <= old:
                    names = ", ".join(sorted(now)[:8])
                    self._set(tid, test_result=f"기존 실패만 남음: {test_cmd}\n작업 전부터 실패하던 테스트 {len(now)}개({names})만 실패하고, "
                                               f"이 작업으로 새로 깨진 것은 없습니다. (이 테스트들은 작업 범위가 아니라 고치지 않았습니다)\n{out[-3500:]}")
                    self.log(tid, "warn", f"작업 전부터 실패하던 테스트만 남음: {names}")
                    break
                self._set(tid, status="executing")
                pre = ""
                if not base[0]:
                    pre = ("\n\n[주의] 이 검증 명령은 작업을 시작하기 전에도 실패하고 있었습니다"
                           + (f" (원래 실패: {', '.join(sorted(old)[:12])})" if old else "") + ". 원래부터 실패하던 것은 이 작업의 범위가 아니므로 "
                           "고치지 말고, 이 작업 때문에 새로 생긴 실패만 고치세요. 새로 생긴 실패가 없으면 아무것도 바꾸지 말고 그렇게 보고하세요."
                           f"\n\n작업 전 출력:\n{base[1][-1500:]}")
                prompt = (f"{self._prefix(t, proj)}{plan}\n\n[지시]\n위 명세대로 구현한 뒤 검증 명령 `{test_cmd}` 이 실패했습니다. 원인을 찾아 "
                          "명세의 범위 안에서만 수정하세요. 범위 밖의 코드나 '하지 말 것'에 적힌 부분을 고쳐서 통과시키지 마세요. "
                          "범위 안에서 해결할 수 없으면 고치지 말고 이유를 보고하세요." + pre + f"\n\n검증 출력:\n{out[-4000:]}"
                          "\n\n끝나면 변경 내용·검증 결과·확인이 필요한 점을 요약 보고하세요.")
            summary = res.text or "(에이전트 요약 없음)"
            if res.denied:
                summary += "\n\n[차단된 시도]\n" + "\n".join(res.denied[:10])
            self._set(tid, status="review", summary=summary, cost=cost)
            self.log(tid, "info", "구현 완료 — diff 검토를 기다립니다.")
            t2 = self.task(tid)
            if t2["auto_merge"] and (t2["test_result"] or "").startswith("통과"):
                self.log(tid, "info", "완전 자동 모드: 검증 통과 → 자동 병합")
                try:
                    await self._merge_inner(tid, t2)
                except Exception as e:  # noqa: BLE001
                    self.log(tid, "warn", f"자동 병합 실패, 검토 대기로 유지: {e}")
        except asyncio.CancelledError:
            self._on_cancel(tid)
        except Exception as e:  # noqa: BLE001
            self._set(tid, status="failed", error=str(e)[:500])
            self.log(tid, "error", str(e)[:500])


FAIL_PATTERNS = [re.compile(p, re.M) for p in (
    r"^(?:FAILED|ERROR)\s+(\S+)",                 # pytest
    r"^(?:FAIL|ERROR):\s+(\S+(?:\s+\(\S+\))?)",   # unittest
    r"^--- FAIL:\s+(\S+)",                        # go test
    r"^test (\S+) \.\.\. FAILED",                 # cargo test
    r"^\s*(?:✕|×|✗)\s+(.+?)(?:\s+\(\d+\s*m?s\))?\s*$",  # jest / vitest / mocha
    r"^\s*(?:Failed|실패)\s+(\S+)\s+\[",          # dotnet test
)]


def failures(out: str) -> set[str]:
    """테스트 출력에서 실패한 테스트 이름들(프레임워크별 흔한 형식). 못 알아보면 빈 집합."""
    found: set[str] = set()
    for p in FAIL_PATTERNS:
        found.update(m.strip() for m in p.findall(out or ""))
    return found


def localize(spec: dict, project_path: str) -> dict:
    """명세 안의 프로젝트 절대 경로를 상대 경로로 바꾼다(작업은 원본이 아니라 작업 사본에서 하므로).
    'cd <원본> && pytest' 같은 검증 명령이 원본에서 도는 일도 막는다."""
    import re
    root = str(project_path).rstrip("\\/")
    variants = sorted({root, root.replace("\\", "/"), root.replace("/", "\\")}, key=len, reverse=True)

    def fix(s: str) -> str:
        for v in variants:
            s = re.sub(re.escape(v) + r"[\\/]+(?=[^\s\\/\"'])", "", s, flags=re.I if os.name == "nt" or ":" in v else 0)
            s = re.sub(re.escape(v) + r"[\\/]*", ".", s, flags=re.I if os.name == "nt" or ":" in v else 0)
        return s

    out = {}
    for k, v in spec.items():
        if isinstance(v, str):
            out[k] = fix(v)
        elif isinstance(v, list):
            out[k] = [fix(x) if isinstance(x, str) else x for x in v]
        else:
            out[k] = v
    tc = out.get("test_command") or ""
    out["test_command"] = re.sub(r"^\s*(cd|Set-Location|sl|pushd)\s+(/d\s+)?[\"']?\.[\"']?\s*(&&|;)\s*", "", tc, flags=re.I)
    return out


async def _branch_exists(path, branch) -> bool:
    return bool((await gitops.git(path, "branch", "--list", branch, check=False)).strip())


async def _run_test(cmd: str, cwd) -> tuple[bool, str]:
    try:
        p = await asyncio.create_subprocess_shell(cmd, cwd=str(cwd), stdout=asyncio.subprocess.PIPE,
                                                  stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(p.communicate(), timeout=900)
        return p.returncode == 0, out.decode(errors="replace")
    except asyncio.TimeoutError:
        p.kill()
        return False, "시간 초과(15분)"
