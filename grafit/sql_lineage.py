"""Статический разбор DML: имена таблиц и колонок без значений и параметров.

Не угадываем схему при нескольких источниках или динамическом имени. Цель —
связи запроса с данными, а не интерпретация SQL конкретной СУБД.
"""
from __future__ import annotations

from bisect import bisect_right
import re

from . import enrich

# Значения превращаются в один непрозрачный токен. Не разбирать содержимое
# незакрытого комментария/строки повторно как текст следующего запроса.
_TOKEN = re.compile(r"""\s+|--[^\n]*|\#[^\n]*|/\*|\$(?:[a-zA-Z_]\w*)?\$|
    '(?:''|\\.|[^'\\])*'|"(?:""|[^"])*"|`[^`]*`|\[[^\]]*\]|
    (?:\$|\@)?\{[^{}]*\}|::|[:@$]\w+|%\(\w+\)s|%s|\w+|.""", re.X | re.S)
_NAME = re.compile(r'[^\W\d]\w{0,127}\Z')
_DML = {'SELECT', 'INSERT', 'UPDATE', 'DELETE'}
_KEYWORDS = _DML | set('''FROM INTO OR REPLACE IGNORE AS JOIN LEFT OUTER RIGHT FULL INNER CROSS
    NATURAL ON USING WHERE AND NOT NULL IS LIKE ILIKE REGEXP RLIKE IN BETWEEN EXISTS TRUE FALSE
    DISTINCT ALL DISTINCTROW TOP LIMIT OFFSET FETCH FIRST LAST NEXT ONLY ROW ROWS UNION EXCEPT
    INTERSECT BY ORDER ASC DESC GROUP HAVING NULLS WITH RECURSIVE SET VALUES DEFAULT
    CASE WHEN THEN ELSE END RETURNING OUTPUT CONFLICT DO DUPLICATE KEY FOR OF NOWAIT SKIP LOCKED
    CAST CONVERT OVER PARTITION WINDOW FILTER COLLATE CURRENT_DATE CURRENT_TIME CURRENT_TIMESTAMP
    INTERVAL ESCAPE EXCLUDED'''.split())
_PREFIX = re.compile(r'\s*(?:(?:select|insert|update|delete)\b|--|/\*|#)', re.I)


def _statements(sql: str, line: int, single: bool):
    tokens = []
    start = line
    pos = 0
    while pos < len(sql):
        m = _TOKEN.match(sql, pos)
        token = m[0]
        pos = m.end()
        if token == '/*' or token.startswith('$') and token.endswith('$') and len(token) > 1:
            close = '*/' if token == '/*' else token
            end = sql.find(close, pos)
            if end < 0:
                return
            pos = end + len(close)
            token = ' ' if token == '/*' else '?'
        if not single:
            line += sql.count('\n', m.start(), pos)
        if token.isspace() or token.startswith(('--', '#')):
            continue
        if token == ';':
            if tokens:
                yield start, tokens
            tokens = []
            continue
        if token in ("'", '"', '`', '['):
            return
        if not tokens:
            start = line
        if len(tokens) >= 8192:
            return
        if token[0] in ('"', '`', '['):
            token = token[1:-1]
            tokens.append('"' + token if _NAME.fullmatch(token) else '?')
        elif _NAME.fullmatch(token):
            tokens.append(token.upper() if token.upper() in _KEYWORDS else token)
        else:
            tokens.append(token if token in ('(', ')', '.', ',', '=', '*', '::') else '?')
    if tokens:
        yield start, tokens


def _name(t: str) -> str:
    return t.lstrip('"') if t not in _KEYWORDS and _NAME.fullmatch(t.lstrip('"')) else ''


