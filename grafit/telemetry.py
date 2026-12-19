"""Локальная сводка MCP. Не сохраняем текст, векторы или идентификаторы сессий."""
from __future__ import annotations

from collections import Counter, OrderedDict, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import math
import os
import re
import stat
from threading import Lock
import time

from . import __version__

SCHEMA_VERSION = 3
_WINDOW = 4 * 1024 * 1024
_SEARCH = frozenset(('grafit_context', 'grafit_search', 'grafit_find_existing'))

# Сходство близких по времени запросов — сигнал, а не отрицательная оценка.
_previous = OrderedDict()
_lock = Lock()
_PHASES = ('queue', 'embed', 'db', 'ranking')
_ACTIVE = ContextVar('grafit_timing', default=None)
_FRAME = ContextVar('grafit_phase', default=None)
_REASONS = {
    'timeout': 'Истёк срок ожидания',
    'cancelled': 'Запрос отменён',
    'invalid_input': 'Неверные параметры запроса',
    'permission_denied': 'Нет прав доступа',
    'not_found': 'Ресурс не найден',
    'graph_missing': 'Граф проекта не загружен',
    'symbol_missing': 'В графе нет символа',
    'unsupported_language': 'Язык не поддержан',
    'mcp_unavailable': 'Инструмент MCP недоступен',
    'not_configured': 'Grafit не настроен',
    'unavailable': 'Нет соединения с сервисом',
    'io_error': 'Ошибка ввода-вывода',
    'undefined_attribute': 'Недоступный атрибут',
    'internal': 'Внутренняя ошибка инструмента',
    'unknown': 'Причина не записана',
}
_CODE = re.compile(r'[a-zA-Z][a-zA-Z0-9_]{0,47}')


class _Timing:
    def __init__(self):
        self.ms = Counter()
        self.reasons = set()

    def fields(self):
        return {'timings_ms': {k: round(v, 3) for k, v in self.ms.items()},
                'degraded': bool(self.reasons), 'degradation_codes': sorted(self.reasons)}


@contextmanager
def capture():
    """Одна область на вызов MCP, в том числе на каждый вложенный вызов batch."""
    timing = _Timing()
    token, frame = _ACTIVE.set(timing), _FRAME.set(None)
    try:
        yield timing
    finally:
        _FRAME.reset(frame)
        _ACTIVE.reset(token)


@contextmanager
def phase(name):
    """Собственное время этапа: не считать вложенные запросы к БД ещё и ранжированием."""
    timing = _ACTIVE.get()
    if timing is None:
        yield
        return
    if name not in _PHASES:
        raise ValueError('Неизвестный этап измерения')
    parent = _FRAME.get()
    frame = [time.perf_counter(), 0.]
    token = _FRAME.set(frame)
    try:
        yield
    finally:
        elapsed = (time.perf_counter() - frame[0]) * 1000
        _FRAME.reset(token)
        timing.ms[name] += max(0., elapsed - frame[1])
        if parent is not None:
            parent[1] += elapsed


def add_ms(name, ms):
    """Время, измеренное сервисом (в частности, ожидание в очереди внутри embed)."""
    timing = _ACTIVE.get()
    if timing is None or name not in _PHASES or not _duration(ms):
        return
    frame = _FRAME.get()
    if frame is not None:
        ms = min(ms, max(0., (time.perf_counter() - frame[0]) * 1000 - frame[1]))
        frame[1] += ms
    timing.ms[name] += ms


def degrade(code):
    timing = _ACTIVE.get()
    if timing is not None and isinstance(code, str) and _CODE.fullmatch(code):
        timing.reasons.add(code)


def error_code(error):
    """Никаких сообщений исключений, аргументов, путей или фрагментов кода в журнале."""
    code = error.get('code') if isinstance(error, dict) else getattr(error, 'code', None)
    if isinstance(code, str) and _CODE.fullmatch(code):
        return code
    if isinstance(error, TimeoutError) or type(error).__name__ in ('TimeoutError', 'TimeoutExpired'):
        return 'timeout'
    if isinstance(error, ConnectionError) or type(error).__name__ == 'ConnectionError':
        return 'unavailable'
    if isinstance(error, PermissionError):
        return 'permission_denied'
    if isinstance(error, FileNotFoundError):
        return 'not_found'
    if isinstance(error, OSError):
        return 'io_error'
    if isinstance(error, AttributeError):
        return 'undefined_attribute'
    if isinstance(error, dict):
        error = error.get('message') or error.get('error')
    text = str(error)[:512].casefold()
    if text in _REASONS:
        return text
    for code, pattern in (
        ('graph_missing', r'граф.{0,90}не (?:загружен|собран|найден)|graph (?:missing|not found)'),
        ('symbol_missing', r'символ.{0,90}не найден|symbol not found'),
        ('unsupported_language', r'язык не поддерж|unsupported language'),
        ('undefined_attribute', r'undefined attribute'),
        ('not_configured', r'не сконфигурирован|not configured'),
        ('mcp_unavailable', r'no such tool|mcp unavailable'),
        ('timeout', r'timeout|timed out|таймаут'),
    ):
        if re.search(pattern, text):
            return code
    if isinstance(error, (ValueError, TypeError)):
        return 'invalid_input'
    return 'internal'


