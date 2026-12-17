"""자동 업데이트: GitHub의 최신 코드를 내려받아 jarvis/ 폴더를 교체하고, 종료코드 75로 재시작을 요청한다.
(Jarvis.bat / jarvis.sh 가 종료코드 75를 받으면 다시 실행한다.) 사용자 데이터(~/.jarvis)는 건드리지 않는다."""
import io
import json
import subprocess
import sys
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

REPO = "sangho2706/sangho"
BRANCH = "claude/determined-mayer-itayzm"
APP_DIR = Path(__file__).resolve().parent.parent
VERSION_FILE = APP_DIR / ".jarvis_sha"
RESTART_CODE = 75
ALLOWED = ("jarvis/", "requirements.txt", "JARVIS.md")


def _get(url: str, accept: str | None = None, timeout=15) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "jarvis-updater", **({"Accept": accept} if accept else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def local_sha() -> str:
    try:
        return VERSION_FILE.read_text().strip()
    except OSError:
        return ""


def remote_sha() -> str:
    url = f"https://api.github.com/repos/{REPO}/commits/{urllib.parse.quote(BRANCH, safe='')}"
    return _get(url, "application/vnd.github.sha").decode().strip()


def is_dev_checkout() -> bool:
    return (APP_DIR / ".git").exists()  # git clone 으로 받은 개발용 폴더는 건드리지 않음


def check() -> dict:
    cur, new = local_sha(), remote_sha()
    return {"current": cur[:7] or "알 수 없음", "latest": new[:7], "available": bool(new) and new != cur, "dev": is_dev_checkout(),
            "note": NOTE}


def apply_zip(data: bytes, app_dir: Path = APP_DIR) -> bool:
    """zip(저장소 전체)에서 허용된 경로만 app_dir 에 덮어쓴다. requirements 가 바뀌면 True."""
    app_dir = Path(app_dir).resolve()
    req_changed = False
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        root = names[0].split("/", 1)[0] + "/"
        for n in names:
            rel = n[len(root):]
            if not rel or rel.endswith("/") or not rel.startswith(ALLOWED) or "__pycache__" in rel:
                continue
            dest = (app_dir / rel).resolve()
            if app_dir not in dest.parents:  # 경로 이탈 방지
                continue
            content = z.read(n)
            if rel == "requirements.txt" and (not dest.exists() or dest.read_bytes() != content):
                req_changed = True
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
    return req_changed


NOTE = ""  # 마지막 업데이트 관련 안내(충돌 등)


def update() -> bool:
    """새 버전이 있으면 적용하고 True. 실패/최신이면 False.
    Git 이 있으면 ~/.jarvis/self 저장소에 GitHub 최신을 병합해 반영(Jarvis 로 직접 고친 내용 유지), 없으면 zip 으로 교체."""
    global NOTE
    if is_dev_checkout():
        return False
    from . import selfdev
    if selfdev.available():
        try:
            r = selfdev.sync_upstream()
            NOTE = r["conflict"]
            if r["conflict"]:
                print(f"[Jarvis] {r['conflict']}", flush=True)
                return False
            if r["remote"] and r["remote"] != local_sha():
                selfdev.deploy()
                VERSION_FILE.write_text(r["remote"])
                return True
            return False
        except Exception as e:  # noqa: BLE001 - git 경로가 실패하면 zip 방식으로
            print(f"[Jarvis] git 업데이트 실패, zip 방식으로 시도: {e}", flush=True)
    new = remote_sha()
    if not new or new == local_sha():
        return False
    data = _get(f"https://codeload.github.com/{REPO}/zip/{new}", timeout=60)
    if apply_zip(data):
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(APP_DIR / "requirements.txt")], check=False)
    VERSION_FILE.write_text(new)
    return True


def auto() -> bool:
    """시작 시 호출. 어떤 오류도 조용히 무시(오프라인이어도 정상 실행)."""
    try:
        if update():
            print("[Jarvis] 새 버전으로 업데이트했습니다. 다시 시작합니다...", flush=True)
            return True
    except Exception as e:  # noqa: BLE001
        print(f"[Jarvis] 업데이트 확인 건너뜀: {e}", flush=True)
    return False
