"""Локальные статические проверки: наружу уходят только имена и координаты."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from fnmatch import fnmatchcase
import os
from pathlib import Path
import re
import stat

from . import common, contracts, sql_lineage
from ._dependencies import Dependencies
from ._field_lineage import Fields

KINDS = ('fields', 'config', 'jobs', 'sql', 'boundaries', 'diagrams')
_DIAGRAM = ('.md', '.markdown', '.mmd', '.mermaid', '.puml', '.plantuml', '.dot', '.gv')
_MAX_FILES = 50000
_MAX_ROWS = 100000
_MAX_BYTES = 256 << 20
_KEY = re.compile(r'[\w][\w.:/-]{0,159}')
_ENV = re.compile(r'\b(?:os\.environ|process\.env|import\.meta\.env|ENV)\s*\[\s*(\x01)\s*\]|'
                  r'\b(?:os\.getenv|os\.environ\.get|os\.Getenv|System\.getenv|Environment\.GetEnvironmentVariable|'
                  r'getenv|Deno\.env\.get|env::var)\s*\(\s*(\x01)\s*(?=[,)])')
_DOT_ENV = re.compile(r'\b(?:process\.env|import\.meta\.env)\.([a-zA-Z_]\w*)')
_CONFIG = re.compile(r'\b_?(?:config(?:uration)?|cfg|settings|appSettings|configurationManager\.appSettings)\s*'
                     r'(?:\[\s*(\x01)\s*\]|\.\s*(get(?:value|section|requiredsection|connectionstring|property|ornull)?|require)'
                     r'\s*(?:<[^;()]{1,100}>)?\s*\(\s*(\x01)\s*(?=[,)]))', re.I)
_SECTION = re.compile(r'\s*\)\s*(?:\[\s*(\x01)\s*\]|\.Get(?:Value|Section)\s*(?:<[^;()]{1,100}>)?\s*\(\s*(\x01)\s*(?=[,)]))', re.I)
_FLAG = re.compile(r'\b(?:isFeatureEnabled|useFeatureFlag|useFlag|featureFlag|isFlagEnabled|FeatureGate|'
                   r'\w*(?:flag|feature|toggle|launchdarkly|unleash|ldclient)\w*\.(?:isEnabled(?:Async)?|enabled|variation|getBooleanValue|isActive|check))'
                   r'\s*\(\s*(\x01)\s*(?=[,)])', re.I)
_VALUE = re.compile(r'@Value\s*\(\s*(\x01)')
_JOB_TYPE = re.compile(r'\bclass\s+(\w+)[^;{}\n]{0,200}?\b(BackgroundService|IHostedService|IJob)\b')
_REGISTER = re.compile(r'\b(AddHostedService|AddJob|ScheduleJob|JobBuilder\.Create|JobBuilder\.newJob)\s*[<(]\s*'
                       r'(?:typeof\s*\(\s*)?(\w+)')
_HANGFIRE = re.compile(r'\b(?:RecurringJob|BackgroundJob|\w*(?:backgroundJobClient|recurringJobManager))\.'
                       r'(AddOrUpdate|Enqueue|Schedule|ContinueJobWith)(?:<\s*(\w+)\s*>)?\s*\(', re.I)
_LAMBDA = re.compile(r'=>\s*(?:new\s+([\w.]+)\s*\([^)]*\)\.)?([\w.]+)\s*\(')
_SCHEDULE = re.compile(r'(?:@(?:Scheduled|scheduled|Cron|scheduler\.scheduled_job|periodic_task)|\[TimerTrigger|'
                       r'\b(?:cron\.schedule|schedule\.scheduleJob|scheduler\.add_job|WithCronSchedule|CronScheduleBuilder\.CronSchedule))\s*\(')
_METHOD = re.compile(r'\b(\w+)\s*\(')
_CRON = re.compile(r'(?:[\d*/?,#LW-]+\s+){4,6}[\d*/?,#LW-]+|@(?:hourly|daily|weekly|monthly|yearly|reboot)')
_CRONTAB = re.compile(r'^\s*((?:[\d*/?,#LW-]+\s+){5}|@\w+\s+)([\w./-]+)')
_CRON_METHOD = re.compile(r'\bCron\.(Hourly|Daily|Weekly|Monthly|Yearly|Minutely)\b')
_QUARTZ_FOR = re.compile(r'\.ForJob\s*<\s*(\w+)\s*>')
_STORED = re.compile(r'\b(?:Query|Execute|QuerySingle|QueryFirst|QueryMultiple)(?:Async)?(?:<[^;()]{1,100}>)?'
                     r'\s*\(\s*(\x01)[^;]{1,400}?\bCommandType\.StoredProcedure\b')
_RAW = re.compile(r'"""[\s\S]*?(?:"""|\Z)|' + contracts._JS.pattern)


class _Unit:
    def __init__(self, file, text):
        self.file = file
        self.strings = {}
        self.breaks = [m.start() for m in re.finditer('\n', text)]

        def mask(m):
            quoted = m.lastgroup or m[0].startswith(('"""', "'''"))
            if quoted:
                size = 1 if m.lastgroup else 3
                self.strings[m.start()] = m[0][size:-size]
            blank = ' ' * (len(m[0])-1) if '\n' not in m[0] else '\n'.join(
                ' ' * len(part) for part in m[0][1:].split('\n'))
            return ('\x01' if quoted else ' ') + blank

        self.code = (contracts._PY if file.endswith('.py') else _RAW).sub(mask, text.replace('\x01', ' '))
        self.classes = {m.start(): m[1] for m in contracts._DECL.finditer(self.code)}
        self.starts = list(self.classes)
        self.default = Path(file).stem
        self.pairs = {}
        stack = []
        for m in re.finditer(r'[{}()]', self.code):
            if m[0] in '({':
                stack.append(m.start())
            elif stack:
                self.pairs[stack.pop()] = m.start()

    def line(self, pos):
        return bisect_right(self.breaks, pos) + 1

    def owner(self, pos):
        index = bisect_right(self.starts, pos)
        return self.classes[self.starts[index-1]] if index else self.default


def _config(u, report):
    for pattern, relation in ((_ENV, 'environment'), (_DOT_ENV, 'environment'), (_CONFIG, 'setting'),
                              (_FLAG, 'feature_flag'), (_VALUE, 'setting')):
        for m in pattern.finditer(u.code):
            key = m[1] if pattern is _DOT_ENV else u.strings[m.start(m.lastindex)]
            if pattern is _VALUE:
                value = re.fullmatch(r'\$\{([\w.-]+)(?::.*)?\}', key)
                if not value:
                    continue
                key = value[1]
            if pattern is _CONFIG and m[2]:
                if m[2].lower() == 'getconnectionstring':
                    key = 'ConnectionStrings:' + key
                elif m[2].lower().endswith('section') and (part := _SECTION.match(u.code, m.end())):
                    key += ':' + u.strings[part.start(part.lastindex)]
            if _KEY.fullmatch(key):
                report.add('config', u.file, u.line(m.start()), relation, u.owner(m.start()), key)


def _jobs(u, report):
    def job(m, target, framework, relation, inferred=False, schedule=None):
        extra = {'schedule': schedule} if schedule else {}
        report.add('jobs', u.file, u.line(m.start()), relation, u.owner(m.start()), target,
                   inferred=inferred, framework=framework, **extra)

    for m in _JOB_TYPE.finditer(u.code):
        job(m, m[1], 'Quartz' if m[2] == 'IJob' else m[2], 'implements')
    for m in _REGISTER.finditer(u.code):
        job(m, m[2], 'BackgroundService' if m[1] == 'AddHostedService' else 'Quartz', m[1], inferred=True)
    for pattern in (_HANGFIRE, _SCHEDULE):
        for m in pattern.finditer(u.code):
            end = u.pairs.get(m.end()-1)
            if end is None:
                continue
            args = u.code[m.end():end]
            cron = next((s for pos in re.finditer('\x01', args)
                         if _CRON.fullmatch(s := u.strings[m.end()+pos.start()])), None)
            if pattern is _HANGFIRE:
                handler = _LAMBDA.search(args)
                if not cron and (method := _CRON_METHOD.search(args)):
                    cron = method[0]
                target = m[2]
                if handler:
                    prefix = m[2] or handler[1]
                    target = prefix + '.' + handler[2].split('.')[-1] if prefix else handler[2]
                job(m, target or u.owner(m.start()), 'Hangfire', m[1], inferred=not target, schedule=cron)
            elif m[0].startswith(('@', '[')):
                handler = _METHOD.search(u.code, end+1, end+400)
                job(m, handler[1] if handler else u.owner(m.start()), 'scheduled', 'schedules', True, cron)
            else:
                handler = re.search(r'(?:^|,)\s*([a-zA-Z_]\w*(?:\.\w+)*)\s*(?:,|$)', args)
                if 'CronSchedule' in m[0]:
                    handler = _QUARTZ_FOR.search(u.code, u.code.rfind(';', 0, m.start()) + 1, m.start())
                job(m, handler[1] if handler else u.owner(m.start()),
                    'Quartz' if 'CronSchedule' in m[0] else 'cron', 'schedules', True, cron)


def _files(root, report, diagrams):
    root = Path(root).absolute()
    if root == Path(root.anchor) or not common.source_path(root, '.'):
        report.partial = True
        return
    patterns = common.default_ignore()
    size = 0
    def skip(_):
        report.partial = True
    try:
        for base, dirs, files, parent in os.fwalk(root, onerror=skip):
            prefix = Path(base).relative_to(root)
            if base == str(root):
                for name in ('.graphifyignore', '.gitignore'):
                    if name in files or name in dirs:
                        st = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        text = contracts._read(root, name, parent, name, st)
                        if text is None:
                            report.partial = True
                            return
                        patterns.extend(p for raw in text.splitlines() if (p := common.parse_ignore_line(raw)))
                        break
            elif '.git' in files or '.git' in dirs:
                dirs.clear()
                continue
            if len(prefix.parts) > 80:
                report.partial = True
                dirs.clear()
                continue
            dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d.isprintable()
                             and not contracts._PRIVATE.search(d) and not common.is_sensitive(str(prefix / d))
                             and d.lower() not in contracts._SKIP - {'migrations'}
                             and (any(p.startswith('!') for p in patterns) or not common.is_ignored(str(prefix / d) + '/', patterns)))
            for name in sorted(files):
                file = str(prefix / name)
                if (name.startswith('.') or not name.isprintable() or contracts._PRIVATE.search(name)
                        or common.is_sensitive(file) or common.is_ignored(file, patterns)):
                    continue
                lower = name.lower()
                if lower.endswith(_DIAGRAM):
                    if 'diagrams' not in report.kinds or diagrams is not None and not any(
                            fnmatchcase(file, mask) or mask.startswith('**/') and fnmatchcase(file, mask[3:]) for mask in diagrams):
                        continue
                elif lower.endswith('.sql'):
                    if not report.kinds.intersection(('sql', 'fields')) or common.is_test_path(file):
                        continue
                elif lower == 'crontab' or lower.endswith(('.cron', '.crontab')):
                    if 'jobs' not in report.kinds:
                        continue
                elif not contracts._eligible(file, patterns):
                    continue
                st = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    continue
                size += st.st_size
                if size > _MAX_BYTES or report.count >= _MAX_FILES or len(report.rows) >= _MAX_ROWS:
                    report.partial = True
                    return
                text = contracts._read(root, file, parent, name, st)
                if text is None:
                    report.partial = True
                    continue
                report.count += 1
                yield file, text
    except OSError:
        report.partial = True


