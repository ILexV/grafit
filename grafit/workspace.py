"""Доверенные пути и формат импорта задаёт оператор, а не модель."""
from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import Path
import re

from . import common, review_scope


_DEFAULTS = {'projects': 'projects', 'id': 'id', 'path': 'path', 'graph': 'graph',
             'active': '.opencode/tasks/.active.json', 'items': '', 'task': 'task',
             'agent': 'agent', 'scope': '.opencode/tasks/{task}/scope.txt', 'files': ''}
_ID = re.compile(r'[\w@][\w.@+-]{0,95}')


class Roots(dict):
    """Снаружи ключом остаётся id оркестратора, даже если граф называется иначе."""
    def __init__(self, adapter):
        super().__init__()
        self.adapter = adapter
        self.preferred = {}


def _json(path):
    if (path.suffix != '.json' or common.is_sensitive(str(path.resolve())) or path.is_symlink()
            or not path.is_file() or path.stat().st_size > 1 << 20):
        raise ValueError('Нужен обычный файл JSON до 1 МиБ')
    return json.loads(path.read_bytes())


def _adapter(filename=None):
    filename = filename or os.getenv('GRAFIT_ADAPTER')
    if not filename:
        return _DEFAULTS
    spec = _json(Path(filename).expanduser().absolute())
    if (not isinstance(spec, dict) or spec.keys() - _DEFAULTS.keys()
            or any(not isinstance(v, str) or len(v) > 384 for v in spec.values())):
        raise ValueError('Некорректная карта полей адаптера')
    return {**_DEFAULTS, **spec}


def _field(data, selector):
    if not selector:
        return data
    for key in selector.split('.'):
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


def load(filename: str, projects: list[str] | None = None, *, adapter: str | None = None) -> Roots:
    """projects.json: {projects: [{id, path, graph?, …}]}. Относительные пути — от файла."""
    path = Path(filename).expanduser().absolute()
    config = _adapter(adapter)
    data = _field(_json(path), config['projects'])
    if not isinstance(data, list):
        raise ValueError('Нужен список projects с id и path')
    paths = {}
    for item in data:
        name, value, graph = (_field(item, config[k]) for k in ('id', 'path', 'graph'))
        if (not isinstance(name, str) or not _ID.fullmatch(name) or name in paths
                or not isinstance(value, str) or not value.strip()
                or graph is not None and (not isinstance(graph, str) or not _ID.fullmatch(graph))):
            raise ValueError('Нужны уникальные id и пути проектов, graph — необязательное имя графа')
        paths[name] = value, graph
    roots = Roots(config)
    for name in paths if projects is None else projects:
        if name not in paths:
            raise ValueError('Запрошен проект вне реестра оркестратора')
        value, graph = paths[name]
        root = (path.parent / Path(value).expanduser()).resolve()
        if (not root.is_dir() or root in (Path(root.anchor), Path.home()) or root in roots.values()
                or common.is_sensitive(str(root))):
            raise ValueError('Нужны разные доступные каталоги проектов')
        roots[name] = root
        if graph:
            roots.preferred[name] = common.graph_name(graph)
    return roots


def graph_names(roots: dict[str, Path], available=None) -> dict[str, str]:
    """Точное совпадение корня обязательно. Не угадывать при нескольких индексах дерева."""
    registry = common.load_registry()
    meta = common.load_meta()
    by_root = {}
    for name, directory in registry.items():
        if available is not None and name not in available:
            continue
        root = Path(directory).expanduser().resolve()
        stored = meta.get(name, {}).get('root')
        if not stored or Path(stored).resolve() == root:
            by_root.setdefault(root, []).append(name)
    names = {}
    for project, root in roots.items():
        candidates = by_root.get(root.resolve(), ())
        explicit = getattr(roots, 'preferred', {}).get(project)
        preferred = explicit or common.graph_name(project)
        if preferred in candidates:
            names[project] = preferred
        elif not explicit and len(candidates) == 1:
            names[project] = candidates[0]
    return names


def _active(root, config):
    path = common.source_path(root, config['active'])
    if not path or path.suffix != '.json':
        raise ValueError('Небезопасный путь файла активных задач')
    try:
        path.stat()
    except FileNotFoundError:
        return {}
    data = _json(path)
    if data is None:
        return {}
    rows = _field(data, config['items'])
    if not isinstance(rows, list):
        rows = [rows]
    active = {}
    for row in rows:
        name = _field(row, config['task'])
        if not isinstance(name, str) or not _ID.fullmatch(name) or name in active:
            raise ValueError('Некорректный или повторный id активной задачи')
        active[name] = row
    return active


def active_ids(root: Path) -> list[str]:
    """Защита обновлений не отключает стандартную ячейку при подключении другого конвейера."""
    active = _active(root, _DEFAULTS)
    config = _adapter()
    if any(config[k] != _DEFAULTS[k] for k in ('active', 'items', 'task')):
        active.update(_active(root, config))
    return list(active)


def active_tasks(roots: dict[str, Path]) -> list[dict]:
    """Снимок активных деклараций без мутации конвейера и без чтения сессий."""
    from ._task_scope import import_scope
    config = roots.adapter if isinstance(roots, Roots) else _adapter()
    tasks = []
    for project, root in roots.items():
        for name, row in _active(root, config).items():
            if len(tasks) >= 32:
                raise ValueError('Не более 32 задач за запрос')
            if config['files']:
                files = _field(row, config['files'])
                if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
                    raise ValueError('Адаптер: files должен указывать на список строк')
            else:
                scope = config['scope'].replace('{task}', name)
                files = review_scope._document(root, scope, '.txt')
            rules, unresolved = import_scope(project, name, files)
            tasks.append({'project': project, 'task': name, 'agent': _field(row, config['agent']) or project,
                          'files': rules, 'unresolved': unresolved})
    counts = Counter(t['task'] for t in tasks)
    for task in tasks:
        if counts[task['task']] > 1:
            task['task'] = task['project'] + ':' + task['task']
    return tasks
