"""Сопоставление контрактов выбранных деревьев и оценка влияния изменений.

Это статические наблюдения, не гарантия совместимости: сериализатор, прокси и
динамическая маршрутизация могут менять контракт. Исходники не исполняются.
"""
from __future__ import annotations

from collections import defaultdict, deque
from itertools import islice
from pathlib import Path

from . import common, contracts as c, review_git

_MAX = 12000
_NUMBERS = {'byte', 'short', 'ushort', 'int', 'uint', 'long', 'ulong', 'float', 'double', 'decimal'}
_WIRE = {**dict.fromkeys(_NUMBERS, 'number'), 'bool': 'boolean', 'Guid': 'string',
         'DateOnly': 'string', 'DateTime': 'string', 'DateTimeOffset': 'string'}


def _base(root, index, base):
    """Переиспользуем неизменённые декларации. Git читает лишь выбранные blob по oid."""
    diff = review_git.compare(root, base, 'worktree', '')
    wanted = {}
    for rel, (oid, _) in diff.blobs.items():
        if not oid.strip(b'0') or not rel.isprintable() or common.is_sensitive(rel):
            continue
        parts = rel.split('/')
        if (any(x.startswith('.') or c._PRIVATE.search(x) or x.lower() in c._SKIP for x in parts)
                or not c._eligible(rel, index.patterns)):
            continue
        if len(wanted) >= 512:
            raise review_git.GitError
        wanted[rel] = oid
    if not wanted and not index.files.keys() & diff.changes.keys():
        return diff.base, index
    blobs = review_git._read_blobs(root, list(dict.fromkeys(wanted.values())), 12 * 1024 * 1024)
    old = c._Index(index.project)
    for rel, sites in index.files.items():
        if rel not in diff.changes:
            old.add(rel, sites)
    for rel, oid in wanted.items():
        data = blobs.get(oid)
        if data is None or b'\0' in data:
            raise review_git.GitError
        old.add(rel, c._extract(rel, data.decode('utf-8', errors='replace')))
    return diff.base, old


def _definitions(index):
    result = defaultdict(list)
    for rel, sites in index.files.items():
        for site in sites:
            if site.role == 'route':
                key = 'http', site.method + ' ' + c._PARAM.sub('{}', site.name)
            elif site.role in ('type', 'enum'):
                key = 'dto', site.name
            elif site.role == 'send' or site.role in c._BROKERS:
                key = ('ws' if site.role == 'send' else site.role), site.name
            else:
                continue
            result[key].append((site, c._Location(index.project, rel, site.line)))
    return result


def _row(kind, key, source, details, *, target=None, breaking=False, **extra):
    item = dict(kind=kind, relation=key[0], contract=key[1], source=source._asdict(),
                breaking=breaking, details=details, **extra)
    if target:
        item['target'] = target._asdict()
    return item


def _fields(index, site, mirror):
    fields = {}
    for field in site.fields:
        enums = index.targets.get(('enum', field.type, ''))
        if enums:
            if len(enums) != 1 or not enums[0][0].fields:
                return None
            values = enums[0][0].fields[0].values
            if mirror:
                values = frozenset(v.split('=', 1)[0] if v.split('=', 1)[1].isdigit()
                                   else v.split('=', 1)[1] for v in values)
            field = field._replace(type='enum', values=values)
        elif mirror:
            kind = field.type.removesuffix('[]')
            field = field._replace(type=_WIRE.get(kind, kind) + field.type[len(kind):])
        fields[field.name.casefold() if mirror else field.name] = field
    return fields


