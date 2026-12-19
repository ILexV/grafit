"""Объявления вне AST graphify. Диапазоны и представление общие для графа и рабочего дерева."""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path
import re

_EXT = {'.sh': 'Bash', '.bash': 'Bash', '.zsh': 'Bash', '.ksh': 'Bash',
        '.ps1': 'PowerShell', '.psm1': 'PowerShell', '.psd1': 'PowerShell',
        '.awk': 'AWK', '.gawk': 'AWK', '.jq': 'jq', '.sql': 'SQL',
        '.md': 'Markdown', '.mdx': 'Markdown', '.markdown': 'Markdown',
        '.yaml': 'YAML', '.yml': 'YAML', '.dockerfile': 'Dockerfile', '.nginx': 'Nginx',
        '.ini': 'INI', '.cfg': 'INI', '.conf': 'INI', '.toml': 'TOML', '.properties': 'Properties',
        **{'.' + ext: 'systemd' for ext in 'service socket timer mount target path slice swap automount'.split()}}


def language(sf: str | None) -> str | None:
    path = (sf or '').lower().replace('\\', '/')
    name = path.rsplit('/', 1)[-1]
    if name in ('dockerfile', 'containerfile') or name.startswith(('dockerfile.', 'containerfile.')):
        return 'Dockerfile'
    if name.startswith('nginx.conf') or ('nginx' in path and name.endswith(('.conf', '.conf.template'))):
        return 'Nginx'
    if '/sites-enabled/' in '/' + path or '/sites-available/' in '/' + path:
        return 'Nginx'
    if name in ('.bashrc', '.profile', '.zshrc'):
        return 'Bash'
    return _EXT.get(name[name.rfind('.'):]) if '.' in name else None


def automation(sf: str | None) -> bool:
    parts = (sf or '').lower().replace('\\', '/').split('/')
    return (parts[-1] in {'agents.md', 'claude.md', 'gemini.md', 'copilot-instructions.md', '.gitlab-ci.yml'}
            or any(p in {'.claude', '.agents', '.opencode', '.omp', '.codex', '.cursor', '.githooks',
                         '.github', '.husky', '.automation'} for p in parts[:-1]))


@dataclass(slots=True)
class Symbol:
    name: str
    line: int
    kind: str
    end: int = 0
    summary: str = ''
    no_snippet: bool = False
    calls: tuple[str, ...] = ()
    file_calls: tuple[str, ...] = ()
    parameters: tuple[str, ...] = ()
    links: tuple[str, ...] = ()

    def node(self, sf: str) -> dict:
        return {'label': self.name, 'source_file': sf, 'source_location': f'L{self.line}-L{self.end}',
                'file_type': 'document' if self.kind == 'section' else 'code',
                'summary': f'{language(sf)} {self.kind} {self.summary}'.strip(),
                'no_snippet': self.no_snippet}


_SHELL = re.compile(r'^\s*(?:function\s+([\w.-]+)(?:\s*\(\s*\))?|([\w.-]+)\s*\(\s*\))\s*(?=[{(]|$)')
_PS = re.compile(r'^\s*(?:function|filter|workflow)\s+(?:(?:global|script|local|private):)?([\w.-]+)', re.I)
_AWK = re.compile(r'^\s*(?:func(?:tion)?\s+(\w+)\s*\(|(BEGIN(?:FILE)?|END(?:FILE)?)\s*\{)')
_JQ = re.compile(r'(?:^|;)\s*def\s+(\w+)\s*(?=[:(])')
_HEREDOC = re.compile(r'''(?<!<)<<-?\s*['"]?([A-Za-z_]\w*)['"]?''')
_COMMAND = re.compile(r'(?:^|[;{(|&]|\b(?:then|do|else|if|while|until)\s+)\s*(?:[\w]+=[^\s;]+\s+)*([\w.-]+)(?![\w.=(%-])')
_PARAM = re.compile(r'\$\{?(\d+|[@*#])|(?:^|[\s|])(--[\w-]+)(?=[)=|\s]|$)|\b(\w+)=(?=["\']?\$\{?\d)')
_PS_PARAM = re.compile(r'(?:\bparam\s*|(?:function|filter)\s+[\w.:-]+\s*)\(([^)]*)\)', re.I)


