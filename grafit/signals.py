"""Локальные косвенные сигналы. Только явно подтверждённый пример попадает в feedback.jsonl."""
from __future__ import annotations

import base64
from collections import Counter, defaultdict
import hashlib
import heapq
import json
import os
from pathlib import Path
import re
import time

from cryptography.exceptions import InvalidTag

from . import __version__, common, decls, dupes, nav, query_cache, reports, review_git, review_graph, telemetry

_TTL = 24 * 3600
_SLOTS = 128
_LIMIT = 30


def _scope(project, purpose):
    return hashlib.sha256(reports.compact([1, purpose, project, os.getenv('GRAFIT_AGENT_ID', '')]).encode()).digest()


def _key(*, create=False):
    directory = common.HOME / 'signals'
    if query_cache._READ is None or (not create and not directory.is_dir()):
        return None
    try:
        return query_cache._cipher(directory)
    except OSError:
        return None


def _seal(cipher, scope, data):
    nonce = os.urandom(12)
    raw = reports.compact([time.time(), data]).encode()
    return base64.urlsafe_b64encode(nonce + cipher.encrypt(nonce, raw, scope)).decode('ascii')


def _open(cipher, scope, token, *, ttl=_TTL):
    try:
        data = base64.b64decode(token, altchars=b'-_', validate=True)
        created, value = json.loads(cipher.decrypt(data[:12], data[12:], scope))
    except (ValueError, InvalidTag):
        return None
    if 0 <= time.time() - created < ttl:
        return created, value
    return None


def _corpus_scope(project):
    # Разметка общая для проекта, не привязана к одному агенту.
    return hashlib.sha256(reports.compact(['regression', 1, project]).encode()).digest()


def captured_queries(project):
    """Шифрованный локальный корпус; только явно полезные ответы, не клики или гипотезы."""
    if os.getenv('GRAFIT_USAGE_LOG') == '0':
        return []
    cipher = _key()
    if cipher is None:
        return []
    expected = defaultdict(set)
    for (query, node), useful in reports.feedback_votes(project).items():
        if useful and re.fullmatch('[a-f0-9]{64}', query):
            expected[query].add(node)
    scope = _corpus_scope(project)
    queries = []
    for query, nodes in sorted(expected.items()):
        slot = int(query[:8], 16) % 512
        path = common.HOME / 'signals' / f'{scope.hex()}.{slot}'
        for row in telemetry._tail(path, 65536):
            if not isinstance(row.get('corpus'), str):
                continue
            sample = _open(cipher, scope, row['corpus'], ttl=30 * _TTL)
            if sample:
                question, kind = sample[1]
                if reports.question_hash(question) == query:
                    queries.append({'q': question, 'kind': kind, 'nodes': sorted(nodes)})
    return queries


def observe(project, question, items, *, kind='prod'):
    """Обычно храним только идентификаторы. Текст — только в явном opt-in корпусе, не в usage."""
    if os.getenv('GRAFIT_USAGE_LOG') == '0' or not project or not question.strip():
        return
    rows = []
    for item in items:
        if item.get('project', project) != project or item.get('type', 'code') != 'code':
            continue
        node, sf, label = item.get('node_id'), item.get('file'), item.get('label')
        if (not node or len(node) > 1024 or common.synthetic_node(node) or not sf or common.is_sensitive(sf)
                or not decls.supported(sf) or not dupes.is_symbol_node(label, sf) or common.is_generic(label)):
            continue
        name = nav._bare(label).rsplit('.', 1)[-1].split('<', 1)[0]
        if re.fullmatch(r'[\w$]+', name):
            rows.append((node, sf, name))
    if not rows:
        return
    cipher = _key(create=True)
    if cipher is None:
        return
    scope = _scope(project, 'observations')
    query = reports.question_hash(question)
    # Слот на страницу, а не на запрос: offset не стирает первую выдачу.
    slot = int(telemetry._digest(query + reports.compact(rows)), 16) % _SLOTS
    path = common.HOME / 'signals' / f'{scope.hex()}.{slot}'
    try:
        common.atomic_json(path, {'page': _seal(cipher, scope, [query, rows])}, compact=True)
        if os.getenv('GRAFIT_QUERY_CORPUS') == '1' and len(question) <= 4096:
            scope = _corpus_scope(project)
            slot = int(query[:8], 16) % 512
            path = common.HOME / 'signals' / f'{scope.hex()}.{slot}'
            common.atomic_json(path, {'corpus': _seal(cipher, scope, [question, kind])}, compact=True)
    except OSError:
        pass  # недоступный локальный журнал не должен ломать поиск


def recent(project, root):
    cipher = _key() if os.getenv('GRAFIT_USAGE_LOG') != '0' else None
    if cipher is None:
        return None, {}, set()
    scope = _scope(project, 'observations')
    candidates = defaultdict(list)
    preferred = set()
    directory = common.HOME / 'signals'
    for path in directory.glob(scope.hex() + '.*'):
        for event in telemetry._tail(path, 1024 * 1024):
            if not isinstance(event.get('page'), str):
                continue
            record = _open(cipher, scope, event['page'])
            if record is None:
                continue
            seen, (query, rows) = record
            try:
                # Наносекунды часов процесса могут опережать округлённое время записи в ФС.
                seen = min(seen, path.lstat().st_mtime)
            except OSError:
                continue
            for node, sf, name in rows:
                sf = sf.removeprefix(str(root) + '/').removeprefix('./')
                preferred.add(sf)
                candidates[name].append((seen, sf, query, node))
    return cipher, candidates, preferred