def _compare_fields(key, left, right, a, b, mirror):
    (old, source), (new, target) = a, b
    if source.file in left.invalid or target.file in right.invalid:
        return
    normalize = mirror and source.file.endswith(c._TS) != target.file.endswith(c._TS)
    before = _fields(left, old, normalize) if old.fields is not None else None
    after = _fields(right, new, normalize) if new.fields is not None else None
    if before is None or after is None:
        yield _row('unknown', key, source, 'Неполная схема или неоднозначный enum; сравнение пропущено', target=target)
        return
    for name in sorted(before.keys() | after.keys()):
        x, y = before.get(name), after.get(name)
        common_args = dict(key=key, source=source, target=target, field=(x or y).name, scope='mirror' if mirror else 'git')
        if not x or not y:
            required = (x or y).required
            if mirror:
                yield _row('field_missing', details='Поле только в одной модели', breaking=required,
                           before=x.type if x else None, after=y.type if y else None, **common_args)
            else:
                yield _row('field_removed' if x else 'field_added', details='Поле удалено' if x else 'Добавлено поле',
                           breaking=bool(x) or required, before=x.type if x else None, after=y.type if y else None,
                           required=required, **common_args)
            continue
        for attr, detail in (('type', 'Тип поля'), ('nullable', 'Допустимость null'), ('required', 'Обязательность')):
            v1, v2 = getattr(x, attr), getattr(y, attr)
            if v1 != v2:
                yield _row(attr + '_changed', details=detail, before=v1, after=v2, breaking=True, **common_args)
        if x.values != y.values and x.type == y.type:
            # Не возвращаем литералы из кода, только размеры различий.
            yield _row('enum_changed', details='Состав или коды перечисления', removed=len(x.values - y.values),
                       added=len(y.values - x.values), breaking=True, **common_args)


def _changes(left, right, prior, current):
    for key in sorted(prior.keys() | current.keys()):
        a, b = prior.get(key, ()), current.get(key, ())
        if key[0] == 'dto' and (len(a) > 1 or len(b) > 1):
            yield _row('ambiguous', key, (b or a)[0][1], 'Несколько объявлений, сопоставление пропущено')
            continue
        if not a or not b:
            site, loc = (a or b)[0]
            if loc.file in left.invalid or loc.file in right.invalid:
                continue
            if key[0] == 'http':
                key = 'http', site.method + ' ' + site.name
            yield _row('contract_removed' if a else 'contract_added', key, loc,
                       'Контракт удалён' if a else 'Новый контракт', breaking=bool(a), scope='git')
        elif key[0] == 'dto' and (a[0][0].fields is not None or a[0][0] is not b[0][0]):
            yield from _compare_fields(key, left, right, a[0], b[0], False)


def _mirrors(indexes, definitions, previous, prior, edges):
    models = defaultdict(list)
    for index in indexes:
        for key, entries in definitions[index.project].items():
            if key[0] == 'dto':
                models[key].extend((index, entry) for entry in entries if entry[0].role != 'enum')
    for key, entries in models.items():
        if len(entries) < 2:
            continue
        servers = [(i, e) for i, e in entries if e[1].file.endswith(c._BACKEND)]
        if len(servers) == 1:
            left, a = servers[0]
        elif (previous and len(prior.get(key, ())) == 1
              and len({i.project for i, _ in entries}) == len(entries)
              and any(i.project == previous.project for i, _ in entries)):
            # Для двух серверных моделей направление вывода известно лишь
            # при сравнении конкретного поставщика с его Git-базой.
            left, a = next(item for item in entries if item[0].project == previous.project)
        elif not servers and len(entries) == 2 and entries[0][0] is not entries[1][0]:
            left, a = entries[0]
        else:
            yield _row('ambiguous', key, entries[0][1][1], 'Нельзя однозначно выбрать поставщика DTO')
            continue
        for right, b in entries:
            if b is a:
                continue
            if (a[1].file.endswith(c._TS) == b[1].file.endswith(c._TS)
                    and len(edges) <= _MAX):
                edges.append(dict(relation='dto', contract=key[1], details='Одноимённые модели выбранных проектов',
                                  confidence=0.5, source=b[1]._asdict(), target=a[1]._asdict()))
            # «Забыли обновить» сильнее простого расхождения: проверяем, что
            # эта же модель потребителя совпадала именно с прежней схемой.
            old = prior.get(key, ())
            was_compatible = (previous and left.project == previous.project and len(old) == 1
                              and old[0][1].file not in previous.invalid
                              and not any(_compare_fields(key, previous, right, old[0], b, True)))
            for row in _compare_fields(key, left, right, a, b, True):
                yield row
                if was_compatible and row['breaking'] and left is not right:
                    yield _row('stale_consumer', key, a[1], 'Модель совпадала с базой, теперь расходится',
                               target=b[1], field=row['field'], breaking=True)