def _script_lines(lang, lines):
    """Маскируем строки и комментарии до поиска скобок и команд, оставляя позиции строк."""
    quote = stop = ''
    for line in lines:
        if stop:
            if line.strip() == stop:
                stop = ''
            yield ''
            continue
        if lang == 'PowerShell' and line.lstrip().startswith('<#'):
            if '#>' not in line:
                stop = '#>'
            yield ''
            continue
        chunks = []
        start = i = 0
        while i < len(line):
            c = line[i]
            if c == ('`' if lang == 'PowerShell' else '\\') and quote != "'":
                i += 2
                continue
            if quote:
                if c == quote:
                    quote = ''
                    start = i + 1
            elif c in "'\"`":
                chunks.append(line[start:i])
                quote = c
            elif c == '#' and (not i or line[i-1].isspace() or lang != 'Bash'):
                break
            elif lang == 'Bash' and c == '<' and (m := _HEREDOC.match(line, i)):
                stop = m[1]
            i += 1
        if not quote:
            chunks.append(line[start:i])
        yield ' '.join(chunks)


def _scripts(sf, lang, lines):
    code = list(_script_lines(lang, lines))
    pattern = {'Bash': _SHELL, 'PowerShell': _PS, 'AWK': _AWK, 'jq': _JQ}[lang]
    found = []
    for line, row in enumerate(code, 1):
        for match in pattern.finditer(row):
            name = next(g for g in match.groups() if g)
            found.append(Symbol(name, line, 'function'))
    if not found:
        first = next((i for i, row in enumerate(code, 1) if row.strip()), None)
        if not first:
            return []
        found.append(Symbol(Path(sf).stem, first, 'script'))
    for i, item in enumerate(found):
        limit = found[i+1].line - 1 if i+1 < len(found) else len(lines)
        depth = 0
        calls, params = {}, {}
        if lang == 'PowerShell':
            signature = '\n'.join(code[item.line-1:min(item.line+8, limit)])
            if m := _PS_PARAM.search(signature):
                params.update(dict.fromkeys(re.findall(r'\$\w+', m[1])))
        for n in range(item.line - 1, max(item.line, limit)):
            row = code[n]
            if lang in ('Bash', 'PowerShell'):
                for m in _COMMAND.finditer(row):
                    if m[1] not in {'function', 'filter', 'local', 'export', 'declare', 'return', 'fi', 'done'}:
                        calls[m[1]] = None
                if lang == 'Bash' and row.strip():
                    for m in _PARAM.finditer(lines[n].split(' #', 1)[0]):
                        params['$' + m[1] if m[1] else m[2] or m[3]] = None
            elif lang == 'AWK':
                calls.update(dict.fromkeys(re.findall(r'\b(\w+)\s*\(', row)))
            else:
                calls.update(dict.fromkeys(re.findall(r'(?<![.$])\b(\w+)\b', row)))
            if item.kind == 'function' and lang != 'jq':
                depth += row.count('{') - row.count('}')
                if '}' in row and depth <= 0:
                    item.end = n + 1
                    break
        calls.pop(item.name, None)
        item.parameters = tuple(params)[:64]
        item.calls = tuple(calls)[:128]
        if params:
            item.summary = 'params: ' + ' '.join(item.parameters)
    if lang in ('Bash', 'PowerShell') and found[0].kind == 'function':
        # Вызов entrypoint после последнего `}` относится к файлу, не к функции.
        outside = {}
        start = 0
        for i, item in enumerate(found):
            for row in code[start:item.line-1]:
                outside.update(dict.fromkeys(m[1] for m in _COMMAND.finditer(row)))
            start = item.end or (found[i+1].line - 1 if i+1 < len(found) else len(code))
        for row in code[start:]:
            outside.update(dict.fromkeys(m[1] for m in _COMMAND.finditer(row)))
        found[0].file_calls = tuple(outside)[:128]
    return found


