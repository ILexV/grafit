"""Снимки для ревью без checkout, записи в индекс и запуска фильтров проекта."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess

from . import common, decls


class GitError(Exception):
    pass


DIFF_FLAGS = ("--no-ext-diff", "--no-textconv", "--no-renames", "--relative", "--ignore-submodules=all")
_REV = re.compile(r"[\w][\w./^~-]{0,199}")
MAX_SOURCE = 2 * 1024 * 1024
_SCAN_BYTES = 12 * 1024 * 1024
_SCAN_FILES = 512


def git(root: Path, *args: str, data: bytes = b"") -> bytes:
    """Не передаём ошибки Git клиенту: они могут содержать пути и фрагменты исходников."""
    try:
        result = subprocess.run(["git", "--no-pager", "--no-optional-locks", "--literal-pathspecs",
                                 "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                                 "-C", str(root), *args], check=True, timeout=15, input=data,
                                env={**{k: v for k, v in os.environ.items() if k not in
                                        ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                                         "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX")},
                                     "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise GitError from None
    if len(result.stdout) > 32 * 1024 * 1024:
        raise GitError
    return result.stdout


def _filters_off(root: Path) -> tuple[str, ...]:
    # Даже diff --raw может запустить clean/process для грязного файла. Не читаем значения.
    keys = git(root, "config", "--name-only", "--list", "-z").split(b"\0")
    settings = []
    for key in set(keys):
        if key.startswith(b"filter.") and key.endswith((b".clean", b".process", b".required")):
            settings.extend(("-c", os.fsdecode(key) + ("=false" if key.endswith(b".required") else "=")))
    return tuple(settings)


def _commit(root: Path, rev: str) -> str:
    if not _REV.fullmatch(rev) or ".." in rev:
        raise ValueError("Укажи один Git-коммит, ветку или тег для каждой границы")
    return git(root, "rev-parse", "--verify", "--end-of-options", rev + "^{commit}").strip().decode("ascii")


@dataclass
class Comparison:
    base: str
    head: str
    mode: str
    args: tuple[str, ...]
    changes: dict[str, str]
    blobs: dict[str, tuple[bytes, bytes]]


def compare(root: Path, base: str, mode: str, head: str) -> Comparison:
    if mode not in ("worktree", "staged", "commit", "range", "branch"):
        raise ValueError("mode: worktree, staged, commit, range или branch")
    if head and mode in ("worktree", "staged"):
        raise ValueError("В этом режиме укажи только base")
    try:
        left = _commit(root, base)
    except GitError:
        if base != "HEAD" or mode not in ("worktree", "staged"):
            raise
        # First review in an unborn branch: compare with Git's empty tree, not another ref.
        ref = git(root, "symbolic-ref", "-q", "HEAD").strip().decode("utf-8")
        if not ref.startswith("refs/heads/") or git(root, "for-each-ref", "--count=1", ref):
            raise
        left = git(root, "hash-object", "-t", "tree", "--stdin").strip().decode("ascii")
    right = ""
    if mode == "commit":
        right = _commit(root, head) if head else left
        parents = git(root, "rev-list", "-1", "--parents", right).split()
        left = (parents[1] if len(parents) > 1 else git(root, "hash-object", "-t", "tree", "--stdin").strip()).decode("ascii")
    elif mode in ("range", "branch"):
        right = _commit(root, head or "HEAD")
        if mode == "branch":
            left = git(root, "merge-base", left, right).strip().decode("ascii")
    flags = _filters_off(root) if mode == "worktree" else ()
    revisions = (left, right) if right else ("--cached", left) if mode == "staged" else (left,)
    args = (*flags, "diff", *DIFF_FLAGS, *revisions)
    raw = git(root, *args, "--raw", "--no-abbrev", "-z", "--", ".")
    parts = iter(raw.split(b"\0"))
    changes, blobs = {}, {}
    for header, path in zip(parts, parts):
        a, b, old, new, status = header.split()
        sf = os.fsdecode(path)
        changes[sf] = status.decode("ascii")
        # Ссылки и подмодули — не исходники, в том числе в истории.
        if a in (b":100644", b":100755", b":000000") and b in (b"100644", b"100755", b"000000"):
            blobs[sf] = (old, new)
    if mode == "worktree":
        for path in git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", ".").split(b"\0"):
            if path:
                sf = os.fsdecode(path)
                changes[sf] = "M" if sf in changes else "?"
                blobs.setdefault(sf, (b"", b""))
    return Comparison(left, right, mode, args, changes, blobs)


def _read_blobs(root: Path, ids: list[bytes], budget: int) -> dict[bytes, bytes]:
    """Два пакетных запроса вместо пары процессов на каждый путь. Размер до распаковки."""
    if not ids:
        return {}
    sizes = git(root, "cat-file", "--batch-check", data=b"\n".join(ids) + b"\n")
    selected = []
    for line in sizes.splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[1] == b"blob" and int(fields[2]) <= min(MAX_SOURCE, budget):
            selected.append(fields[0])
            budget -= int(fields[2])
    if not selected:
        return {}
    raw = git(root, "cat-file", "--batch", data=b"\n".join(selected) + b"\n")
    pos, found = 0, {}
    for oid in selected:
        start = raw.index(b"\n", pos) + 1
        end = start + int(raw[pos:start].split()[2])
        found[oid] = raw[start:end]
        pos = end + 1
    return found


def sources(root: Path, diff: Comparison, paths: dict[str, Path], page: list[str], patterns: list[str],
            *, preferred=()):
    """Сначала страница, затем остальной diff (переносы), потом окружение (циклы/клиенты)."""
    wanted = [sf for sf in dict.fromkeys([*page, *paths]) if decls.supported(sf)]
    if not wanted:
        return {}, False
    selected = {sf: diff.blobs[sf] for sf in wanted[:_SCAN_FILES] if sf in diff.blobs}
    partial = len(wanted) > len(selected)
    if len(selected) < _SCAN_FILES:
        priority = set(preferred) - diff.changes.keys()
        others = {}
        for row in git(root, "ls-tree", "-r", "-z", diff.base, "--", ".").split(b"\0"):
            if not row.startswith(b"100"):
                continue
            info, name = row.split(b"\t", 1)
            sf = os.fsdecode(name)
            if (sf in diff.changes or not sf.isprintable() or not decls.supported(sf)
                    or sf.startswith("graphify-out/") or common.is_sensitive(sf) or common.is_ignored(sf, patterns)):
                continue
            if len(selected) >= _SCAN_FILES or (not priority and len(selected) + len(others) >= _SCAN_FILES):
                partial = True
                break
            oid = info.split()[2]
            if sf in priority:
                priority.remove(sf)
                selected[sf] = (oid, oid)
            elif len(selected) + len(others) < _SCAN_FILES:
                others[sf] = (oid, oid)
            else:
                partial = True
        for sf, pair in others.items():
            if len(selected) >= _SCAN_FILES:
                partial = True
                break
            selected[sf] = pair
    else:
        partial = True
    ids = dict.fromkeys(oid for pair in selected.values() for oid in pair if oid.strip(b"0"))
    blobs = _read_blobs(root, list(ids), _SCAN_BYTES)
    result = {}
    budget = _SCAN_BYTES
    for sf, (old, new) in selected.items():
        status = diff.changes.get(sf)
        before = b"" if status in ("A", "?") else blobs.get(old)
        after = b"" if status == "D" else blobs.get(new)
        if status and status != "D" and diff.mode == "worktree":
            after = None
            path = paths[sf]
            try:
                if path.is_file() and path.stat().st_size <= min(MAX_SOURCE, budget):
                    with path.open("rb") as stream:
                        after = stream.read(min(MAX_SOURCE, budget) + 1)
                    budget -= len(after)
            except OSError:
                after = None
        if before is None or after is None or b"\0" in before or b"\0" in after or budget < 0:
            partial = True
        else:
            result[sf] = (before, after)
    return result, partial
