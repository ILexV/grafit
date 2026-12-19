"""Локальная аналитика Grafit. Отчёты не включают запросы, цитаты, пути и имена агентов."""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from . import __version__, common, reports, signals, telemetry


# Считаем замечания, а не число файлов: повтор одной строки в archive и handoff-2 — один сигнал.
_MENTION = re.compile(r'grafit|graphify|\b(?:find_existing|similar)\b|no such tool|undefined attribute', re.I)
_TOPICS = {name: re.compile(pattern, re.I) for name, pattern in {
    'unavailable': r'недоступ|не (?:подключ|поднят|выдан|доступ)|нет (?:mcp|инструмент)|no such tool|unavailable|not connected',
    'stale': r'устарел|отста[ёл]|измен[её]н\S* после сборки|stale|behind \d+',
    'unsupported': r'не поддерж|не индексир|вне графа|unsupported|not indexed',
    'uncommitted': r'незакомми|не закомми|uncommitted|untracked',
    'noise': r'шум|ложн\S* (?:срабатыв|совпаден)|нерелевант|false positive|noise',
    'missed': r'не (?:наш[её]л|показал|вывел)|пропустил|нашли (?:grep|вручную)|missed',
    'timeout': r'таймаут|timeout|timed out|медленно',
    'error': r'undefined attribute|ошибк|exception|failed',
    'repeated_search': r'не значит.{0,20}дублей нет|второй вызов|повторный поиск',
    'reused': r'переиспользова(?:ли|н|л\b)|\breused\b',
    'rejected': r'не дубль|не дубликат|not a duplicate',
}.items()}


def analyze_handoffs(roots):
    """Только handoff*.md внутри указанного дерева задач. Не переходим по ссылкам."""
    topics = Counter()
    files = skipped = repeats = 0
    seen = set()
    for root in dict.fromkeys(Path(p).absolute() for p in roots):
        if root.resolve() != root or not root.is_dir() or common.is_sensitive(str(root)):
            raise ValueError('Нужен обычный несекретный каталог handoff')
        for folder, dirs, names in os.walk(root):
            dirs[:] = [d for d in dirs if not common.is_sensitive(d) and not (Path(folder) / d).is_symlink()]
            for name in names:
                if not re.fullmatch(r'handoff(?:[.-][\w.-]+)?\.md', name, re.I):
                    continue
                path = common.source_path(root, str(Path(folder) / name))
                if path is None:
                    skipped += 1
                    continue
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, 'rb') as stream:
                        info = os.fstat(fd)
                        if not stat.S_ISREG(info.st_mode) or info.st_size > 1_048_576:
                            skipped += 1
                            continue
                        text = stream.read(1_048_576).decode('utf-8', 'replace')
                except OSError:
                    skipped += 1
                    continue
                files += 1
                section = False
                for line in text.splitlines():
                    if re.match(r'^\s*#{1,6}\s+', line):
                        section = bool(_MENTION.search(line))
                    if not section and not _MENTION.search(line):
                        continue
                    matched = [key for key, rx in _TOPICS.items() if rx.search(line)]
                    if not matched:
                        continue
                    normalized = ' '.join(re.findall(r'\w+', line.casefold().lstrip('0123456789. -')))
                    digest = telemetry._digest(str(root) + '\0' + Path(folder).name + '\0' + normalized)
                    if digest in seen:
                        repeats += 1
                        continue
                    seen.add(digest)
                    topics.update(matched)
    return {'files': files, 'skipped': skipped, 'unique': len(seen), 'repeats': repeats,
            'topics': dict(topics), 'scope': 'Эвристика по строкам, не оценки. Одна строка может затронуть несколько тем.'}


def _share(numerator, denominator):
    return round(numerator / denominator, 4) if denominator else None