def _parse(tokens: list[str]):
    """(отношение, таблица, колонка); пустая колонка — доступ ко всей таблице."""
    op = tokens[0]
    if op not in _DML:
        return
    end = len(tokens)
    t = tokens + ['', '', '']
    depth = 0
    tables, aliases, skip, writes = {}, {}, set(), set()
    output_names = set()
    target = ''
    clause = ''
    assignment = False
    for i in range(end):
        word = t[i]
        if word == '(':
            depth += 1
        if word == ')':
            depth -= 1
        if depth:
            # Не смешивать пространства имён подзапроса и внешнего SELECT.
            if word in _DML:
                return
            continue
        if word in ('SET', 'FROM', 'WHERE', 'GROUP', 'ORDER', 'HAVING', 'LIMIT', 'VALUES',
                    'RETURNING', 'SELECT', 'ON', 'UNION'):
            clause = word
            assignment = word == 'SET'
        if clause == 'SELECT' and _name(word) and (t[i - 1] in ('AS', ')') or _name(t[i - 1])):
            output_names.add(_name(word).lower())
            skip.add(i)
        if clause in ('ORDER', 'GROUP', 'HAVING') and t[i - 1] != '.' and _name(word).lower() in output_names:
            skip.add(i)
        if clause == 'SET' and word == ',':
            assignment = True
        if assignment and word == '=':
            assignment = False
            if i > 0 and _name(t[i - 1]):
                writes.add(i - 1)
        is_target = (i == 0 and op == 'UPDATE' or word == 'INTO' and op == 'INSERT'
                     or word == 'FROM' and op == 'DELETE' and not target)
        if not is_target and word not in ('FROM', 'JOIN') and not (word == ',' and clause == 'FROM'):
            continue
        j = i + 1
        if not _name(t[j]):
            return
        parts = [_name(t[j])]
        skip.add(j)
        while t[j + 1] == '.' and _name(t[j + 2]) and len(parts) < 3:
            j += 2
            parts.append(_name(t[j]))
            skip.add(j)
        table = '.'.join(parts)
        if is_target:
            target = table
        else:
            tables[table] = None
        aliases[parts[-1].lower()] = table
        j += 1 + (t[j + 1] == 'AS')
        if alias := _name(t[j]):
            aliases[alias.lower()] = table
            skip.add(j)
            j += 1
        if is_target and op == 'INSERT' and t[j] == '(':
            for k in range(j + 1, end):
                if t[k] == ')':
                    break
                if _name(t[k]):
                    writes.add(k)
    if depth or op == 'UPDATE' and not writes or op != 'SELECT' and not target:
        return
    if target:
        # UPDATE u SET ... FROM dbo.users u ...
        target = aliases.get(target.lower(), target)
        yield 'writes_table', target, ''
    for table in tables:
        yield 'reads_table', table, ''
    single = next(iter(tables)) if len(tables) == 1 and (op == 'INSERT' or not target or target in tables) else ''
    if not tables:
        single = target
    for i, word in enumerate(tokens):
        name = _name(word)
        if not name or i in skip:
            continue
        if i in writes:
            yield 'writes_column', target, name
            continue
        if (t[i - 1] in ('AS', '::', 'COLLATE') or t[i + 1] in ('.', '(')
                or word.upper() in ('N', 'E', 'DATE', 'TIME', 'TIMESTAMP') and t[i + 1] == '?'):
            continue
        # Неявное имя результата: SELECT u.id user_id, count(*) n ...
        if (_name(t[i - 1]) or t[i - 1] == ')') and i - 1 not in skip:
            continue
        table = aliases.get(_name(t[i - 2]).lower()) if t[i - 1] == '.' else single
        if table:
            yield 'reads_column', table, name


def queries(text: str, ext: str):
    """Номер строки, оператор и упорядоченные уникальные зависимости запроса."""
    embedded = ext != '.sql'
    chunks = enrich._literals(text, ext) if embedded else [(1, text)]
    for first, chunk in chunks:
        if embedded and not _PREFIX.match(chunk) or enrich._SECRET.search(chunk):
            continue
        single = embedded and '\n' not in chunk
        if single:
            chunk = chunk.replace('\\n', '\n')
        for line, tokens in _statements(chunk, first, single):
            accesses = dict.fromkeys(_parse(tokens))
            if accesses:
                yield line, tokens[0], accesses


