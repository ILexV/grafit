"""Private agent observations. Never write to the human ranking/vote journals."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import sqlite3
import time

from cryptography.exceptions import InvalidTag

from . import __version__, common, query_cache, ranking

CATEGORIES = ('false_positive', 'false_negative', 'ranking', 'wrong_dependency', 'missing_dependency',
              'parse_error', 'unsupported', 'stale_index', 'slow', 'verbose', 'unclear', 'feature',
              'error', 'success', 'suggestion')
STATUSES = ('new', 'confirmed', 'unverified', 'not_reproduced', 'fixed', 'regression', 'closed')
_SEVERITY = ('low', 'medium', 'high')
_DAYS = 90
_CAP = 5000
_ID = re.compile(r'[\w@][\w.@:+-]{0,127}')
_SECRET = re.compile(r'(?i)(?:\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|authorization|пароль|токен)'
                     r'\s*[:=]|\bbearer\s+|-----BEGIN |://[^\s/]+@|\b(?:gh[pousr]_|github_pat_|sk-)[\w-]{10,}|'
                     r'```|\beyJ[\w-]+\.[\w-]+\.[\w-]+)')


def enabled():
    return os.getenv('GRAFIT_FEEDBACK', '1').lower() not in ('0', 'off', 'false')


def _text(value, size=500, *, required=False):
    if not isinstance(value, str) or len(value) > size or _SECRET.search(value) or not value.isprintable():
        raise ValueError('Нужен краткий однострочный текст без секретов, кода и управляющих символов')
    value = value.strip()
    if required and not value:
        raise ValueError('Пустое обязательное поле')
    return value


def _id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value) or _SECRET.search(value):
        raise ValueError('Недопустимый идентификатор')
    return value


def _agent(value):
    current = os.getenv('GRAFIT_AGENT_ID')
    if value:
        return _id(value)
    return hashlib.sha256(current.encode()).hexdigest()[:24] if current else ''


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec='seconds')


@contextmanager
def _store(write=False):
    folder = common.HOME / 'agent-feedback'
    path = folder / 'events.sqlite3'
    if not write and not path.exists():
        yield None, None
        return
    if write and not enabled():
        raise ValueError('Сбор отключён: GRAFIT_FEEDBACK=0')
    if folder.is_symlink() or path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError('Небезопасное хранилище обратной связи')
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = folder.lstat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError('Нужен приватный каталог agent-feedback (0700)')
    db = sqlite3.connect(path, timeout=1)
    db.row_factory = sqlite3.Row
    try:
        with db:
            if write:
                db.execute('BEGIN IMMEDIATE')
                db.execute('''CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, stream TEXT NOT NULL, ts REAL NOT NULL,
                    project TEXT NOT NULL, agent TEXT, version TEXT, issue TEXT, tool TEXT,
                    category TEXT, signature TEXT, payload BLOB NOT NULL)''')
                db.execute('CREATE INDEX IF NOT EXISTS event_stream ON events(stream,seq)')
                db.execute('CREATE INDEX IF NOT EXISTS event_issue ON events(issue,project)')
                db.execute('CREATE INDEX IF NOT EXISTS event_age ON events(ts)')
                db.execute('DELETE FROM events WHERE ts < ?', (time.time() - _DAYS * 86400,))
            else:
                db.execute('BEGIN')
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
                    yield None, None
                    return
            # The initial writer creates the key under BEGIN IMMEDIATE. Other
            # clients must never see a half-written key or replace a lost key.
            if not (folder / 'key').exists() and db.execute('SELECT 1 FROM events LIMIT 1').fetchone():
                raise ValueError('Утрачен локальный ключ agent-feedback')
            cipher = query_cache._cipher(folder)
            if cipher is None:
                raise ValueError('Небезопасный ключ agent-feedback')
            yield db, cipher
    finally:
        db.close()


def _decode(cipher, row):
    blob = row['payload']
    try:
        raw = cipher.decrypt(blob[:12], blob[12:], (row['stream'] + ':' + row['project']).encode())
    except InvalidTag as exc:
        raise ValueError('Ключ или содержимое agent-feedback изменены') from exc
    return dict(json.loads(raw), project=row['project'], version=row['version'], agent=row['agent'], ts=_iso(row['ts']))


def _save(db, cipher, stream, project, payload, *, agent='', issue='', tool='', category='', signature='', version=''):
    _id(project)
    now = time.time()
    version = version or __version__
    nonce = os.urandom(12)
    data = nonce + cipher.encrypt(nonce, json.dumps(payload, ensure_ascii=False).encode(), (stream + ':' + project).encode())
    seq = db.execute('''INSERT INTO events(stream,ts,project,agent,version,issue,tool,category,signature,payload)
                        VALUES(?,?,?,?,?,?,?,?,?,?)''', (stream, now, project, agent, version, issue,
                                                       tool, category, signature, data)).lastrowid
    if stream == 'report' and not issue:
        issue = f'GFT-{seq:04d}'
        db.execute('UPDATE events SET issue=? WHERE seq=?', (issue, seq))
    db.execute('''DELETE FROM events WHERE stream=? AND seq <=
                  (SELECT seq FROM events WHERE stream=? ORDER BY seq DESC LIMIT 1 OFFSET ?)''', (stream, stream, _CAP))
    return dict(id=issue, project=project, version=version, ts=_iso(now))


def _scope(project, days=0, version='', agent='', category='', issue_id=''):
    if type(days) is not int or days < 0:
        raise ValueError('days ≥ 0')
    fields = ['ts >= ?']
    values = [time.time() - min(days or _DAYS, _DAYS) * 86400]
    if isinstance(project, (list, tuple, set)):
        fields.append('project IN (' + ','.join('?' for _ in project) + ')')
        values.extend(map(_id, project))
    elif project:
        fields.append('project=?')
        values.append(_id(project))
    for key, value in [('version', version), ('agent', agent), ('category', category), ('issue', issue_id)]:
        if value:
            fields.append(key + '=?')
            values.append(_id(value))
    return ' AND '.join(fields), values


def _concepts(description):
    # Use the same multilingual concepts as hybrid search, without sending free text to a service.
    return ranking.Query(description).concepts


def _group(db, cipher, project, tool, category, data):
    target = data['node_id'] or data['symbol']
    words = set(data['concepts'])
    best, score = '', .79
    for row in db.execute('''SELECT * FROM events WHERE stream='report' AND tool=? AND category=?
                             ORDER BY seq DESC''', (tool, category)):
        other = _decode(cipher, row)
        if target != (other['node_id'] or other['symbol']):
            continue
        if row['project'] == project and any(data[k] and other[k] and data[k] != other[k]
                                             for k in ('file', 'question', 'kind', 'rank')):
            continue
        if data['description'].casefold() == other['description'].casefold():
            return row['issue']
        if len(words) < 3:
            continue
        prior = set(other['concepts'])
        overlap = len(words & prior)
        similarity = 2 * overlap / (len(words) + len(prior))
        if overlap >= 3 and similarity > score:
            score, best = similarity, row['issue']
    return best


def report(project, tool, category, description, *, expected='', severity='medium', task='', file='', line=0,
           verified=False, call_id='', symbol='', question='', node_id='', rank=5, kind='prod', agent='',
           index_state='unknown'):
    if category not in CATEGORIES or severity not in _SEVERITY:
        raise ValueError('category: ' + ', '.join(CATEGORIES) + '; severity: low, medium, high')
    if type(line) is not int or not 0 <= line <= 10**8 or type(rank) is not int or not 1 <= rank <= 100:
        raise ValueError('line ≥ 0, rank: 1…100')
    if type(verified) is not bool or kind not in ('prod','code','tests','docs','frontend','backend','automation','all'):
        raise ValueError('Проверь verified и kind')
    if file and (not isinstance(file, str) or common.is_sensitive(file) or ':' in file or '\\' in file
                 or any(x in ('', '.', '..') for x in file.split('/'))):
        raise ValueError('Нужен относительный путь без секретов')
    tool = 'grafit_' + _id(tool).removeprefix('grafit_')
    agent = _agent(agent)
    data = dict(description=_text(description, required=True), expected=_text(expected), severity=severity,
                task=_text(task, 128), file=_text(file, 512), line=line, verified=verified, source='agent',
                call_id=_id(call_id) if call_id else '', symbol=_text(symbol, 256), question=_text(question, 1024),
                node_id=_text(node_id, 256), rank=rank, kind=kind)
    data['concepts'] = sorted(_concepts(data['description']))
    meta = common.load_meta().get(project, {})
    data['index'] = {k: meta[k] for k in ('commit','built_at','index_version') if k in meta}
    data['index']['state'] = index_state
    with _store(True) as (db, cipher):
        issue = _group(db, cipher, project, tool, category, data)
        if issue and (task or call_id):
            for row in db.execute("SELECT * FROM events WHERE stream='report' AND issue=? AND project=? AND agent=? AND version=?",
                                  (issue, project, agent, __version__)):
                prev = _decode(cipher, row)
                if (task and task == prev['task']) or (not task and call_id and call_id == prev['call_id']):
                    return dict(id=issue, duplicate=True, project=project)
        return dict(_save(db, cipher, 'report', project, data, agent=agent, tool=tool, category=category, issue=issue),
                    duplicate=False)


def task_feedback(project, task, outcome, usefulness, *, helped_with=None, problems=None, workarounds=None,
                  suggestions=None, agent=''):
    if type(usefulness) is not int or not 1 <= usefulness <= 5:
        raise ValueError('usefulness: 1…5')
    agent = _agent(agent)
    data = dict(task=_text(task, 128, required=True), outcome=_text(outcome, 80, required=True), usefulness=usefulness)
    for name, items in [('helped_with', helped_with), ('problems', problems), ('workarounds', workarounds),
                        ('suggestions', suggestions)]:
        if items is not None and (not isinstance(items, list) or len(items) > 8):
            raise ValueError('До 8 наблюдений каждого вида')
        data[name] = [_text(i, 300, required=True) for i in items or ()]
    key = hashlib.sha256(data['task'].encode()).hexdigest()
    with _store(True) as (db, cipher):
        db.execute("DELETE FROM events WHERE stream='task' AND project=? AND agent=? AND signature=? AND version=?",
                   (project, agent, key, __version__))
        return dict(_save(db, cipher, 'task', project, data, agent=agent, signature=key), saved=True)


def implicit(project, tool, signal, *, agent='', call_id='', count=1):
    implicit_many({(project, signal): count}, tool, agent=agent, call_id=call_id)


def implicit_many(counts, tool, *, agent='', call_id=''):
    if not counts or not enabled():
        return
    agent = _agent(agent)
    with _store(True) as (db, cipher):
        for (project, signal), count in counts.items():
            if project and type(count) is int and count > 0:
                _save(db, cipher, 'implicit', project, dict(signal=_id(signal), count=count, call_id=call_id),
                      agent=agent, tool=tool)


def record_check(issue_id, project, status, reason, *, version='', expected_seq=None):
    if status not in STATUSES:
        raise ValueError('Неизвестный статус')
    with _store(True) as (db, cipher):
        if expected_seq is not None:
            current = db.execute('SELECT MAX(seq) FROM events WHERE issue=? AND project=?', (issue_id, project)).fetchone()
            if current[0] != expected_seq:
                return None
        projects = {r[0] for r in db.execute("SELECT DISTINCT project FROM events WHERE stream='report' AND issue=?", (issue_id,))}
        if not project and len(projects) == 1:
            project = projects.pop()
        elif project not in projects:
            raise ValueError('Укажи проект, для которого есть такое замечание')
        data = dict(status=status, reason=_text(reason, required=True))
        return dict(_save(db, cipher, 'check', project, data, issue=issue_id, version=version), **data)


def _groups(db, cipher, project, *, days=0, version='', agent='', category='', issue_id=''):
    if not db:
        return
    where, params = _scope(project, days, version, agent, category, issue_id)
    groups = defaultdict(list)
    for row in db.execute(f"SELECT * FROM events WHERE stream='report' AND {where} ORDER BY seq DESC", params):
        groups[row['issue']].append(row)
    if not groups:
        return
    history = defaultdict(list)
    clause, params = _scope(project, issue_id=issue_id)
    for row in db.execute(f"SELECT * FROM events WHERE stream='check' AND {clause} ORDER BY seq", params):
        if row['issue'] in groups:
            history[row['issue'], row['project']].append((row['seq'], _decode(cipher, row)))
    for issue, rows in groups.items():
        cases_by_project = {}
        examples = []
        severity = 0
        for row in rows:
            p = row['project']
            item = _decode(cipher, row)
            severity = max(severity, _SEVERITY.index(item['severity']))
            if p not in cases_by_project:
                checks = history[issue, p]
                state = 'new'
                for seq, check in checks:
                    if seq > row['seq'] and not (check['status'] == 'unverified' and state in
                                                 ('confirmed', 'fixed', 'regression', 'closed')):
                        state = check['status']
                cases_by_project[p] = dict(item, id=issue, status=state, tool=row['tool'], category=row['category'],
                                           seq=max(row['seq'], checks[-1][0]) if checks else row['seq'],
                                           history=[c for _, c in checks])
            if len(examples) < 12:
                examples.append({k: v for k, v in item.items() if k not in ('question', 'concepts', 'node_id')})
        yield issue, rows, cases_by_project, examples, severity


def cases(project='', issue_id=''):
    with _store() as (db, cipher):
        return [case for _, _, mapped, _, _ in _groups(db, cipher, project, issue_id=issue_id)
                for case in mapped.values()]


def _issues(db, cipher, project, *, status='', backlog=False, **filters):
    result = []
    for issue, rows, mapped, examples, severity in _groups(db, cipher, project, **filters):
        states = {c['status'] for c in mapped.values()}
        state = next(s for s in ('regression','confirmed','new','unverified','not_reproduced','fixed','closed') if s in states)
        category = rows[0]['category']
        if status and state != status or backlog and (state in ('fixed','closed') or category == 'success'):
            continue
        agents = sorted({r['agent'] for r in rows if r['agent']})
        score = severity * 3 + min(3, len(mapped)-1) + min(2, len(agents)) + min(3, len(rows)//3)
        score += {'regression': 8, 'confirmed': 3}.get(state, 0)
        history = sorted((v for c in mapped.values() for v in c['history']), key=lambda v:v['ts'])
        result.append(dict(id=issue, tool=rows[0]['tool'], category=category, status=state, count=len(rows),
                           priority='high' if score >= 6 else 'medium' if score >= 3 else 'low',
                           severity=_SEVERITY[severity], projects=sorted(mapped), agents=agents,
                           versions=sorted({r['version'] for r in rows}), first_seen= _iso(rows[-1]['ts']),
                           last_seen=_iso(rows[0]['ts']), description=examples[0]['description'],
                           expected=examples[0]['expected'], examples=examples, history=history, score=score))
    if backlog:
        result.sort(key=lambda x: -x['score'])
    return result


def _page(items, offset, limit):
    if offset < 0 or not 1 <= limit <= 500:
        raise ValueError('offset ≥ 0, limit: 1…500')
    end = offset + limit
    return dict(total=len(items), items=items[offset:end], next_offset=end if end < len(items) else None)


def issues(project='', *, status='', category='', version='', agent='', days=0, limit=50, offset=0,
           issue_id='', backlog=False):
    with _store() as (db, cipher):
        return _page(_issues(db, cipher, project, status=status, category=category, version=version, agent=agent,
                             days=days, issue_id=issue_id, backlog=backlog), offset, limit)


def _events(db, cipher, stream, project, days, version, agent):
    if db:
        where, params = _scope(project, days, version, agent)
        for row in db.execute(f'SELECT * FROM events WHERE stream=? AND {where} ORDER BY seq DESC', [stream, *params]):
            item = _decode(cipher, row)
            if stream == 'implicit':
                item['tool'] = row['tool']
            yield item


def tasks(project='', *, days=0, agent='', version='', limit=50, offset=0):
    with _store() as (db, cipher):
        return _page(list(_events(db, cipher, 'task', project, days, version, agent)), offset, limit)


def summary(project='', *, status='', category='', version='', agent='', days=0):
    with _store() as (db, cipher):
        rows = _issues(db, cipher, project, status=status, category=category, version=version, agent=agent, days=days)
        signals, errors = Counter(), defaultdict(set)
        for item in _events(db, cipher, 'implicit', project, days, version, agent):
            signals[item['signal']] += item['count']
            if item['signal'].startswith('error_'):
                errors[item['tool'], item['signal']].add(item['project'])
        for (_, code), projects in errors.items():
            if len(projects) > 1:
                signals['cross_project_' + code] = max(signals['cross_project_' + code], len(projects))
        scores = [item['usefulness'] for item in _events(db, cipher, 'task', project, days, version, agent)]
    states = Counter(r['status'] for r in rows)
    groups = {'by_' + key: dict(Counter(v for r in rows for v in r[key + 's'])) for key in ('agent','version','project')}
    return dict(reports=sum(r['count'] for r in rows), issues=len(rows), confirmed=states['confirmed'],
                fixed=states['fixed'], regressions=states['regression'], by_status=dict(states),
                by_category=dict(Counter(r['category'] for r in rows)), tasks=len(scores),
                average_usefulness=round(sum(scores)/len(scores), 2) if scores else None,
                implicit=dict(signals), **groups)
