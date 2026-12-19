"""Снимок кода на диске. Git даёт кандидатов, хеши отличают новые правки от уже залитых."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from . import common, extractors

# Сменить при изменении схемы графа/обогащения, даже если сам graph.json прежний.
INDEX_VERSION = 4


def manifest_path(name: str) -> Path:
    return common.HOME / f"sources.{common.sanitize(name)}.json"


def git_paths(root: Path, *args: str) -> list[str]:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                            check=True, timeout=30)
    paths = []
    for raw in result.stdout.split(b"\0"):
        if raw:
            try:
                paths.append(raw.decode("utf-8"))
            except UnicodeDecodeError:
                continue  # graphify тоже пропускает такие файлы
    return paths


def indexed(rel: str, patterns: list[str]) -> bool:
    """Документация участвует в снимке, но не в оценке отставания по коду."""
    if rel.startswith('graphify-out/') or 'node_modules' in rel.split('/'):
        return False
    if extractors.language(rel) == 'Markdown':
        return not common.is_sensitive(rel) and not common.node_ignored('.', rel, patterns)
    return common.is_graph_code(rel, patterns)


def _paths(root: Path, git: bool):
    if git:
        yield from git_paths(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        return
    skip = {".git", "node_modules", "graphify-out", ".venv", "__pycache__"}
    for directory, dirs, files in os.walk(root):
        base = Path(directory).relative_to(root)
        dirs[:] = [d for d in dirs if d not in skip and not common.is_sensitive(str(base / d))]
        for file in files:
            rel = str(base / file)
            if not any(0xDC80 <= ord(c) <= 0xDCFF for c in rel):
                yield rel


@lru_cache(maxsize=4)
def _read(path: Path, mtime: int, ino: int) -> dict:
    return json.loads(path.read_bytes())


def manifest(name: str, meta: dict) -> dict | None:
    if not meta.get("source_sha"):
        return None
    path = manifest_path(name)
    try:
        st = path.stat()
        data = _read(path, st.st_mtime_ns, st.st_ino)
    except (OSError, ValueError):
        return None
    if (isinstance(data, dict) and data.get("sha") == meta["source_sha"]
            and isinstance(data.get("files"), dict) and isinstance(data.get("dirty"), list)):
        return data
    return None


@lru_cache(maxsize=4096)
def _hash(path: Path, signature: tuple) -> str:
    return common.file_sha(path)


def _entry(root: Path, rel: str, previous: dict) -> list | None:
    path = common.source_path(root, rel)
    if path is None:
        return None
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return None
        signature = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        old = previous.get(rel)
        if old and tuple(old[1:]) == signature:
            return old
        return [_hash(path, signature), *signature]
    except (FileNotFoundError, NotADirectoryError):
        return None


def _digest(files: dict) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        entry = files[rel]
        h.update(rel.encode("utf-8") + b"\0")
        h.update((entry[0].encode("ascii") if entry else b"-") + b"\0")
    return h.hexdigest()


@dataclass
class Snapshot:
    git: dict
    files: dict
    dirty: list[str]
    sha: str

    def save(self, name: str) -> None:
        common.atomic_json(manifest_path(name), {"sha": self.sha, "files": self.files,
                                                "dirty": self.dirty}, compact=True)


def capture(name: str, root: Path, patterns: list[str], *, meta: dict | None = None) -> Snapshot:
    """Снимать ДО graphify/эмбеддингов: более поздние сохранения увидит следующий refresh."""
    git = common.git_info(root) or {}
    dirty = []
    if git:
        changed = common.changed_since(root, git["commit"])
        if changed is None:
            raise RuntimeError("не удалось определить незакоммиченные файлы для снимка")
        # Включая удалённые: их восстановление может оставить git diff совершенно пустым.
        dirty = [p for p in changed if indexed(p, patterns)]
    if meta is None:
        meta = common.load_meta().get(name, {})
    previous = manifest(name, meta) or {}
    old = previous.get("files", {})
    files = {}
    for rel in _paths(root, bool(git) or (root / ".git").exists()):
        if indexed(rel, patterns):
            entry = _entry(root, rel, old)
            if entry:
                files[rel] = entry
    return Snapshot(git, files, dirty, _digest(files))


def delta(root: Path, patterns: list[str], baseline: dict, changed: list[str] | None) -> dict:
    """Проверять только diff + грязные при сборке. Без git — stat и хеш лишь при смене файла."""
    old = baseline["files"]
    if changed is None:
        candidates = set(old)
        candidates.update(_paths(root, (root / ".git").exists()))
    else:
        candidates = set(changed)
        candidates.update(baseline["dirty"])
    diff = {}
    for rel in candidates:
        if indexed(rel, patterns):
            entry = _entry(root, rel, old)
            before = old.get(rel)
            if (entry and entry[0]) != (before and before[0]):
                diff[rel] = entry
    code, docs = [], []
    for rel in sorted(diff):
        (docs if extractors.language(rel) == 'Markdown' else code).append(rel)
    return {"code_changed": code, "docs_changed": docs, "change_sha": _digest(diff)}
