"""Статический разбор DML: имена таблиц и колонок без значений и параметров.

Не угадываем схему при нескольких источниках или динамическом имени. Цель —
связи запроса с данными, а не интерпретация SQL конкретной СУБД.
"""
from __future__ import annotations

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
