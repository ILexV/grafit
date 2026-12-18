"""Прямые зависимости исходников и их сопоставление с диаграммами."""
from __future__ import annotations

from collections import defaultdict
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
import re

from . import review_graph

_JS = re.compile(r'\b(?:from\s*|import\s*\(?\s*|require\s*\(\s*)(\x01)')
_PY = re.compile(r'^\s*(?:from\s+([.\w]+)\s+import\s+(\w+)|import\s+([.\w]+))', re.M)
_USING = re.compile(r'\b(?:using|import)\s+(?:static\s+)?([\w.]+)\s*;')
_TYPES = re.compile(r'\b(?:new\s+([A-Z]\w*)\b|([A-Z]\w*)\??\s+[_a-z]\w*\s*(?=[,);={])|'
                    r'\w+\s*:\s*([A-Z]\w*)\b|([A-Z]\w*)\.\w+\s*\()')
_DB_TYPE = re.compile(r'(?:\w*DbContext|I?DbConnection|SqlConnection|NpgsqlConnection|EntityManager|PrismaClient|MongoClient|DbSet|JdbcTemplate)')
_DATABASE = re.compile(r'\b(?:\w*DbContext|I?DbConnection|SqlConnection|NpgsqlConnection|EntityManager|PrismaClient|MongoClient|DbSet|JdbcTemplate)\b|'
                       r'\b_?(?:db|dbContext|context|database|connection|session|prisma)\.(?:SaveChanges(?:Async)?|Execute\w*|Query\w*|Set|cursor|execute|query|commit|[A-Z]\w*\.\w+)\b')
_CONTROLLER = re.compile(r'(?:^|[/_.-])controllers?(?:[/_.-]|$)|Controller(?:Base)?$', re.I)
_NAME = r'[\w@./](?:[\w@./-]{0,126}[\w@/])?'
_NODE = rf'({_NAME})(?:\s*(?:\[([^\]\n]{{1,100}})\]|\(([^)\n]{{1,100}})\)))?'
_EDGE = re.compile(rf'(?<![\w@./]){_NODE}\s*(--+>|-\.->|==>|->|\.\.>|<--+|<-)\s*(?:\|[^|\n]{{1,120}}\|\s*)?{_NODE}')
_FENCE = re.compile(r'^\s*(?:```|~~~)\s*(mermaid|plantuml|puml|dot|graphviz)?\s*$', re.I)
_ALIAS = re.compile(r'\b(?:component|class|interface|database|rectangle|package)\s+["\[]?([\w./-]+)["\]]?\s+as\s+(\w+)')


def _match(values, glob):
    mask = glob.casefold()
    return any(fnmatchcase(value.casefold(), mask) or
               mask.startswith('**/') and fnmatchcase(value.casefold(), mask[3:]) for value in values)


def _aliases(label, path):
    names = {label, label.rsplit('.', 1)[-1]}
    if path:
        p = PurePosixPath(path)
        names.update((path, p.stem, str(p.with_suffix(''))))
    return names


