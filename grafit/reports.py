"""Структурированные результаты MCP. Баллы ранжирования не являются вероятностями."""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path

from . import common, nav, search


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
              'quality': search.result_quality(res)}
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


def context(items, freshness, token_budget, *, detail='full', seen=()):
    """Проверяем сериализованный JSON целиком: BPE объединяет токены на границах полей."""
    if not 128 <= token_budget <= 64000:
        raise ValueError('token_budget: 128…64000')
    path = os.environ.get('GRAFIT_TOKENIZER')
    encoder = _tokenizer(path, os.stat(path).st_mtime_ns) if path else None
    result = {'items': [], 'truncated': False, 'budget_unit': 'tokens' if encoder else 'bytes'}

    def fits(data=None):
        if data is None:
            data = compact(result)
        return (len(encoder.encode(data, add_special_tokens=False).ids) if encoder
                else len(data.encode('utf-8'))) <= token_budget

    details = ('risk', 'tests', 'contracts', 'neighbors', 'snippet', 'reasons')
    known = set(seen)
    accepted = []
    for row in items:
        core = {k: row[k] for k in ('project', 'file', 'location', 'label', 'changed', 'node_id')}
        fields = {key: row[key] for key in details if row.get(key)}
        digest = hashlib.sha256(compact([detail, core, fields]).encode()).hexdigest()[:24]
        if digest in known:
            result['unchanged'] = result.get('unchanged', 0) + 1
            continue
        accepted.append((core, fields, digest))
    result['items'] = [c for c, _, _ in accepted]
    # Наиболее частый случай: одна токенизация всего ответа вместо одной на каждое поле.
    result['freshness'] = freshness
    for core, fields, digest in accepted:
        core.update(fields)
        core['ref'] = digest
    full = compact(result)
    if fits(full):
        return full
    del result['freshness']
    for core, fields, _ in accepted:
        del core['ref']
        for key in fields:
            del core[key]
    if not fits():
        result['truncated'] = True
        while accepted and not fits():
            accepted.pop()
            result['items'].pop()
    result['freshness'] = freshness
    if not fits():
        del result['freshness']
        result['truncated'] = True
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
            if not fits():
                del core[key]
                result['truncated'] = True
    return compact(result)


def feedback(name: str, question: str, node_id: str, useful: bool):
    """Отдельный opt-in журнал разметки: не сохраняем ни исходники, ни текст запроса."""
    if not question.strip() or not node_id or len(node_id) > 1024:
        raise ValueError('Нужен запрос и node_id из выдачи')
    record = {'project': name, 'ts': common.now_iso(), 'useful': useful,
              'query_hash': hashlib.sha256(' '.join(question.casefold().split()).encode()).hexdigest(),
              'node_id': node_id}
    common.HOME.mkdir(exist_ok=True, parents=True)
    fd = os.open(common.HOME / 'feedback.jsonl', os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a', encoding='utf-8') as f:
        f.write(compact(record) + '\n')
    return record


def feedback_stats(name):
    path = common.HOME / 'feedback.jsonl'
    votes = {}
    if path.is_file() and not path.is_symlink():
        with path.open(encoding='utf-8') as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if r['project'] == name:
                        votes[r['query_hash'], r['node_id']] = r['useful']
                except (ValueError, KeyError, TypeError):
                    continue
    return {'rated': len(votes), 'useful': sum(v is True for v in votes.values())}
