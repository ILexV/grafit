"""Координация активных задач по явным декларациям, без доступа к сессиям агентов.

Область анализа — только переданные проекты. Потребитель зависит от поставщика,
совместная правка разводит задачи по разным этапам без выдуманной зависимости.
"""
from __future__ import annotations

from collections import defaultdict
from contextvars import copy_context
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path, PurePosixPath
import re

from . import common, compatibility, contracts, dupes, insights, nav, review_scope, workspace
from ._task_copies import copies


_CHANGES = {'add', 'edit', 'read', 'rename', 'signature', 'delete'}
_BREAKING = {'rename', 'signature', 'delete'}
_NAME = re.compile(r'[\w@][\w .:@/+\-]{0,95}')
_LABEL = re.compile(r'[\w.$@<>+`():,#~\[\] -]{1,160}')


def _valid_file(sf, *, template=False):
    if (not isinstance(sf, str) or not 0 < len(sf) <= 384 or not sf.isprintable()
            or sf.startswith('/') or ':' in sf or '\\' in sf):
        return False
    path = PurePosixPath(sf)
    # Только имя шаблона в декларации: родительские каталоги, другие признаки
    # секрета и все пути чтения по-прежнему проверяются без исключений.
    if template and path.name.lower().endswith(('.example', '.template')):
        path = path.with_name(re.sub(r'(?<![^._-])env(?=[._-])', 'sample', path.name, flags=re.I))
    return not common.is_sensitive(str(path)) and not any(contracts._PRIVATE.search(p) for p in path.parts)


def _path(sf, *, prefix=False, template=False):
    if not _valid_file(sf, template=template) or (not prefix and str(PurePosixPath(sf)) == '.'):
        raise ValueError('Нужен относительный путь внутри проекта, без секретов')
    return str(PurePosixPath(sf))


def _list(row, key, size):
    values = row.get(key, [])
    if not isinstance(values, list) or len(values) > size or any(not isinstance(v, str) for v in values):
        raise ValueError(f'{key}: нужен список до {size} строк')
    return values


@dataclass
class _Task:
    name: str
    agent: str
    project: str
    change: str
    files: set[str]
    selectors: list[str]
    depends: list[str]
    contracts: list[str] = field(default_factory=list)
    # Указание символа сужает область файла; перечисление файла не означает
    # одновременную правку всех его функций.
    scoped: set[str] = field(default_factory=set)
    nodes: dict = field(default_factory=dict)
    planned: set = field(default_factory=set)
    unresolved: list = field(default_factory=list)
    risks: list = field(default_factory=list)
    partial: bool = False
    masks: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)

    def denied(self, sf):
        return any(review_scope._matches(sf, mask) for mask in self.exclude)

    def matches(self, sf):
        return any(review_scope._matches(sf, mask) for mask in self.masks) and not self.denied(sf)


