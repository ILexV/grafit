"""Структурированные результаты MCP. Баллы ранжирования не являются вероятностями."""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path

from . import __version__, common, nav, search


def confidence(rel: str) -> str:
    return 'compiler' if rel in ('calls_ts', 'calls_roslyn') else common.relation_kind(rel)


def neighbors(graph, node_id, limit):
    if not limit:
        return []
    return [{'direction': d, 'relation': rel, 'label': label, 'file': sf,
             'confidence': confidence(rel)}
            for d, rel, label, sf in search.neighbors(graph, node_id, limit)
            if not common.is_sensitive(sf)]


def hit(name, row, res, changed):
    nid, label, ft, sf, loc, _, _, dist = row
    result = {'project': name, 'node_id': nid, 'label': label, 'type': ft, 'file': sf,
              'location': loc, 'changed': sf in changed,
              'score': round(1 - dist, 5) if dist is not None else None,
              'reasons': res.get('reasons', {}).get(nid, []),
              'quality': res.get('qualities', {}).get(nid) or search.result_quality(res)}
    for key in ('contracts', 'copies'):
        note = res.get(key, {}).get(nid)
        if note:
            result[key] = note
    return result


def page(rows, offset, limit):
    if offset < 0 or not 1 <= limit <= 200:
        raise ValueError('Нужны offset ≥ 0 и limit от 1 до 200')
    return {'items': rows[offset:offset + limit], 'offset': offset,
            'next_offset': offset + limit if len(rows) > offset + limit else None}


def similarity(anchor, result, short):
    item = {key: anchor[key] for key in ('id', 'label', 'sf', 'loc') if key in anchor}
    for key in ('candidates', 'near'):
        if short and key == 'near':
            continue
        item[key] = [{'node_id': nid, 'label': label, 'file': sf, 'location': loc,
                      'score': round(1 - dist, 5), 'jaccard': round(jacc, 5)}
                     for nid, label, _, sf, loc, _, dist, jacc in result[key]]
    return item


def patterns(graph, rows, limit):
    """Ищем повторённые вызовы, зависимости и соглашения, а не просто близкие вектора."""
    groups = defaultdict(dict)
    for r in rows:
        sf, label = r['file'], nav._bare(r['label'])
        if not sf or not label or label == Path(sf).name:
            continue
        for e in neighbors(graph, r['node_id'], 24):
            if e['direction'] != 'out' or e['relation'] not in nav.DEPENDENCY_RELS:
                continue
            if e['file'] and not common.is_generic(e['label']):
                rel = 'calls' if e['relation'] in nav.CALL_RELS else e['relation']
                groups[rel, e['label'], e['file']][sf] = r
        parent = Path(sf).parent.as_posix()
        groups['directory', parent, ''][sf] = r
    ranked = sorted(groups.items(), key=lambda pair: -len(pair[1]))
    return [{'relation': rel, 'value': value, 'file': path, 'file_count': len(files),
             'examples': [{'file': r['file'], 'label': r['label'], 'location': r['location']}
                          for r in list(files.values())[:3]]}
            for (rel, value, path), files in ranked if len(files) > 1][:limit]