class _Report:
    def __init__(self, project, kinds):
        self.project = project
        self.kinds = kinds
        self.rows = []
        self.partial = False
        self.count = 0

    def add(self, kind, file, line, relation, source, target, *, inferred=False, **extra):
        if kind not in self.kinds:
            return
        if len(self.rows) >= _MAX_ROWS:
            self.partial = True
            return
        self.rows.append(dict(kind=kind, project=self.project, file=file, line=line, relation=relation,
                              source=source, target=target, confidence='inferred' if inferred else 'direct', **extra))

    def scan(self, root, rules, diagrams):
        fields = Fields(self) if 'fields' in self.kinds else None
        deps = Dependencies(self, rules) if self.kinds.intersection(('boundaries', 'diagrams')) else None
        sql = sql_lineage.Catalog(self) if 'sql' in self.kinds or fields else None
        for file, text in _files(root, self, diagrams):
            lower = file.lower()
            if lower.endswith(_DIAGRAM):
                deps.diagram(file, text)
            elif lower.endswith('.sql'):
                sql.scan(file, text)
            elif lower.endswith(('.cron', '.crontab')) or Path(lower).name == 'crontab':
                for line, raw in enumerate(text.splitlines(), 1):
                    if (m := _CRONTAB.match(raw)) and _CRON.fullmatch(m[1].strip()):
                        self.add('jobs', file, line, 'schedules', file, Path(m[2]).name,
                                 framework='cron', schedule=m[1].strip())
            else:
                u = _Unit(file, text)
                if fields:
                    fields.scan(u)
                if deps:
                    deps.scan(u)
                if 'jobs' in self.kinds:
                    _jobs(u, self)
                if 'config' in self.kinds:
                    _config(u, self)
                if sql:
                    if file.endswith('.cs') and 'sql' in self.kinds:
                        for m in _STORED.finditer(u.code):
                            name = u.strings[m.start(1)]
                            if re.fullmatch(sql_lineage._OBJECT, name):
                                self.add('sql', file, u.line(m.start()), 'calls', u.owner(m.start()),
                                         sql_lineage._identifier(name))
                    for pos, literal in u.strings.items():
                        if len(literal) >= 6:
                            sql.scan(file, literal, u.line(pos), embedded=True)
        for analyzer in (sql, fields, deps):
            if analyzer:
                analyzer.finish()