def output_size(result):
    """Точная длина компактного ответа; без настроенного токенизатора явно отмечаем оценку."""
    from . import reports
    try:
        text = result if isinstance(result, str) else reports.compact(result)
        size = len(text.encode('utf-8', 'replace'))
    except (TypeError, ValueError, RecursionError):
        return {}
    path = os.getenv('GRAFIT_TOKENIZER')
    if path and size <= 1_048_576:
        try:
            encoder = reports._tokenizer(path, os.stat(path).st_mtime_ns)
            tokens = len(encoder.encode(text, add_special_tokens=False).ids)
            return {'output_bytes': size, 'output_tokens': tokens, 'token_method': 'tokenizer'}
        except (OSError, ImportError, ValueError, RuntimeError):
            pass
    return {'output_bytes': size, 'output_tokens': (size + 3) // 4, 'token_method': 'bytes/4'}


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:24]


def annotate(project, tool, question, *, error=None, result=None):
    agent = os.getenv('GRAFIT_AGENT_ID', '')
    annotations = {'schema_version': SCHEMA_VERSION, 'grafit_version': __version__}
    if result is not None:
        annotations.update(output_size(result))
        if isinstance(result, dict) and error is None and (result.get('error') or result.get('ok') is False):
            error = result.get('error') or result
            if result.get('error_code') or result.get('code'):
                error = {'code': result.get('error_code') or result.get('code'), 'error': error}
    if error is not None:
        annotations.update(ok=False, error_code=error_code(error))
    if agent:
        annotations['agent_hash'] = _digest(agent)
    if not project or not question or tool not in _SEARCH:
        return annotations
    normalized = ' '.join(question.casefold().split())
    terms = frozenset(_digest(t) for t in re.findall(r'\w{3,}', normalized[:4096]))
    fingerprint = _digest(normalized)
    annotations['query_hash'] = fingerprint
    key = (project, agent)
    with _lock:
        now = time.monotonic()
        previous = _previous.pop(key, None)
        _previous[key] = (now, fingerprint, terms)
        if len(_previous) > 128:
            _previous.popitem(last=False)
    if previous:
        ts, original, words = previous
        shared = len(terms & words)
        if (now - ts <= 120 and original != fingerprint and shared >= 2
                and 2 * shared >= max(len(terms), len(words))):
            annotations['reformulated_from'] = original
    return annotations


def _tail(path, limit=_WINDOW):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return
            if limit and info.st_size > limit:
                stream.seek(info.st_size - limit - 1)
                stream.readline(limit + 1)  # начало первой строки могло остаться за окном
            for line in stream:
                try:
                    item = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(item, dict):
                    yield item
    except OSError:
        return


def _duration(value):
    return type(value) in (float, int) and 0 <= value <= 86_400_000