# Каталог — отдельный слой над DML. Не используем текст CREATE как запрос:
# параметры процедуры, аргументы EXEC и значения DEFAULT не являются колонками.
_IDENT = r'(?:[^\W\d]\w{0,127}|\[[^\W\d]\w{0,127}\]|"[^\W\d]\w{0,127}"|`[^\W\d]\w{0,127}`)'
_OBJECT = rf'{_IDENT}(?:\s*\.\s*{_IDENT}){{0,2}}'
_DDL = re.compile(
    rf'\b(?:create(?:\s+or\s+(?:replace|alter))?|alter)\s+(?:materialized\s+)?'
    rf'(proc(?:edure)?|function|trigger|view)\s+(?:if\s+not\s+exists\s+)?({_OBJECT})', re.I)
_BATCH = re.compile(r'^\s*GO(?:\s+\d+)?\s*$|^\s*/\s*$|\b(?:create|alter|drop)\s+(?:table|index|schema)\b', re.I | re.M)
_EXEC = re.compile(rf'\b(?:exec(?:ute)?(?:\s+(?:procedure|function))?|call|perform)\s+'
                   rf'(?:@\w+\s*=\s*)?({_OBJECT})(?![\w.])', re.I)
_FUNCTION = re.compile(rf'(?<![\w.@])({_OBJECT})\s*\(', re.I)
_ON = re.compile(rf'\bon\s+({_OBJECT})', re.I)
_QUERY = re.compile(r'\b(select|insert|update|delete)\b', re.I)
_BLOCK = re.compile(r'\b(?:begin|case|end)\b', re.I)
_PROJECTION = re.compile(rf'^\s*({_OBJECT})(?:\s+(?:as\s+)?({_IDENT}))?\s*$', re.I)
_INSERT = re.compile(rf'\binsert\s+into\s+({_OBJECT})\s*\(([^()]*)\)\s*(select\b|values\s*\(([^()]*)\))', re.I)
_SQL_START = re.compile(r'\s*(?:select|exec(?:ute)?|call|insert|update|delete|create|alter|perform)\b', re.I)


def _identifier(raw):
    return re.sub(r'[\s\[\]"`]', '', raw)


def _masked_sql(sql, *, body=True):
    """Сохраняем смещения. $$ — код лишь после AS в DDL функции/процедуры."""
    pos = 0
    while pos < len(sql):
        token = _TOKEN.match(sql, pos)
        word = token[0]
        pos = token.end()
        if word == '/*' or len(word) > 1 and word.startswith('$') and word.endswith('$'):
            delimiter = '*/' if word == '/*' else word
            end = sql.find(delimiter, pos)
            if end < 0:
                return
            if (body and word != '/*' and re.search(r'\bas\s*$', sql[max(0, token.start()-64):token.start()], re.I)
                    and re.search(r'\b(proc(?:edure)?|function)\b', sql[max(0, token.start()-4096):token.start()], re.I)):
                yield ' ' * len(word)
                yield from _masked_sql(sql[pos:end], body=False)
                yield ' ' * len(word)
            else:
                yield ' ' * (end + len(delimiter) - token.start())
            pos = end + len(delimiter)
        elif word in ("'", '"', '`', '['):
            return
        elif word.startswith(('--', '#', "'")) or (word[0] in '"`[' and not re.fullmatch(_IDENT, word)):
            yield ' ' * len(word)
        else:
            yield word


def _projection(sql, view, accesses):
    """Только прямые проекции с известным источником и позицией результата."""
    insert = _INSERT.match(sql)
    if insert and insert[4] is not None:
        return
    if not insert and not view:
        return
    start = insert.start(3) if insert else 0
    selected = re.match(r'select\s+(?:distinct\s+)?(.{1,8192}?)\s+from\b', sql[start:], re.I | re.S)
    if not selected or '(' in selected[1]:
        return
    parts = selected[1].split(',')
    names = insert[2].split(',') if insert else []
    if insert and len(names) != len(parts):
        return
    columns = {}
    for rel, table, col in accesses:
        if rel == 'reads_column':
            columns.setdefault(col.casefold(), set()).add(f'{table}.{col}')
    for i, part in enumerate(parts):
        m = _PROJECTION.fullmatch(part)
        if not m:
            continue
        name = _identifier(m[1]).split('.')[-1]
        candidates = columns.get(name.casefold())
        if candidates and len(candidates) == 1:
            target = _identifier(insert[1]) if insert else view
            column = _identifier(names[i] if insert else (m[2] or name))
            if _NAME.fullmatch(column):
                yield next(iter(candidates)), f'{target}.{column}'