def _parse(roots, tasks, architecture, limit, *, registration=False, imported=0):
    if (not isinstance(roots, dict) or not 1 <= len(roots) <= 8
            or not isinstance(tasks, list) or len(tasks) > 32
            or type(limit) is not int or not 1 <= limit <= 100):
        raise ValueError('Нужно 1–8 проектов, до 32 задач и limit от 1 до 100')
    if not isinstance(architecture, dict) or not architecture.keys() <= roots.keys():
        raise ValueError('architecture: нужна карта выбранных проектов')
    modules = {}
    for project, root in roots.items():
        if (not isinstance(project, str) or not _NAME.fullmatch(project)
                or root.absolute() == Path(root.anchor) or not common.source_path(root, '.')):
            raise ValueError('Некорректное имя или корень проекта')
        mapping = architecture.get(project, {})
        if not isinstance(mapping, dict) or len(mapping) > 128:
            raise ValueError('architecture: до 128 префиксов на проект')
        for prefix, identifier in mapping.items():
            key = project, _path(prefix, prefix=True)
            if key in modules or not isinstance(identifier, str) or not _NAME.fullmatch(identifier):
                raise ValueError('architecture: нужны уникальные префиксы и идентификаторы узлов')
            modules[key] = identifier
    plans = {}
    count = 0
    for index, row in enumerate(tasks):
        if not isinstance(row, dict):
            raise ValueError('Каждая задача должна быть объектом')
        name, agent, project = (row.get(k) for k in ('task', 'agent', 'project'))
        if (not all(isinstance(x, str) and _NAME.fullmatch(x) for x in (name, agent, project))
                or project not in roots or name in plans):
            raise ValueError('Нужны уникальный task, agent и выбранный project')
        change = row.get('change', 'edit')
        if not isinstance(change, str) or change not in _CHANGES:
            raise ValueError('change: add, edit, read, rename, signature или delete')
        files = _list(row, 'files', 256)
        symbols = _list(row, 'symbols', 128)
        claims = _list(row, 'contracts', 128)
        if any(not re.fullmatch(r'[\w .:/{}@*+#-]{1,256}', c) or not c.strip()
               or common.is_sensitive(c) or '://' in c for c in claims):
            raise ValueError('Нужны имена контрактов без URL и параметров запроса')
        count += len(symbols) + len(claims)
        issues = row['unresolved'] if index < imported else []
        if count > 128 or not (files or symbols or claims or registration or issues):
            raise ValueError('Укажи files, symbols или contracts для каждой задачи, до 128 символов и контрактов')
        for s in symbols:
            if not s.strip() or len(s) > 512 or not s.isprintable() or common.is_sensitive(s):
                raise ValueError('Недопустимый селектор символа')
            if not s.startswith('@id:') and (m := nav._FILE_SELECTOR.fullmatch(s)):
                _path(m[1])
        plan = plans[name] = _Task(name, agent, project, change, set(),
                                   list(dict.fromkeys(symbols)), list(dict.fromkeys(_list(row, 'depends_on', 32))),
                                   list(dict.fromkeys(' '.join(c.split()) for c in claims)),
                                   unresolved=issues, partial=bool(issues))
        if files:
            allow, deny = review_scope._rules(files)
            # Маски запрета (включая !.env*) никогда не являются целью чтения.
            plan.exclude = list(dict.fromkeys(deny))
            for sf in dict.fromkeys(_path(f, template=not registration) for f in allow):
                if any(c in sf for c in '*?['):
                    plan.masks.append(sf)
                elif not plan.denied(sf):
                    plan.files.add(sf)
    if any(not _NAME.fullmatch(dep) or (not registration and dep not in plans) or dep == t.name
           for t in plans.values() for dep in t.depends):
        raise ValueError('depends_on: укажи другую задачу из этого запроса')
    from ._task_scope import expand
    for project, root in roots.items():
        wildcard = [t for t in plans.values() if t.project == project and t.masks]
        if wildcard:
            expand(root, wildcard, templates=not registration)
    return plans, modules


def _indexes(roots, graphs, names):
    out = {}
    for project, root in roots.items():
        # Не привязываем к дереву без графа метаданные одноимённого проекта реестра.
        if graphs.get(project) is None:
            out[project] = {'graph': names.get(project), 'available': False, 'state': 'unknown',
                            'stale': None, 'reason': 'no_graph'}
            continue
        from . import inventory
        f = common.graph_freshness(names[project], root)
        meta = f['graph']
        known = f['state'] != 'unknown' or f.get('reason') == 'missing_manifest'
        drift = inventory.drift(f, root)
        stale = common.is_stale(f) if known else None
        if known and drift['code_files'] == 0 and drift['docs_files']:
            stale = False
        out[project] = {'graph': names[project], 'available': True, 'state': f['state'],
                        'stale': stale, **drift,
                        'behind': f.get('behind'), 'reason': f.get('reason'),
                        'changed_files': len(f['code_changed']) if f.get('code_changed') is not None else None,
                        **{k: meta.get(k) for k in ('built_at', 'short', 'nodes', 'edges')}}
    return out