def compact(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'))


@lru_cache(maxsize=1)
def _tokenizer(path, mtime):
    # Только доверенный локальный файл оператора, без сетевых запросов и путей из MCP.
    from tokenizers import Tokenizer
    encoder = Tokenizer.from_file(path)
    encoder.no_truncation()
    encoder.no_padding()
    return encoder


_CORE = ('project', 'file', 'location', 'label', 'changed', 'node_id')
_DETAILS = ('risk', 'tests', 'contracts', 'neighbors', 'snippet', 'reasons')


def _prepare(items, detail, known, result):
    accepted = []
    for row in items:
        core = {k: row[k] for k in _CORE}
        fields = {key: row[key] for key in _DETAILS if row.get(key)}
        digest = hashlib.sha256(compact([detail, core, fields]).encode()).hexdigest()[:24]
        if digest in known:
            result['unchanged'] = result.get('unchanged', 0) + 1
            continue
        accepted.append((core, fields, digest))
    return accepted


def _pack(accepted, freshness, result, render, details=_DETAILS, *, prefer_refs=False):
    """render возвращает готовую строку или None. Учитываем BPE на границах полей JSON."""
    result['items'] = [c for c, _, _ in accepted]
    # Наиболее частый случай: одна токенизация всего ответа вместо одной на каждое поле.
    result['freshness'] = freshness
    for core, fields, digest in accepted:
        for key in details:
            if key in fields:
                core[key] = fields[key]
        core['ref'] = digest
    full = render()
    if full is not None:
        return full
    del result['freshness']
    result['truncated'] = True
    if prefer_refs:
        # В сессии важнее законченные карточки: при следующем вызове их не придётся
        # передавать повторно. Если не помещается ни одна, оставляем приоритетные поля.
        while accepted:
            payload = render()
            if payload is not None:
                return payload
            if len(accepted) == 1:
                break
            accepted.pop()
            result['items'].pop()
    for core, fields, _ in accepted:
        del core['ref']
        for key in fields:
            del core[key]
    while accepted and render() is None:
        accepted.pop()
        result['items'].pop()
    result['freshness'] = freshness
    if render() is None:
        del result['freshness']
    for key in (*details, 'ref'):
        for core, fields, digest in accepted:
            if key == 'ref':
                # Не подавляем в следующем запросе сведения, которые клиент ещё не получил.
                if not fields.keys() <= core.keys():
                    continue
                core[key] = digest
            elif key in fields:
                core[key] = fields[key]
            else:
                continue
            if render() is None:
                del core[key]
    payload = render()
    if payload is None:
        raise ValueError('token_budget слишком мал для служебных полей ответа')
    return payload


def context(items, freshness, token_budget, *, detail='full', seen=()):
    if not 128 <= token_budget <= 64000:
        raise ValueError('token_budget: 128…64000')
    path = os.environ.get('GRAFIT_TOKENIZER')
    encoder = _tokenizer(path, os.stat(path).st_mtime_ns) if path else None
    result = {'items': [], 'truncated': False, 'budget_unit': 'tokens' if encoder else 'bytes'}

    def render():
        data = compact(result)
        size = len(encoder.encode(data, add_special_tokens=False).ids) if encoder else len(data.encode())
        return data if size <= token_budget else None

    return _pack(_prepare(items, detail, set(seen), result), freshness, result, render)


def feedback(name: str, question: str, node_id: str, useful: bool):
    """Отдельный opt-in журнал разметки: не сохраняем ни исходники, ни текст запроса."""
    if not question.strip():
        raise ValueError('Нужен запрос и node_id из выдачи')
    return feedback_hashed(name, question_hash(question), node_id, useful)


def question_hash(question):
    return hashlib.sha256(' '.join(question.casefold().split()).encode()).hexdigest()


def feedback_hashed(name, query_hash, node_id, useful, *, reuse=False):
    """Одна и та же явная оценка при ручной разметке и подтверждении рекомендации."""
    if not node_id or len(node_id) > 1024 or type(useful) is not bool:
        raise ValueError('Нужен node_id из выдачи и булева оценка')
    record = {'project': name, 'ts': common.now_iso(), 'useful': useful, 'grafit_version': __version__,
              'query_hash': query_hash, 'node_id': node_id, 'source': 'reuse' if reuse else 'feedback'}
    common.HOME.mkdir(exist_ok=True, parents=True)
    fd = os.open(common.HOME / 'feedback.jsonl',
                 os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'a', encoding='utf-8') as f:
        f.write(compact(record) + '\n')
    return record


def feedback_votes(name):
    from .telemetry import _tail
    votes = {}
    for r in _tail(common.HOME / 'feedback.jsonl', limit=None):
        query, node = r.get('query_hash'), r.get('node_id')
        if (r.get('project') == name and type(r.get('useful')) is bool
                and isinstance(query, str) and len(query) == 64 and isinstance(node, str) and 0 < len(node) <= 1024):
            votes[query, node] = r['useful']
    return votes


def feedback_stats(name):
    votes = feedback_votes(name)
    return {'rated': len(votes), 'useful': sum(votes.values())}
