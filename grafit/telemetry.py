"""Локальная сводка MCP. Не сохраняем текст, векторы или идентификаторы сессий."""
from __future__ import annotations

from collections import Counter, OrderedDict
import hashlib
import json
import os
import re
import stat
from threading import Lock
import time

from . import __version__

SCHEMA_VERSION = 2
_WINDOW = 4 * 1024 * 1024
_SEARCH = frozenset(('grafit_context', 'grafit_search', 'grafit_find_existing'))

# Сходство близких по времени запросов — сигнал, а не отрицательная оценка.
_previous = OrderedDict()
_lock = Lock()


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:24]


def annotate(project, tool, question):
    agent = os.getenv('GRAFIT_AGENT_ID', '')
    annotations = {'schema_version': SCHEMA_VERSION, 'grafit_version': __version__}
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
    for rec in _tail(path):
        project = rec.get('project')
        tool = rec.get('tool')
        if not isinstance(project, str) or not set(project.split(',')) <= scope:
            continue
        if not isinstance(tool, str) or not re.fullmatch(r'grafit_[a-z_]+', tool):
            continue
        version = rec.get('grafit_version')
        if not isinstance(version, str) or not re.fullmatch(r'[0-9][0-9A-Za-z.+_-]{0,39}', version):
            version = 'legacy'
        schema = rec.get('schema_version')
        schema = str(schema) if type(schema) is int and 0 < schema <= 999 else 'legacy'
        if version not in versions:
            versions[version] = _usage()
        if schema not in schemas:
            schemas[schema] = _usage()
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
    return {**totals, 'agent_calls': dict(by_agent), 'retried_queries': dict(retried.most_common(10)),
            'grafit_version': __version__, 'schema_version': SCHEMA_VERSION,
            'versions': versions, 'schemas': schemas,
            'window_bytes': _WINDOW, 'logging': os.getenv('GRAFIT_USAGE_LOG') != '0',
            'scope': 'calls — все версии; legacy — версия не записана. searches, empty и возможные '
                     'переформулировки — только по поискам с метаданными; это не оценки полезности.'}
