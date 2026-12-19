"""Проекция зависимостей задачи при регистрации. Без сниппетов и текстов узлов."""
from __future__ import annotations

from collections import defaultdict, deque
from fnmatch import fnmatchcase
from hashlib import blake2s
from itertools import combinations
import os
import re
import stat

from . import common, nav, orchestration as orch, review_graph, review_scope
from ._task_copies import _source


def import_scope(project, task, lines):
    """Изолируем ошибки отдельных строк только у импортированных задач, не у запросов на запись."""
    rules, unresolved = [], []
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        location = f'{project}, задача {task}, строка {number}'
        if len(rules) + len(unresolved) >= 256:
            raise ValueError(f'{location}: больше 256 правил scope')
        try:
            # Запрет не является целью чтения: !.env* допустим и сохраняет приоритет.
            if line.startswith('!'):
                _, deny = review_scope._rules(['**', line])
                if not deny[0].isprintable() or ':' in deny[0]:
                    raise ValueError('Недопустимая маска запрета')
            else:
                allow, _ = review_scope._rules([line])
                orch._path(allow[0], template=True)
        except ValueError as exc:
            # Не выдаём текст недоверенной строки, даже в сообщении о ней.
            unresolved.append({'reason': 'invalid_mask', 'line': number, 'message': f'{location}: {exc}'})
        else:
            rules.append(line)
    if not any(not line.startswith('!') for line in rules):
        if not unresolved:
            raise ValueError(f'{project}, задача {task}: в scope нужна хотя бы одна разрешающая маска')
        rules.clear()
    return rules, unresolved


def expand(root, tasks, *, templates=False):
    """Один обход на проект, без перехода по ссылкам. Явные пути не обязаны существовать."""
    prefixes = {re.split(r'[*?[]', pattern, 1)[0].rpartition('/')[0] for t in tasks for pattern in t.masks}

    def incomplete(_error=None):
        for task in tasks:
            task.partial = True

    visited = 0
    for directory, dirs, files, fd in os.fwalk(root, onerror=incomplete):
        prefix = os.path.relpath(directory, root)
        prefix = '' if prefix == '.' else prefix + '/'
        if prefix and ('.git' in dirs or '.git' in files):
            dirs.clear()
            continue
        visited += len(dirs) + len(files)
        if visited > 50000:
            incomplete()
            return
        dirs[:] = sorted(d for d in dirs if d not in {'node_modules', '.venv', '__pycache__', 'graphify-out'}
                         and orch._valid_file(prefix + d)
                         and any(not p or p == prefix + d or p.startswith(prefix + d + '/')
                                 or prefix.startswith(p + '/') for p in prefixes))
        for name in sorted(files):
            sf = prefix + name
            if not orch._valid_file(sf, template=templates):
                continue
            for task in tasks:
                if not task.matches(sf) or sf in task.files:
                    continue
                if len(task.files) >= 256:
                    task.partial = True
                    tasks = [t for t in tasks if t is not task]
                    if not tasks:
                        return
                    continue
                try:
                    if stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                        task.files.add(sf)
                except OSError:
                    task.partial = True


def _advance(patterns, char):
    """Остатки масок после одного символа; **/ пропускает целые сегменты, * — нет."""
    result = set()
    for mask in patterns:
        while mask:
            if mask == '**':
                result.add(mask)
                break
            if mask.startswith('**/'):
                if char != '/':
                    result.add('*/' + mask)
                mask = mask[3:]
                continue
            if mask[0] == '*':
                if char != '/':
                    result.add(mask)
                mask = mask[1:]
                continue
            end = mask.find(']', 2) if mask[0] == '[' else -1
            if end != -1:
                if char != '/' and fnmatchcase(char, mask[:end + 1]):
                    result.add(mask[end + 1:])
            elif mask[0] == char or (mask[0] == '?' and char != '/'):
                result.add(mask[1:])
            break
    return frozenset(result)


