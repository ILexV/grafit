"""Реестр и живая БД — разные источники. Недоступная БД не означает пустую БД."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat
import time

from redis.exceptions import RedisError

from . import common, sources

_RELEASE = re.compile(r"(?:^|[-_./])releases?[-_./]v?\d+(?:[._-]\d+)*(?:$|[-_./])", re.I)
_WORKTREE = re.compile(r"(?:^|[/._-])worktrees?(?:$|[/._-])", re.I)
_DOCS = {".md", ".mdx", ".markdown", ".rst", ".adoc", ".txt"}


def _root(path) -> Path | None:
    if not isinstance(path, str) or not path or "\0" in path or common.is_sensitive(path):
        return None
    root = Path(path)
    return root if root.is_absolute() and ".." not in root.parts and root not in (Path(root.anchor), Path.home()) else None


def valid_roots() -> dict[str, Path]:
    """Доступные локальные каталоги, без запуска Git и подключения к FalkorDB."""
    return {name: root for name, path in common.load_registry().items()
            if (root := _root(path)) and root.is_dir()}


def copy_kind(name: str, path: str | None) -> str | None:
    root = _root(path)
    if _RELEASE.search(name) or (root and _RELEASE.search(path)):
        return "release"
    if _WORKTREE.search(name) or (root and any(part in {".worktrees", "worktrees", ".worktree", "worktree"}
                                               for part in root.parts)):
        return "worktree"
    if not root:
        return None
    # У submodule .git тоже файл, но его gitdir указывает в modules/, не в worktrees/.
    marker = root / ".git"
    try:
        if stat.S_ISREG(marker.lstat().st_mode):
            with marker.open("rb") as stream:
                line = stream.readline(4096)
            if line.startswith(b"gitdir: ") and b"/worktrees/" in line:
                return "worktree"
    except OSError:
        pass
    if path.startswith(("/tmp/", "/var/tmp/", "/dev/shm/", "/private/tmp/")) or ".cache" in root.parts:
        return "tmp"
    return None


def search_scope(scope: list[str], *, include_temporary: bool = False) -> list[str]:
    """Убираем копии только из межпроектного поиска. Прямой запрос всегда разрешён."""
    if include_temporary or len(scope) < 2:
        return scope
    registry = common.load_registry()
    meta = common.load_meta() if any(name not in registry for name in scope) else {}
    result = [name for name in scope if not copy_kind(name, registry.get(name) or meta.get(name, {}).get("root"))]
    if not result:
        raise ValueError("Все графы — временные копии; укажи include_temporary=true или один граф")
    return result


def age_days(entry: dict) -> int | None:
    try:
        built = datetime.fromisoformat(entry.get("built_at", "")).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return max(0, int((time.time() - built) // 86400))


def _document(path: str) -> bool:
    return Path(path).suffix.lower() in _DOCS


def drift(f: dict, root: Path) -> dict:
    """Файлы — итоговое отличие со всеми правками; коммиты — по затронутым слоям.

    Смешанный коммит учитывается в обоих слоях, откат не стирает историю.
    """
    code, changed = f.get("code_changed"), f.get("changed")
    behind = f.get("behind")
    counts = {"code_files": None if code is None else sum(not _document(p) for p in code),
              "docs_files": None if changed is None else sum(map(_document, changed)),
              "code_behind": 0 if behind == 0 else None, "docs_behind": 0 if behind == 0 else None}
    if not behind or behind > 1000:
        return counts
    base = (f.get("graph") or {}).get("commit")
    head = (f.get("live") or {}).get("commit")
    if not all(re.fullmatch(r"[a-f0-9]{40,64}", ref or "") for ref in (base, head)):
        return counts
    from . import review_git
    try:
        # -z плюс пустая метка в формате коммита: два NUL отделяют группы имён.
        data = review_git.git(Path(root), "log", *review_git.DIFF_FLAGS, "--format=%x00", "-z",
                              "--name-only", f"{base}..{head}", "--")
    except review_git.GitError:
        return counts
    patterns = common.load_ignore_patterns(root)
    code_commits = docs_commits = 0
    for group in data.split(b"\0\0"):
        if not group:
            continue
        has_code = has_docs = False
        for raw in group.lstrip(b"\0").removeprefix(b"\n").split(b"\0"):
            if not raw:
                continue
            path = os.fsdecode(raw)
            if _document(path):
                has_docs |= not common.is_sensitive(path) and not path.startswith("graphify-out/")
            elif not has_code:
                has_code = common.is_graph_code(path, patterns)
            if has_code and has_docs:
                break
        code_commits += has_code
        docs_commits += has_docs
    counts.update(code_behind=code_commits, docs_behind=docs_commits)
    return counts


def _graph_mb(conn, name: str) -> int | None:
    # https://docs.falkordb.com/commands/graph.memory — оценка в МБ, не байты Redis MEMORY.
    try:
        response = conn.execute_command("GRAPH.MEMORY", "USAGE", name)
    except (RedisError, OSError):
        return None  # старые версии сервера не поддерживают GRAPH.MEMORY
    if not isinstance(response, dict):
        it = iter(response)
        response = dict(zip(it, it))
    return response.get("total_graph_sz_mb", response.get(b"total_graph_sz_mb"))


def _size(path: Path | None) -> int | None:
    """Логические байты обычных файлов, без перехода по ссылкам."""
    if path is None:
        return None
    try:
        st = path.lstat()
        if stat.S_ISREG(st.st_mode):
            return st.st_size
        if not stat.S_ISDIR(st.st_mode):
            return 0
        total = 0
        for child in path.iterdir():
            size = _size(child)
            if size is None:
                return None
            total += size
        return total
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def _caches(conn) -> dict:
    local = {name: _size(common.HOME / name) for name in
             ("index-cache", "compiler-cache", "query-cache", "native/models", "tokenizers")}
    embeddings = None
    if conn is not None:
        try:
            embeddings = {os.fsdecode(key): conn.execute_command("MEMORY", "USAGE", key)
                          for key in conn.scan_iter(match="grafit:emb:*", count=128)}
        except (RedisError, OSError):
            pass
    return {"local_bytes": local, "embeddings_bytes": embeddings}


def inventory(host: str, port: int, *, days: int = 30, stale: bool = False, orphan: bool = False,
              sizes: bool = False, show_drift: bool = False, include_orphans: bool = False) -> dict:
    if days < 1:
        raise ValueError("--days должен быть положительным")
    registry, meta = common.load_registry(), common.load_meta()
    try:
        conn = common.connect(host, port).connection
        live = {os.fsdecode(name) for name in conn.execute_command("GRAPH.LIST")}
    except (RedisError, OSError):
        conn = live = None
    rows = []
    hidden = 0
    for name in sorted(registry.keys() | (live or set())):
        path = registry.get(name)
        root = _root(path)
        missing = not root or not root.is_dir()
        if orphan and not missing:
            continue
        if missing and not (orphan or include_orphans):
            hidden += 1
            continue
        entry = meta.get(name, {})
        present = name in live if live is not None else None
        age = age_days(entry)
        row = {"name": name, "path": path, "registered": name in registry, "available": present,
               "orphan": missing, "copy": copy_kind(name, path), "age_days": age,
               **{key: entry.get(key) for key in ("built_at", "nodes", "edges")}}
        if missing:
            row["orphan_reason"] = ("unregistered" if name not in registry else
                                    "invalid_path" if not root else "directory_unavailable")
        if stale or show_drift:
            f = common.graph_freshness(name, root) if entry and not missing else {}
            row.update(drift(f, root))
            reasons = []
            if age is not None and age >= days:
                reasons.append("age")
            if present is False:
                reasons.append("no_graph")
            if not entry:
                reasons.append("no_meta")
            elif not missing and entry.get("ignore_sha") != common.ignore_sha(common.load_ignore_patterns(root)):
                reasons.append("ignore")
            if row["code_files"]:
                reasons.append("code")
            elif row["code_files"] is None and common.is_stale(f):
                reasons.append(f.get("reason") or f.get("state"))
            if stale and not reasons:
                continue
            row.update(stale=bool(reasons), reasons=reasons)
        if sizes:
            row.update(graph_mb=_graph_mb(conn, name) if present else None,
                       manifest_bytes=_size(sources.manifest_path(name)) if name in registry else None,
                       graph_json_bytes=_size(common.source_path(root, "graphify-out/graph.json"))
                       if not missing else None)
        rows.append(row)
    result = {"database_available": live is not None, "projects": rows, "hidden_orphans": hidden}
    if sizes:
        result["caches"] = _caches(conn)
    return result


def add_list_args(parser):
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--orphan", action="store_true", help="только графы без каталога исходников")
    scope.add_argument("--all", action="store_true", help="включить недоступные и незарегистрированные графы")
    parser.add_argument("--stale", action="store_true", help="давно не собраны, изменены код или шаблоны игнора, нет графа/метаданных")
    parser.add_argument("--days", type=int, default=30, help="возраст сборки для --stale, дней (30)")
    parser.add_argument("--drift", action="store_true", help="отставание кода и документации, коммиты и файлы")
    parser.add_argument("--sizes", action="store_true", help="память БД, файлы графов и общие кэши")
    parser.add_argument("--json", action="store_true", help="машиночитаемый отчёт")


def list_projects(args):
    report = inventory(args.host, args.port, days=args.days, stale=args.stale, orphan=args.orphan,
                       sizes=args.sizes, show_drift=args.drift, include_orphans=args.all)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
        return
    print("Графы проектов в FalkorDB:" if report["database_available"] else "БД недоступна, только реестр:")
    for row in report["projects"]:
        tags = [row["copy"], row.get("orphan_reason"),
                "нет в БД" if row["available"] is False else None]
        if row["age_days"] is not None:
            tags.append(f"{row['age_days']} дн.")
        if row.get("stale"):
            tags.append("stale: " + ",".join(row["reasons"]))
        for key in ("code_behind", "docs_behind", "code_files", "docs_files", "graph_mb", "graph_json_bytes", "manifest_bytes"):
            if key in row:
                tags.append(f"{key}={row[key] if row[key] is not None else '?'}")
        print(f"  • {row['name']:30} {row['path'] or '(нет в реестре)'}", " · ".join(filter(None, tags)))
    if report["hidden_orphans"]:
        print(f"Без доступного каталога: {report['hidden_orphans']} · grafit list --orphan")
    if args.sizes:
        print("Общие кэши (байт):", json.dumps(report["caches"], ensure_ascii=False))


def _command(args):
    from . import cleanup
    try:
        if hasattr(args, "name"):
            print(cleanup.drop(args.name or args.graph, apply=args.apply, host=args.host, port=args.port))
            return
        if args.enable or args.disable:
            if args.graph or args.interval_hours or args.days < 1:
                raise ValueError("Политика задаётся для всех временных копий, без интервала, --days ≥ 1")
            policy = common.HOME / "auto-cleanup.json"
            action = f"включить очистку временных копий старше {args.days} дн." if args.enable else "отключить очистку"
            if not args.apply:
                print(f"При refresh --all-stale: {action}. Для сохранения добавьте --apply.")
                return
            if args.enable:
                common.atomic_json(policy, {"days": args.days, "host": args.host, "port": args.port})
            else:
                policy.unlink(missing_ok=True)
            print(f"Политика refresh --all-stale: {action}")
            return
        if args.interval_hours < 0:
            raise ValueError("Интервал не может быть отрицательным")
        while True:
            found = False
            for line in cleanup.cleanup_stale(apply=args.apply, host=args.host, port=args.port,
                                              temporary_days=args.days, graph=args.graph):
                print(line, flush=True)
                found = True
            if not found:
                print("Нет временных графов для очистки.", flush=True)
            if not args.interval_hours:
                return
            time.sleep(args.interval_hours * 3600)
    except RedisError as exc:
        raise RuntimeError("FalkorDB: не удалось завершить удаление") from exc


def register(sub):
    drop = sub.add_parser("drop", allow_abbrev=False, help="удалить выбранный зарегистрированный граф")
    name = drop.add_mutually_exclusive_group(required=True)
    name.add_argument("name", nargs="?", help="точное имя графа")
    name.add_argument("--graph", help="точное имя графа")
    auto = sub.add_parser("auto-cleanup", allow_abbrev=False,
                          help="очистка старых временных графов только исчезнувших каталогов")
    auto.add_argument("--days", type=int, default=30, help="минимальный возраст сборки в днях (30)")
    policy = auto.add_mutually_exclusive_group()
    policy.add_argument("--enable", action="store_true", help="сохранить политику для refresh --all-stale")
    policy.add_argument("--disable", action="store_true", help="отключить автоматическую очистку при refresh")
    auto.add_argument("--graph", help="ограничить очистку одним графом")
    auto.add_argument("--interval-hours", type=int, default=0, help="повторять через N часов, 0 — один раз")
    for parser in (drop, auto):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--apply", action="store_true", help="применить план")
        mode.add_argument("--dry-run", action="store_true", help="только предварительный просмотр (по умолчанию)")
        parser.set_defaults(fn=_command)
