"""Косвенные наблюдения MCP: не пишем запросы, ответы, пути и оценки полезности."""
from __future__ import annotations

from collections import Counter, OrderedDict
import json
import os
import re
import sqlite3
from threading import Lock
import time

from . import common, telemetry

_ERRORS = telemetry._REASONS.keys() | {
    'file_missing', 'graph_not_loaded', 'graph_unavailable', 'incompatible_vectors',
    'embedding_failed', 'graph_query_failed', 'git_comparison_failed', 'project_scan_failed',
}
_EXTENSIONS = common._FRONT_EXT | common._BACK_EXT | {'sql', 'json', 'sh', 'ps1', 'other'}
SIGNAL_CODES = frozenset({
    'reformulation', 'repeated_reformulation', 'prod_to_all', 'empty_then_exact',
    'repeated_pagination', 'repeated_context', 'slow', 'budget_exceeded', 'reuse', 'reuse_inferred',
    *('error_' + code for code in _ERRORS),
    *('cross_project_error_' + code for code in _ERRORS),
    *('parser_partial_' + ext for ext in _EXTENSIONS),
})

# Окно совпадает с telemetry.annotate. Общий лимит в том числе для разных сессий и запросов.
_recent = OrderedDict()
_lock = Lock()


def _remember(key, value, ttl=120):
    now = time.monotonic()
    expires, previous = _recent.pop(key, (0, None))
    if value is not None:
        _recent[key] = now + ttl, value
        if len(_recent) > 512:
            _recent.popitem(last=False)
    return previous if now < expires else None


def _sequence(scope, rec, args, signals):
    tool = rec['tool']
    offset = args.get('offset', 0)
    if offset:
        # Не связываем страницы разных фильтров, символов или баз сравнения.
        params = {k: v for k, v in args.items() if k not in ('offset', 'project', 'projects', 'output')}
        page = telemetry._digest(json.dumps(params, sort_keys=True))
        previous = _remember((scope, tool, 'page', page), offset)
        if previous and offset > previous:
            signals.add('repeated_pagination')
        return

    if tool in telemetry._SEARCH:
        query = rec.get('query_hash')
        if not query:
            return
        kind = args.get('kind', 'auto' if tool == 'grafit_find_existing' else 'prod')
        if kind == 'auto':
            from . import dupes
            kind = dupes.auto_kind(args['file']) if args.get('file') else 'prod'
        current = {'query': query, 'kind': kind, 'empty': rec.get('n') == 0, 'rewrites': 0}
        previous = _remember((scope, 'search'), current)
        if not previous:
            return
        if previous['query'] == query:
            if previous['kind'] == 'prod' and kind == 'all':
                signals.add('prod_to_all')
            return
        if rec.get('reformulated_from') == previous['query']:
            signals.add('reformulation')
            current['rewrites'] = previous['rewrites'] + 1
            if current['rewrites'] == 3:
                signals.add('repeated_reformulation')
        if previous['empty'] and tool == 'grafit_search' and re.fullmatch(
                r'(?:@id:|[\w./-]+:)?[\w$]+(?:\.[\w$]+)*(?:\(\))?', args.get('question', '')):
            signals.add('empty_then_exact')
    elif args.get('symbol'):
        previous = _remember((scope, 'search'), None)
        if previous and previous['empty']:
            signals.add('empty_then_exact')


def _context(scope, args, data, counts):
    # Grafit возвращает JSON-строку. ref учитывает detail и содержимое; seen/delta не
    # считаются повтором, пока агент не получил ту же карточку второй раз.
    session = telemetry._digest(args.get('session', ''))
    strings = data.get('strings', ())
    for item in data['items']:
        project = item['project']
        if isinstance(project, int):
            project = strings[project]
        ref = item.get('ref')
        if ref and project in scope[-1] and _remember((scope, 'context', session, ref), True):
            counts[project, 'repeated_context'] = 1