def _intersection(a, b):
    """Ищем свидетельство пересечения с учётом запретов даже до создания файлов.

    Состояние состоит из остатков двух наборов разрешений и объединения запретов.
    Наружу не отдаём выдуманный путь. При исчерпании бюджета явно помечаем неполноту.
    """
    start = frozenset(a.masks), frozenset(b.masks), frozenset(a.exclude + b.exclude)
    chars = set('x0a./_-') | set(''.join((*start[0], *start[1], *start[2])))
    # Для диапазонов нужны представители классов по обе стороны границы.
    chars.update(chr(ord(c) + 1) for c in tuple(chars) if ord(c) < 0x10ffff)
    alphabet = sorted(c for c in chars if c.isprintable() and c not in ':\\')
    queue = deque([(start, '')])
    seen = set()
    budget = 100000
    while queue:
        state, path = queue.popleft()
        key = state, not path or path.endswith('/')
        if key in seen:
            continue
        seen.add(key)
        if not key[1] and a.matches(path) and b.matches(path) and orch._valid_file(path, template=True):
            return True
        if len(path) >= 384:
            continue
        budget -= len(alphabet) * sum(map(len, state))
        if budget < 0:
            a.partial = b.partial = True
            break
        for char in alphabet:
            if char == '/' and key[1]:
                continue
            left = _advance(state[0], char)
            if left and (right := _advance(state[1], char)):
                queue.append(((left, right, _advance(state[2], char)), path + char))
    return False


def mask_conflicts(plans, conflicts):
    """Бронь включает также ещё не созданные файлы другой задачи."""
    if not any(t.masks for t in plans.values()):
        return
    for a, b in combinations((t for t in plans.values() if t.change != 'read'), 2):
        if a.project != b.project or not (a.masks or b.masks) or not a.files.isdisjoint(b.files):
            continue
        path = next((sf for t, other in ((a, b), (b, a)) if t.masks
                     for sf in sorted(other.files) if t.matches(sf)), None)
        if path:
            conflicts.append({'kind': 'file', 'tasks': [a.name, b.name], 'project': a.project, 'file': path})
        elif a.masks and b.masks and _intersection(a, b):
            conflicts.append({'kind': 'scope', 'tasks': [a.name, b.name], 'project': a.project, 'inferred': True})


def _graph(project, root):
    from . import workspace
    roots = {project: root}
    if project not in workspace.graph_names(roots):
        return None
    from . import mcp_server
    return mcp_server._workspace_graphs(roots, required=False).get(project)


def _key(nid):
    return blake2s(nid.encode(), digest_size=16).hexdigest()


def _outgoing(task, graph):
    """Одно ребро от выбранных символов или определений в файле; не теряем запись при чтении той же таблицы."""
    owners = {nid: loc['file'] for nid, loc in task.nodes.items()}
    for sf in sorted(task.files - task.scoped):
        rows = graph.query("MATCH (n:Entity) WHERE n.source_file = $file AND n.file_type = 'code' "
                           "RETURN n.id ORDER BY n.id LIMIT 257", params={'file': sf}).result_set
        task.partial |= len(rows) > 256
        owners.update((r[0], sf) for r in rows[:256])
    if not owners:
        return []
    rows = graph.query(nav._hop_query('out') + ' ORDER BY parent, m.id, rel LIMIT 1025',
                       params={'ids': list(owners), 'rels': sorted(nav.DEPENDENCY_RELS), 'all': False}).result_set
    task.partial |= len(rows) > 1024
    edges = set()
    for parent, relation, nid, _, _, sf in rows[:1024]:
        if (orch._valid_file(sf) and sf != '.') or (not sf and relation.startswith(('reads_', 'writes_'))):
            edges.add((owners[parent], sf or '', relation, _key(nid)))
    return sorted(edges)


class _LocalFiles:
    """Проверяем только кандидатов импорта, не обходим всё дерево ради одной задачи."""
    def __init__(self, root):
        self.root = root
        self.ignore = common.load_ignore_patterns(root)

    def __contains__(self, sf):
        if not orch._valid_file(sf) or not common.is_graph_code(sf, self.ignore):
            return False
        path = common.source_path(self.root, sf)
        return path is not None and path.is_file()


