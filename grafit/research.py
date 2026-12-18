"""Карта исследования между вызовами MCP. На диске только указатели, не запросы и код."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re

from . import assist, common, contracts, dupes, insights, reports


_PRIORITIES = {
    '': reports._DETAILS,
    'planner': ('contracts', 'neighbors', 'risk', 'reasons', 'tests', 'snippet'),
    'implementer': ('snippet', 'neighbors', 'contracts', 'tests', 'reasons', 'risk'),
    'reviewer': ('risk', 'contracts', 'reasons', 'tests', 'neighbors', 'snippet'),
    'tester': ('tests', 'risk', 'contracts', 'neighbors', 'snippet', 'reasons'),
}
_MAX_NODES = 256


def _encoder(model):
    # Не передаём клиентскую строку в from_pretrained: нет сетевого доступа и чтения
    # произвольных путей. Имена моделей Hugging Face имеют не более двух частей.
    path = os.environ.get('GRAFIT_TOKENIZER')
    if path:
        return reports._tokenizer(path, os.stat(path).st_mtime_ns), 'configured'
    if model:
        if (len(model) > 192 or common.is_sensitive(model) or
                not re.fullmatch(r'[\w][\w.-]*(?:/[\w][\w.-]*)?', model)):
            raise ValueError('Ожидается имя модели, не путь к файлу')
        directory = common.HOME / 'tokenizers'
        for name in (f'{model}/tokenizer.json', f'{model}.json'):
            local = common.source_path(directory, name)
            if local and local.is_file():
                return reports._tokenizer(str(local), local.stat().st_mtime_ns), model
        from huggingface_hub import try_to_load_from_cache
        cached = try_to_load_from_cache(model, 'tokenizer.json')
        if isinstance(cached, str):
            return reports._tokenizer(cached, os.stat(cached).st_mtime_ns), model
    return None, 'utf8'


@contextmanager
def _memory(session, projects, registry, *, write):
    if not re.fullmatch(r'[\w][\w.:-]{0,127}', session):
        raise ValueError('session: идентификатор из 1…128 букв, цифр, _, ., : или -')
    if isinstance(projects, str) or not 1 <= len(projects) <= 8 or not all(p.strip() for p in projects):
        raise ValueError('Нужны имена 1…8 проектов')
    directory = common.HOME / 'research'
    if directory.is_symlink():
        raise ValueError('Недопустимый каталог сессий')
    namespace = os.getenv('GRAFIT_WORKSPACE', '')
    key = hashlib.sha256(f'{namespace}\0{session}'.encode()).hexdigest()
    path = directory / f'{key}.json'
    if not write and not path.exists():
        yield {p: {'nodes': {}} for p in projects}
        return
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Блокируем отдельный inode: atomic_json подменяет файл состояния через rename.
    fd = os.open(directory / f'{key}.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {}
        selected = {}
        for project in projects:
            # Повторная регистрация того же имени в другом рабочем дереве не даёт
            # доступа к старым ссылкам, даже если совпали session и node_id.
            scope = hashlib.sha256(f'{project}\0{registry.get(project, "")}'.encode()).hexdigest()
            selected[project] = data.setdefault(scope, {'nodes': {}, 'last': []})
        yield selected
        if write:
            common.atomic_json(path, data, compact=True)


def resume(session, projects):
    """Передаваемый идентификатор — сама session. Применяем явный фильтр проектов."""
    with _memory(session, projects, common.load_registry(), write=False) as state:
        return {'session': session, 'projects': list(state),
                'items': [row for part in state.values() for row in part['nodes'].values()]}


def _compact(data):
    """Числа в полях имён — индексы в пределах этого ответа, а не ссылки сессии."""
    counts = Counter()
    for row in data['items']:
        counts.update((row['project'], row['file'], row['label']))
        counts.update(row.get('tests', ()))
        for edge in row.get('neighbors', ()):
            counts.update((edge.get('label'), edge.get('file')))
    strings = [s for s, n in counts.items() if n > 1 and s]
    if not strings:
        return data
    ids = {s: i for i, s in enumerate(strings)}

    def replace(row):
        return {k: ids.get(v, v) if k in ('project', 'file', 'label') else v for k, v in row.items()}

    items = []
    for row in data['items']:
        item = replace(row)
        if 'tests' in row:
            item['tests'] = [ids.get(f, f) for f in row['tests']]
        if 'neighbors' in row:
            item['neighbors'] = [replace(edge) for edge in row['neighbors']]
        items.append(item)
    return {**data, 'items': items, 'strings': strings}


def _source_bytes(items, registry):
    # Не читаем файлы ради статистики. Без локального файла считаем только известные цитаты.
    files = {}
    for row in items:
        key = row['project'], row['file']
        files[key] = files.get(key, 0) + len(row.get('snippet', '').encode())
    for (project, file), quoted in files.items():
        root = registry.get(project)
        path = root and common.source_path(root, file)
        if path and path.is_file():
            try:
                files[project, file] = max(quoted, path.stat().st_size)
            except FileNotFoundError:  # рабочее дерево изменилось во время запроса
                pass
    return sum(files.values())


def _render(data, budget, encoder, compact, cost):
    wire = _compact(data) if compact else data
    if cost is None:
        payload = reports.compact(wire)
        size = len(encoder.encode(payload, add_special_tokens=False).ids) if encoder else len(payload.encode())
        return payload if size <= budget else None
    meta = {**cost, 'excluded_source_bytes': cost['excluded_source_bytes'] - sum(
        len(row['snippet'].encode()) for row in data['items'] if 'snippet' in row)}
    wire = {**wire, 'cost': meta}
    # Счётчик входит в измеряемую строку; учитываем изменение длины самого числа.
    for _ in range(5):
        payload = reports.compact(wire)
        size = len(encoder.encode(payload, add_special_tokens=False).ids) if encoder else len(payload.encode())
        if size > budget:
            return None
        tokens = size if encoder else (size + 3) // 4
        if tokens == meta['tokens']:
            return payload
        meta['tokens'] = tokens
    # Некоторые BPE разбивают соседние числа по-разному: не выдаём оценку за точное число.
    meta['estimated'] = True
    payload = reports.compact(wire)
    if len(encoder.encode(payload, add_special_tokens=False).ids) <= budget:
        return payload
    return None


def _remember(state, items, result, detail, delta):
    for project, part in state.items():
        nodes = part['nodes']
        if project in result.get('freshness', {}):
            part['source_ref'] = _source_ref(result['freshness'][project])
        current = {row['node_id'] for row in items if row['project'] == project}
        if delta:
            removed = set(result.get('removed', ()))
            for nid in part['last']:
                if nodes[nid]['ref'] in removed:
                    del nodes[nid]
            # Не потерять удалённые ссылки, которые не влезли в ответ.
            current.update(part['last'])
        for row in result['items']:
            if row['project'] != project or 'ref' not in row:
                continue
            nid = row['node_id']
            previous = nodes.pop(nid, None)
            refs = {}
            if (previous and detail not in previous['refs'] and
                    all(previous[k] == row[k] for k in reports._CORE)):
                refs = previous['refs']
            refs[detail] = row['ref']
            nodes[nid] = {**{k: row[k] for k in reports._CORE}, 'ref': row['ref'],
                          'detail': detail, 'refs': refs}
        while len(nodes) > _MAX_NODES:
            del nodes[next(iter(nodes))]
        part['last'] = [nid for nid in nodes if nid in current]


def _source_ref(source):
    return hashlib.sha256(reports.compact(source).encode()).hexdigest()[:24]


def context(items, sources, token_budget, *, detail='full', seen=(), session='', role='', model='',
            compact=False, delta=False):
    if not (session or role or model or compact or delta):
        return reports.context(items, sources, token_budget, detail=detail, seen=seen)
    if not 128 <= token_budget <= 64000:
        raise ValueError('token_budget: 128…64000')
    if role not in _PRIORITIES or detail not in ('outline', 'evidence', 'full'):
        raise ValueError('role: planner|implementer|reviewer|tester; detail: outline|evidence|full')
    if delta and not session:
        raise ValueError('Для delta нужна session')
    if any(row['project'] not in sources or common.is_sensitive(row['file']) for row in items):
        raise ValueError('Узел вне доступной области проекта')
    encoder, tokenizer = _encoder(model)
    registry = common.load_registry()
    source_bytes = _source_bytes(items, registry)
    result = {'items': [], 'truncated': False, 'budget_unit': 'tokens' if encoder else 'bytes'}
    if session:
        result['session'] = session
    if role:
        result['role'] = role
    store = _memory(session, sources, registry, write=True) if session else nullcontext({})
    with store as state:
        known = set(seen)
        known.update(node['refs'].get(detail) for part in state.values() for node in part['nodes'].values())
        accepted = reports._prepare(items, detail, known, result)
        if delta:
            sources = {p: source for p, source in sources.items()
                       if state[p].get('source_ref') != _source_ref(source)}
            current = {(row['project'], row['node_id']) for row in items}
            result['removed'] = [part['nodes'][nid]['ref'] for project, part in state.items()
                                 for nid in part['last'] if (project, nid) not in current]
            for core, _, _ in accepted:
                nodes = state[core['project']]['nodes']
                core['change'] = 'changed' if core['node_id'] in nodes else 'new'
        cost = {'tokens': 0, 'estimated': not encoder, 'tokenizer': tokenizer,
                'repeats': result.get('unchanged', 0), 'excluded_source_bytes': source_bytes}

        def render():
            return _render(result, token_budget, encoder, compact, cost)

        # На минимальном бюджете важнее передать удалённую ссылку, чем счётчики.
        if render() is None:
            result['truncated'] = True
            if delta:
                while len(result['removed']) > 1 and render() is None:
                    result['removed'].pop()
            if render() is None:
                cost = None
            for key in ('role', 'session', 'unchanged'):
                if render() is None:
                    result.pop(key, None)
        payload = reports._pack(accepted, sources, result, render, _PRIORITIES[role],
                                prefer_refs=bool(session))
        if session:
            _remember(state, items, result, detail, delta)
        return payload


_FOCUS = {
    'planner': ('contracts', 'consumers', 'related_files', 'risks'),
    'implementer': ('existing', 'examples', 'conventions', 'duplicates'),
    'reviewer': ('risks', 'consumers', 'contracts', 'inconsistencies', 'duplicates'),
    'tester': ('verification', 'tests', 'risks', 'contracts'),
}


def _modify(graph, project, root, review):
    target = review['symbol']
    file, nid = target['sf'], target['id']
    links = [e for e in contracts.links({project: root})
             if any(e[side]['file'] == file for side in ('source', 'target'))]
    consumers = review['dependents']
    tests = review['tests']
    edges = reports.neighbors(graph, nid, 20)
    history = assist.related_changes(root, [file], 10)
    related = {e['file'] for e in edges if e['file']}
    related.update(dep['sf'] for dep in consumers)
    related.update(row['file'] for row in history['candidates'])
    related.update(e[side]['file'] for e in links for side in ('source', 'target'))
    related.discard(file)
    return {
        'risks': [{k: v for k, v in review.items() if k not in ('tests', 'dependents')}],
        'consumers': [{**d, 'confidence': 'inferred' if d['inferred'] else reports.confidence(d['relation'])}
                      for d in consumers[:40]],
        'contracts': links[:40], 'tests': tests[:40],
        'verification': assist.select_tests({'@id:' + nid: tests}),
        'neighbors': edges, 'related_files': sorted(related)[:40], 'related_changes': history,
        'truncated': review['truncated'] or max(len(consumers), len(links), len(tests),
                                                 len(related)) > 40 or history['truncated'],
    }


def preflight(server, action, project, description='', symbol='', file='', role=''):
    """Одна точная цель изменения и одна семантическая выборка для всех сравнений."""
    if role not in _PRIORITIES:
        raise ValueError('role: planner|implementer|reviewer|tester')
    if action not in ('create', 'modify') or not (description if action == 'create' else symbol).strip():
        raise ValueError('create требует description, modify — symbol')
    graph, name = server._graph(project or None)
    root = Path(server._root(name)).absolute()
    if file:
        path = common.source_path(root, file)
        if not path or path.is_dir():
            raise ValueError('Файл вне доступной области проекта')
        file = path.relative_to(root).as_posix()
    report = {'action': action, 'project': name, 'role': role}
    duplicates = []
    if action == 'modify':
        selector = f'{file}:{symbol}' if file and ':' not in symbol else symbol
        review = insights.risk(graph, selector)
        if 'error' in review or 'alternatives' in review:
            return {**report, 'error': review.get('error') or 'Уточни путь, строку или @id',
                    'evidence': review}
        target = review['symbol']
        if file and target['sf'] != file:
            raise ValueError('Файл не соответствует символу')
        report['target'] = target
        file = target['sf']
        description = description.strip() or target['label']
        checks = _modify(graph, name, root, review)
        match = dupes.similar(graph, '@id:' + target['id'], k=4)
        if match:
            duplicates.append(reports.similarity(target, match, short=True))
    elif file and symbol:
        # У создаваемого символа может ещё не быть узла или даже файла.
        anchor = dupes.worktree_text(root, file, symbol)
        if anchor:
            vec, _ = server._embed_passage(anchor['text'])
            match = dupes.similar_to_text(graph, vec, anchor, k=4)
            duplicates.append(reports.similarity(anchor, match, short=True))

    kind = dupes.auto_kind(file) if file else 'prod'
    hits = server._lookup(description, project, None, 12, kind, 0, False, 0)
    rows = [r for r in hits['items'] if r['project'] == name and not common.is_sensitive(r['file'])
            and (action != 'modify' or r['node_id'] != target['id'])]
    conventions = assist.conventions(graph, rows, 5)
    if action == 'create':
        plan = assist.change_plan(graph, root, rows[:3])
        checks = {'risks': plan['inspect'], 'consumers': plan['consumers'], 'contracts': plan['contracts'],
                  'tests': plan['verification']['selected'], 'verification': plan['verification'],
                  'related_files': [r['file'] for r in plan['consumers']], 'truncated': plan['truncated'],
                  'risk_scope': 'Оценка для переиспользования первых трёх аналогов, не для нового кода.'}
        # Без тела нового символа можно проверить смысл и копии у найденных аналогов,
        # но нельзя объявить близость векторов запроса доказательством копипаста.
        for row in rows[:5]:
            copies = [{'label': label, 'file': sf, 'location': loc}
                      for label, sf, loc in row.get('copies', ()) if not common.is_sensitive(sf)]
            duplicates.append({'kind': 'semantic', 'node_id': row['node_id'], 'score': row['score'],
                               'quality': row['quality'], 'copies': copies[:5]})

    evidence = {
        'existing': [{k: v for k, v in r.items() if k != 'copies'} for r in rows[:5]],
        'conventions': conventions['conventions'], 'inconsistencies': conventions['inconsistencies'],
        'examples': [{k: row[k] for k in ('node_id', 'label', 'file', 'location', 'shared_rules')}
                     for row in conventions['examples']],
        'convention_scope': conventions['scope'], 'duplicates': duplicates, **checks,
    }
    evidence['truncated'] |= conventions['truncated'] or len(rows) > 5 or hits['next_offset'] is not None
    report['sources'] = hits['sources']
    for key in _FOCUS.get(role, ()):
        report[key] = evidence.pop(key)
    return {**report, **evidence}
