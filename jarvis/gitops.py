"""git 작업. 모든 수정은 별도 worktree/브랜치에서만 이루어진다."""
import asyncio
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


async def init_repo(path):
    """git이 없거나 커밋이 없는 폴더를 초기화하고 현재 상태를 첫 커밋으로 남긴다."""
    p = Path(path)
    if not await is_repo(p):
        await git(p, "init")
    if not await has_commits(p):
        await git(p, "add", "-A")
        await git(p, "commit", "--allow-empty", "-m", "Jarvis: 초기 스냅샷", ident=True)


async def worktree_add(project, wt: Path, branch: str, base_commit: str):
    wt.parent.mkdir(parents=True, exist_ok=True)
    await git(project, "worktree", "add", "-b", branch, str(wt), base_commit)


async def commit_all(wt, message: str) -> bool:
    await git(wt, "add", "-A")
    if not (await git(wt, "status", "--porcelain")).strip():
        return False
    await git(wt, "commit", "-m", message, ident=True)
    return True


async def diff_stat(wt, base) -> str:
    return await git(wt, "diff", "--stat", base, "HEAD")


async def diff(wt, base, limit=300_000) -> str:
    d = await git(wt, "diff", base, "HEAD")
    return d if len(d) <= limit else d[:limit] + "\n... (diff가 너무 길어 잘렸습니다)"


async def changed_files(wt, base) -> list[str]:
    return [l for l in (await git(wt, "diff", "--name-only", base, "HEAD")).splitlines() if l]


async def merge(project, branch: str, message: str):
    if not await is_clean(project):
        raise GitError("프로젝트 폴더에 커밋되지 않은 변경이 있습니다. 먼저 커밋/정리한 뒤 병합하세요.")
    try:
        await git(project, "merge", "--no-ff", "-m", message, branch, ident=True)
    except GitError as e:
        await git(project, "merge", "--abort", check=False)
        raise GitError(f"병합 충돌로 중단했습니다(원본은 변경되지 않음): {e}")


async def remove_worktree(project, wt: Path, branch: str, delete_branch=True):
    await git(project, "worktree", "remove", "--force", str(wt), check=False)
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    await git(project, "worktree", "prune", check=False)
    if delete_branch:
        await git(project, "branch", "-D", branch, check=False)
