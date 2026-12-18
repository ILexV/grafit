"""Локальная сводка MCP. Не сохраняем текст, векторы или идентификаторы сессий."""
from __future__ import annotations

from collections import Counter, OrderedDict
import hashlib
import json
import os
import re
from threading import Lock
import time

# Сходство близких по времени запросов — сигнал, а не отрицательная оценка.
_previous = OrderedDict()
_lock = Lock()


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:24]


def annotate(project, tool, question):
    agent = os.getenv('GRAFIT_AGENT_ID', '')
    annotations = {'agent_hash': _digest(agent)} if agent else {}
    if not project or not question or tool not in ('grafit_context', 'grafit_search', 'grafit_find_existing'):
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


def _tail(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return
    with os.fdopen(fd, 'rb') as stream:
        if not stream.seekable():
            return
        stream.seek(max(0, os.fstat(fd).st_size - 4 * 1024 * 1024))
        for line in stream:
            try:
                item = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(item, dict):
                yield item


def summary(path, projects, agent_names=()):
    """Последние 4 МиБ; только вызовы, целиком относящиеся к запрошенным проектам."""
    scope = set(projects)
    agents = {_digest(a): a for a in agent_names}
    counts, by_agent, retried = Counter(), Counter(), Counter()
    empty = errors = searches = 0
    for rec in _tail(path):
        project = rec.get('project')
        tool = rec.get('tool')
        if not isinstance(project, str) or not set(project.split(',')) <= scope:
            continue
        if not isinstance(tool, str) or not re.fullmatch(r'grafit_[a-z_]+', tool):
            continue
        counts[tool] += 1
        errors += rec.get('ok') is False
        if rec.get('query_hash'):
            searches += 1
            empty += rec.get('n') == 0
        original = rec.get('reformulated_from')
        if isinstance(original, str) and re.fullmatch('[a-f0-9]{24}', original):
            retried[original] += 1
        agent = rec.get('agent_hash')
        if isinstance(agent, str) and agent in agents:
            by_agent[agents[agent]] += 1
    return {'calls': sum(counts.values()), 'tools': dict(counts), 'errors': errors,
            'agent_calls': dict(by_agent), 'searches': searches, 'empty': empty,
            'possible_reformulations': sum(retried.values()), 'retried_queries': dict(retried.most_common(10)),
            'window_bytes': 4 * 1024 * 1024, 'logging': os.getenv('GRAFIT_USAGE_LOG') != '0'}