def _votes(projects, usage):
    latest, by_version = {}, defaultdict(dict)
    for row in telemetry._tail(common.HOME / 'feedback.jsonl', limit=None):
        project, q, node = row.get('project'), row.get('query_hash'), row.get('node_id')
        if (not isinstance(project, str) or project not in projects or type(row.get('useful')) is not bool
                or not isinstance(q, str) or not re.fullmatch('[a-f0-9]{64}', q)
                or not isinstance(node, str) or not 0 < len(node) <= 1024):
            continue
        pair = signals.reuse_id(project, q, node)
        latest[pair] = (row['useful'], row.get('source') == 'reuse')
        by_version[telemetry.version_of(row)][pair] = row['useful']
    for version, stats in usage['versions'].items():
        votes = by_version[version]
        stats['rated'] = len(votes)
        stats['precision_of_rated'] = _share(sum(votes.values()), len(votes))
    pending = set()
    for event in telemetry._tail(common.HOME / 'signals' / 'reuse.jsonl'):
        if (isinstance(event.get('project'), str) and event['project'] in projects
                and isinstance(event.get('pairs'), list)):
            pending.update(key for key in event['pairs'] if isinstance(key, str) and key not in latest)
    useful = sum(v for v, _ in latest.values())
    reused = sum(v and reuse for v, reuse in latest.values())
    rated = rejected = 0
    for name in projects:
        pairs = signals.duplicate_votes(name)
        rated += len(pairs)
        rejected += len(pairs) - sum(pairs.values())
    return {'explicit': {'rated': len(latest), 'useful': useful, 'rejected': len(latest) - useful,
                         'reused': reused, 'share': _share(useful, len(latest))},
            'implicit': {'reuse': len(pending), **{key: usage[key] for key in
                                                    ('searches', 'empty', 'possible_reformulations')}},
            'duplicates': {'rated': rated, 'false_positives': rejected, 'share': _share(rejected, rated)},
            'scope': 'Явные оценки: последний голос за пару. Reused — только подтверждение нового вызова. '
                     'Implicit — неподтверждённые сигналы в хвосте журнала, не голоса.'}


def _unused(projects, usage, access):
    from . import mcp_server
    tools = {name for name, fn in vars(mcp_server).items() if name.startswith('grafit_') and callable(fn)}
    if access is None:
        from . import readiness
        registry = common.load_registry()
        access = []
        for name in sorted(projects):
            root = registry.get(name)
            if root and Path(root).is_dir():
                access.extend(readiness.role_access(Path(root)))
    # Отсутствие другого клиента (например, OpenCode на машине с OMP) не отменяет доступ.
    active = [r for r in access if r.get('config') != 'missing' or r.get('runtime') == 'verified']
    access = active or access
    unused = []
    for name in sorted(tools - usage['tools'].keys()):
        states = Counter()
        for role in access:
            info = role['tools'].get(name, {})
            runtime = info.get('runtime', 'unverified')
            state = info.get('access', 'unverified') if runtime == 'unverified' else runtime
            states[state] += 1
        blocked = sum(states[k] for k in ('denied', 'missing', 'unsupported'))
        if not usage['logging']:
            reason = 'logging_disabled'
        elif not mcp_server.tool_enabled(name):
            reason = 'disabled_by_profile'
        elif blocked and blocked == len(access):
            reason = 'misconfigured'
        elif blocked:
            reason = 'restricted_roles'
        elif not usage['calls']:
            reason = 'insufficient_data'
        elif states['verified']:
            reason = 'no_observed_demand'
        else:
            reason = 'access_unverified'
        unused.append({'tool': name, 'reason': reason, 'roles': dict(states)})
    return unused


def _compare(versions):
    """Соседние реально наблюдавшиеся версии. Нет голосов/токенов — нет дельты."""
    names = [v for v in versions if v != 'legacy']
    comparisons = []
    for old, new in zip(names, names[1:]):
        a, b = versions[old], versions[new]
        def change(before, after):
            return round(after - before, 4) if before is not None and after is not None else None
        methods = set(a['token_methods']) | set(b['token_methods'])
        tools = a['latency_by_tool'].keys() & b['latency_by_tool'].keys()
        comparisons.append({'from': old, 'to': new,
                            'p95_ms_delta': change(a['latency']['p95_ms'], b['latency']['p95_ms']),
                            'p95_ms_delta_by_tool': {tool: change(a['latency_by_tool'][tool]['p95_ms'],
                                                                  b['latency_by_tool'][tool]['p95_ms'])
                                                     for tool in sorted(tools)},
                            'precision_of_rated_delta': change(a['precision_of_rated'], b['precision_of_rated']),
                            'tokens_per_call_delta': change(a['tokens_per_call'], b['tokens_per_call'])
                            if len(methods) == 1 and 'unknown' not in methods else None})
    return comparisons


def dashboard(projects: list[str], *, access=None):
    scope = set(projects)
    usage = telemetry.summary(common.HOME / 'usage.jsonl', scope)
    usage.pop('retried_queries')
    usage['usefulness'] = _votes(scope, usage)
    usage['comparisons'] = _compare(usage['versions'])
    usage['unused'] = _unused(scope, usage, access)
    return usage


