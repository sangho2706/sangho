"""git 작업. 모든 수정은 별도 worktree/브랜치에서만 이루어진다."""
import asyncio
import os
import re
import shutil
from pathlib import Path

IDENT = ["-c", "user.name=Jarvis", "-c", "user.email=jarvis@local"]


class GitError(Exception):
    pass


async def git(cwd, *args, check=True, ident=False) -> str:
    cmd = ["git", *(IDENT if ident else []), *args]
    p = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(cwd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await p.communicate()
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)} 실패: {err.decode(errors='replace').strip()}")
    return out.decode(errors="replace")


async def is_repo(path) -> bool:
    if not Path(path).is_dir():
        return False
    r = await git(path, "rev-parse", "--is-inside-work-tree", check=False)
    return r.strip() == "true"


async def has_commits(path) -> bool:
    return bool((await git(path, "rev-parse", "--verify", "-q", "HEAD", check=False)).strip())


async def ready(path) -> bool:
    return await is_repo(path) and await has_commits(path)


async def current_branch(path) -> str:
    return (await git(path, "rev-parse", "--abbrev-ref", "HEAD")).strip()


async def head(path) -> str:
    return (await git(path, "rev-parse", "HEAD")).strip()


async def is_clean(path) -> bool:
    return not (await git(path, "status", "--porcelain")).strip()


DEFAULT_GITIGNORE = """# Jarvis 기본 제외 목록(빌드 결과물/의존성/캐시)
node_modules/
__pycache__/
*.pyc
.venv/
venv/
env/
bin/
obj/
build/
dist/
.vs/
.idea/
*.log
*.tmp
.DS_Store
Thumbs.db
.env
"""
BIG_FILE = 50 * 1024 * 1024


def _big_files(root: Path, limit=2000) -> list[str]:
    """50MB 넘는 파일(동영상·설치파일 등)은 스냅샷에서 제외해 저장소가 비대해지는 것을 막는다."""
    out, n = [], 0
    skip = {".git", "node_modules", ".venv", "venv", "__pycache__"}
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d not in skip]
        for f in fn:
            n += 1
            if n > 200_000:
                return out
            fp = Path(dp) / f
            try:
                if fp.stat().st_size > BIG_FILE:
                    out.append(fp.relative_to(root).as_posix())
            except OSError:
                pass
            if len(out) >= limit:
                return out
    return out


async def init_repo(path):
    """git이 없거나 커밋이 없는 폴더를 초기화하고 현재 상태를 첫 커밋으로 남긴다.
    .gitignore 가 없으면 빌드 결과물/의존성 제외 목록을 만들고, 50MB 넘는 파일은 제외한다."""
    p = Path(path)
    if not await is_repo(p):
        await git(p, "init")
    if not await has_commits(p):
        gi = p / ".gitignore"
        if not gi.exists():
            gi.write_text(DEFAULT_GITIGNORE, encoding="utf-8")
        big = await asyncio.to_thread(_big_files, p)
        if big:
            ex = p / ".git" / "info" / "exclude"
            ex.parent.mkdir(parents=True, exist_ok=True)
            with ex.open("a", encoding="utf-8") as fh:
                fh.write("\n# Jarvis: 50MB 초과 파일 제외\n" + "\n".join("/" + b for b in big) + "\n")
        await git(p, "add", "-A")
        await git(p, "commit", "--allow-empty", "-m", "Jarvis: 초기 스냅샷", ident=True)


async def worktree_add(project, wt: Path, branch: str, base_commit: str):
    wt.parent.mkdir(parents=True, exist_ok=True)
    await git(project, "worktree", "add", "-b", branch, str(wt), base_commit)


async def commit_all(wt, message: str) -> bool:
    await git(wt, "add", "-A")
    merging = bool((await git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False)).strip())  # 합치는 중이면 변경이 없어도 마무리
    if not merging and not (await git(wt, "status", "--porcelain")).strip():
        return False
    await git(wt, "commit", "-m", message, ident=True)
    return True


def has_conflict_markers(path) -> bool:
    try:
        txt = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(re.search(r"^(<{7} |>{7} |={7}$)", txt, re.M))


