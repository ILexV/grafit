"""Статические привязки свойств к свойствам и колонкам. Не исполняет ORM."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
import re

from . import sql_lineage

_TYPED = re.compile(r'\b([A-Z]\w*)\??\s+([a-z_]\w*)\s*(?=[,)=;{])')
_METHOD = re.compile(r'(?:^|[;{}])\s*(?:(?:public|private|protected|internal|static|async|override|virtual)\s+)*'
                     r'[\w.<>?\[\]]+\s+\w+\s*\([^;{}]*\)\s*(?:\{|=>)', re.M)
_ANNOTATED = re.compile(r'\b([a-z_]\w*)\s*:\s*([A-Z]\w*)\b')
_NEW = re.compile(r'\b(\w+)\s*=\s*new\s+([A-Z]\w*)\b')
_ASSIGN = re.compile(r'\b(\w+)\.(\w+)\s*=\s*(\w+)\.(\w+)\b(?=\s*[,;}\n]|\s*$)')
_INITIALIZER = re.compile(r'\bnew\s+([A-Z]\w*)\s*(?:\([^()]*\)\s*)?\{|'
                          r'\b\w+\s*:\s*([A-Z]\w*)\s*=\s*\{|\b([A-Z]\w*)\s*\(')
_MEMBER = re.compile(r'(?:^|,)\s*(\w+)\s*[:=]\s*(\w+)\.(\w+)\s*(?=,|$)')
_MAP = re.compile(r'\bCreateMap\s*<\s*(\w+)\s*,\s*(\w+)\s*>\s*\(\s*\)([^;]{0,4096})')
_FOR_MEMBER = re.compile(r'\.ForMember\s*\(\s*(\w+)\s*=>\s*\1\.(\w+)\s*,\s*\w+\s*=>\s*\w+\.MapFrom'
                         r'\s*\(\s*(\w+)\s*=>\s*\3\.(\w+)\s*\)\s*\)')
_TABLE = re.compile(r'\[Table\s*\(\s*(\x01)\s*(?:,\s*Schema\s*=\s*(\x01)\s*)?\)\s*\]')
_COLUMN = re.compile(r'\[Column\s*\(\s*(\x01)[^\]]*\)\s*\]')
_PROPERTY = re.compile(r'\bpublic\s+(?:(?:required|virtual|override|init)\s+)*[\w.<>?\[\]]+\s+(\w+)\s*\{\s*get\b')
_DBSET = re.compile(r'\bDbSet\s*<\s*(\w+)\s*>\s*(\w+)')
_ENTITY = re.compile(r'\bEntity\s*<\s*(\w+)\s*>\s*\(\s*(?:\w+\s*=>\s*\{|\))')
_BUILDER = re.compile(r'\bEntityTypeBuilder\s*<\s*(\w+)\s*>\s+(\w+)')
_TO_TABLE = re.compile(r'\.ToTable\s*\(\s*(\x01)\s*(?:,\s*(\x01)\s*)?\)')
_TO_COLUMN = re.compile(r'\.Property\s*\(\s*(\w+)\s*=>\s*\1\.(\w+)\s*\)[^;{}]{0,512}?'
                        r'\.HasColumnName\s*\(\s*(\x01)\s*\)')
_EXECUTE = re.compile(r'\bExecute(?:Async)?\s*\(\s*@?(\x01)\s*,\s*(\w+)\s*[,)]')


def _literal(unit, pos):
    name = unit.strings.get(pos, '')
    return name if re.fullmatch(r'[^\W\d]\w{0,127}(?:\.[^\W\d]\w{0,127})?', name) else ''


class Fields:
    def __init__(self, report):
        self.report = report
        self.tables = defaultdict(dict)
        self.columns = defaultdict(dict)
        self.maps = []

    def scan(self, u):
        types = defaultdict(list)
        for pattern in (_TYPED, _ANNOTATED, _NEW):
            for m in pattern.finditer(u.code):
                typ, var = m.groups() if pattern is _TYPED else (m[2], m[1])
                types[var].append((m.start(), typ))

        starts = [m.start() for m in _METHOD.finditer(u.code)] if u.file.endswith(('.cs', '.java')) else []
        for bindings in types.values():
            bindings.sort()

        def owner(var, pos):
            if var in {'this', 'self'}:
                return u.owner(pos)
            if var[0].isupper():
                return var
            bindings = types.get(var)
            if not bindings:
                return ''
            idx = bisect_right(bindings, pos, key=lambda item: item[0])
            if not idx:
                return ''
            at, typ = bindings[idx-1]
            if bisect_right(starts, at) != bisect_right(starts, pos):
                return ''
            return typ

        def assign(dst, prop, var, field, pos):
            src = owner(var, pos)
            if src and dst and (src, field) != (dst, prop):
                self.report.add('fields', u.file, u.line(pos), 'assigns', f'{src}.{field}', f'{dst}.{prop}', inferred=True)

        for m in _ASSIGN.finditer(u.code):
            assign(owner(m[1], m.start()), m[2], m[3], m[4], m.start())
        for m in _INITIALIZER.finditer(u.code):
            end = u.pairs.get(m.end() - 1)
            if not end or end - m.end() > 8192:
                continue
            for field in _MEMBER.finditer(u.code[m.end():end]):
                assign(m[1] or m[2] or m[3], *field.groups(), m.end() + field.start(1))
        if not u.file.endswith('.cs'):
            return
        for m in _MAP.finditer(u.code):
            mapped = set()
            for field in _FOR_MEMBER.finditer(m[3]):
                mapped.add(field[2])
                self.report.add('fields', u.file, u.line(m.start(3) + field.start()), 'maps',
                                f'{m[1]}.{field[4]}', f'{m[2]}.{field[2]}')
            if m[3].count('.ForMember') == len(mapped):
                self.maps.append((m[1], m[2], mapped, u.file, u.line(m.start())))
        for m in _EXECUTE.finditer(u.code):
            entity = owner(m[2], m.start())
            if not entity:
                continue
            sql = ''.join(sql_lineage._masked_sql(u.strings[m.start(1)]))
            insert = sql_lineage._INSERT.fullmatch(sql.strip().rstrip(';'))
            if not insert or not insert[4]:
                continue
            columns, values = insert[2].split(','), insert[4].split(',')
            if len(columns) != len(values):
                continue
            table = sql_lineage._identifier(insert[1])
            for col, value in zip(columns, values):
                param = re.fullmatch(r'\s*[@:](\w+)\s*', value)
                if param and re.fullmatch(sql_lineage._IDENT, col.strip()):
                    self.report.add('fields', u.file, u.line(m.start()), 'binds', f'{entity}.{param[1]}',
                                    f'{table}.{sql_lineage._identifier(col)}', inferred=True)
        self._orm(u)

    def _orm(self, u):
        def table(entity, name, schema, pos, priority):
            if name:
                self.tables[entity][priority, f'{schema}.{name}' if schema else name] = (u.file, u.line(pos))

        def column(entity, prop, name, pos, priority):
            if name:
                self.columns[entity, prop][priority, name] = (u.file, u.line(pos))

        for m in _DBSET.finditer(u.code):
            table(m[1], m[2], '', m.start(), 1)
        for m in _TABLE.finditer(u.code):
            decl = re.match(r'\s*(?:(?:public|sealed|partial|internal|abstract)\s+)*(?:class|record)\s+(\w+)', u.code[m.end():m.end()+256])
            if decl:
                table(decl[1], _literal(u, m.start(1)), _literal(u, m.start(2)), m.start(), 2)
        for m in _PROPERTY.finditer(u.code):
            entity = u.owner(m.start())
            column(entity, m[1], m[1], m.start(), 1)
            attrs = u.code[max(0, m.start()-512):m.start()]
            attr = _COLUMN.search(attrs, max(attrs.rfind('}'), attrs.rfind('{'), attrs.rfind(';')) + 1)
            if attr:
                pos = m.start() - len(attrs)
                column(entity, m[1], _literal(u, pos + attr.start(1)), pos + attr.start(), 2)

        def configure(entity, start, end):
            for m in _TO_TABLE.finditer(u.code, start, end):
                table(entity, _literal(u, m.start(1)), _literal(u, m.start(2)), m.start(), 3)
            for m in _TO_COLUMN.finditer(u.code, start, end):
                column(entity, m[2], _literal(u, m.start(3)), m.start(), 3)

        for m in _ENTITY.finditer(u.code):
            if u.code[m.end()-1] == '{':
                end = u.pairs.get(m.end()-1, m.end())
            else:
                end = u.code.find(';', m.end())
            configure(m[1], m.end(), end)
        for m in _BUILDER.finditer(u.code):
            brace = u.code.find('{', m.end(), m.end()+128)
            if brace in u.pairs:
                configure(m[1], brace, u.pairs[brace])

    @staticmethod
    def _resolve(choices):
        priority = max(p for p, _ in choices)
        names = [name for p, name in choices if p == priority]
        if len(names) == 1:
            return priority, names[0], choices[priority, names[0]]
        return None

    def finish(self):
        props = defaultdict(set)
        for (entity, prop), choices in self.columns.items():
            props[entity].add(prop)
            selected = self._resolve(choices)
            if not selected:
                continue
            rank, column, (file, line) = selected
            tables = self.tables.get(entity)
            if tables:
                resolved = self._resolve(tables)
                if not resolved:
                    continue
                table_rank, name, (sf, at) = resolved
            elif rank > 1:
                table_rank, name, sf, at = 0, entity, file, line
            else:
                continue
            self.report.add('fields', file, line, 'column', f'{entity}.{prop}', f'{name}.{column}',
                            inferred=rank == 1 or table_rank < 2, table_file=sf, table_line=at)
        for src, dst, explicit, file, line in self.maps:
            for prop in sorted((props[src] & props[dst]) - explicit):
                self.report.add('fields', file, line, 'maps', f'{src}.{prop}', f'{dst}.{prop}', inferred=True)
