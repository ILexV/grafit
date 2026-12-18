"""Проекция зависимостей задачи при регистрации. Без сниппетов и текстов узлов."""
from __future__ import annotations

from collections import defaultdict
from hashlib import blake2s
from pathlib import Path

from . import common, nav, orchestration as orch, review_graph
from ._task_copies import _source


def _graph(project, root):
    # Сначала путь, затем имя: разные workspace могут использовать одинаковый alias.
    registry = common.load_registry()
    candidates = [name for name, directory in registry.items() if Path(directory).resolve() == root]
    preferred = common.graph_name(project)
    if preferred in candidates:
        name = preferred
    elif len(candidates) == 1:
        name = candidates[0]
    else:
        return None
    stored = common.load_meta().get(name, {}).get('root')
    if stored and Path(stored).resolve() != root:
        return None
    # Учитываем в том числе переданные серверу --host и --port.
    from . import mcp_server
    return mcp_server._workspace_graphs({name: root}, required=False).get(name)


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
                          unresolved=row['unresolved'])
        plans[name] = task
        for sf in row['files']:
            by_file[project, sf].append(name)
        if task.change != 'read':
            for kind in ('file', 'symbol', 'contract'):
                for target in row[kind + 's']:
                    claims[project, kind, target].append(name)
    reservations = [{'project': p, 'kind': k, 'target': t, 'tasks': names, 'advisory': True}
                    for (p, k, t), names in claims.items()]
    _, conflicts = orch._overlaps(plans, by_file)
    dependencies = _dependencies(plans, scopes, by_file, conflicts)
    schedule = orch._advice(plans, dependencies, conflicts)
    return {'tasks': tasks, 'reservations': reservations, 'conflicts': conflicts,
            'dependencies': dependencies, **schedule}