async def diff_stat(wt, base) -> str:
    return await git(wt, "diff", "--stat", base, "HEAD")


async def diff(wt, base, limit=300_000) -> str:
    d = await git(wt, "diff", base, "HEAD")
    return d if len(d) <= limit else d[:limit] + "\n... (diff가 너무 길어 잘렸습니다)"


async def changed_files(wt, base) -> list[str]:
    return [l for l in (await git(wt, "diff", "--name-only", base, "HEAD")).splitlines() if l]


def _porcelain_paths(out: str) -> set[str]:
    paths = set()
    for line in out.splitlines():
        if len(line) < 4:
            continue
        p = line[3:]
        if " -> " in p:
            a, b = p.split(" -> ", 1)
            paths.update({a.strip('"'), b.strip('"')})
        else:
            paths.add(p.strip('"'))
    return paths


async def merge(project, branch: str, message: str, base: str | None = None):
    """병합. 원본에 커밋 안 된 변경이 있어도, 이번 작업이 바꾼 파일과 겹치지 않으면 병합한다(사용자 작업 보존)."""
    dirty = _porcelain_paths(await git(project, "status", "--porcelain", "--untracked-files=all"))
    if dirty:
        changed = set((await git(project, "diff", "--name-only", base or "HEAD", branch)).split()) if base else set()
        if not base:
            raise GitError("프로젝트 폴더에 커밋되지 않은 변경이 있습니다. 먼저 커밋/정리한 뒤 병합하세요.")
        both = sorted(dirty & changed)
        if both:
            raise GitError("작업이 바꾼 파일을 원본에서도 수정 중이라 병합하지 않았습니다(원본 보호): " + ", ".join(both[:10]) +
                           " — 그 파일을 저장/커밋하거나 되돌린 뒤 다시 병합하세요.")
    try:
        await git(project, "merge", "--no-ff", "-m", message, branch, ident=True)
    except GitError as e:
        await git(project, "merge", "--abort", check=False)
        raise GitError(f"병합 충돌로 중단했습니다(원본은 변경되지 않음): {e}")


DEP_DIRS = ("node_modules", ".venv", "venv")


def link_deps(project, wt: Path) -> list[str]:
    """원본의 의존성 폴더(node_modules/.venv)를 작업 폴더에 연결해 테스트를 바로 돌릴 수 있게 한다(복사하지 않음)."""
    linked = []
    for name in DEP_DIRS:
        src, dst = Path(project) / name, Path(wt) / name
        if not src.is_dir() or dst.exists() or dst.is_symlink():
            continue
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(src), str(dst))  # 관리자 권한 불필요
            else:
                os.symlink(src, dst, target_is_directory=True)
            linked.append(name)
        except OSError:
            continue
    if linked:  # 연결 자체가 커밋되지 않도록 제외 목록에 추가
        ex = Path(project) / ".git" / "info" / "exclude"
        try:
            cur = ex.read_text(encoding="utf-8") if ex.exists() else ""
            add = [f"/{n}" for n in DEP_DIRS if f"/{n}" not in cur.split()]
            if add:
                ex.parent.mkdir(parents=True, exist_ok=True)
                ex.write_text(cur + ("\n" if cur and not cur.endswith("\n") else "") + "\n".join(add) + "\n", encoding="utf-8")
        except OSError:
            pass
    return linked


def unlink_deps(wt: Path):
    for name in DEP_DIRS:
        d = Path(wt) / name
        try:
            if d.is_symlink():
                os.unlink(d)
            elif _is_junction(d):
                os.rmdir(d)  # junction 은 rmdir 로 연결만 제거됨
        except OSError:
            pass


async def remove_worktree(project, wt: Path, branch: str, delete_branch=True):
    unlink_deps(wt)  # 반드시 먼저: 연결만 끊어 원본 의존성 폴더가 지워지지 않게 한다
    await git(project, "worktree", "remove", "--force", str(wt), check=False)
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    await git(project, "worktree", "prune", check=False)
    if delete_branch:
        await git(project, "branch", "-D", branch, check=False)


def _is_junction(p: Path) -> bool:
    try:
        return bool(getattr(os.path, "isjunction", lambda _: False)(p))
    except OSError:
        return False