def _location(project, node):
    loc = re.match(r'L?(\d{1,10})', str(node.get('loc') or ''))
    label = node.get('label') or ''
    return {'project': project, 'file': node['sf'], 'line': int(loc[1]) if loc else None,
            'label': label if _LABEL.fullmatch(label) else None}


def _resolve(plans, graphs, *, registration=False, names=None):
    # Кэш в пределах запроса: повторный селектор не требует нового обхода.
    cache = {}
    pending = []
    active = None
    for t in plans.values():
        graph = graphs.get(t.project)
        if t.selectors and graph is not None and not registration and active != t.project:
            common.use_layers(names[t.project])
            active = t.project
        # Один явный файл ограничивает поиск одноимённых символов. Не сужаем
        # остальные селекторы по файлам, найденным уже в процессе обхода.
        scope = next(iter(t.files)) if len(t.files) == 1 and not t.masks else None
        for raw in t.selectors:
            selector = f'{scope}:{raw}' if scope and ':' not in raw else raw
            key = t.project, selector
            if key not in cache:
                if registration and graph is not None:
                    node = nav.resolve_node(graph, selector)
                    if node and node['match'] != 'exact':
                        node = None
                    cache[key] = {'alternatives': True} if node and node['ambiguous'] else {'symbol': node}
                else:
                    cache[key] = insights.risk(graph, selector) if graph is not None else {}
            risk = cache[key]
            node = risk.get('symbol')
            if node and 'alternatives' not in risk and _valid_file(node['sf']):
                if t.denied(node['sf']):
                    t.unresolved.append({'selector': selector, 'reason': 'excluded'})
                    continue
                t.files.add(node['sf'])
                t.scoped.add(node['sf'])
                if node['id'] not in t.nodes:
                    t.nodes[node['id']] = _location(t.project, node)
                    if not registration:
                        t.risks.append(risk)
                continue
            reason = 'ambiguous' if 'alternatives' in risk else 'unavailable' if graph is None else 'not_found'
            t.unresolved.append({'selector': selector, 'reason': reason})
            if not selector.startswith('@id:') and (m := nav._FILE_SELECTOR.fullmatch(selector)):
                sf = _path(m[1])
                if t.denied(sf):
                    t.unresolved[-1]['reason'] = 'excluded'
                    continue
                t.files.add(sf)
                t.scoped.add(sf)
                if reason != 'ambiguous' and _LABEL.fullmatch(m[3]):
                    t.planned.add((sf, nav._bare(m[3]), int(m[2]) if m[2] else None))
        if graph is not None and not registration:
            files = t.files - t.scoped
            if files:
                pending.append((t, files))

    # Делим оба бюджета между задачами с файловой областью и графом.
    # Неиспользованная доля остаётся следующим задачам.
    symbols_left, files_left = 32, 128
    for i, (t, files) in enumerate(pending):
        graph = graphs[t.project]
        if active != t.project:
            common.use_layers(names[t.project])
            active = t.project
        remaining = len(pending) - i
        extra = symbols_left // remaining
        file_budget = files_left // remaining
        for sf in sorted(files):
            if sf.lower().endswith(('.example', '.template')) and not _valid_file(sf):
                continue
            if not extra or not file_budget:
                t.partial = True
                break
            file_budget -= 1
            files_left -= 1
            rows = graph.query("MATCH (n:Entity) WHERE n.source_file = $sf AND n.file_type = 'code' "
                               "RETURN n.id, n.label, n.file_type, n.source_file, n.source_location "
                               "ORDER BY n.id LIMIT 17", params={'sf': sf}).result_set
            t.partial |= len(rows) > 16
            fragments = dupes.fragment_ids(graph, rows[:16]) if rows else set()
            for nid, label, _, _, _ in rows[:16]:
                if nid in fragments and dupes.is_symbol_node(label, sf):
                    continue
                key = t.project, f'@id:{nid}'
                if key not in cache:
                    if not extra:
                        t.partial = True
                        break
                    cache[key] = insights.risk(graph, key[1])
                    extra -= 1
                    symbols_left -= 1
                risk = cache[key]
                if 'dependents' in risk:
                    t.risks.append(risk)