def _flow(edge):
    """Рёбра links для HTTP и DTO направлены от пользователя к определению."""
    pair = edge['source'], edge['target']
    return pair[::-1] if edge['relation'] in ('dto', 'http') else pair


def _key(row):
    return row['relation'], row['contract']


def _stale(project, changes, old_edges, edges):
    breaking = {_key(row) for row in changes if row['breaking']}
    now = set()
    for edge in edges:
        src, dest = _flow(edge)
        if src['project'] == project:
            now.add((_key(edge), dest['project'], dest['file']))
    for edge in old_edges:
        src, dest = _flow(edge)
        if src['project'] != project or dest['project'] == project or _key(edge) not in breaking:
            continue
        # Потребитель в другом дереве по-прежнему обращается к исчезнувшему API.
        if (_key(edge), dest['project'], dest['file']) not in now:
            yield dict(kind='stale_consumer', relation=edge['relation'], contract=edge['contract'], source=src,
                       target=dest, breaking=True, details='Ссылка на прежний контракт осталась в выбранном проекте')


def _unbound(indexes):
    for index in indexes:
        for site, loc in index.sources:
            if site.role in c._BROKERS or site.role == 'send':
                relation, matches = c._candidates(indexes, site)
                if not matches:
                    yield _row('missing_consumer', (relation, site.name), loc,
                               'В выбранных проектах не найден статический обработчик')


def _matches(row, needle):
    return not needle or needle in ' '.join([*_key(row), row.get('field', ''), row.get('kind', ''),
                                              *(loc[k] for loc in (row['source'], row.get('target', {}))
                                                for k in ('project', 'file') if k in loc)]).casefold()


def _plan(edges, findings, needle, project, limit):
    """Кратчайшие цепочки поставщик → потребитель. Не выдаём их за стек вызовов."""
    affected = {_key(row) for row in findings if row.get('scope') == 'git' or row['breaking']}
    reverse = {_key(row) for row in findings if row['breaking']}
    graph = defaultdict(dict)
    starts = []
    for edge in edges:
        src, dest = _flow(edge)
        a, b = src['project'], dest['project']
        if a == b:
            continue
        graph[a].setdefault(b, edge)
        if (_key(edge) in affected or (not affected and _matches(edge, needle) and (needle or a == project))):
            starts.append((a, b, edge))
    dependencies = defaultdict(set)
    queue = deque()
    seen = set()
    for a, b, edge in starts:
        backwards = _key(edge) in reverse or edge['relation'] in c._BROKERS
        if (a, b, backwards) not in seen:
            seen.add((a, b, backwards))
            queue.append((a, b, backwards, [edge]))
    # Отдельно сохраняем цепочки вызова HTTP-клиент → сервер → публикация.
    # Для выкладки направление зависимости клиента остаётся обратным.
    requests = []
    for edge in edges:
        if edge['relation'] != 'http' or (needle and not _matches(edge, needle)):
            continue
        caller, server = edge['source']['project'], edge['target']['project']
        if caller == server or (not needle and project not in (caller, server)):
            continue
        for dest, following in graph[server].items():
            if dest != caller and following['relation'] in c._BROKERS | {'ws'}:
                requests.append([edge, following])
                if len(requests) >= limit:
                    break
        if len(requests) >= limit:
            break
    traces = []
    while queue:
        a, b, backwards, path = queue.popleft()
        first, second = (b, a) if backwards else (a, b)
        dependencies[second].add(first)
        dependencies[first]
        if len(traces) < limit:
            traces.append(path)
        for dest, edge in graph[b].items():
            if (b, dest, backwards) not in seen:
                seen.add((b, dest, backwards))
                queue.append((b, dest, backwards, [*path, edge]))
    order = []
    while dependencies:
        ready = sorted(name for name, deps in dependencies.items() if not deps)
        if not ready:
            break
        order.append(ready)
        for name in ready:
            del dependencies[name]
        for deps in dependencies.values():
            deps.difference_update(ready)
    # Не помечать собственно циклом проекты, которые только зависят от него.
    cycles = []
    for name in sorted(dependencies):
        reach = set(dependencies[name])
        stack = list(reach)
        while stack:
            nxt = stack.pop()
            stack.extend(dependencies[nxt] - reach)
            reach.update(dependencies[nxt])
        if name in reach:
            cycles.append(name)
    return (traces + requests)[:limit], order, cycles, len(seen) + len(requests) > limit


