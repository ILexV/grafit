"""Дубли между активными задачами. Сравниваем тела, не имена, и не выдаём текст."""
from __future__ import annotations

from collections import defaultdict
from itertools import combinations
import os
import re

from . import common, contracts, decls, dupes, nav


def _source(root, sf):
    """Читаем только одиночный обычный файл по дескриптору его каталога."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    *parents, name = sf.split('/')
    try:
        fd = os.open(root, flags)
        try:
            for parent in parents:
                child = os.open(parent, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            return contracts._read(root, sf, fd, name, st)
        finally:
            os.close(fd)
    except OSError:
        return None


def _body(text):
    # Убираем сигнатуру, в том числе имя самой функции. Одно объявление
    # интерфейса без реализации не должно стать «дублем».
    start = re.search(r'\)\s*(?:->[^:\n]+)?\s*:|=>|\{', text)
    if start:
        text = text[start.end():]
    elif '\n' in text:
        text = text.partition('\n')[2]
    else:
        return None
    # Граница объявления приблизительна: после однострочного помощника
    # в тот же фрагмент может попасть код вне функции.
    first = text.partition('\n')[0].strip()
    if first and start and (first.count('}') > first.count('{')
                            or start[0] == '=>' and first.endswith(';')):
        return None
    text = text[:2048].strip()
    if '\n' not in text.rstrip(' \t\r\n};'):
        return None
    # Базовый токенизатор шинглов игнорирует числа; различаем числовые константы.
    literal = dupes.shingles(re.sub(r'\b(\d+)', r'number\1', text))
    if len(literal) < 5:
        return None
    return literal, dupes._shape(text), re.findall(r'\b\d+', text)


def _implementations(root, graph, sf, tasks):
    wanted = defaultdict(set)
    for task in tasks:
        for node in task.nodes.values():
            if node['file'] == sf and node['label']:
                wanted[task.name].add((nav._bare(node['label']), node['line']))
        for path, label, line in task.planned:
            if path == sf:
                wanted[task.name].add((label, line))
    if decls.supported(sf):
        text = _source(root, sf)
        if text is not None:
            lines = text.splitlines()
            for label, start, end in decls.spans(decls.declarations(sf, text), lines):
                owners = [t.name for t in tasks if sf not in t.scoped or (label, start) in wanted[t.name]
                          or (label, None) in wanted[t.name]]
                if owners:
                    yield label, start, owners, '\n'.join(lines[start - 1:min(end, start + 40)])[:2304], 'worktree'
            return
    if graph is None:
        return
    # Для остальных языков используем только кодовую часть снимка узла.
    by_id = defaultdict(list)
    for task in tasks:
        for risk in task.risks:
            node = risk['symbol']
            if node['sf'] == sf and dupes.is_symbol_node(node['label'], sf):
                by_id[node['id']].append((task.name, node))
    for nid, entries in by_id.items():
        node = entries[0][1]
        label = nav._bare(node['label'])
        if not re.fullmatch(r'[\w.$@<>`+]{1,160}', label):
            continue
        m = re.match(r'L?(\d{1,10})', str(node['loc']))
        text = dupes.code_part(node['label'], sf, dupes.node_text(graph, nid))
        yield label, int(m[1]) if m else None, [name for name, _ in entries], text[:2304], 'index'


def copies(roots, graphs, tasks, limit):
    """Ограниченный набор объявлений из затронутых файлов, без поиска по всем графам."""
    files = defaultdict(list)
    for t in tasks:
        if t.change not in {'read', 'delete'}:
            for sf in sorted(t.files):
                if common.kind_matches(sf, 'code', 'prod'):
                    files[t.project, sf].append(t)
    projects = {p for p, _ in files}
    if len(projects) < 2:
        return [], False
    # Даже при сотне целей в первом дереве оставляем место другим проектам.
    available = dict.fromkeys(projects, 192 // len(projects))
    patterns = {}
    candidates = []
    partial = False
    for (project, sf), owners in files.items():
        root = roots[project]
        if project not in patterns:
            patterns[project] = common.load_ignore_patterns(root)
        if not available[project]:
            partial = True
            continue
        if not common.source_path(root, sf) or common.is_ignored(sf, patterns[project]):
            continue
        for i, (label, line, names, code, origin) in enumerate(_implementations(root, graphs.get(project), sf, owners)):
            if i >= 8 or not available[project]:
                partial = True
                break
            body = _body(code)
            if body:
                available[project] -= 1
                candidates.append(({'project': project, 'file': sf, 'label': label, 'line': line,
                                    'tasks': names, 'origin': origin}, body))
    pairs = []
    for (left, a), (right, b) in combinations(candidates, 2):
        if left['project'] == right['project']:
            continue
        literal = dupes.jaccard(a[0], b[0])
        shape = dupes.jaccard(a[1], b[1]) if min(len(a[1]), len(b[1])) >= 10 and a[2] == b[2] else 0
        if literal >= dupes.COPY_OTHER_NAME_J or shape >= .85:
            pairs.append({'left': left, 'right': right, 'jaccard': round(literal, 4),
                          'shape_jaccard': round(shape, 4)})
    pairs.sort(key=lambda row: (-max(row['jaccard'], row['shape_jaccard']), -row['jaccard']))
    return pairs[:limit], partial or len(pairs) > limit