def _validate(kinds, rules, diagrams):
    if kinds is not None and (not isinstance(kinds, (list, tuple)) or not kinds or any(k not in KINDS for k in kinds)):
        raise ValueError('kinds: ' + ', '.join(KINDS))
    if rules is not None and (not isinstance(rules, list) or len(rules) > 100 or any(
            not isinstance(r, dict) or not {'from', 'to'} <= r.keys() or r.keys() - {'from', 'to', 'name'}
            or any(not isinstance(x, str) or not 1 <= len(x) <= 256 for x in r.values()) for r in rules)):
        raise ValueError('rules: список запретов {name?, from: glob, to: glob}')
    if diagrams is not None and (not isinstance(diagrams, list) or len(diagrams) > 100 or any(
            not isinstance(p, str) or not 1 <= len(p) <= 256 or p.startswith('/') or '\\' in p
            or '..' in Path(p).parts or not p.isprintable() for p in diagrams)):
        raise ValueError('diagrams: список относительных путей или glob внутри проекта')


def _scan(roots, kinds, rules=None, diagrams=None):
    for project, root in roots.items():
        report = _Report(project, kinds)
        report.scan(root, rules, diagrams)
        yield report


def analyze(roots, *, query='', kinds=None, rules=None, diagrams=None, limit=100, offset=0):
    """Ключи конфигурации, поля, SQL, задания и проверка прямых зависимостей."""
    if not 1 <= limit <= 500 or offset < 0:
        raise ValueError('limit: 1…500, offset ≥ 0')
    _validate(kinds, rules, diagrams)
    needle = query.strip().casefold()
    rows, files, partial = [], {}, False
    for report in _scan(roots, set(kinds or KINDS), rules, diagrams):
        files[report.project] = report.count
        partial |= report.partial
        rows.extend(r for r in report.rows if not needle or any(
            needle in v.casefold() for v in r.values() if isinstance(v, str)))
    rows.sort(key=lambda r: (r['project'], r['file'], r['line'], r['kind'], r['source'], r['target'], r['relation']))
    return dict(items=rows[offset:offset+limit], total=len(rows), offset=offset, limit=limit,
                counts=dict(Counter(r['kind'] for r in rows)), files=files, partial=partial,
                next_offset=offset + limit if offset + limit < len(rows) else None,
                scope='Статические наблюдения в рабочем дереве. direct — явное имя в коде; inferred — гипотеза. '
                      'not_observed означает отсутствие подтверждения в просмотренных зависимостях, не доказательство удаления.')