def distribution(values):
    if not values:
        return {'samples': 0, 'p50_ms': None, 'p95_ms': None, 'max_ms': None}
    ordered = sorted(values)
    count = len(ordered)
    return {'samples': count, 'p50_ms': ordered[(count - 1) // 2],
            'p95_ms': ordered[math.ceil(count * .95) - 1], 'max_ms': ordered[-1]}


def _trend(tool, series):
    """Два последних равных окна по 10–50 измерений. Не тревожим из-за единичных миллисекунд."""
    width = min(50, len(series) // 2)
    if width < 10:
        return
    before = distribution(series[-2 * width:-width])
    after = distribution(series[-width:])
    for metric in ('p95_ms', 'p50_ms'):
        old, new = before[metric], after[metric]
        if new >= old * 1.5 and new - old >= 100:
            yield {'tool': tool, 'metric': metric, 'previous': old, 'current': new, 'samples_each': width}


def version_of(record):
    name = record.get('grafit_version')
    if isinstance(name, str) and re.fullmatch(r'[0-9][0-9A-Za-z.+_-]{0,39}', name):
        return name
    return 'legacy'


def _usage():
    return {'calls': 0, 'errors': 0, 'tools': Counter(), 'search_calls': 0,
            'searches': 0, 'empty': 0, 'untracked_searches': 0, 'possible_reformulations': 0}


def _count(stats, tool, rec, tracked, reformulated):
    stats['calls'] += 1
    stats['tools'][tool] += 1
    stats['errors'] += rec.get('ok') is False
    if tool in _SEARCH:
        stats['search_calls'] += 1
        stats['untracked_searches'] += not tracked
        if tracked:
            stats['searches'] += 1
            stats['empty'] += rec.get('n') == 0
            stats['possible_reformulations'] += reformulated


def summary(path, projects, agent_names=()):
    """Последние 4 МиБ; только вызовы, целиком относящиеся к запрошенным проектам."""
    scope = set(projects)
    agents = {_digest(a): a for a in agent_names}
    totals, versions, schemas = _usage(), {}, {}
    by_agent, retried = Counter(), Counter()
    errors, reasons = defaultdict(Counter), {}
    timings = defaultdict(lambda: defaultdict(list))
    by_version = defaultdict(lambda: defaultdict(list))
    degraded = 0
    degradations = Counter()
    for rec in _tail(path):
        project = rec.get('project')
        tool = rec.get('tool')
        if not isinstance(project, str) or not set(project.split(',')) <= scope:
            continue
        if not isinstance(tool, str) or not re.fullmatch(r'grafit_[a-z_0-9]{1,64}|claude_hook', tool):
            continue
        version = version_of(rec)
        schema = rec.get('schema_version')
        schema = str(schema) if type(schema) is int and 0 < schema <= 999 else 'legacy'
        if version not in versions:
            versions[version] = {**_usage(), 'output_tokens': 0, 'token_samples': 0,
                                 'token_methods': Counter(), 'output_bytes': 0}
        if schema not in schemas:
            schemas[schema] = _usage()
        if rec.get('ok') is False:
            code = rec.get('error_code')
            if not isinstance(code, str) or not _CODE.fullmatch(code):
                code = error_code(rec['why']) if rec.get('why') else 'unknown'
            errors[tool][code] += 1
            reasons[code] = _REASONS.get(code, code.replace('_', ' '))
        if rec.get('degraded') is True:
            degraded += 1
            codes = rec.get('degradation_codes')
            if isinstance(codes, list):
                degradations.update({c for c in codes if isinstance(c, str) and _CODE.fullmatch(c)})
        if _duration(rec.get('ms')):
            timings[tool]['total'].append(rec['ms'])
            by_version[version][tool].append(rec['ms'])
        phases = rec.get('timings_ms')
        if isinstance(phases, dict):
            for key in _PHASES:
                if _duration(phases.get(key)):
                    timings[tool][key].append(phases[key])
        if type(rec.get('output_tokens')) is int and _duration(rec['output_tokens']):
            info = versions[version]
            info['output_tokens'] += rec['output_tokens']
            info['token_samples'] += 1
            method = rec.get('token_method')
            info['token_methods'][method if method in ('tokenizer', 'bytes/4') else 'unknown'] += 1
            if _duration(rec.get('output_bytes')):
                info['output_bytes'] += rec['output_bytes']
        query, original = rec.get('query_hash'), rec.get('reformulated_from')
        tracked = isinstance(query, str) and bool(re.fullmatch('[a-f0-9]{24}', query))
        reformulated = (tracked and tool in _SEARCH and original != query and isinstance(original, str)
                        and bool(re.fullmatch('[a-f0-9]{24}', original)))
        if reformulated:
            retried[original] += 1
        for stats in (totals, versions[version], schemas[schema]):
            _count(stats, tool, rec, tracked, reformulated)
        agent = rec.get('agent_hash')
        if isinstance(agent, str) and agent in agents:
            by_agent[agents[agent]] += 1
    latency, alerts = {}, []
    for tool, samples in timings.items():
        series = samples.pop('total', [])
        latency[tool] = {**distribution(series), 'phases': {k: distribution(v) for k, v in samples.items()}}
        alerts.extend(_trend(tool, series))
    for version, stats in versions.items():
        samples = by_version[version]
        stats['latency'] = distribution([v for series in samples.values() for v in series])
        stats['latency_by_tool'] = {tool: distribution(values) for tool, values in samples.items()}
        n = stats['token_samples']
        stats['tokens_per_call'] = round(stats['output_tokens'] / n, 2) if n else None
    return {**totals, 'agent_calls': dict(by_agent), 'retried_queries': dict(retried.most_common(10)),
            'grafit_version': __version__, 'schema_version': SCHEMA_VERSION,
            'versions': versions, 'schemas': schemas,
            'errors_by_tool': dict(errors), 'error_reasons': reasons,
            'latency': latency, 'degradation': alerts, 'degraded': degraded,
            'degradation_codes': degradations,
            'window_bytes': _WINDOW, 'logging': os.getenv('GRAFIT_USAGE_LOG') != '0',
            'scope': 'calls — все версии; legacy — версия не записана. searches, empty и возможные '
                     'переформулировки — только по поискам с метаданными; это не оценки полезности.'}