class _Overlay:
    """Привязка к ID внешней схемы по самому длинному префиксу пути."""
    def __init__(self, modules, limit):
        self.modules = modules
        self.limit = limit
        self.nodes = {}
        self.edges = set()
        self.partial = False

    def mark(self, project, sf, task, role):
        path = PurePosixPath(sf)
        module = next((self.modules[project, p] for p in (sf, *map(str, path.parents))
                       if (project, p) in self.modules), None)
        if module is None:
            module = path.parts[0] if len(path.parts) > 1 else '.'
        key = project, module
        if key not in self.nodes:
            if len(self.nodes) >= self.limit:
                self.partial = True
                return None
            self.nodes[key] = {'id': f'n{len(self.nodes)}', 'project': project, 'module': module,
                               'touched': [], 'affected': []}
        node = self.nodes[key]
        if task not in node[role]:
            node[role].append(task)
        return node['id']

    def link(self, source, target, task, relation):
        a, b = (self.mark(loc['project'], loc['file'], task, 'affected') for loc in (source, target))
        if a and b and a != b:
            if len(self.edges) < self.limit:
                self.edges.add((a, b, relation))
            elif (a, b, relation) not in self.edges:
                self.partial = True

    def result(self):
        nodes = list(self.nodes.values())
        edges = [{'from': a, 'to': b, 'relation': rel} for a, b, rel in sorted(self.edges)]
        mermaid = ['flowchart LR', '  classDef touched stroke:#d97706,stroke-width:3px']
        for n in nodes:
            label = re.sub(r'[^\w ./:-]', '_', f"{n['project']}: {n['module']}")
            mermaid.append(f'  {n["id"]}["{label}"]' + (':::touched' if n['touched'] else ''))
        for e in edges:
            rel = re.sub(r'[^\w.-]', '_', e['relation'])
            mermaid.append(f"  {e['from']} -->|{rel}| {e['to']}")
        return {'nodes': nodes, 'edges': edges, 'mermaid': '\n'.join(mermaid)}


def _overlaps(plans, by_file):
    symbols = defaultdict(list)
    locations = {}
    for t in plans.values():
        for nid, loc in t.nodes.items():
            key = t.project, nid
            symbols[key].append(t.name)
            locations[key] = loc
        for sf, label, line in sorted(t.planned, key=str):
            key = t.project, sf, label, line
            symbols[key].append(t.name)
            locations[key] = {'project': t.project, 'file': sf, 'label': label, 'line': line}
    shared, conflicts, exact = [], [], set()
    claims = defaultdict(list)
    for t in plans.values():
        for contract in t.contracts:
            claims[t.project, 'contract', contract].append(t.name)
        for item in t.unresolved:
            if item['reason'] == 'excluded' or 'selector' not in item:
                continue
            selector = item['selector']
            if selector.startswith('@id:') or not nav._FILE_SELECTOR.fullmatch(selector):
                claims[t.project, 'symbol', selector].append(t.name)
    for (project, kind, target), names in claims.items():
        if len(names) > 1:
            shared.append({'project': project, 'kind': kind, 'target': target, 'tasks': names,
                           'agents': sorted({plans[n].agent for n in names})})
            for a, b in combinations((n for n in names if plans[n].change != 'read'), 2):
                conflicts.append({'kind': kind, 'tasks': [a, b], 'project': project, 'target': target})
    for key, names in symbols.items():
        if len(names) < 2:
            continue
        loc = locations[key]
        kind = 'symbol' if len(key) == 2 else 'planned_symbol'
        shared.append({**loc, 'kind': kind, 'tasks': names, 'agents': sorted({plans[n].agent for n in names})})
        for a, b in combinations((n for n in names if plans[n].change != 'read'), 2):
            conflicts.append({'kind': kind, 'tasks': [a, b], **loc})
            exact.add((a, b, loc['file']))
    for (project, sf), names in by_file.items():
        for a, b in combinations((n for n in names if plans[n].change != 'read'), 2):
            if (a, b, sf) not in exact:
                conflicts.append({'kind': 'file', 'tasks': [a, b], 'project': project, 'file': sf})
    from ._task_scope import mask_conflicts
    mask_conflicts(plans, conflicts)
    return shared, conflicts