def _reuse(scope, project, data, counts):
    # Уже рассчитано signals.reuse по снимкам Git; повторный review_diff или assess
    # не является новым вызовом функции. Окно наблюдений signals — сутки.
    for row in data.get('reuse', {}).get('suggestions', ()):
        evidence = row.get('evidence')
        if evidence not in ('new_call', 'new_call_inferred'):
            continue
        key = (scope, 'reuse', row['query_hash'], telemetry._digest(row['node_id']))
        if not _remember(key, True, 86400):
            counts[project, 'reuse' if evidence == 'new_call' else 'reuse_inferred'] += 1


def _parser_files(tool, data, project):
    if tool == 'grafit_interfaces' and not data.get('offset'):
        for name, reasons in data.get('partial_reasons', {}).items():
            for reason in reasons:
                if reason['code'] == 'unbalanced_delimiters':
                    for path in reason['files']:
                        yield name, path
    elif tool == 'grafit_breaking_changes':
        for row in data.get('findings', ()):
            if row['kind'] == 'parse_error':
                yield row['source']['project'], row['source']['file']
    elif tool == 'grafit_check_changes':
        for row in data.get('unsupported', ()):
            if row['reason'] in ('no_declarations', 'unsupported_language'):
                yield row.get('project', project), row['file']


def _observe(rec, args, result):
    tool = rec['tool']
    data = result if isinstance(result, dict) else {}
    names = rec.get('project') or data.get('project')
    if not names:
        return {}
    projects = tuple(dict.fromkeys(names.split(',')))
    project = projects[0]
    scope = (common.HOME, rec.get('agent_hash', ''), projects)
    signals, counts = set(), Counter()
    errors = set(data.get('errors', ())) if tool == 'grafit_check_changes' else set()
    if rec.get('ok') is False:
        errors.add(rec.get('error_code', 'unknown'))
    if data.get('graph_error'):
        errors.add(data['graph_error'])
    for code in errors:
        if code in _ERRORS:
            signals.add('error_' + code)
        elif rec.get('ok') is False:
            signals.add('error_unknown')
    ms = rec.get('ms', 0)
    budget = args.get('budget_ms') or data.get('budget_ms')
    if ms >= 5000:
        signals.add('slow')
    if (data.get('timed_out') or 'timeout' in errors or 'timeout' in rec.get('degradation_codes', ())
            or (budget and budget > 0 and ms > budget)):
        signals.add('budget_exceeded')

    if rec.get('ok') is not False:
        if tool == 'grafit_context' and isinstance(result, str):
            data = json.loads(result)
        with _lock:
            _sequence(scope, rec, args, signals)
            if tool == 'grafit_context':
                _context(scope, args, data, counts)
            elif tool in ('grafit_review_diff', 'grafit_assess'):
                _reuse(scope, project, data, counts)
    for name, path in _parser_files(tool, data, project):
        if name in projects and not common.is_sensitive(path):
            ext = path.rpartition('.')[2].lower()
            counts[name, 'parser_partial_' + (ext if ext in _EXTENSIONS else 'other')] = 1
    for name in projects:
        for signal in signals:
            counts[name, signal] = 1
    return counts


def observe(rec: dict, arguments: dict, result) -> None:
    """После usage: только фиксированные категории и счётчики. Не меняет результат MCP."""
    from . import feedback
    if (os.getenv('GRAFIT_USAGE_LOG') == '0' or not feedback.enabled()
            or rec['tool'].startswith('grafit_feedback')
            or rec['tool'] in ('grafit_task_feedback', 'grafit_report', 'grafit_confirm', 'grafit_usage')):
        return
    try:
        counts = _observe(rec, arguments, result)
        if counts:
            feedback.implicit_many(counts, rec['tool'], agent=rec.get('agent_hash', ''),
                                   call_id=rec.get('call_id', ''))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        # Сбой локального хранилища или несовместимый формат ответа не ломает инструмент.
        return
