"""Read workflow markers, never change them. Keep deferred intents outside the project."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re

from . import _clients, common, workspace


def _tasks(root: Path) -> list[str]:
    found = workspace.active_ids(root)
    for marker in ('.claude/tasks/.active.json', '.autopilot/.active.json'):
        path = common.source_path(root, marker)
        if path is None:
            raise ValueError('Некорректный путь состояния')
        if path.exists():
            data = json.loads(_clients.read(root, marker))
            if data not in (None, []):
                found.append(marker)
    # Some pipelines keep only per-task checklists, including while paused for review.
    directory = common.source_path(root, '.opencode/tasks')
    if directory is None:
        raise ValueError('Некорректный каталог задач')
    if not directory.exists() or found:
        return found
    for child in directory.iterdir():
        if child.name in ('completed', 'archive', 'archived') or common.is_sensitive(child.name):
            continue
        if child.is_symlink():
            raise ValueError('Ссылка вместо состояния задачи')
        if not child.is_dir():
            continue
        name = f'.opencode/tasks/{child.name}/checklist.json'
        if not (root / name).exists():
            continue
        data = json.loads(_clients.read(root, name))
        if not isinstance(data, dict):
            raise ValueError('Неверный формат checklist.json')
        if data.get('status') not in ('completed', 'archived', 'cancelled', 'canceled', 'done', 'accepted'):
            found.append(child.name if re.fullmatch(r'[\w.-]{1,200}', child.name) else 'checklist.json')
    return found


def active_tasks(root: Path) -> list[str]:
    """An unreadable state is not evidence that a repository is idle."""
    try:
        tasks = _tasks(root)
        # Passing --root pointing at a subdirectory must not bypass the repository guard.
        if not (root / '.git').exists():
            for parent in root.parents:
                if (parent / '.git').exists():
                    tasks.extend(_tasks(parent))
                    break
        return sorted(set(tasks))
    except (OSError, ValueError, RecursionError):
        return ['не удалось безопасно проверить состояние задач']


def _key(root: Path) -> str:
    return hashlib.sha256(str(root).encode()).hexdigest()


def _directory() -> Path:
    directory = common.HOME / 'pending-instructions'
    if directory.is_symlink():
        raise ValueError('Очередь инструкций не должна быть ссылкой')
    return directory


@contextmanager
def locked(root: Path):
    import fcntl
    directory = _directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = directory / f'{_key(root)}.lock'
    if lock.is_symlink():
        raise ValueError('Недопустимый файл блокировки')
    with lock.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _path(root: Path, client: str | None) -> Path:
    return _directory() / f'{_key(root)}-{client or "update"}.json'


def save(root, client, *, remove, instructions, include, auto_apply, version):
    stat = root.stat()
    intent = dict(root=str(root), identity=[stat.st_dev, stat.st_ino], client=client, remove=remove,
                  instructions=instructions, include=include, auto_apply=auto_apply, version=version)
    if intent not in pending(root):
        common.atomic_json(_path(root, client), intent)


def clear(root, client):
    _path(root, client).unlink(missing_ok=True)


def pending(root: Path | None) -> list[dict]:
    records = []
    pattern = f'{_key(root)}-*.json' if root else '*.json'
    for path in sorted(_directory().glob(pattern)):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
            raise ValueError('Недопустимая запись очереди инструкций')
        record = json.loads(path.read_bytes())
        if (not isinstance(record, dict) or not isinstance(record.get('root'), str)
                or 'client' not in record or record['client'] not in (*_clients.FILES, None)
                or any(type(record.get(k)) is not bool for k in ('remove', 'instructions', 'auto_apply'))
                or 'include' not in record or record['include'] is not None and type(record['include']) is not bool
                or not isinstance(record.get('version'), str) or 'identity' not in record):
            raise ValueError('Повреждена запись очереди инструкций')
        project = Path(record['root'])
        if (not project.is_absolute() or project.resolve() != project or common.is_sensitive(str(project))
                or _path(project, record['client']) != path or root and project != root):
            raise ValueError('Недопустимый проект в очереди инструкций')
        records.append(record)
    return records