def handoff(project: str):
    """Короткая сводка без цитат и повторных шапок свежести, в том числе без подключения к БД."""
    data = telemetry.summary(common.HOME / 'usage.jsonl', [project])
    votes = _votes({project}, data)
    explicit = votes['explicit']
    flags = Counter(data['degradation_codes'])
    for codes in data['errors_by_tool'].values():
        flags.update(codes)
    if data['degradation']:
        flags['slower'] = len({row['tool'] for row in data['degradation']})
    if not data['logging']:
        flags['logging_disabled'] = 1
    warnings = dict(flags.most_common(5))
    freshness = common.graph_freshness(project)
    changed = freshness.get('code_changed')
    index = {'state': freshness['state'], 'stale': common.is_stale(freshness),
             'code_changed': len(changed) if changed is not None else None}
    status = ('граф устарел' if index['stale'] else
              'свежесть неизвестна' if index['state'] == 'unknown' else 'код актуален')
    if index['stale'] and changed:
        status += f" ({len(changed)} изм.)"
    text = (f"Grafit: {status}; {data['calls']} выз., ошибок {data['errors']}; "
            f"подтверждено повторных использований {explicit['reused']}, отклонено {explicit['rejected']}, "
            f"ложных дублей {votes['duplicates']['false_positives']}.")
    if warnings:
        text += ' ' + ', '.join(f'{k} ×{n}' for k, n in warnings.items())
    return {'project': project, 'text': text, 'index': index, 'warnings': warnings, 'calls': data['calls'],
            'errors': data['errors'], 'window_bytes': data['window_bytes'], 'explicit': explicit,
            'duplicates': votes['duplicates'], 'scope': 'Вызовы — хвост журнала; оценки — проект целиком.'}


def _fraction(value):
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError('Порог или метрика должны быть числом от 0 до 1')
    return value


def _cases(corpus, project):
    raw = corpus.get('queries') if corpus else signals.captured_queries(project)
    if not isinstance(raw, list) or not 1 <= len(raw) <= 512:
        raise ValueError('Нужны 1…512 запросов с эталонами: --corpus либо GRAFIT_QUERY_CORPUS=1 и явная разметка')
    cases = []
    seen = set()
    for item in raw:
        if (not isinstance(item, dict) or not isinstance(item.get('q'), str)
                or not item['q'].strip() or len(item['q']) > 4096):
            raise ValueError('В корпусе нужен непустой q до 4096 символов')
        kind = item.get('kind', 'prod')
        if kind not in ('prod', 'all', 'tests', 'code', 'frontend', 'backend', 'docs', 'automation'):
            raise ValueError('Неизвестный kind в корпусе')
        expect, nodes = item.get('expect'), item.get('nodes', [])
        if expect is not None:
            if not isinstance(expect, str) or not re.fullmatch(r'.+:[^:]+', expect):
                raise ValueError('Для expect нужен полный путь:символ')
        elif not isinstance(nodes, list) or not nodes or not all(isinstance(n, str) and n for n in nodes):
            raise ValueError('Нужен expect или список эталонных nodes')
        key = (kind, reports.question_hash(item['q']))
        if key in seen:
            raise ValueError('Повтор запроса в корпусе')
        seen.add(key)
        cases.append({'q': item['q'], 'kind': kind, 'expect': expect, 'nodes': [] if expect else nodes})
    return cases