def _relations(plans, by_file, roots, overlay, limit):
    deps, impact = {}, {}
    for t in plans.values():
        for other in t.depends:
            deps[t.name, other, 'declared'] = {'from': t.name, 'to': other, 'relation': 'declared'}
        item = impact[t.name] = {'symbols': [], 'consumers': [], 'tests': [], 'contracts': [],
                                 'truncated': t.partial}
        seen_tests = set()
        for risk in t.risks:
            node = _location(t.project, risk['symbol'])
            if len(item['symbols']) < limit:
                item['symbols'].append({**node, 'level': risk['level'], 'direct': risk['direct'],
                                        'direct_tests': risk['direct_tests']})
            else:
                item['truncated'] = True
            item['truncated'] |= risk['truncated']
            for test in risk['tests']:
                sf = test['sf']
                if not _valid_file(sf) or sf in seen_tests:
                    continue
                if len(item['tests']) == limit:
                    item['truncated'] = True
                    break
                seen_tests.add(sf)
                item['tests'].append({'file': sf, 'confidence': test['confidence']})
            for dep in risk['dependents']:
                sf = dep['sf']
                if not _valid_file(sf):
                    continue
                source = _location(t.project, dep)
                relation = dep['relation'] if dep['depth'] == 1 else 'indirect'
                edge = {'source': source, 'target': node, 'relation': relation, 'inferred': dep['inferred']}
                if len(item['consumers']) < limit:
                    item['consumers'].append(edge)
                    overlay.link(source, node, t.name, relation)
                else:
                    item['truncated'] = True
                for other in by_file.get((t.project, sf), ()):
                    client = plans[other]
                    if other != t.name and (sf not in client.scoped or dep['id'] in client.nodes):
                        deps.setdefault((other, t.name, relation), {'from': other, 'to': t.name, **edge})
    if by_file:
        for link in contracts.links(roots):
            # В отличие от передачи события, зависимость идёт от слушателя
            # к издателю. Для HTTP и DTO исходная стрелка уже верна.
            target, source = compatibility._flow(link)
            if not all(_valid_file(loc['file']) for loc in (source, target)):
                continue
            callers, providers = (by_file.get((loc['project'], loc['file']), ()) for loc in (source, target))
            if not (callers or providers):
                continue
            rel = link['relation']
            # Текст маршрута/события не нужен: места в коде точнее и безопаснее.
            edge = {'source': source, 'target': target, 'relation': rel, 'inferred': True,
                    'confidence': link['confidence']}
            for name in dict.fromkeys((*callers, *providers)):
                item = impact[name]
                if len(item['contracts']) < limit:
                    item['contracts'].append(edge)
                    overlay.link(source, target, name, rel)
                else:
                    item['truncated'] = True
            for a in callers:
                for b in providers:
                    if a != b:
                        deps.setdefault((a, b, rel), {'from': a, 'to': b, **edge})
    return impact, list(deps.values())