_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})')
_HEADING = re.compile(r'^ {0,3}#{1,6}[ \t]+(.+?)\s*$')
_LINK = re.compile(r'(?<!!)\[[^\]\n]*\]\(<?([^\s)>]+)>?(?:\s+"[^"]*")?\)')


def _markdown(lines):
    fence, previous = '', ''
    found = []
    for i, row in enumerate(lines, 1):
        if fence:
            if re.fullmatch(rf' {{0,3}}{fence[0]}{{{len(fence)},}}\s*', row):
                fence = ''
            continue
        if m := _FENCE.match(row):
            fence, previous = m[1], ''
            continue
        if m := _HEADING.match(row):
            found.append(Symbol(re.sub(r'\s+#+$', '', m[1]), i, 'section'))
            previous = ''
        elif previous and re.fullmatch(r' {0,3}(?:=+|-+)\s*', row):
            found.append(Symbol(previous, i - 1, 'section'))
            previous = ''
        else:
            previous = row.strip() if not row.startswith(('    ', '\t')) else ''
        if found and '[' in row and len(found[-1].links) < 128:
            references = _LINK.finditer(re.sub(r'`[^`]*`', '', row))
            for ref in references:
                if len(ref[1]) < 512:
                    found[-1].links += (ref[1],)
                    if len(found[-1].links) == 128:
                        break
    return found


def _sql(text):
    from . import sql_lineage as sql
    masked = ''.join(sql._masked_sql(text, body=False))
    starts = [m.start() for m in re.finditer('\n', text)]
    other = re.compile(rf'\b(?:create|alter)\s+(?:(?:temp(?:orary)?|unique|clustered|nonclustered)\s+)*'
                       rf'(table|index|schema|sequence|type|database)\s+(?:if\s+not\s+exists\s+)?({sql._OBJECT})', re.I)
    found = []
    for rx in (sql._DDL, other):
        for match in rx.finditer(masked):
            line = 1 + bisect_right(starts, match.start())
            found.append(Symbol(sql._identifier(match[2]), line, match[1].lower(), no_snippet=True))
    for line, tokens in sql._statements(text, 1, False):
        if tokens[0] in sql._DML or tokens[0] == 'WITH':
            target = next(sql._parse(tokens), None)
            name = 'SQL ' + tokens[0] + (' ' + target[1] if target else '')
            found.append(Symbol(name, line, 'query', no_snippet=True))
    found.sort(key=lambda s: s.line)
    # Для поиска по телу сохраняем только структуру и имена из маскированного SQL, без значений.
    if found:
        code = ''.join(sql._masked_sql(text))
        for i, item in enumerate(found):
            start = starts[item.line-2]+1 if item.line > 1 else 0
            end = starts[found[i+1].line-2] if i+1 < len(found) and found[i+1].line > 1 else len(code)
            body = re.sub(r'\b\d+(?:\.\d+)?\b', '?', code[start:min(start+2048, end)])
            item.summary = ' '.join(body.split())[:500]
    return found


_YAML = re.compile(r'''^( *)(?:-\s+)?["']?([\w./-]+)["']?\s*:(?=\s|$)\s*(.*)$''')
_SECTION = re.compile(r'^\s*\[\[?([\w .@:/-]+)\]\]?')
_SETTING = re.compile(r'^\s*([\w.-]+)\s*[:=]')
_STAGE = re.compile(r'^\s*FROM\s+(?:--\S+\s+)?(\S+)(?:\s+AS\s+([\w.-]+))?', re.I)
_DIRECTIVE = re.compile(r'^\s*([\w-]+)\b')
_NGINX = re.compile(r'(?:^|[;{}])\s*(upstream|location|server|map|http|stream)\b([^;{}]*)\{')


