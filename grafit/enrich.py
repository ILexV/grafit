"""Дополнение graphify при загрузке: вызовы TS/JS и код внутри литералов.

На вход компилятору попадают лишь разрешённые исходники, уже представленные в
графе. Отсутствие Node/TypeScript не мешает индексации строковых литералов.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from . import common

_JS = {'.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.mts', '.cts'}
_HOSTS = _JS | {'.py', '.cs', '.go', '.java', '.kt', '.rb', '.rs', '.php', '.scala'}
_MAX_FILE = 2 << 20
_MAX_PROGRAM = 64 << 20


def _runtime(root: Path) -> tuple[Path, Path] | None:
    """Никакого npx, require('typescript') или поиска в node_modules проекта."""
    override = os.environ.get('GRAFIT_TYPESCRIPT')
    executable = shutil.which('node')
    if override == '' or not executable:
        return None
    node = Path(executable).resolve()
    prefix = node.parent.parent
    nvm = Path.home() / '.nvm/versions/node'
    if (node.is_relative_to(root) or node.parent.name != 'bin' or
            (prefix not in (Path('/usr'), Path('/usr/local'), Path('/opt/homebrew')) and
             not (prefix.parent == nvm and re.fullmatch(r'v[\d.]+', prefix.name)))):
        return None
    if override:
        library = Path(override)
        if (library.is_absolute() and not library.is_relative_to(root) and
                library.is_file() and not library.resolve().is_relative_to(root)):
            return node, library.resolve()
        return None
    # TS 7 поставляется без прежнего JS Compiler API. Он может оставаться
    # установленным вместе с глобальным language server.
    for modules in dict.fromkeys((prefix / 'lib/node_modules', Path('/usr/local/lib/node_modules'),
                                  Path('/usr/lib/node_modules'), Path('/usr/share/nodejs'))):
        for package in ('typescript', 'typescript-language-server/node_modules/typescript',
                        'vscode-langservers-extracted/node_modules/typescript'):
            library = modules / package / 'lib/typescript.js'
            if library.is_file() and library.resolve() == library and not library.is_relative_to(root):
                return node, library
    return None


def _read(path: Path, limit: int = _MAX_FILE) -> str | None:
    try:
        if path.is_file() and path.stat().st_size <= limit:
            return path.read_text(encoding='utf-8-sig')
    except (OSError, UnicodeError):
        return None
    return None


def _configs(root, files, patterns):
    """Только tsconfig/jsconfig рядом с разрешёнными файлами и выше, до корня."""
    dirs = {d for rel, _, _ in files for d in Path(rel).parents}
    for directory in sorted(dirs):
        for name in ('tsconfig.json', 'jsconfig.json'):
            rel = (directory / name).as_posix()
            path = common.source_path(root, rel)
            if path and not common.is_ignored(rel, patterns):
                text = _read(path, 256 << 10)
                if text:
                    yield rel, text
                    break


def _analyze(root, files, patterns):
    runtime = _runtime(root)
    if not runtime:
        common.log('Нет доверенного Node.js/TypeScript JS API — вызовы остаются из graphify.')
        return None
    node, library = runtime
    script = Path(__file__).with_name('ts_calls.cjs').resolve()
    payload = {'files': files, 'configs': list(_configs(root, files, patterns))}
    # Без стандартных сигнатур Array.map/forEach параметр callback стал бы
    # any даже для массива с известным типом. Только файл рядом с компилятором.
    lib = library.with_name('lib.es5.d.ts')
    if lib.is_file() and lib.resolve() == lib and not lib.is_relative_to(root):
        payload['lib'] = _read(lib)
    try:
        # Не наследуем NODE_OPTIONS (--require/--import), NODE_PATH и cwd проекта.
        proc = subprocess.run([node, '--max-old-space-size=1536', script, library],
                              input=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              cwd='/', env={}, timeout=90, check=True)
        return json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        common.log('Не удалось разобрать вызовы TypeScript — оставлены связи graphify.')
        return None


# Для других языков и установок без TypeScript: пропускаем комментарии и
# извлекаем только строки, не применяем эвристики к исходному файлу целиком.
_DELIMITER = re.compile(r'''//|/\*|\#|"""|\'{3}|["'`]''')


def _literals(text: str, ext: str):
    pos, line = 0, 1
    while match := _DELIMITER.search(text, pos):
        line += text.count('\n', pos, match.start())
        token, pos = match.group(), match.end()
        hash_comments = ext in {'.py', '.rb'}
        if (token == '#' and not hash_comments) or (token in ('//', '/*') and hash_comments):
            continue
        if token in ('#', '//', '/*'):
            end = text.find('*/' if token == '/*' else '\n', pos)
            if end < 0:
                break
            end += 2 if token == '/*' else 1
        else:
            end = text.find(token, pos)
            while end >= 0 and text[end - 1] == '\\':
                i = end - 1
                while i >= pos and text[i] == '\\':
                    i -= 1
                if (end - i) % 2:
                    break
                end = text.find(token, end + 1)
            if end < 0:
                break
            if end - pos >= 4:
                yield line, text[pos:end]
            end += len(token)
        line += text.count('\n', pos, end)
        pos = end


_PYTHON = re.compile(r'^(?:(?:async\s+)?def\s+([^\W\d]\w*)\s*\(|class\s+([^\W\d]\w*)\s*[:(])')
_SHELL = re.compile(r'^(?:function\s+([\w.-]+)(?:\s*\(\))?|([\w.-]+)\s*\(\))\s*\{')
_SQL = re.compile(r'^(select\b.{0,4096}?\bfrom|insert\s+into|update(?=\s+[\"`\[]?[\w.]+[\"`\]]?\s+set\b)|delete\s+from|'
                  r'create\s+(?:table|view|index)(?:\s+if\s+not\s+exists)?|alter\s+table|'
                  r'drop\s+table(?:\s+if\s+exists)?)\s+["`\[]?([\w.]+)', re.I | re.S)