def _resource_edges(plans, graphs):
    """Общий идентификатор таблицы, поля или состояния важнее совпадения имён."""
    grouped = defaultdict(lambda: defaultdict(dict))
    for task in plans.values():
        if task.change == 'read' or graphs.get(task.project) is None:
            continue
        for risk in task.risks:
            node = risk['symbol']
            grouped[task.project][node['id']][task.name] = node['sf']
    rels = sorted(r for r in nav.DEPENDENCY_RELS if r.startswith(('reads_', 'writes_')))
    for project, owners in grouped.items():
        if len({name for group in owners.values() for name in group}) < 2:
            continue
        rows = common.query_all(graphs[project], nav._hop_query('out'), 'parent, m.id, rel',
                                {'ids': list(owners), 'rels': rels, 'all': False})
        for parent, relation, nid, _, _, sf in rows:
            if not sf or _valid_file(sf):
                for name, source in owners[parent].items():
                    yield name, source, relation, nid


def _shared_resources(plans, edges, conflicts):
    access = defaultdict(dict)
    for name, source, relation, token in edges:
        if not token or not relation.startswith(('reads_', 'writes_')) or plans[name].change == 'read':
            continue
        owners = access[plans[name].project, token]
        if name not in owners or relation.startswith('writes_'):
            owners[name] = source, relation
    seen = set()
    for (project, _), owners in access.items():
        for a, b in combinations(sorted(owners), 2):
            left, right = owners[a], owners[b]
            if (a, b) in seen or left[0] == right[0] or not any(
                    rel.startswith('writes_') for rel in (left[1], right[1])):
                continue
            seen.add((a, b))
            conflicts.append({'kind': 'shared_resource', 'tasks': [a, b], 'project': project,
                              'files': [left[0], right[0]], 'relations': [left[1], right[1]]})


def _schedule(plans, dependencies, conflicts):
    """Kahn по готовым задачам; конфликт — нельзя параллельно, но направление не задано."""
    needs = {name: set() for name in plans}
    exclude = defaultdict(set)
    for dep in dependencies:
        needs[dep['from']].add(dep['to'])
    for conflict in conflicts:
        a, b = conflict['tasks']
        exclude[a].add(b)
        exclude[b].add(a)
    batches = []
    while needs:
        busy, batch = set(), []
        for name, wait in needs.items():
            if not wait and name not in busy:
                batch.append(name)
                busy.update(exclude[name])
        if not batch:
            break
        batches.append(batch)
        for name in batch:
            del needs[name]
        for wait in needs.values():
            wait.difference_update(batch)

    # Заблокированные потомки и отсутствующие поставщики не являются участниками цикла.
    reach = {}
    for name in needs:
        seen, todo = set(), [name]
        while todo:
            current = todo.pop()
            if current not in seen:
                seen.add(current)
                todo.extend(needs.get(current, ()))
        reach[name] = seen
    cycles, grouped = [], set()
    for name in needs:
        if name not in grouped:
            component = [n for n in needs if name in reach[n] and n in reach[name]]
            if len(component) > 1 or name in needs[name]:
                cycles.append(component)
            grouped.update(component)
    return {'order': [n for batch in batches for n in batch], 'batches': batches, 'cycles': cycles,
            'blocked': list(needs), 'missing': sorted({n for wait in needs.values() for n in wait if n not in plans})}


def _advice(plans, dependencies, conflicts):
    for dep in dependencies:
        a, b = dep['from'], dep['to']
        if dep['relation'] == 'declared' or 'read' in (plans[a].change, plans[b].change):
            continue
        breaking = plans[b].change in _BREAKING
        if not breaking and all(dep['source'][k] == dep['target'][k] for k in ('project', 'file')):
            continue
        conflicts.append({'kind': 'breaking_dependency' if breaking else 'semantic_dependency',
                          'tasks': [a, b], 'relation': dep['relation'], 'source': dep['source'],
                          'target': dep['target'], 'inferred': dep['inferred']})
    return _schedule(plans, dependencies, conflicts)