def _imports(task, root):
    files = _LocalFiles(root)
    edges = set()
    for sf in sorted(task.files):
        if not sf.endswith(('.py', '.ts', '.js', '.tsx', '.jsx', '.mjs', '.cjs', '.mts', '.cts')) or sf not in files:
            continue
        text = _source(root, sf)
        if not text:
            continue
        module = review_graph._parse(sf, text.encode(), changed=False)
        for path in sorted(module.imports):
            target = review_graph._target(sf, path, files)
            if target and target != sf:
                edges.add((sf, target, 'imports', None))
                if len(edges) >= 256:
                    task.partial = True
                    return sorted(edges)
    return sorted(edges)


def project_scope(task, root, graphs):
    """Запросы к индексу выполняются вне транзакции реестра."""
    from redis.exceptions import RedisError
    original = task.files.copy()
    try:
        graph = graphs.get(task.project) if graphs is not None else _graph(task.project, root)
        orch._resolve({task.name: task}, {task.project: graph}, registration=True)
        links = _outgoing(task, graph) if graph is not None else _imports(task, root)
    except RedisError:
        # Сервер мог исчезнуть посреди разрешения селекторов. Не смешиваем полуснимки.
        task.files = original
        task.nodes.clear()
        task.scoped.clear()
        task.planned.clear()
        task.unresolved.clear()
        task.partial = True
        graph = None
        orch._resolve({task.name: task}, {}, registration=True)
        links = _imports(task, root)
    for sf in task.files:
        if not common.source_path(root, sf):
            raise ValueError('Недопустимый путь или ссылка в области задачи')
    # Даже метки узлов могут оказаться фрагментами кода. Сохраняем только идентичность и путь.
    nodes = {_key(nid): {'project': task.project, 'file': loc['file'], 'line': loc['line']}
             for nid, loc in task.nodes.items()}
    return {'nodes': nodes, 'scoped': sorted(task.scoped), 'planned': sorted(task.planned, key=str),
            'links': links, 'indexed': graph is not None, 'partial': task.partial}


def _dependencies(plans, scopes, by_file, conflicts):
    deps = {}
    for name, task in plans.items():
        for provider in task.depends:
            deps[name, provider, 'declared'] = {'from': name, 'to': provider, 'relation': 'declared'}
        for source, target, relation, token in scopes[name]['links']:
            for provider in by_file.get((task.project, target), ()):
                if provider == name:
                    continue
                other = plans[provider]
                if token and target in other.scoped and token not in other.nodes:
                    continue
                key = name, provider, relation
                if key not in deps:
                    deps[key] = {'from': name, 'to': provider, 'relation': relation,
                                 'source': {'project': task.project, 'file': source},
                                 'target': {'project': task.project, 'file': target},
                                 'inferred': not token or common.relation_kind(relation) == 'inferred'}
    orch._shared_resources(plans, ((name, source, relation, token) for name in plans
                                   for source, _, relation, token in scopes[name]['links']), conflicts)
    return list(deps.values())


def advice(tasks, scopes):
    plans, claims = {}, defaultdict(list)
    by_file = defaultdict(list)
    for row in tasks:
        name, project = row['id'], row['project']
        scope = scopes[name]
        task = orch._Task(name, row['agent'], project, row['change'], set(row['files']),
                          row['symbols'], row['depends_on'], row['contracts'], scoped=set(scope['scoped']),
                          nodes=scope['nodes'], planned={tuple(item) for item in scope['planned']},
                          unresolved=row['unresolved'], masks=row.get('masks', []), exclude=row.get('exclude', []))
        plans[name] = task
        for sf in row['files']:
            by_file[project, sf].append(name)
        if task.change != 'read':
            for mask in task.masks:
                claims[project, 'mask', mask].append(name)
            for kind in ('file', 'symbol', 'contract'):
                for target in row[kind + 's']:
                    claims[project, kind, target].append(name)
    reservations = [{'project': p, 'kind': k, 'target': t, 'tasks': names, 'advisory': True}
                    for (p, k, t), names in claims.items()]
    _, conflicts = orch._overlaps(plans, by_file)
    for row in tasks:
        row['partial'] |= plans[row['id']].partial
    dependencies = _dependencies(plans, scopes, by_file, conflicts)
    schedule = orch._advice(plans, dependencies, conflicts)
    return {'tasks': tasks, 'reservations': reservations, 'conflicts': conflicts,
            'dependencies': dependencies, **schedule}
