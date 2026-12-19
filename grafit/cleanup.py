"""Удаление зарегистрированных графов. Исходники и общие кэши никогда не удаляются."""
from __future__ import annotations

import json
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


def _matches(name: str, path: str, meta: dict, host: str, port: int) -> bool:
    return (name == common.sanitize(name) and isinstance(path, str) and "\x00" not in path
            and Path(path).is_absolute() and ".." not in Path(path).parts
            and meta.get("root", path) == path and meta.get("db_host", "localhost") == host
            and meta.get("db_port", 6399) == port)


def _remove(db, name: str, path: str, expected: dict, *, require_missing: bool) -> tuple[bool, str]:
    if not common.become_active_loader(name):
        return False, "идёт загрузка — пропуск"
    try:
        # Не использовать common.list_graphs: при ошибке GRAPH.LIST тот возвращает реестр.
        live = db.connection.execute_command("GRAPH.LIST")
        exists = name in live or name.encode() in live
        with common.metadata_lock():
            registry = common.load_registry()
            meta = common.load_meta()
            if (registry.get(name) != path or common.rerun_pending(name)
                    or meta.get(name, {}) != expected or (require_missing and not _missing(path))):
                return False, "состояние изменилось — пропуск"
            if exists:
                db.select_graph(name).delete()
            # При ошибке FalkorDB локальная регистрация сохраняется для следующей попытки.
            if name in meta:
                del meta[name]
                common.atomic_json(common.META_PATH, meta)
            sources.manifest_path(name).unlink(missing_ok=True)
            del registry[name]
            common.save_registry(registry)
            return True, "граф и регистрация удалены" if exists else "удалена регистрация отсутствующего графа"
    finally:
        common.release_project_lock()


def drop(name: str, *, apply: bool = False, host: str = "localhost", port: int = 6399) -> str:
    """Точное имя, без нормализации, поиска по cwd и удаления произвольных ключей БД."""
    path = common.load_registry().get(name)
    meta = common.load_meta().get(name, {})
    if not _matches(name, path, meta, host, port):
        raise ValueError("Укажи точное имя зарегистрированного графа с совпадающими путём и адресом БД")
    if common.rerun_pending(name):
        raise RuntimeError(f"{name}: ожидает перезагрузки")
    target = f"{name} ({path!r}, {host}:{port})"
    if not apply:
        return (f"{target}: --apply удалит граф, регистрацию, метаданные и снимок Grafit; "
                "исходники и общие кэши останутся")
    removed, result = _remove(common.connect(host, port), name, path, meta, require_missing=False)
    if not removed:
        raise RuntimeError(f"{target}: {result}")
    return f"{target}: {result}"


def scheduled(host: str, port: int, *, dry_run: bool):
    """Только явное согласие для конкретной БД, только после общего refresh."""
    path = common.HOME / "auto-cleanup.json"
    if not path.exists() or path.is_symlink():
        return
    policy = json.loads(path.read_bytes())
    if not isinstance(policy, dict) or type(policy.get("days")) is not int or policy["days"] < 1:
        raise ValueError("Некорректная политика auto-cleanup; очистка отменена")
    if (policy.get("host"), policy.get("port")) == (host, port):
        yield from cleanup_stale(host=host, port=port, temporary_days=policy["days"], apply=not dry_run)


def cleanup_stale(*, apply: bool = False, graph: str | None = None,
                  host: str = "localhost", port: int = 6399, temporary_days: int | None = None):
    """Кандидаты только из реестра, не из GRAPH.LIST, meta.json или списка каталогов."""
    from .inventory import age_days, copy_kind

    if temporary_days is not None and temporary_days < 1:
        raise ValueError("Минимальный срок хранения — один день")
    db = None
    meta = common.load_meta()
    for name, path in sorted(common.load_registry().items()):
        if graph is not None and graph != name:
            continue
        entry = meta.get(name, {})
        if (not _matches(name, path, entry, host, port) or not _missing(path)
                or common.rerun_pending(name)):
            continue
        if temporary_days is not None:
            age = age_days(entry)
            if (age is None or age < temporary_days or entry.get("root") != path
                    or not copy_kind(name, path)):
                continue
        if not apply:
            yield f"{name}: нет каталога {path!r} — будет удалён только с --apply"
            continue
        if db is None:
            db = common.connect(host, port)
        _, result = _remove(db, name, path, entry, require_missing=True)
        yield f"{name}: {result} ({path!r})"