def _yaml(lines):
    found, parents = [], []
    scalar = None
    for line, row in enumerate(lines, 1):
        if not row.strip() or row.lstrip().startswith('#'):
            continue
        if scalar is not None:
            if len(row) - len(row.lstrip()) > scalar:
                continue
            scalar = None
        if row.strip() == '---':
            while parents:
                parents.pop()[1].end = line - 1
            continue
        if not (m := _YAML.match(row)):
            continue
        indent, key, value = len(m[1]), m[2], m[3]
        while parents and parents[-1][0] >= indent:
            parents.pop()[1].end = line - 1
        if value.startswith(('|', '>')):
            scalar = indent
        parent = parents[-1][1] if parents else None
        name = f'{parent.name}.{key}' if parent else key
        if len(parents) >= 16 or len(name) > 256:
            continue
        if parent and len(parent.summary) < 400:
            parent.summary += ' ' + key
        service = parent and parent.name == 'services'
        child = not value or value.startswith(('#', '&', '|', '>'))
        if not parent or service or child or len(parents) <= 2:
            kind = 'service' if service else ('mapping' if child else 'setting')
            item = Symbol(name, line, kind, no_snippet=True)
            found.append(item)
            parents.append((indent, item))
    for _, item in parents:
        item.end = len(lines)
    return found


def _config(lang, lines):
    found = []
    stack = []
    depth = 0
    for i, row in enumerate(lines, 1):
        if not row.strip() or row.lstrip().startswith(('#', ';')):
            continue
        if lang == 'Dockerfile':
            if m := _STAGE.match(row):
                name = m[2] or f'stage-{len(found)+1}'
                found.append(Symbol(name, i, 'stage', no_snippet=True))
            if found and (m := _DIRECTIVE.match(row)) and len(found[-1].summary) < 400:
                found[-1].summary += ' ' + m[1].upper()
        elif lang == 'Nginx':
            code = row.split('#', 1)[0]
            for m in _NGINX.finditer(code):
                name = (m[1] + ' ' + m[2].strip()).strip()
                item = Symbol(name, i, 'block', no_snippet=True)
                found.append(item)
                stack.append((depth + code.count('{', 0, m.end()) - code.count('}', 0, m.end()), item))
            if stack and (m := _DIRECTIVE.match(row)) and len(stack[-1][1].summary) < 400:
                stack[-1][1].summary += ' ' + m[1]
            depth += code.count('{') - code.count('}')
            while stack and stack[-1][0] > depth:
                stack.pop()[1].end = i
        elif m := _SECTION.match(row):
            found.append(Symbol(m[1], i, 'section-key', no_snippet=True))
        elif m := _SETTING.match(row):
            if not found or found[-1].kind == 'setting':
                found.append(Symbol(m[1], i, 'setting', no_snippet=True))
            elif len(found[-1].summary) < 400:
                found[-1].summary += ' ' + m[1]
    return found


_SENSITIVE = re.compile(r'private key-----|(?:password|passwd|api[_-]?key|access[_-]?token|secret|authorization)\s*[:=]', re.I)


def symbols(sf: str, text: str) -> list[Symbol]:
    lang = language(sf)
    if not lang or not text or '\0' in text:
        return []
    lines = text.splitlines()
    if lang in ('Bash', 'PowerShell', 'AWK', 'jq'):
        found = _scripts(sf, lang, lines)
    elif lang == 'Markdown':
        found = _markdown(lines)
        if not found and automation(sf) and text.strip():
            found.append(Symbol(Path(sf).stem, 1, 'section'))
    elif lang == 'SQL':
        found = _sql(text)
    elif lang == 'YAML':
        found = _yaml(lines)
    else:
        if lang == 'INI' and re.search(r'^\s*(?:server|location|upstream|http)\b[^;\n]*\{', text, re.M):
            lang = 'Nginx'
        found = _config(lang, lines)
    private = _SENSITIVE.search(text)
    for i, item in enumerate(found):
        if not item.end:
            item.end = max(item.line, found[i+1].line-1) if i+1 < len(found) else len(lines)
        while item.end > item.line and not lines[item.end-1].strip():
            item.end -= 1
        item.name = item.name[:256]
        if private:
            item.no_snippet = True
            if lang == 'SQL':
                item.summary = ''
    return [s for s in found if s.name and not _SENSITIVE.search(s.name)]
