"""Copy the client repo into TestPulse's workspace and keep its knowledge base up to date."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from testpulse.config import Settings
from testpulse.kb.knowledge_base import KnowledgeBase
from testpulse.kb.rag.embedder import embedding_signature

# VCS data, virtualenvs, caches, local databases, secrets and TestPulse's own files
_IGNORE_PATTERNS = (
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".testpulse", "*.db", "*.sqlite", "*.sqlite3", "*.pyc",
    ".env", ".env.*",
)
_IGNORE = shutil.ignore_patterns(*_IGNORE_PATTERNS)


class ClientRepoError(RuntimeError):
    pass


def assert_outside_repo(repo_path: Path, destination: Path) -> None:
    """The client repo is read-only: nothing TestPulse writes may live inside it."""
    if Path(destination).resolve().is_relative_to(Path(repo_path).resolve()):
        raise ClientRepoError(
            f"{destination} is inside the client repository {repo_path}. Point "
            "TESTPULSE_WORKSPACE_DIR somewhere outside it.")


def _git_files(repo: Path) -> list[str] | None:
    """The files git would keep: tracked plus untracked ones that are not ignored, relative to
    `repo`. None when `repo` is not inside a git work tree (or git is missing)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return [p for p in proc.stdout.decode("utf-8", errors="replace").split("\0") if p]


def _ignored(rel: str) -> bool:
    parts = rel.split("/")
    return any(_IGNORE(str(i), [part]) for i, part in enumerate(parts))


def create_snapshot(repo_path: Path, dest: Path) -> Path:
    """Copy the repo. In a git work tree only the files git keeps are copied, so ignored
    secrets, build output and local data never reach the knowledge base or a model."""
    source = Path(repo_path).resolve()
    if not source.is_dir():
        raise ClientRepoError(f"repository not found: {source}")
    assert_outside_repo(source, dest)
    files = _git_files(source)
    if files is None:
        shutil.copytree(source, dest, dirs_exist_ok=True, ignore=_IGNORE)
        return Path(dest)
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for rel in files:
        origin = source / rel
        if _ignored(rel) or not origin.exists():  # deleted in the work tree
            continue
        target = dest / rel
        if origin.is_dir():  # a submodule
            shutil.copytree(origin, target, dirs_exist_ok=True, ignore=_IGNORE)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(origin, target)
    return dest


def _file_hashes(repo: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for folder, dirs, files in os.walk(repo):
        root = Path(folder)
        skipped = _IGNORE(folder, [*dirs, *files])
        dirs[:] = sorted(d for d in dirs if d not in skipped)
        for name in sorted(set(files) - skipped):
            path = root / name
            hashes[path.relative_to(repo).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _kb_code_version() -> str:
    """Hash of TestPulse's own knowledge-base code: a change there must rebuild every graph."""
    kb_dir = Path(__file__).resolve().parents[1] / "kb"
    digest = hashlib.sha256()
    for path in sorted(kb_dir.rglob("*.py")):
        digest.update(path.relative_to(kb_dir).as_posix().encode() + path.read_bytes())
    return digest.hexdigest()[:16]


def sync_knowledge_base(
    repo_path: Path,
    settings: Settings,
    *,
    embedder_fn: Callable[[list[str]], list[list[float]]] | None = None,
    query_embedder_fn: Callable[[str], list[float]] | None = None,
    workspace_id: str | None = None,
) -> KnowledgeBase:
    """
    Build or update the knowledge base. When no file changed since the last build, nothing is
    parsed or embedded. `kb.sync_stats` reports what happened.
    """
    assert_outside_repo(repo_path, settings.workspace_dir)
    kb = KnowledgeBase(repo_path, kb_root=settings.kb_dir, qdrant_path=settings.qdrant_path,
                       embedder_fn=embedder_fn, query_embedder_fn=query_embedder_fn,
                       workspace_id=workspace_id)
    state_path = kb.kb_dir / "file_hashes.json"
    previous = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    current = {"embedding": embedding_signature(), "kb_code": _kb_code_version(),
               "files": _file_hashes(kb.workspace_path)}

    same_tools = all(previous.get(k) == current[k] for k in ("embedding", "kb_code"))
    old_files = previous.get("files", {}) if same_tools else {}
    changed = [f for f, h in current["files"].items() if old_files.get(f) != h]
    removed = [f for f in old_files if f not in current["files"]]
    rebuild = bool(changed or removed) or not kb.is_built() or not kb.qdrant_path.exists()
    if rebuild:
        kb.build()
        # written only after a successful build, so a failed one is retried
        state_path.write_text(json.dumps(current), encoding="utf-8")
    kb.sync_stats = {"rebuilt": rebuild, "reindexed": len(changed), "removed": len(removed),
                     "skipped": len(current["files"]) - len(changed)}
    return kb
