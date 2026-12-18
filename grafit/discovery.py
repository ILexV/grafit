"""Стратегия поиска CLI/MCP: ограниченное расширение, модель и стабильный префикс."""
from __future__ import annotations

import re
from functools import lru_cache

from . import offline, ranking, search

# Размер первоначальной выборки НЕ зависит от страницы. Иначе HNSW, BM25, фон,
# свёртка копий и даже решение о повторном поиске меняются при листании.
_HEAD = 32
_CROSS = 16


def _alternatives(question, query):
    if query.groups:
        terms = ' '.join(dict.fromkeys(form for group in query.groups for form in group))
        yield 'dictionary', f'{terms} {question}'
    if query.frames or query.error:
        names = [name or path.rsplit('/', 1)[-1] for path, _, name in query.frames[:3]]
        yield 'exception', ' '.join([*names, query.error, query.message]).strip()
    words = list(dict.fromkeys(word for word in ranking._words(question) if word not in ranking._STOP))
    translated = ' '.join(dict.fromkeys(ranking._translations(word)[0] for word in words))
    if translated:
        yield 'concepts', translated
    synonyms = ' '.join(dict.fromkeys(term for word in words for term in ranking._translations(word)[1:]))
    if synonyms:
        yield 'synonyms', f'{translated} {synonyms}'
    yield 'implementation', 'function implementation: ' + (translated or question)


def _preference(result):
    if not result['rows']:
        return (-1,)
    row = result['rows'][0]
    return ({'strong': 2, 'weak': 1, 'none': 0}[result['quality']],
            result['scores'][row[0]], -row[7] if row[7] is not None else -2.)


@lru_cache(maxsize=1)
def _model(threads, name, local_cache):
    # Не переиспользовать модель из онлайн-режима в автономном профиле.
    if name or local_cache:
        return search.get_reranker(threads=threads, model_name=name, prepared=bool(local_cache))
    return search.get_reranker(threads=threads)


def _rerank(result, question, mode, settings, threads, test_penalty):
    rows = result['rows']
    if mode == 'off' or len(rows) < 2:
        return 'skipped'
    scores = result['scores']
    if mode == 'auto':
        gap = scores[rows[0][0]] - scores[rows[1][0]]
        if result['quality'] == 'none' or (result['quality'] == 'strong' and gap > .15):
            return 'unambiguous'
    selected = settings.get('reranker')
    local = offline.enabled() or (not selected and offline.has_reranker())
    if mode == 'auto' and not selected and not local:
        return 'not-configured'
    try:
        model, name = _model(threads, selected if isinstance(selected, str) else None,
                             offline.cache() if local else '')
        if model is None:
            raise ValueError('Модель реранкера недоступна')
        search._cross_rank(model, question, rows[:_CROSS], scores, result['reasons'], test_penalty)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        if mode == 'on':
            raise ValueError('Реранкер недоступен: проверьте локальную модель и режим offline') from exc
        return 'unavailable'
    rows.sort(key=lambda row: -scores[row[0]])
    result['quality'] = result['qualities'][rows[0][0]]
    result['best_dist'] = rows[0][7]
    return name


def _extend(result, wider):
    """Новые кандидаты не могут вытеснить уже показанные, в том числе между проектами."""
    rows = result['rows']
    locations = {(r[3], r[4]) for r in rows if r[3] and r[4]}
    scores = result['scores']
    ceiling = scores[rows[-1][0]]
    for row in wider['rows']:
        nid = row[0]
        if nid in scores or (row[3], row[4]) in locations:
            continue
        rows.append(row)
        scores[nid] = min(ceiling, wider['scores'][nid])
        for field in ('qualities', 'reasons', 'contracts', 'copies'):
            if nid in wider[field]:
                result[field][nid] = wider[field][nid]
    for field in ('candidates', 'filtered_out', 'more'):
        result[field] = wider[field]


def lookup(graph, project, question, *, embed, kind, k, offset, freshness, config, endpoint,
           exclude=(), rewrite=True, rerank='auto', language='', threads=4, **search_options):
    """Возвращает префикс search_ex до offset + k включительно. Срез делает reports.page."""
    if k <= 0 or offset < 0:
        raise ValueError('Нужны k > 0 и offset ≥ 0')
    if rerank not in ('auto', 'on', 'off'):
        raise ValueError('rerank: auto, on или off')
    clean, filters = ranking.parse_filters(question, exclude)
    if not clean.strip():
        raise ValueError('Нужен запрос помимо исключений')
    language = language.strip().lower() or ('ru' if re.search('[а-яё]', clean, re.I) else 'en')
    settings = (config or {}).get('search', {})
    dictionary = settings.get('projects', {}).get(project, {}).get('dictionary', {})
    base = max(search.VEC_POOL, 4 * search_options.get('cand', 60))
    hybrid = search_options.get('hybrid', True)
    pools = {}

    def fetch(vec, size, candidates):
        # Варианты меняют поиск соседей, но не исходные критерии доказательства,
        # фильтры, профиль, точное имя и привязку явной обратной связи.
        return search.search_ex(graph, vec, clean, k=size, _vcand=candidates, kind=kind,
                                project=project, config=config, freshness=freshness, endpoint=endpoint,
                                language=language, dictionary=dictionary, exclude=filters,
                                feedback_question=question, _pools=pools, **search_options)

    def head(text):
        vector = embed(text)
        pool = base
        candidate = fetch(vector, _HEAD, pool)
        if candidate['more'] and len(candidate['rows']) < _HEAD:
            pool *= 4
            candidate = fetch(vector, _HEAD, pool)
        return candidate, vector, pool

    result, vector, pool = head(clean)
    attempts = []
    chosen = 'original'
    if hybrid and rewrite and result['quality'] != 'strong':
        seen = {' '.join(clean.casefold().split())}
        query = pools.get('query') or ranking.Query(clean, dictionary)
        for reason, text in _alternatives(clean, query):
            key = ' '.join(text.casefold().split())
            if not key or key in seen:
                continue
            seen.add(key)
            other, vec, width = head(text)
            attempts.append({'method': reason, 'quality': other['quality']})
            if _preference(other) > _preference(result):
                result, vector, pool, chosen = other, vec, width, reason
            if result['quality'] == 'strong' or len(attempts) == 2:
                break
    model = _rerank(result, clean, rerank if hybrid else 'off', settings, threads,
                    search_options.get('test_penalty', .5))
    result['strategy'] = {'language': language, 'model': (config or {}).get('model'),
                          'thresholds': result['thresholds'], 'exclude': list(filters),
                          'attempts': attempts, 'selected': chosen, 'reranker': model}
    need = offset + k + 1
    size = _HEAD
    # Расширяем фиксированными полосами. Порядок и веса прежней полосы заморожены;
    # запрос произвольной глубины собирает тот же префикс, что и серия мелких страниц.
    while result['rows'] and len(result['rows']) < need and result['more']:
        size *= 4
        pool = max(pool, base * (size // _HEAD))
        _extend(result, fetch(vector, size, pool))
        if size >= max(2048, 4 * need):
            break
    if len(result['rows']) > need:
        result['more'] = True
        for row in result['rows'][need:]:
            for field in ('scores', 'qualities', 'reasons', 'copies', 'contracts'):
                result[field].pop(row[0], None)
        del result['rows'][need:]
    return result
