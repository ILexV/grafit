"""Статические маршруты: вызовы, чтение/запись и привязанные к файлам контракты."""
from __future__ import annotations

from collections import defaultdict
import re

from . import common, contracts, nav, reports

# Запись идёт к хранилищу, чтение — от хранилища к потребителю.
_READS = {'reads_table', 'reads_column', 'selects_state', 'reads_state', 'subscribes_to'}


def _boundary_index(roots, reverse):
    index = defaultdict(list)
    for edge in contracts.links(roots):
        source, target = edge['source'], edge['target']
        # Описание типа → потребитель, а не наоборот.
        if reverse != (edge['relation'] == 'dto'):
            source, target = target, source
        index[source['project'], source['file']].append((source, edge, target))
        # Данные HTTP идут и в ответе: endpoint → вызвавший его клиент.
        if edge['relation'] == 'http':
            index[target['project'], target['file']].append(
                (target, {**edge, 'relation': 'http_response'}, source))
    return index


def _owner(graph, address, cache):
    key = address['project'], address['file']
    if key not in cache:
        rows = common.query_all(graph, "MATCH (n:Entity) WHERE n.source_file = $file AND n.file_type = 'code' "
                                "RETURN n.id,n.label,n.source_location", 'n.id', {'file': key[1]})
        cache[key] = [(int(m[1]), nid, label, int(m[2]) if m[2] else None) for nid, label, loc in rows
                      if not common.synthetic_node(nid) and (m := re.search(r'(\d+)(?:-L?(\d+))?', str(loc)))]
    line = address['line']
    return max((r for r in cache[key] if r[0] <= line and (not r[3] or line <= r[3])),
               key=lambda r: (r[0], bool(r[3])), default=None)


def _field_trace(roots, project, selector, reverse, hops, limit):
    from . import architecture_checks

    if not re.fullmatch(r'[^\W\d]\w*(?:\.[^\W\d]\w*){1,3}', selector):
        raise ValueError('field:Тип.Поле или field:схема.таблица.колонка')
    adjacency = defaultdict(list)
    locations = {}
    partial = False
    for report in architecture_checks._scan(roots, {'fields'}):
        partial |= report.partial
        for row in report.rows:
            a, b = row['source'], row['target']
            if reverse:
                a, b = b, a
            for label in (a, b):
                locations.setdefault((report.project, label.casefold()), (label, row))
            adjacency[report.project, a.casefold()].append((b, row))
    # Одноимённые колонки разных БД и типы разных проектов не тождественны.
    # Переходим между проектами лишь по существующим контрактам DTO.
    if len(roots) > 1:
        members = defaultdict(list)
        for name, key in locations:
            members[name, key.split('.', 1)[0]].append(key)
        linked = set()
        for edge in contracts.links(roots):
            if edge['relation'] != 'dto':
                continue
            left, right = edge['source'], edge['target']
            if left['project'] == right['project']:
                continue
            # Зеркальные DTO могут передаваться и с запросом, и с ответом.
            for a, b in ((left, right), (right, left)):
                route = a['project'], b['project'], edge['contract'].casefold()
                if route in linked:
                    continue
                linked.add(route)
                for key in members[a['project'], route[2]]:
                    if other := locations.get((b['project'], key)):
                        adjacency[a['project'], key].append((other[0], {**b, 'relation': 'dto', 'confidence': 'inferred'}))

    key = (project, selector.casefold())
    if key not in locations:
        return {'error': 'Поле не найдено в статических привязках', 'partial': partial}
    label, first = locations[key]
    start = {'id': 'field:' + label, 'label': label, 'sf': first['file'], 'line': first['line']}
    queue = [(project, label, 0, False)]
    seen = {key}
    steps = []
    truncated = False
    for origin, parent, depth, inferred in queue:
        if depth >= hops or truncated:
            break
        for child, row in adjacency[origin, parent.casefold()]:
            key = row['project'], child.casefold()
            if key in seen:
                continue
            if len(steps) >= limit:
                truncated = True
                break
            seen.add(key)
            guessed = inferred or row['confidence'] == 'inferred'
            steps.append({'parent': {'project': origin, 'id': 'field:' + parent}, 'project': row['project'],
                          'id': 'field:' + child, 'label': child, 'file': row['file'], 'line': row['line'],
                          'relation': row['relation'], 'hop': depth + 1,
                          'confidence': 'inferred' if guessed else 'direct'})
            queue.append((row['project'], child, depth + 1, guessed))
    return {'project': project, 'source': start, 'reverse': reverse, 'steps': steps, 'truncated': truncated,
            'partial': partial, 'scope': 'Статические привязки полей, не доказательство переноса значения во время исполнения.'}


def trace(graphs, roots, project, source, *, reverse=False, hops=4, limit=60):
    if not 1 <= hops <= 8 or not 1 <= limit <= 200:
        raise ValueError('hops: 1…8, limit: 1…200')
    if source.startswith('field:'):
        return _field_trace(roots, project, source[6:], reverse, hops, limit)
    start = nav.resolve_node(graphs[project], source)
    if not start or common.is_sensitive(start['sf']):
        return {'error': 'Символ не найден'}
    if start['ambiguous'] or start['match'] != 'exact':
        return {'error': 'Уточни путь:символ или @id', 'alternatives': [
            a for a in start['alternatives'] if not common.is_sensitive(a['sf'])]}
    index = _boundary_index(roots, reverse)
    owners = {}
    queue = [(project, start['id'], start['sf'], 0, False)]
    seen = {(project, start['id'])}
    edges = []
    truncated = False

    def emit(name, child, file, label, relation, inferred, contract=None):
        nonlocal truncated
        key = (name, child) if child else (name, file, label)
        if not file or common.is_sensitive(file) or key in seen:
            return
        if len(edges) >= limit:
            truncated = True
            return
        seen.add(key)
        edge = {'parent': {'project': origin, 'id': parent}, 'project': name, 'id': child,
                'label': label, 'file': file, 'relation': relation, 'hop': depth + 1,
                'confidence': 'inferred' if inferred else reports.confidence(relation)}
        if contract:
            edge['contract'] = contract
        edges.append(edge)
        if child is not None:
            queue.append((name, child, file, depth + 1, inferred))

    for origin, parent, file, depth, guessed in queue:
        if depth >= hops or truncated:
            break
        for direction, relations in [('out', nav.FLOW_RELS - _READS), ('in', _READS)]:
            if reverse:
                direction = 'in' if direction == 'out' else 'out'
            rows, more = nav.expand(graphs[origin], [parent], direction, relations, 1, limit + 1)
            for row in rows:
                emit(origin, row['id'], row['source_file'], row['label'], row['rel'], guessed or row['inferred'])
            truncated |= more
        for address, edge, target in index.get((origin, file), ()):
            caller = _owner(graphs[origin], address, owners)
            if caller and caller[1] != parent:
                continue
            name = target['project']
            owner = _owner(graphs[name], target, owners)
            emit(name, owner[1] if owner else None, target['file'], owner[2] if owner else edge['contract'],
                 edge['relation'], True, edge)
    return {'project': project, 'source': start, 'reverse': reverse, 'steps': edges, 'truncated': truncated,
            'scope': 'Дерево достижимости, не трассировка значений. Переходы по контрактам — гипотезы по файлу и ближайшей строке.'}