def analyze(roots: dict[str, Path], graphs: dict, tasks: list[dict] | None = None, *,
            architecture: dict[str, dict[str, str]] | None = None, limit: int = 30,
            active: bool = False, usage: bool = False) -> dict:
    """Снимок совместной работы. task, agent, project обязательны; files, symbols и contracts
    задают область. change: edit (по умолчанию), add, delete, rename, signature или read.
    depends_on — ID задач запроса. architecture: проект → префикс пути → ID модуля.
    limit ограничивает каждую выдачу находок, но не перечень задач, агентов и индексов.
    usage добавляет локальную статистику вызовов по графам этих проектов.
    """
    imported = []
    if tasks is None or active:
        if not 1 <= len(roots) <= 8 or tasks is not None and not isinstance(tasks, list):
            raise ValueError('Нужно 1–8 проектов, tasks — список задач')
        imported = workspace.active_tasks(roots)
        tasks = [*imported, *(tasks or ())]
    plans, modules = _parse(roots, tasks, {} if architecture is None else architecture, limit, imported=len(imported))
    names = workspace.graph_names(roots)
    # Псевдонимы workspace могут схлопнуться в одно имя БД (app-ui и app_ui).
    # Не использовать чужие символы, слои и метаданные даже при совпадении имени.
    if graphs:
        meta = common.load_meta()
        for p in roots:
            if graphs.get(p) is not None and p not in names:
                names[p] = getattr(roots, 'preferred', {}).get(p) or common.graph_name(p)
        graphs = {p: graphs[p] for p, root in roots.items() if graphs.get(p) is not None
                  and (not (stored := meta.get(names[p], {}).get('root'))
                       or Path(stored).resolve() == root.resolve())}
    copy_context().run(_resolve, plans, graphs, names=names)
    overlay = _Overlay(modules, limit)
    by_file = defaultdict(list)
    agents = defaultdict(list)
    rows = []
    for t in plans.values():
        agents[t.agent].append(t.name)
        for sf in sorted(t.files):
            by_file[t.project, sf].append(t.name)
            overlay.mark(t.project, sf, t.name, 'touched')
        rows.append({'task': t.name, 'agent': t.agent, 'project': t.project, 'change': t.change,
                     'files': sorted(t.files), 'symbols': list(t.nodes.values()), 'contracts': t.contracts,
                     'masks': t.masks, 'exclude': t.exclude, 'unresolved': t.unresolved})
    shared, conflicts = _overlaps(plans, by_file)
    impact, dependencies = _relations(plans, by_file, roots, overlay, limit)
    _shared_resources(plans, _resource_edges(plans, graphs), conflicts)
    advice = _advice(plans, dependencies, conflicts)
    duplicates, partial = copies(roots, graphs, plans.values(), limit)
    conflict_counts = defaultdict(int)
    for conflict in conflicts:
        for agent in {plans[n].agent for n in conflict['tasks']}:
            conflict_counts[agent] += 1
    stats = [{'agent': agent, 'tasks': names, 'projects': sorted({plans[n].project for n in names}),
              'files': len({(plans[n].project, f) for n in names for f in plans[n].files}),
              'symbols': len({(plans[n].project, i) for n in names for i in plans[n].nodes}),
              'conflicts': conflict_counts[agent]}
             for agent, names in agents.items()]
    if usage:
        from . import mcp_server, telemetry
        advice['usage'] = telemetry.summary(mcp_server.USAGE_LOG, names.values(), agents)
    return {**advice, 'indexes': _indexes(roots, graphs, names), 'tasks': rows, 'agents': stats, 'impact': impact,
            'shared': shared[:limit], 'conflicts': conflicts[:limit], 'dependencies': dependencies[:limit],
            'duplicates': duplicates, 'overlay': overlay.result(),
            'truncated': partial or overlay.partial or any(i['truncated'] for i in impact.values())
                         or any(len(group) > limit for group in (shared, conflicts, dependencies)),
            'scope': 'Активные декларации; from зависит от to. Пересечение файлов, связи контрактов и '
                     'сходство тел — поводы для проверки, не доказательства конфликта или копирования.'}
