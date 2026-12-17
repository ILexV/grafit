"""Только явно запрошенная очистка графов исчезнувших проектов. Не трогает исходники."""
from __future__ import annotations

from pathlib import Path

from . import common, sources


def _missing(path: str) -> bool:
    if not isinstance(path, str) or not path or "\x00" in path:
        return False
    root = Path(path)
    if not root.is_absolute() or ".." in root.parts:
        return False
    try:
        root.lstat()  # сломанная ссылка тоже существует; ошибки доступа не означают удаление
    except FileNotFoundError:
        return root.parent.is_dir()  # если исчез весь том, не сносить все его проекты
    except OSError:
        pass
    return False


def _candidate(name: str, path: str, meta: dict, host: str, port: int) -> bool:
    return (name == common.sanitize(name) and meta.get("root", path) == path
            and meta.get("db_host", "localhost") == host and meta.get("db_port", 6399) == port
            and _missing(path))


def _remove(db, name: str, path: str, host: str, port: int) -> str:
    if not common.become_active_loader(name):
        return "идёт загрузка — пропуск"
    try:
        # Не использовать common.list_graphs: при ошибке GRAPH.LIST тот возвращает реестр.
        live = db.connection.execute_command("GRAPH.LIST")
        exists = name in live or name.encode() in live
        with common.metadata_lock():
            registry = common.load_registry()
            meta = common.load_meta()
            if (registry.get(name) != path or common.rerun_pending(name)
                    or not _candidate(name, path, meta.get(name, {}), host, port)):
                return "состояние изменилось — пропуск"
            if exists:
                db.select_graph(name).delete()
            # При ошибке FalkorDB локальная регистрация сохраняется для следующей попытки.
            if name in meta:
                del meta[name]
                common.atomic_json(common.META_PATH, meta)
            sources.manifest_path(name).unlink(missing_ok=True)
            del registry[name]
            common.save_registry(registry)
            return "граф и регистрация удалены" if exists else "удалена регистрация отсутствующего графа"
    finally:
        common.release_project_lock()


def cleanup_stale(*, apply: bool = False, graph: str | None = None,
                  host: str = "localhost", port: int = 6399):
    """Кандидаты только из реестра, не из GRAPH.LIST, meta.json или списка каталогов."""
    db = None
    meta = common.load_meta()
    for name, path in sorted(common.load_registry().items()):
        if graph is not None and graph != name:
            continue
        if not _candidate(name, path, meta.get(name, {}), host, port):
            continue
        if not apply:
            yield f"{name}: нет каталога {path!r} — будет удалён только с --apply"
            continue
        if db is None:
            db = common.connect(host, port)
        result = _remove(db, name, path, host, port)
        yield f"{name}: {result} ({path!r})"
