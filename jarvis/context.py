"""프로젝트 이해용 컨텍스트(트리·핵심파일·기억·최근작업) 생성."""
import asyncio
import os
from pathlib import Path

IGNORE = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".idea", ".vscode",
          ".next", "target", "bin", "obj", ".pytest_cache", ".mypy_cache", ".jarvis-worktrees"}
KEY_FILES = ["README.md", "README.txt", "README", "CLAUDE.md", "package.json", "pyproject.toml",
             "requirements.txt", "Cargo.toml", "go.mod", "pom.xml"]


def tree(root: Path, depth=3, limit=250) -> str:
    lines: list[str] = []

    def walk(d: Path, level: int):
        if len(lines) >= limit:
            return
        try:
            entries = sorted(d.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        except OSError:
            return
        for e in entries:
            if e.name in IGNORE or e.name.startswith(".") and e.name not in (".github",):
                continue
            lines.append("  " * level + e.name + ("/" if e.is_dir() else ""))
            if len(lines) >= limit:
                lines.append("  ... (생략)")
                return
            if e.is_dir() and level + 1 < depth:
                walk(e, level + 1)

    walk(root, 0)
    return "\n".join(lines)


def key_files(root: Path, each=2500) -> str:
    out = []
    for n in KEY_FILES:
        f = root / n
        if f.is_file():
            try:
                out.append(f"### {n}\n{f.read_text(errors='replace')[:each]}")
            except OSError:
                pass
    return "\n\n".join(out)


async def build(project: dict, recent_tasks: list[dict], branch: str = "") -> str:
    root = Path(project["path"])
    t, k = await asyncio.gather(asyncio.to_thread(tree, root), asyncio.to_thread(key_files, root))
    rec = "\n".join(f"- [{x['status']}] {x['title']}: {(x.get('summary') or '')[:200]}" for x in recent_tasks[:6]) or "(없음)"
    return (f"# 프로젝트: {project['name']}\n경로: {root}\n브랜치: {branch}\n\n"
            f"## 프로젝트 기억(사용자/Jarvis가 정리한 내용)\n{project.get('memory') or '(아직 없음)'}\n\n"
            f"## 파일 구조\n{t}\n\n## 핵심 파일\n{k or '(없음)'}\n\n## 최근 작업\n{rec}")