def regression(corpus_path: Path | None, *, project=None, baseline=None, max_drop=.02):
    """Воспроизвести реальные запросы без boost от их разметки; на выходе только номера промахов."""
    from . import discovery, eval, nav, quality, search
    corpus = quality._read(Path(corpus_path)) if corpus_path is not None else None
    if corpus_path is not None and (not isinstance(corpus, dict) or not corpus):
        raise ValueError('Неверный формат корпуса')
    corpus_project = (corpus or {}).get('project')
    if corpus_project is not None and (not isinstance(corpus_project, str) or not corpus_project.strip()):
        raise ValueError('Нужно имя проекта в корпусе')
    name = common.graph_name(project or corpus_project)
    if corpus_project and name != common.graph_name(corpus_project):
        raise ValueError('Корпус относится к другому проекту')
    cases = _cases(corpus, name)
    digest = hashlib.sha256(reports.compact([name, cases]).encode()).hexdigest()
    thresholds = {'recall@5': _fraction((corpus or {}).get('min_recall', 0. if baseline else 1.)),
                  'mrr@10': _fraction((corpus or {}).get('min_mrr', 0.))}
    _fraction(max_drop)
    if baseline:
        previous = quality._read(Path(baseline))
        if (not isinstance(previous, dict) or previous.get('corpus_sha256') != digest
                or not isinstance(previous.get('metrics'), dict) or previous['metrics'].get('queries') != len(cases)):
            raise ValueError('Baseline и корпус не совпадают')
        for key in thresholds:
            thresholds[key] = max(thresholds[key], _fraction(previous['metrics'].get(key)) - max_drop)
    cfg = common.load_config()
    if not cfg:
        raise ValueError('Нет конфигурации модели Grafit')
    host, port = os.getenv('GRAFIT_HOST', 'localhost'), int(os.getenv('GRAFIT_PORT', '6399'))
    db = common.connect(host, port)
    if name not in db.connection.execute_command('GRAPH.LIST'):
        raise ValueError('Граф проекта не загружен')
    graph = db.select_graph(name)
    common.use_layers(name)
    common.check_vectors(name, cfg, common.load_meta().get(name) or {})
    model = search.get_embedder(cfg)
    ranks, milliseconds, methods = [], [], Counter()
    tokens = 0

    def embed(q):
        return search.embed_query(model, cfg, q)

    for case in cases:
        start = time.perf_counter()
        result = discovery.lookup(graph, name, case['q'], kind=case['kind'], k=10, offset=0,
                                  embed=embed, freshness=None,
                                  config=cfg, endpoint=(host, port), use_feedback=False)
        milliseconds.append(round((time.perf_counter() - start) * 1000, 3))
        rows = [] if search.result_quality(result) == 'none' else [
            row for row in result['rows'] if not common.is_sensitive(row[3])][:10]
        rank = next((i for i, row in enumerate(rows, 1) if row[0] in case['nodes']
                     or f'{row[3]}:{nav._bare(row[1])}' == case['expect']), None)
        ranks.append(rank)
        size = telemetry.output_size([reports.hit(name, row, result, ()) for row in rows])
        methods[size['token_method']] += 1
        tokens += size['output_tokens']
    metrics = eval.rank_metrics(ranks)
    report = {'grafit_version': __version__, 'corpus_sha256': digest, 'metrics': metrics,
              'misses': [i for i, rank in enumerate(ranks, 1) if not rank or rank > 5],
              'latency': telemetry.distribution(milliseconds), 'output_tokens': tokens,
              'token_methods': methods, 'thresholds': thresholds,
              'regressions': [key for key, floor in thresholds.items() if metrics[key] + 1e-12 < floor]}
    if baseline:
        delta = {key: round(metrics[key] - previous['metrics'][key], 4) for key in thresholds}
        old_timing = previous.get('latency')
        if isinstance(old_timing, dict) and telemetry._duration(old_timing.get('p95_ms')):
            delta['p95_ms'] = round(report['latency']['p95_ms'] - old_timing['p95_ms'], 3)
        if type(previous.get('output_tokens')) is int and previous.get('token_methods') == methods:
            delta['output_tokens'] = tokens - previous['output_tokens']
        report['comparison'] = {'from': telemetry.version_of(previous), 'to': __version__, 'delta': delta}
    return report


def _run(args):
    if args.cmd == 'regression':
        if args.save and (common.is_sensitive(str(args.save.resolve())) or any(
                other and args.save.resolve() == other.resolve() for other in (args.corpus, args.baseline))):
            raise ValueError('Нужен отдельный несекретный путь для отчёта')
        report = regression(args.corpus, project=args.project, baseline=args.baseline, max_drop=args.max_drop)
        if args.save:
            common.atomic_json(args.save, report)
    elif args.cmd == 'handoff':
        report = handoff(common.graph_name(args.project))
    else:
        report = dashboard([common.graph_name(p) for p in args.project or (None,)])
        if args.handoffs:
            report['handoffs'] = analyze_handoffs(args.handoffs)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report.get('regressions'):
        raise SystemExit(1)


def register(sub):
    p = sub.add_parser('analytics', help='ошибки, этапы задержки, полезность, версии и доступность инструментов')
    p.add_argument('--project', action='append', help='имя графа, можно повторять')
    p.add_argument('--handoffs', type=Path, action='append', help='каталог задач с handoff*.md, можно повторять')
    p.set_defaults(fn=_run)
    p = sub.add_parser('handoff', help='компактная сводка Grafit для передачи задачи')
    p.add_argument('--project')
    p.set_defaults(fn=_run)
    p = sub.add_parser('regression', help='воспроизвести размеченные запросы агентов до обновления')
    p.add_argument('--project')
    p.add_argument('--corpus', type=Path, help='JSON с queries; иначе локальная выборка GRAFIT_QUERY_CORPUS=1')
    p.add_argument('--save', type=Path)
    p.add_argument('--baseline', type=Path)
    p.add_argument('--max-drop', type=float, default=.02)
    p.set_defaults(fn=_run)
