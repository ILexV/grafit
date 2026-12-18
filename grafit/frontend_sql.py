"""Связи React/Zustand и SQL в загружаемом графе, без исполнения исходников."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from pathlib import Path
import re

from . import common, enrich, react_state, sql_lineage

_MAX_FILES = 20_000
_MAX_BYTES = 64 << 20


class _Graph:
    def __init__(self, nodes, links):
        self.nodes, self.links = nodes, links
        self.ids = {n['id'] for n in nodes}
        self.edges = {(e['source'], e['target'], e.get('relation')) for e in links}
        self.stop = len(nodes) + 60_000, len(links) + 180_000

    def node(self, ident, label, sf, line):
        if ident not in self.ids:
            if len(self.nodes) >= self.stop[0]:
                return None
            self.ids.add(ident)
            self.nodes.append({'id': ident, 'label': label, 'file_type': 'code',
                               'source_file': sf, 'source_location': f'L{line}-L{line}',
                               'no_snippet': True})
        return ident

    def link(self, source, target, relation):
        if not source or not target or source == target or len(self.links) >= self.stop[1]:
            return
        key = source, target, relation
        if key not in self.edges:
            self.edges.add(key)
            self.links.append({'source': source, 'target': target, 'relation': relation})


class _Source:
    """Привязка к существующим узлам graphify, в том числе к SQL из enrich."""
    def __init__(self, graph, sf, nodes):
        self.graph, self.sf = graph, sf
        self.file = None
        self.names, self.embedded = {}, {}
        ranges = []
        filename = Path(sf).name
        for n in nodes:
            ident = n['id']
            name = n.get('label') or ''
            loc = re.findall(r'\d{1,9}', str(n.get('source_location') or ''))
            if name in (filename, sf):
                self.file = ident
            elif n.get('embedded_language') == 'SQL' and loc:
                self.embedded[int(loc[0]), name] = ident
                n['no_snippet'] = True
            elif loc and not n.get('embedded_language') and not ident.startswith(('sql:', 'frontend:')):
                start = int(loc[0])
                self.names[start, name.strip('.()')] = ident
                if name.endswith('()') or len(loc) > 1:
                    ranges.append((start, int(loc[1]) if len(loc) > 1 else None, ident))
        self.ranges = sorted(ranges, key=lambda r: r[0])
        self.starts = [r[0] for r in self.ranges]

    def owner(self, line):
        index = bisect_right(self.starts, line)
        for i in range(index - 1, max(-1, index - 17), -1):
            _, end, ident = self.ranges[i]
            if end is None or end >= line:
                return ident
        if not self.file:
            prefix = 'sql' if self.sf.lower().endswith('.sql') else 'frontend'
            self.file = self.graph.node(f'{prefix}:file:{self.sf}', Path(self.sf).name, self.sf, 1)
        return self.file

    def symbol(self, name, line, kind):
        existing = self.names.get((line, name))
        if existing:
            return existing
        ident = self.graph.node(f'frontend:{kind}:{self.sf}:{line}:{name}', name, self.sf, line)
        self.graph.link(self.file, ident, 'contains')
        return ident

    def sql(self, text, ext):
        for line, op, accesses in sql_lineage.queries(text, ext):
            owner = self.owner(line)
            label = f'SQL {op} {next(iter(accesses))[1]}'
            query = self.embedded.get((line, label))
            if not query and ext == '.sql':
                query = self.graph.node(f'sql:query:{self.sf}:{line}:{label}', label, self.sf, line)
            self.graph.link(owner, query, 'contains')
            for rel, table, column in accesses:
                target = self.graph.node('sql:table:' + table.lower(), table, self.sf, line)
                if column:
                    label = f'{table}.{column}'
                    field = self.graph.node('sql:column:' + label.lower(), label, self.sf, line)
                    self.graph.link(target, field, 'defines')
                    target = field
                self.graph.link(owner, target, rel)
                self.graph.link(query, target, rel)


def augment(root: Path, nodes: list, links: list, files=None) -> None:
    """Дополнить граф на месте. files — имена файлов снимка, в т. ч. SQL без узлов."""
    root = root.resolve()
    patterns = common.load_ignore_patterns(root)
    grouped = defaultdict(list)
    for n in nodes:
        sf = n.get('source_file')
        if not sf:
            continue
        path = Path(sf)
        if path.is_absolute():
            if not path.is_relative_to(root):
                continue
            path = path.relative_to(root)
        if path.suffix.lower() in enrich._HOSTS or path.suffix.lower() == '.sql':
            grouped[path.as_posix()].append(n)
    if files is not None:
        for sf in files:
            if sf.lower().endswith('.sql'):
                grouped.setdefault(sf, [])
    graph = _Graph(nodes, links)
    react = react_state.Analyzer(graph)
    remaining = _MAX_BYTES
    for idx, sf in enumerate(sorted(grouped)):
        if idx >= _MAX_FILES or remaining <= 0:
            common.log('Лимит исходников React/SQL: проанализирована только часть файлов.')
            break
        if ('node_modules' in Path(sf).parts or sf.startswith('graphify-out/')
                or common.is_ignored(sf, patterns)):
            continue
        path = common.source_path(root, sf)
        if not path:
            continue
        text = enrich._read(path, min(enrich._MAX_FILE, remaining))
        if not text or '\0' in text:
            continue
        remaining -= len(text)
        ext = path.suffix.lower()
        src = _Source(graph, sf, grouped[sf])
        if ext in enrich._JS:
            react.add(src, text)
        if ext == '.sql' or re.search(r'\b(?:select|insert|update|delete)\b', text, re.I):
            src.sql(text, ext)
    react.finish()
    if len(nodes) >= graph.stop[0] or len(links) >= graph.stop[1]:
        common.log('Лимит графа React/SQL: показаны не все связи.')
