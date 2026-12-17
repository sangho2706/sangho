"""Jarvis 가 자기 자신을 고치는 길.
~/.jarvis/self 에 Jarvis 소스(GitHub 저장소)를 git 으로 받아 두고, 일반 프로젝트처럼 작업(격리 브랜치→테스트→병합)한다.
병합되면 설치 폴더에 반영하고 재시작한다. 자동 업데이트는 이 저장소에 GitHub 최신을 git 병합하므로
사용자가 Jarvis 로 고친 내용과 개발자 업데이트가 함께 유지된다(같은 줄을 둘 다 고쳐 충돌하면 업데이트를 건너뛰고 알린다)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from .config import HOME
from .updater import ALLOWED, APP_DIR, BRANCH, REPO

SELF = HOME / "self"
NAME = "Jarvis 앱 (자기 자신)"
IDENT = ["-c", "user.name=Jarvis", "-c", "user.email=jarvis@localhost"]
NOTE = ("Jarvis 앱 소스입니다. 구조: jarvis/server.py(API·대화 흐름·Jarvis 도구), jarvis/assistant.py(자비스 에이전트 지시문/권한), "
        "jarvis/web/app.js·style.css·index.html(화면, 휴대폰 PWA 포함), jarvis/tasks.py(작업 실행), jarvis/guard.py·pc.py(안전장치), "
        "jarvis/sessions.py(Claude 작업 항목 읽기), tests/test_jarvis.py(테스트). android/ 는 APK 껍데기(GitHub 빌드)라 PC에서 반영 안 됨. "
        "변경 시 tests 에 테스트를 추가하세요. 병합하면 설치 폴더에 반영되고 Jarvis 가 재시작됩니다.")


def test_command() -> str:
    return f'"{sys.executable}" -m pytest -q -x tests'


def _git(*args, cwd=SELF, check=True, timeout=180) -> str:
    r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])} 실패: {(r.stderr or r.stdout).strip()[:400]}")
    return r.stdout


def available() -> bool:
    return shutil.which("git") is not None


def ready() -> bool:
    return (SELF / ".git").is_dir()


def ensure_clone() -> Path:
    """소스 저장소를 준비(없으면 GitHub 에서 받음 — 공개 저장소라 로그인 불필요)."""
    if not available():
        raise RuntimeError("PC에 Git이 없습니다. Jarvis.bat 을 다시 실행하면 자동 설치됩니다.")
    if not ready():
        if SELF.exists():
            shutil.rmtree(SELF, ignore_errors=True)
        SELF.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "--branch", BRANCH, "--single-branch", f"https://github.com/{REPO}.git", str(SELF), cwd=SELF.parent, timeout=600)
    return SELF


def sync_upstream() -> dict:
    """GitHub 최신을 로컬 소스에 병합. {'changed': bool, 'remote': sha, 'conflict': str}"""
    ensure_clone()
    if _git("status", "--porcelain", "--untracked-files=no").strip():
        return {"changed": False, "remote": "", "conflict": "Jarvis 소스에 커밋되지 않은 변경이 있어 업데이트를 건너뜀"}
    if _git("rev-parse", "--abbrev-ref", "HEAD").strip() != BRANCH:
        _git("checkout", BRANCH)
    _git("fetch", "origin", BRANCH, timeout=300)
    remote = _git("rev-parse", "FETCH_HEAD").strip()
    if subprocess.run(["git", "merge-base", "--is-ancestor", remote, "HEAD"], cwd=SELF).returncode == 0:
        return {"changed": False, "remote": remote, "conflict": ""}
    r = subprocess.run(["git", *IDENT, "merge", "--no-edit", remote], cwd=SELF, capture_output=True, text=True)
    if r.returncode != 0:
        _git("merge", "--abort", check=False)
        return {"changed": False, "remote": remote,
                "conflict": "Jarvis 로 고친 부분과 새 업데이트가 같은 곳을 바꿔 자동 병합하지 못했습니다(내 수정은 그대로 유지)."}
    return {"changed": True, "remote": remote, "conflict": ""}


def deploy(src: Path = SELF, app_dir: Path = APP_DIR) -> bool:
    """소스의 허용된 파일을 설치 폴더에 반영. requirements 가 바뀌면 True."""
    src, app_dir = Path(src), Path(app_dir)
    req_changed = False
    for rel in ALLOWED:
        s = src / rel
        if rel.endswith("/"):
            if not s.is_dir():
                continue
            for f in s.rglob("*"):
                if f.is_dir() or "__pycache__" in f.parts:
                    continue
                d = app_dir / f.relative_to(src)
                if not d.exists() or d.read_bytes() != f.read_bytes():
                    d.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, d)
            # 소스에서 지운 파일은 설치 폴더에서도 지움(.py/.js/.css/.html 만)
            for d in (app_dir / rel).rglob("*"):
                if d.is_file() and "__pycache__" not in d.parts and d.suffix in (".py", ".js", ".css", ".html") \
                        and not (src / d.relative_to(app_dir)).exists():
                    d.unlink()
        elif s.is_file():
            d = app_dir / rel
            if not d.exists() or d.read_bytes() != s.read_bytes():
                req_changed |= rel == "requirements.txt"
                shutil.copy2(s, d)
    if req_changed:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(app_dir / "requirements.txt")], check=False)
    return req_changed


def is_self(path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(str(path))) == os.path.normcase(os.path.realpath(str(SELF)))
    except OSError:
        return False