def analyze(roots: dict[str, Path], query: str = '', base: str = 'HEAD', project: str = '',
            limit: int = 50, offset: int = 0) -> dict:
    """Сравнить одно дерево с Git и модели всех выбранных проектов между собой.

    base='' отключает сравнение с Git. Только переданные проекты, до восьми.
    offset/limit — страница замечаний, план строится по всей выборке.
    """
    project = project or next(iter(roots), '')
    if project not in roots or len(roots) > 8:
        raise ValueError('Выбери проект из области анализа (от 1 до 8 проектов)')
    needle = query.strip().casefold()
    limit, offset = max(1, min(200, limit)), max(0, offset)
    indexes = [c._index(name, root) for name, root in roots.items()]
    current = next(i for i in indexes if i.project == project)
    warnings = []
    truncated = any(i.partial for i in indexes)
    if truncated:
        warnings.append('Не все исходники доступны или превышен лимит обхода')
    definitions = {i.project: _definitions(i) for i in indexes}
    edges = list(islice(c._edges(indexes), _MAX + 1))
    old_edges, changes, commit = [], [], ''
    previous, prior = None, {}
    if base and not current.partial:
        try:
            commit, previous = _base(Path(roots[project]), current, base)
        except review_git.GitError:
            warnings.append('Git-база недоступна или превышен лимит чтения; сравнение ревизий пропущено')
        else:
            if previous is not current:
                prior = _definitions(previous)
                changes = list(islice(_changes(previous, current, prior, definitions[project]), _MAX + 1))
            if any(r['breaking'] for r in changes):
                before = [previous if i is current else i for i in indexes]
                old_edges = list(islice(c._edges(before), _MAX + 1))
            if previous.invalid:
                warnings.append('В базе есть неполные объявления; часть сравнения пропущена')
    invalid = (_row('parse_error', ('source', rel), c._Location(i.project, rel, 1),
                    'Не удалось безопасно прочитать или разобрать файл; удаление контракта не подтверждено')
               for i in indexes for rel in sorted(i.invalid))
    rows = []
    for group in (invalid, changes, _stale(project, changes, old_edges, edges),
                  _mirrors(indexes, definitions, previous, prior, edges), _unbound(indexes)):
        rows.extend(islice(group, _MAX + 1 - len(rows)))
    truncated |= max(len(rows), len(edges), len(old_edges)) > _MAX
    selected = [r for r in rows if _matches(r, needle)]
    selected.sort(key=lambda r: (not r['breaking'], *_key(r), r.get('field', ''), r['kind'],
                                 *r['source'].values(), *r.get('target', {}).values()))
    traces, order, cycles, cut = _plan([*edges, *old_edges], selected, needle, project, limit)
    if cycles:
        warnings.append('Цикл зависимостей: нужен переходный совместимый контракт или согласованный релиз')
    return dict(project=project, base=base, commit=commit, findings=selected[offset:offset + limit],
                total=len(selected), offset=offset, limit=limit, traces=traces, deploy_order=order,
                cycles=cycles, warnings=warnings, truncated=truncated or cut)
