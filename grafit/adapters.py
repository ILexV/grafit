"""Декларативный импорт задач и безопасная проекция потока Grafit для панелей."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from . import common, workspace


def _active(args):
    from . import orchestration
    roots = workspace.load(args.workspace, args.project, adapter=args.adapter)
    if not 1 <= len(roots) <= 8:
        raise ValueError('Выбери 1–8 проектов через --project')
    graphs = {}
    if not args.offline:
        from . import mcp_server
        mcp_server.HOST, mcp_server.PORT = args.host, args.port
        graphs = mcp_server._workspace_graphs(roots, required=False)
    result = orchestration.analyze(roots, graphs, limit=args.limit, usage=args.usage)
    print(json.dumps(result, ensure_ascii=False))


def _iso(epoch):
    if type(epoch) not in (int, float) or not 0 <= epoch < 253402300799:
        raise ValueError('Некорректное время события')
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[\w@][\w .:@+\-]{0,95}', value):
        raise ValueError('Некорректный идентификатор события')
    return value


def _event(row, event_id):
    """Белый список полей. Никаких путей, описаний, URL и текстов из рабочих деревьев."""
    if not isinstance(row, dict):
        raise ValueError('Ожидается событие Grafit')
    cursor = row.get('id', event_id)
    if type(cursor) is not int or not 0 < cursor < 2**63 or event_id not in (None, cursor):
        raise ValueError('Некорректный номер события')
    kind = row.get('type')
    event = {'id': cursor, 'type': kind, 'project': _name(row.get('project')), 'at': _iso(row.get('at'))}
    if kind == 'conflicts':
        count, tasks = row.get('count'), row.get('tasks')
        if type(count) is not int or count < 0 or not isinstance(tasks, list) or len(tasks) > 64:
            raise ValueError('Некорректное событие conflicts')
        event.update(count=count, tasks=[_name(t) for t in tasks])
    elif kind in ('task_created', 'task_updated', 'task_removed', 'task_expired', 'context_stale', 'dependency_changed'):
        event['task_id'] = _name(row.get('task_id'))
    else:
        return None
    return event


def events(stream):
    """SSE из stdin (например, curl -N): keepalive, многострочные data, повторы при reconnect."""
    lines, cursor, current, size = [], 0, None, 0
    for raw in stream:
        line = raw.rstrip('\r\n')
        size += len(raw)
        if size > 1 << 20:
            raise ValueError('Событие SSE превышает 1 МиБ')
        if line:
            field, _, value = line.partition(':')
            if field == 'id':
                current = int(value)
            elif field == 'data':
                lines.append(value.removeprefix(' '))
            continue
        if lines:
            event = _event(json.loads('\n'.join(lines)), current)
            if event and event['id'] > cursor:
                cursor = event['id']
                yield event
        lines, current, size = [], None, 0
    if lines:
        raise ValueError('Оборвано событие SSE')


def _projects(feed, aliases):
    if not isinstance(feed, dict) or feed.get('v') != 1 or not isinstance(feed.get('projects'), list):
        raise ValueError('Ожидается status-feed v1 с projects')
    projects = {}
    for project in feed['projects']:
        if not isinstance(project, dict):
            raise ValueError('Некорректный проект status-feed')
        name = _name(project.get('id'))
        for key in (name, aliases.get(name, common.graph_name(name))):
            if key in projects and projects[key] is not project:
                raise ValueError('Неоднозначный id проекта status-feed')
            projects[key] = project
    return projects


def _waiting(project, state):
    project['grafit'] = state
    pipeline = project.get('pipeline')
    if not isinstance(pipeline, dict) or not isinstance(pipeline.get('waitingHuman'), list):
        return
    waiting = [r for r in pipeline['waitingHuman'] if r.get('source') != 'grafit']
    for task in sorted(set(state['contextStale']) | set(state['conflictTasks'])):
        reasons = []
        if task in state['conflictTasks']:
            reasons.append('конфликт областей задач')
        if task in state['contextStale']:
            reasons.append('контекст устарел')
        waiting.append({'source': 'grafit', 'task': task, 'kind': 'answer', 'title': None,
                        'what': 'Grafit: ' + '; '.join(reasons), 'command': None})
    pipeline['waitingHuman'] = waiting


def _stamp(path):
    info = path.stat()
    return info.st_ino, info.st_mtime_ns, info.st_size


def rustel(source, stream, aliases=None):
    """Добавляем расширение и штатные уведомления v1; время/свежесть чужих данных не меняем."""
    stamp = _stamp(source) if isinstance(source, Path) else None
    feed = workspace._json(source) if stamp else source
    projects = _projects(feed, aliases or {})
    states = {p['id']: p['grafit'] for p in feed['projects'] if 'grafit' in p}
    for event in stream:
        # Писатель оркестратора заменяет status.json независимо от соединения SSE.
        if stamp and (current := _stamp(source)) != stamp:
            stamp = current
            feed = workspace._json(source)
            projects = _projects(feed, aliases or {})
            for row in feed['projects']:
                if row['id'] in states:
                    _waiting(row, states[row['id']])
        project = projects.get(event['project'])
        if project is None:
            continue
        state = states.setdefault(project['id'], {'contextStale': [], 'conflicts': 0, 'conflictTasks': []})
        if event['id'] <= state.get('lastEventId', 0):
            continue
        state.update(lastEventId=event['id'], updatedAt=event['at'])
        if event['type'] == 'conflicts':
            state.update(conflicts=event['count'], conflictTasks=event['tasks'])
        else:
            stale = set(state['contextStale'])
            if event['type'] in ('context_stale', 'dependency_changed'):
                stale.add(event['task_id'])
            else:
                stale.discard(event['task_id'])
            state['contextStale'] = sorted(stale)
        _waiting(project, state)
        yield feed


def _publish(path, data):
    # В отличие от приватного кэша Grafit, ленту внутри каталога 0700 читает другой uid.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8', delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            os.fchmod(out.fileno(), 0o644)
            out.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _dashboard(args):
    stream = events(sys.stdin)
    if args.format == 'rustel':
        if not args.status:
            raise ValueError('Укажи --status исходной ленты status-feed v1')
        path = Path(args.status).expanduser().absolute()
        if args.output:
            output = Path(args.output).expanduser().absolute()
            if output.resolve() == path.resolve() or output.suffix != '.json' or common.is_sensitive(str(output.resolve())):
                raise ValueError('Укажи отдельный выходной JSON, не исходную ленту')
        aliases = {}
        if args.workspace:
            roots = workspace.load(args.workspace, adapter=args.adapter)
            aliases = {**roots.preferred, **workspace.graph_names(roots)}
        stream = rustel(path, stream, aliases)
    elif args.status or args.output or args.workspace or args.adapter:
        raise ValueError('Параметры ленты требуют --format rustel')
    for item in stream:
        data = json.dumps(item, ensure_ascii=False, separators=(',', ':'))
        if args.output:
            _publish(output, data)
        elif args.format == 'sse':
            print(f"id: {item['id']}\nevent: {item['type']}\ndata: {data}\n", flush=True)
        else:
            print(data, flush=True)


def register(sub):
    p = sub.add_parser('active', help='анализ задач из состояния конвейера и scope.txt')
    p.add_argument('--workspace', required=True, help='projects.json оркестратора')
    p.add_argument('--project', action='append', help='id проекта (можно повторять, по умолчанию все)')
    p.add_argument('--adapter', help='JSON-карта полей и путей внешнего конвейера')
    p.add_argument('--offline', action='store_true', help='без подключения к FalkorDB')
    p.add_argument('--usage', action='store_true', help='добавить локальную статистику вызовов Grafit')
    p.add_argument('--limit', type=int, default=30)
    p.set_defaults(fn=_active)
    p = sub.add_parser('dashboard', help='поток SSE Grafit из stdin → события панели или status-feed v1')
    p.add_argument('--format', choices=('jsonl', 'sse', 'rustel'), default='jsonl')
    p.add_argument('--status', help='исходный status.json v1 (только чтение)')
    p.add_argument('--output', help='публиковать снимки в отдельный JSON атомарно вместо stdout')
    p.add_argument('--workspace', help='projects.json для привязки графов к id панели')
    p.add_argument('--adapter', help='JSON-карта полей projects.json')
    p.set_defaults(fn=_dashboard)