def _matches(root, before, after, files, observations):
    """Требуем именно новый вызов и существовавшее объявление в том же или импортированном модуле."""
    for sf in files:
        if sf not in after or (sf.endswith('.py') and after[sf].approximate):
            continue
        calls = (after[sf].calls - before[sf].calls) & observations.keys()
        if not calls:
            continue
        path = common.source_path(root, sf)
        try:
            modified = path.stat().st_mtime if path else 0
        except OSError:
            continue
        imports = {review_graph._target(sf, ref, after) for ref in after[sf].imports}
        for name in sorted(calls):
            matches = []
            for seen, target, query, node in observations[name]:
                if (seen > modified or target not in after or name not in before[target].definitions
                        or name not in after[target].definitions):
                    continue
                if target != sf and (name in after[sf].definitions or not (
                        target in imports or (sf.endswith('.cs') and target.endswith('.cs')))):
                    continue
                matches.append((seen, target, query, node))
            if len({m[3] for m in matches}) != 1:
                continue  # одноимённые кандидаты не различимы
            _, target, query, node = max(matches)
            yield query, node, {'from': sf, 'to': target, 'symbol': name, 'node_id': node,
                                'evidence': 'new_call' if sf.endswith('.py') else 'new_call_inferred'}


def reuse_id(project, query, node):
    return telemetry._digest(reports.compact([project, query, node]))


def reuse(project, root, before, after, files, partial, history, *, votes=None):
    """Уже прочитанные снимки review_diff: не запускаем ещё один обход Git."""
    enabled = os.getenv('GRAFIT_USAGE_LOG') != '0'
    result = {'logging': enabled, 'suggestions': [], 'partial': partial, 'observed': 0,
              'scope': 'Косвенный сигнал за 24 ч: в diff новый вызов найденного символа. Python — AST, '
                       'TS/JS и C# — эвристика. Проверь источник и вызови grafit_confirm(confirmation_id, '
                       'useful=true), только если результат действительно пригодился.'}
    if not enabled:
        return result
    cipher, observations, _ = history
    if not observations:
        return result
    if votes is None:
        votes = reports.feedback_votes(project)
    result['observed'] = sum(map(len, observations.values()))
    emitted = set()
    for query, node, item in _matches(root, before, after, files, observations):
        if (query, node) in votes or (query, node) in emitted:
            continue
        if len(emitted) >= _LIMIT:
            result['partial'] = True
            break
        emitted.add((query, node))
        item['query_hash'] = query[:24]
        item['confirmation_id'] = _seal(cipher, _scope(project, 'confirm'), ['reuse', query, node])
        result['suggestions'].append(item)
    if emitted:
        # Не записываем даже имена файлов. Повторные review_diff сворачиваем при чтении.
        event = {'project': project, 'grafit_version': __version__, 'ts': common.now_iso(),
                 'pairs': [reuse_id(project, q, node) for q, node in emitted]}
        try:
            _append('reuse.jsonl', event)
        except OSError:
            pass
    return result


def _pair_reasons(a, b, jaccard):
    reasons = []
    if any(dupes.is_interface_member(label, sf) for label, sf, _ in (a, b)):
        reasons.append('interface_contract')
    if any(dupes.is_noise_label(label) for label, _, _ in (a, b)):
        reasons.append('framework_template')
    if dupes.is_family_pair(a[0], b[0]):
        reasons.append('related_roles')
    if any(re.search(r'(^|/)(generated|migrations|__generated__)/|\.(g|generated|designer)\.', sf, re.I)
           for _, sf, _ in (a, b)):
        reasons.append('generated_code')
    if any(common.is_test_path(sf) for _, sf, _ in (a, b)):
        reasons.append('test_fixture')
    if jaccard < dupes.LITERAL_JACCARD:
        reasons.append('low_token_overlap')
    return reasons


def duplicate_votes(project):
    votes = {}
    if os.getenv('GRAFIT_USAGE_LOG') == '0':
        return votes
    for record in telemetry._tail(common.HOME / 'signals' / 'duplicates.jsonl', limit=None):
        if (record.get('project') == project and isinstance(record.get('pair'), str)
                and type(record.get('duplicate')) is bool):
            votes[record['pair']] = record['duplicate']
    return votes


def duplicate_key(project, a, b, jaccard):
    sides = dupes.pair_key(reports.compact(a), reports.compact(b))
    return telemetry._digest(reports.compact([project, sides, round(jaccard, 5)]))


def duplicate_ticket(project, key):
    cipher = _key(create=True) if os.getenv('GRAFIT_USAGE_LOG') != '0' else None
    if cipher is not None:
        return _seal(cipher, _scope(project, 'confirm'), ['duplicate', key])
    return None