class Catalog:
    """Сопоставление вызовов с DDL не зависит от порядка обхода файлов."""
    def __init__(self, report):
        self.report = report
        self.functions = {}
        self.calls = []

    def scan(self, file, sql, first=1, *, embedded=False):
        if embedded and not _SQL_START.match(sql):
            return
        code = ''.join(_masked_sql(sql))
        breaks = [m.start() for m in re.finditer('\n', sql)]
        def line(pos):
            return first + bisect_right(breaks, pos)

        declarations = list(_DDL.finditer(code))
        ranges = [(0, file, '', 0)]
        for m in declarations:
            kind = 'procedure' if m[1].lower().startswith('proc') else m[1].lower()
            name = _identifier(m[2])
            self.report.add('sql', file, line(m.start()), 'defines', name, kind)
            if kind == 'function':
                for key in {name.casefold(), name.rsplit('.', 1)[-1].casefold()}:
                    self.functions.setdefault(key, set()).add(name)
            ranges.append((m.start(), name, kind, m.end()))
        ranges.append((len(code), '', '', 0))
        for (_, name, kind, start), (end, *_) in zip(ranges, ranges[1:]):
            boundary = _BATCH.search(code, start, end) if kind else None
            stop = boundary.start() if boundary else end
            if kind:
                # Представления и однооператорные тела заканчиваются на первом `;`.
                # Для BEGIN…END не отдаём последующие независимые вызовы процедуре.
                semi = code.find(';', start, stop)
                if semi >= 0:
                    if kind == 'view' or not re.search(r'\bbegin\b', code[start:semi], re.I):
                        stop = semi + 1
                    else:
                        depth = 0
                        for block in _BLOCK.finditer(code, start, stop):
                            depth += -1 if block[0].lower() == 'end' else 1
                            if not depth:
                                stop = block.end()
                                break
            self._body(file, code[start:stop], start, line, name, kind)
            if stop < end:
                self._body(file, code[stop:end], stop, line, file, '')

    def _body(self, file, body, start, line, owner, kind):
        if kind == 'trigger' and (m := _ON.search(body)):
            self.report.add('sql', file, line(start + m.start()), 'fires_on', owner, _identifier(m[1]))
        if 'sql' in self.report.kinds:
            direct = set()
            for m in _EXEC.finditer(body):
                if m[1].lower() not in {'immediate', 'as', 'procedure', 'function'}:
                    direct.add(m.start(1))
                    self.report.add('sql', file, line(start + m.start()), 'calls', owner, _identifier(m[1]))
            for m in _FUNCTION.finditer(body):
                if m.start(1) not in direct:
                    self.calls.append((file, line(start + m.start()), owner, _identifier(m[1])))
        if not kind and 'fields' not in self.report.kinds:
            return
        if kind == 'trigger':
            # UPDATE/INSERT внутри заголовка AFTER UPDATE ON ... — не DML тела.
            begin = re.search(r'\b(?:begin|as|execute)\b', body, re.I)
            if begin:
                start += begin.start()
                body = body[begin.start():]
        for statement in re.finditer(r'[^;]+', body):
            op = _QUERY.search(statement[0])
            if not op:
                continue
            query = statement[0][op.start():]
            at = line(start + statement.start() + op.start())
            for _, tokens in _statements(query, at, False):
                accesses = dict.fromkeys(_parse(tokens))
                if kind:
                    for rel, table, column in accesses:
                        self.report.add('sql', file, at, rel, owner,
                                        f'{table}.{column}' if column else table, inferred=True)
                if 'fields' in self.report.kinds:
                    view = owner if kind == 'view' else ''
                    for source, target in _projection(query, view, accesses):
                        self.report.add('fields', file, at, 'projects', source, target, inferred=True)

    def finish(self):
        for file, at, owner, called in self.calls:
            names = self.functions.get(called.casefold())
            if names and len(names) == 1:
                self.report.add('sql', file, at, 'calls', owner, next(iter(names)), inferred=True)