_HTML = re.compile(r'^(?:<!doctype\s+html[^>]*>\s*)?<([a-z][\w:-]*)\b[^>]*>', re.I)
_SECRET = re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----|'
                     r'''\b(?:password|api[_-]?key|access[_-]?token|secret)\s*[:=]\s*["'][^"'\s]+''', re.I)


def _fragments(text: str, first: int):
    """(язык, метка без значений/аргументов, физические строки в файле-хозяине)."""
    if _SECRET.search(text):
        return
    # В однострочном литерале все экранированные переводы строк физически
    # находятся на одной строке. В многострочных String.raw их не разворачиваем.
    single = '\n' not in text
    if single:
        text = text.replace('\\n', '\n')
    rows = text.split('\n')
    definitions = []
    for i, row in enumerate(rows):
        stripped = row.lstrip()
        if m := _PYTHON.match(stripped):
            definitions.append((i, 'Python', m[1] + '()' if m[1] else m[2]))
        elif m := _SHELL.match(stripped):
            definitions.append((i, 'Bash', (m[1] or m[2]) + '()'))
    if not definitions:
        start = next((i for i, row in enumerate(rows) if row.strip()), None)
        if start is None:
            return
        code = text.strip()
        if m := _SQL.match(code):
            label = f'SQL {m[1].split()[0].upper()} {m[2]}'
            lang = 'SQL'
        elif re.match(r'^(?:select\s+(?:\d+|count\s*\()|with\s+\w+\s+as\s*\(\s*select\b)', code, re.I):
            lang, label = 'SQL', 'SQL SELECT'
        elif (m := _HTML.match(code)) and ('</' in code or '/>' in code or m[1].lower() in
                                         {'img', 'br', 'hr', 'input', 'link', 'meta'}):
            lang, label = 'HTML', f'HTML <{m[1]}>'
        elif re.match(r'^#![^\n]*\b(?:ba|z)?sh\b|^(?:set -[eu]|echo |printf |curl |export \w+=)', code):
            lang, label = 'Bash', 'Bash script'
        elif re.match(r'^(?:#![^\n]*python|from [\w.]+ import |import [\w.]+\s*\n|print\()', code):
            lang, label = 'Python', 'Python script'
        else:
            return
        definitions.append((start, lang, label))
    for index, (start, lang, label) in enumerate(definitions):
        end = definitions[index + 1][0] - 1 if index + 1 < len(definitions) else len(rows) - 1
        while end > start and not rows[end].strip():
            end -= 1
        yield lang, label, first if single else first + start, first if single else first + end


