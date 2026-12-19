"""Реестр активных деклараций одного workspace. Брони не блокируют запись кода.

Данные агента поступают только через upsert. В журнал попадают идентификаторы,
относительные пути и причины, а не описания задач, исходники или ответы графа.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from hashlib import blake2s
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

from . import common, contracts, orchestration as orch
from ._task_scope import advice, project_scope


def _digest(value):
    return blake2s(json.dumps(value, sort_keys=True).encode(), digest_size=16).hexdigest()


def _stamp(root, sf):
    path = common.source_path(root, sf)
    if path is not None:
        try:
            info = path.lstat()
        except OSError:
            return None
        if stat.S_ISREG(info.st_mode):
            return list(contracts._signature(info))
    return None


def _declaration(roots, row, graphs):
    if not isinstance(row, dict) or not isinstance(row.get('project'), str) or row['project'] not in roots:
        raise ValueError('Укажи проект из текущего workspace')
    ttl = row.get('ttl', 3600)
    if type(ttl) not in (int, float) or not 0 < ttl <= 604800:
        raise ValueError('ttl: положительное число секунд, не больше недели')
    description = row.get('description', '')
    if not isinstance(description, str) or len(description) > 1024 or (description and not description.isprintable()):
        raise ValueError('description: до 1024 печатных символов')
    project = row['project']
    root = roots[project]
    context = sorted({orch._path(sf) for sf in orch._list(row, 'context', 128)})
    if any(not common.source_path(root, sf) for sf in context):
        raise ValueError('Недопустимый путь или ссылка в контексте')
    request = {**row, 'task': row.get('id'), 'agent': row.get('agent', row.get('id'))}
    plans, _ = orch._parse({project: root}, [request], {}, 100, registration=True)
    plan = plans[request['task']]
    if '/' in plan.name or any('/' in dep for dep in plan.depends):
        raise ValueError('Идентификаторы задач не должны содержать /')
    scope = project_scope(plan, root, graphs)
    task = {'id': plan.name, 'agent': plan.agent, 'project': project, 'change': plan.change,
            'description': description, 'files': sorted(plan.files), 'symbols': plan.selectors,
            'contracts': plan.contracts, 'context': context, 'depends_on': plan.depends,
            'masks': plan.masks, 'exclude': plan.exclude,
            'ttl': ttl, 'stale': False, 'unresolved': plan.unresolved, 'indexed': scope['indexed'],
            'partial': scope['partial']}
    return task, scope


class Registry:
    """Отдельное соединение на операцию. BEGIN IMMEDIATE сериализует также разные процессы."""

    def __init__(self, path: Path, roots: dict[str, Path], *, graphs=None):
        self.path = Path(path).absolute()
        self.roots = {name: Path(root).resolve() for name, root in roots.items()}
        self.graphs = graphs
        # Даже после изменения состава workspace не возвращать задачи старых корней.
        self._owner = _digest({name: str(root) for name, root in self.roots.items()})
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with self._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS tasks (
                owner TEXT, id TEXT, expires REAL NOT NULL, task TEXT NOT NULL,
                scope TEXT NOT NULL, watch TEXT, PRIMARY KEY (owner, id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, event TEXT NOT NULL)''')
            db.execute('CREATE INDEX IF NOT EXISTS event_cursor ON events (owner, id)')
            db.execute('''CREATE TABLE IF NOT EXISTS conflicts (
                owner TEXT, project TEXT, digest TEXT NOT NULL, PRIMARY KEY (owner, project))''')

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            yield db

    def _emit(self, db, task, kind, **details):
        event = {'type': kind, 'task_id': task['id'], 'project': task['project'], 'at': time.time(), **details}
        cursor = db.execute('INSERT INTO events(owner, event) VALUES (?, ?)', (self._owner, json.dumps(event)))
        # Ограничиваем журнал; идентификаторы не переиспользуются при очистке.
        if cursor.lastrowid % 256 == 0:
            db.execute('DELETE FROM events WHERE id <= ?', (cursor.lastrowid - 10000,))

    def _expire(self, db, now):
        expired = db.execute('SELECT task FROM tasks WHERE owner=? AND expires<=? ORDER BY id',
                             (self._owner, now)).fetchall()
        if expired:
            db.execute('DELETE FROM tasks WHERE owner=? AND expires<=?', (self._owner, now))
            for (raw,) in expired:
                self._emit(db, json.loads(raw), 'task_expired')
        return bool(expired)

    def _conflicts(self, db, tasks, scopes):
        """Публикуем изменения и снятие конфликтов в той же транзакции, что и бронь."""
        previous = dict(db.execute('SELECT project,digest FROM conflicts WHERE owner=?', (self._owner,)))
        if len(tasks) < 2 and not previous:
            return
        grouped = {}
        for item in advice(list(tasks.values()), scopes)['conflicts']:
            for project in {tasks[name]['project'] for name in item['tasks']}:
                grouped.setdefault(project, []).append(item)
        for project in sorted(grouped.keys() | previous.keys()):
            items = grouped.get(project, [])
            digest = _digest(items)
            if previous.get(project) == digest:
                continue
            if items:
                db.execute('INSERT OR REPLACE INTO conflicts VALUES (?,?,?)', (self._owner, project, digest))
            else:
                db.execute('DELETE FROM conflicts WHERE owner=? AND project=?', (self._owner, project))
            self._emit(db, {'project': project, 'id': None}, 'conflicts', count=len(items),
                       tasks=sorted({name for item in items for name in item['tasks']
                                     if tasks[name]['project'] == project}),
                       kinds=sorted({item['kind'] for item in items}))

    def _sync(self, db, *, changed_tasks=True):
        """Сравнивать с последней отметкой, не с моментом очередного подключения SSE."""
        tasks, scopes, watches = {}, {}, {}
        for name, task, scope, watch in db.execute(
                'SELECT id,task,scope,watch FROM tasks WHERE owner=? ORDER BY id', (self._owner,)):
            tasks[name] = json.loads(task)
            scopes[name] = json.loads(scope)
            watches[name] = json.loads(watch) if watch else None
        stamps = {}

        def stamp(project, sf):
            key = (project, sf)
            if key not in stamps:
                stamps[key] = _stamp(self.roots[project], sf)
            return stamps[key]

        # Поставщик может находиться в другом проекте только по явной ссылке depends_on.
        providers = {}
        for task in tasks.values():
            for name in task['depends_on']:
                if name in providers or name not in tasks:
                    continue
                other = tasks[name]
                providers[name] = _digest([other['project'], other['change'], other['symbols'], other['contracts'],
                                           other['depends_on'], {sf: stamp(other['project'], sf) for sf in other['files']}])
        for name, task in tasks.items():
            project = task['project']
            files = {sf: stamp(project, sf) for sf in (*task['files'], *task['context'])}
            links = {sf: stamp(project, sf) for _, sf, _, _ in scopes[name]['links'] if sf}
            deps = {dep: providers.get(dep) for dep in task['depends_on']}
            current = {'files': files, 'links': links, 'deps': deps}
            old = watches[name]
            if old == current:
                continue
            if old is not None:
                direct = [sf for sf, value in files.items() if old['files'][sf] != value]
                changed = [sf for sf, value in links.items() if old['links'][sf] != value]
                changed_deps = [dep for dep, value in deps.items() if old['deps'][dep] != value]
                if changed or changed_deps:
                    self._emit(db, task, 'dependency_changed', files=changed, dependencies=changed_deps)
                task['stale'] = True
                self._emit(db, task, 'context_stale', files=sorted(set(direct + changed)), dependencies=changed_deps)
            db.execute('UPDATE tasks SET task=?, watch=? WHERE owner=? AND id=?',
                       (json.dumps(task), json.dumps(current), self._owner, name))
        if changed_tasks:
            self._conflicts(db, tasks, scopes)
        return list(tasks.values()), scopes

    def upsert(self, task: dict) -> dict:
        """Повторная декларация обновляет TTL, заменяет брони и фиксирует новый контекст."""
        task, scope = _declaration(self.roots, task, self.graphs)
        with self._transaction() as db:
            now = time.time()
            self._expire(db, now)
            existing = db.execute('SELECT task FROM tasks WHERE owner=? AND id=?',
                                  (self._owner, task['id'])).fetchone()
            if existing and json.loads(existing[0])['project'] != task['project']:
                raise ValueError('Этот id уже используется в другом проекте')
            if not existing and db.execute('SELECT count(*) FROM tasks WHERE owner=?', (self._owner,)).fetchone()[0] >= 64:
                raise ValueError('Не более 64 активных задач в workspace')
            task['expires_at'] = now + task['ttl']
            db.execute('INSERT OR REPLACE INTO tasks(owner,id,expires,task,scope) VALUES (?,?,?,?,?)',
                       (self._owner, task['id'], task['expires_at'], json.dumps(task), json.dumps(scope)))
            self._emit(db, task, 'task_updated' if existing else 'task_created')
            self._sync(db)
        return task

    def remove(self, task_id: str) -> dict:
        if not isinstance(task_id, str) or not orch._NAME.fullmatch(task_id):
            raise ValueError('Некорректный id задачи')
        with self._transaction() as db:
            expired = self._expire(db, time.time())
            key = self._owner, task_id
            existing = db.execute('SELECT task FROM tasks WHERE owner=? AND id=?', key).fetchone()
            if existing:
                db.execute('DELETE FROM tasks WHERE owner=? AND id=?', key)
                self._emit(db, json.loads(existing[0]), 'task_removed')
            if existing or expired:
                self._sync(db)
        return {'id': task_id, 'removed': bool(existing)}

    def poll(self):
        with self._transaction() as db:
            self._sync(db, changed_tasks=self._expire(db, time.time()))

    def events(self, after: int = 0) -> list[dict]:
        if type(after) is not int or not 0 <= after < 2**63:
            raise ValueError('Нужен неотрицательный номер события')
        with self._transaction() as db:
            if self._expire(db, time.time()):
                self._sync(db)
            return [{'id': event_id, **json.loads(row)} for event_id, row in db.execute(
                'SELECT id,event FROM events WHERE owner=? AND id>? ORDER BY id', (self._owner, after))]

    def snapshot(self) -> dict:
        with self._transaction() as db:
            tasks, scopes = self._sync(db, changed_tasks=self._expire(db, time.time()))
        return advice(tasks, scopes)