def _duplicates(project, root, pairs, limit):
    """Ручные вердикты считаем отдельно от эвристик; отрицательная оценка не понижает узел поиска."""
    cipher = _key(create=True) if pairs and os.getenv('GRAFIT_USAGE_LOG') != '0' else None
    votes = duplicate_votes(project) if cipher is not None else {}
    reasons, rejected, seen, items = Counter(), Counter(), set(), []
    paths = {}
    rated = false_positives = suspected = 0
    for pair in pairs:
        a, b = pair['a'], pair['b']
        for _, sf, _ in (a, b):
            if sf not in paths:
                path = common.source_path(root, sf) if sf and sf.isprintable() else None
                paths[sf] = path.relative_to(root).as_posix() if path else None
        if not paths[a[1]] or not paths[b[1]]:
            continue
        a, b = (a[0], paths[a[1]], a[2]), (b[0], paths[b[1]], b[2])
        key = duplicate_key(project, a, b, pair['jaccard'])
        if key in seen:
            continue
        seen.add(key)
        flags = _pair_reasons(a, b, pair['jaccard'])
        vote = votes.get(key)
        if vote is not None:
            rated += 1
            if not vote:
                false_positives += 1
                rejected.update(flags or ['other'])
        elif flags:
            suspected += 1
            reasons.update(flags)
        priority = (vote is None, len(flags), -pair['jaccard'], key)
        if len(items) >= limit and priority < items[0][0]:
            continue
        row = {'a': a, 'b': b, 'jaccard': round(pair['jaccard'], 5), 'distance': round(pair['dist'], 5),
               'reasons': flags, 'duplicate': vote}
        if len(items) < limit:
            heapq.heappush(items, (priority, row))
        else:
            heapq.heapreplace(items, (priority, row))
    output = []
    for (_, _, _, key), row in sorted(items, reverse=True):
        if cipher is not None:
            row['confirmation_id'] = _seal(cipher, _scope(project, 'confirm'), ['duplicate', key])
        output.append(row)
    return {'pairs': len(seen), 'rated': rated, 'false_positives': false_positives,
            'false_positive_share_of_rated': round(false_positives / rated, 4) if rated else None,
            'suspected': suspected, 'suspected_by_reason': dict(reasons), 'false_positives_by_reason': dict(rejected),
            'items': output, 'truncated': len(seen) > len(output),
            'scope': 'Причины — гипотезы, не оценки. В grafit_confirm(confirmation_id, useful) укажи '
                     'false для ложного срабатывания, true для настоящего дубля. Доля только по размеченным парам.'}


def _append(name, record):
    fd = os.open(common.HOME / 'signals' / name,
                 os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'a', encoding='utf-8') as stream:
        stream.write(reports.compact(record) + '\n')


def confirm(project, confirmation_id, useful):
    """Принимаем только выданную этому проекту и агенту рекомендацию, не произвольный хеш запроса."""
    cipher = _key()
    ticket = (_open(cipher, _scope(project, 'confirm'), confirmation_id)
              if cipher is not None and len(confirmation_id) <= 8192 else None)
    if not ticket or type(useful) is not bool:
        raise ValueError('Нужна действующая рекомендация этого проекта и агента (до 24 часов) и булева оценка')
    _, payload = ticket
    if payload[0] == 'reuse':
        _, query, node = payload
        return {'kind': 'reuse', **reports.feedback_hashed(project, query, node, useful, reuse=True)}
    _, key = payload
    record = {'project': project, 'ts': common.now_iso(), 'pair': key, 'duplicate': useful,
              'grafit_version': __version__}
    _append('duplicates.jsonl', record)
    return {'kind': 'duplicate', **record}


def assess(project, root: Path, *, pairs=None, base='HEAD', limit=30):
    """Проверка ранее показанных результатов по рабочему дереву и разбор плоского списка пар."""
    root = root.resolve()
    if not 1 <= limit <= 100:
        raise ValueError('limit: 1…100')
    history = recent(project, root)
    _, observations, preferred = history
    before, after, files, partial = {}, {}, [], False
    error = None
    if observations:
        try:
            diff = review_git.compare(root, base, 'worktree', '')
            patterns = common.load_ignore_patterns(root)
            paths = {sf: path for sf in diff.changes if sf.isprintable() and decls.supported(sf)
                     and common.is_graph_code(sf, patterns) and (path := common.source_path(root, sf))}
            files = sorted(paths)
            sources, partial = review_git.sources(root, diff, paths, files, patterns, preferred=preferred)
            before, after = review_graph.snapshots(sources)
        except (review_git.GitError, OSError, ValueError):
            error = 'Сравнение Git недоступно: проверь базу и размер изменений.'
            partial = True
    votes = reports.feedback_votes(project)
    result = {'project': project, 'explicit_feedback': {'rated': len(votes), 'useful': sum(votes.values())},
              'reuse': reuse(project, root, before, after, files, partial, history, votes=votes)}
    if error:
        result['reuse']['error'] = error
    if pairs is not None:
        result['duplicates'] = _duplicates(project, root, pairs, limit)
    return result
