"""Проверяем наблюдаемые противоречия в документации; отдельный индекс черновиков в памяти."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re

from . import common, decls, enrich, extractors, sources

_PARAM = re.compile(r'''<param(?:ref)?\s+name\s*=\s*["'](\w+)|@param\s+(?:\{[^}]+\}\s*)?\[?(?:\.\.\.)?(\w+)|:param\s+(?:\w+\s+)?(\w+)\s*:''')
_RETURNS = re.compile(r'<returns\b|@returns?\b(?!\s*\{(?:void|undefined)\})|:returns?\s*:')
_LITERAL = re.compile(r'''\b(?:returns?|возвращает)\s+(?:HTTP\s+)?[`"']?(true|false|null|none|[1-5]\d\d)\b[`"']?(?!\s+(?:if|when|если|при|or|или))''', re.I)


def _issues(doc, names, void, literal):
    for param in sorted({next(g for g in m.groups() if g) for m in _PARAM.finditer(doc)} - names):
        yield 'unknown_parameter', param
    if void and _RETURNS.search(doc):
        yield 'void_return', 'void'
    if literal and (m := _LITERAL.search(doc)) and m[1].lower() != literal.lower():
        yield 'return_mismatch', f'{m[1]} → {literal}'


def _python(text):
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return
    lines = text.splitlines()
    for f in ast.walk(tree):
        if not isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        doc = ast.get_docstring(f) or _leading(lines, f.lineno)
        if not doc:
            continue
        args = f.args
        names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg) if a}
        void = isinstance(f.returns, ast.Constant) and f.returns.value is None
        body = f.body[1:] if ast.get_docstring(f) is not None else f.body
        literal = None
        if len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Constant):
            val = body[0].value.value
            if val is None or isinstance(val, bool) or isinstance(val, int) and 100 <= val < 600:
                literal = str(val)
        yield f.name, f.lineno, doc, names, void, literal


def _leading(lines, line):
    block = []
    for i in range(line-2, max(line-34, -1), -1):
        row = lines[i].strip()
        if not row or row.startswith(('[', '@')):
            continue
        if not row.startswith(('//', '/*', '*', '#')):
            break
        block.append(row)
        if row.startswith('/*'):
            break
    return '\n'.join(reversed(block))


def _signatures(sf, text):
    if sf.lower().endswith('.py'):
        yield from _python(text)
        return
    lines = text.splitlines()
    for name, line in decls.declarations(sf, text):
        doc = _leading(lines, line)
        if not doc:
            continue
        signature = '\n'.join(lines[line-1:line+15])[:4096]
        match = re.match(r'([^({;]*)\(([^()]*)\)([^;{\n]*)', signature)
        if not match or name not in match[1]:
            continue
        names = set(re.findall(r'[\w$]+', match[2]))
        void = bool(re.search(r'\bvoid\s+' + re.escape(name) + r'\b', match[1])
                    or re.match(r'\s*:\s*void\b', match[3]))
        literal = re.match(r'\s*(?::\s*[\w<>?]+\s*)?(?:=>\s*|\{\s*return\s+)'
                           r'(?:(?:Results\.)?StatusCode\(([1-5]\d\d)\)|(true|false|null|[1-5]\d\d))'
                           r'\s*;?\s*(?:\}|$|\n)', signature[match.end(2)+1:])
        yield name, line, doc, names, void, (literal[1] or literal[2]) if literal else None


def _scan(root, paths, limit, analyze):
    result = {'items': [], 'truncated': False, 'files': 0, 'skipped': 0}
    remaining = enrich._MAX_PROGRAM
    for sf in paths:
        if remaining <= 0 or result['files'] >= 20_000:
            result['truncated'] = True
            break
        path = common.source_path(root, sf)
        text = enrich._read(path, min(remaining, enrich._MAX_FILE)) if path else None
        if text is None or '\0' in text:
            result['skipped'] += 1
            continue
        result['files'] += 1
        remaining -= len(text)
        for item in analyze(sf, text):
            if len(result['items']) >= limit:
                result['truncated'] = True
                return result
            result['items'].append({'file': sf, **item})
    return result


def doc_check(root: Path, *, limit=100) -> dict:
    """Сигнал с координатами, без копирования комментариев или кода в отчёт."""
    root = Path(root).resolve(strict=True)
    patterns = common.load_ignore_patterns(root)
    paths = (sf for sf in sources._paths(root, (root / '.git').exists())
             if decls._patterns(sf) and sources.indexed(sf, patterns))

    def analyze(sf, text):
        for name, line, doc, names, void, literal in _signatures(sf, text):
            for reason, detail in _issues(doc, names, void, literal):
                yield dict(line=line, symbol=name, reason=reason, detail=detail)

    return _scan(root, paths, limit, analyze)


def task_index(root: Path, task: str, *, query='', limit=100) -> dict:
    """Явный выбор одной задачи: не добавляется в основной граф, manifest или кэш."""
    if not re.fullmatch(r'[\w-][\w.-]{0,127}', task):
        raise ValueError('нужно одно имя каталога в .scratch/')
    root = Path(root).resolve(strict=True)
    prefix = f'.scratch/{task}'
    folder = common.source_path(root, prefix)
    if not folder or not folder.is_dir():
        raise ValueError('каталог задачи недоступен')
    # Явный запрос снимает только общее исключение .scratch, не частные запреты внутри неё.
    patterns = [p for p in common.load_ignore_patterns(root) if p.strip('/') not in ('.scratch', '.scratch/**')]
    paths = (f'{prefix}/{sf}' for sf in sources._paths(folder, False) if decls.supported(sf)
             and not common.is_ignored(f'{prefix}/{sf}', patterns))
    words = query.casefold().split()

    def analyze(sf, text):
        if extractors.language(sf):
            entries = extractors.symbols(sf, text)
        else:
            entries = (extractors.Symbol(n, a, 'function', b) for n, a, b in
                       decls.spans(decls.declarations(sf, text), text.splitlines()))
        lines = text.splitlines() if words else []
        for s in entries:
            if words:
                search = f'{sf} {s.name} {s.summary}'
                if not s.no_snippet:
                    search += ' ' + '\n'.join(lines[s.line-1:s.end])
                search = search.casefold()
                if not all(word in search for word in words):
                    continue
            yield dict(line=s.line, end=s.end, symbol=s.name, kind=s.kind)

    return {'task': task, **_scan(root, paths, limit, analyze)}


def _run(args):
    if not 1 <= args.limit <= 10_000:
        raise ValueError('--limit: 1…10000')
    data = (task_index(args.root, args.task, query=args.query, limit=args.limit) if hasattr(args, 'task')
            else doc_check(args.root, limit=args.limit))
    if args.json:
        print(json.dumps(data, ensure_ascii=False))
        return
    for item in data['items']:
        label = item.get('reason') or item['kind']
        print(f"{item['file']}:{item['line']} {item['symbol']} — {label} {item.get('detail', '')}".rstrip())
    print(f"файлов: {data['files']}, пропущено: {data['skipped']}, найдено: {len(data['items'])}" +
          (' (неполный результат)' if data['truncated'] else ''))


def register(sub):
    docs = sub.add_parser('doc-check', help='противоречия между документацией и сигнатурами/возвратами')
    task = sub.add_parser('task-index', help='поиск в отдельном временном индексе .scratch/<задача>')
    task.add_argument('task', help='имя каталога задачи')
    task.add_argument('--query', default='', help='все слова в пути, названии или теле')
    for parser in (docs, task):
        parser.add_argument('--root', type=Path, default=Path('.'))
        parser.add_argument('--limit', type=int, default=100)
        parser.add_argument('--json', action='store_true')
        parser.set_defaults(fn=_run)