def _merge_calls(links, calls):
    # Не плодим параллельные calls/calls_ts; подтверждение заменяет более
    # слабую оценку, а предположение не понижает существующее AST-ребро.
    known = {(e['source'], e['target']): e for e in links
             if e.get('relation') in ('calls', 'calls_ts', 'calls_inferred')}
    for source, target, relation in calls:
        edge = known.get((source, target))
        if edge is None:
            edge = {'source': source, 'target': target, 'relation': relation}
            known[source, target] = edge
            links.append(edge)
        elif relation == 'calls_ts':
            edge['relation'] = relation


def augment(root: Path, nodes: list, links: list, *, files=None) -> None:
    """Дополнить узлы и рёбра на месте. Не изменяет graph.json и исходники."""
    from . import frontend_sql, roslyn
    root = root.resolve()
    _augment_sources(root, nodes, links)
    roslyn.augment(root, nodes, links)
    frontend_sql.augment(root, nodes, links, files=files)


def _augment_sources(root, nodes, links):
    patterns = common.load_ignore_patterns(root)
    grouped = {}
    for n in nodes:
        sf = n.get('source_file')
        if sf and not n.get('embedded_language') and Path(sf).suffix.lower() in _HOSTS:
            grouped.setdefault(str(root / sf), []).append(n)
    files, seen, owners = [], {n['id'] for n in nodes}, {}
    total = 0

    def embed(rel, owner, line, text):
        for lang, label, start, end in _fragments(text, line):
            ident = f'embedded:{rel}:{start}:{lang}:{label}'
            if ident in seen:
                continue
            seen.add(ident)
            node = {'id': ident, 'label': label, 'file_type': 'code', 'source_file': rel,
                    'source_location': f'L{start}-L{end}', 'embedded_language': lang}
            if owner:
                node['community'] = owners[owner].get('community')
                links.append({'source': owner, 'target': ident, 'relation': 'contains'})
            nodes.append(node)

    def fallback(rel, text, entries):
        p = Path(rel)
        owner = next((ident for ident, name, _ in entries if name == p.name), None)
        for line, literal in _literals(text, p.suffix.lower()):
            embed(rel, owner, line, literal)

    for sf, group in grouped.items():
        path = common.source_path(root, sf)
        if not path:
            continue
        rel = path.relative_to(root).as_posix()
        if 'node_modules' in path.parts or common.is_ignored(rel, patterns):
            continue
        text = _read(path)
        if not text:
            continue
        entries = []
        for n in group:
            owners[n['id']] = n
            line = re.search(r'\d{1,9}', str(n.get('source_location') or ''))
            entries.append((n['id'], n.get('label') or '', int(line[0]) if line else None))
        if path.suffix.lower() not in _JS:
            fallback(rel, text, entries)
            continue
        total += len(text)
        if total <= _MAX_PROGRAM:
            files.append((rel, text, entries))
        else:
            fallback(rel, text, entries)
    if not files:
        return
    if total > _MAX_PROGRAM:
        common.log('Лимит исходников TS/JS: для части файлов доступны только связи graphify.')
    result = _analyze(root, files, patterns)
    if result is None:
        for file in files:
            fallback(*file)
        return
    _merge_calls(links, result['calls'])
    for item in result['strings']:
        embed(*item)