class Dependencies:
    def __init__(self, report, rules):
        self.report = report
        self.rules = rules
        self.files = set()
        self.owners = defaultdict(set)
        self.uses = []
        self.diagrams = []

    def scan(self, u):
        self.files.add(u.file)
        for label in u.classes.values():
            self.owners[label].add(u.file)

        def use(m, target, relation):
            self.uses.append((u.file, u.line(m.start()), u.owner(m.start()), target, relation))

        if u.file.endswith('.py'):
            for m in _PY.finditer(u.code):
                path = m[1] or m[3]
                if m[2] and path.endswith('.'):
                    path += m[2]
                use(m, path, 'imports')
        elif u.file.endswith(('.cs', '.java', '.kt')):
            for m in _USING.finditer(u.code):
                use(m, m[1], 'imports')
        else:
            for m in _JS.finditer(u.code):
                path = u.strings[m.start(1)]
                if re.fullmatch(r'[\w@./-]{1,240}', path):
                    use(m, path, 'imports')
        for m in _TYPES.finditer(u.code):
            target = m[m.lastindex]
            if target != u.owner(m.start()) and not _DB_TYPE.fullmatch(target):
                use(m, target, 'uses_type')
        for m in _DATABASE.finditer(u.code):
            target = m[0] if _DB_TYPE.fullmatch(m[0]) else 'database'
            use(m, target, 'accesses_database')

    def diagram(self, file, text):
        markdown = file.lower().endswith(('.md', '.markdown'))
        edges, aliases = [], {}
        active = not markdown
        for line, raw in enumerate(text.splitlines(), 1):
            if markdown and (fence := _FENCE.match(raw)):
                if active and edges:
                    self.diagrams.append((file, edges, aliases))
                active, edges, aliases = bool(fence[1]), [], {}
                continue
            if not active or raw.lstrip().startswith(("'", '//', '%%', '#')):
                continue
            if m := _ALIAS.search(raw):
                aliases[m[2]] = m[1]
            raw = raw.split('%%', 1)[0].split('//', 1)[0]
            pos = 0
            while m := _EDGE.search(raw, pos):
                pos = m.start(5)
                for key, label in ((m[1], m[2] or m[3]), (m[5], m[6] or m[7])):
                    if label and re.fullmatch(_NAME, label.strip('"()')):
                        aliases[key] = label.strip('"()')
                src, dst = (m[5], m[1]) if m[4].startswith('<') else (m[1], m[5])
                edges.append((src, dst, line))
        if edges:
            self.diagrams.append((file, edges, aliases))

    def finish(self):
        seen = set()
        actual = defaultdict(dict)
        documented = {aliases.get(dst, dst).casefold() for _, edges, aliases in self.diagrams for _, dst, _ in edges}
        for file, line, src, dst, relation in self.uses:
            dest = None
            if relation == 'imports' and (dst.startswith('.') or file.endswith('.py')):
                dest = review_graph._target(file, dst, self.files)
            elif len(self.owners.get(dst, ())) == 1:
                dest = next(iter(self.owners[dst]))
            source = _aliases(src, file)
            target = _aliases(dst, dest)
            if relation == 'accesses_database':
                target.update(('database', 'db'))
            if (file, line, src, dst) in seen:
                continue
            seen.add((file, line, src, dst))
            if 'boundaries' in self.report.kinds:
                if self.rules is None:
                    names = ['controller-to-database'] if (relation == 'accesses_database'
                            and any(_CONTROLLER.search(value) for value in source)) else []
                else:
                    names = [rule.get('name', f"{rule['from']} → {rule['to']}") for rule in self.rules
                             if _match(source, rule['from']) and _match(target, rule['to'])]
                for name in names:
                    self.report.add('boundaries', file, line, 'forbidden_dependency', src, dst,
                                    inferred=relation != 'imports', rule=name, dependency=relation, target_file=dest)
            if not self.diagrams:
                continue
            if not dest and relation != 'accesses_database' and dst.casefold() not in documented:
                continue
            label = PurePosixPath(dest).stem if dest and relation == 'imports' else dst
            for name in source:
                actual[name.casefold()].setdefault(label.casefold(), (src, label, file, line, target))
        for file, edges, aliases in self.diagrams:
            self._compare(file, edges, aliases, actual)

    def _compare(self, file, edges, aliases, actual):
        documented = defaultdict(dict)
        for src, dst, line in edges:
            documented[src].setdefault(dst, line)
        for src, targets in documented.items():
            key = aliases.get(src, src).casefold()
            available = actual.get(key) or actual.get(src.casefold(), {})
            observed = set()
            for dst, line in targets.items():
                keys = {aliases.get(dst, dst).casefold(), dst.casefold()}
                matches = {label for label, (*_, names) in available.items()
                           if any(name.casefold() in keys for name in names)}
                if not matches:
                    self.report.add('diagrams', file, line, 'not_observed', aliases.get(src, src),
                                    aliases.get(dst, dst), inferred=True)
                observed.update(matches)
            for label in available.keys() - observed:
                source, target, sf, at, _ = available[label]
                self.report.add('diagrams', sf, at, 'undocumented', source, target, inferred=True,
                                diagram=file, diagram_line=next(iter(targets.values())))
