"""Повторяем только проверяемые признаки. Из описания не строим команд и запросов."""
from __future__ import annotations

import ast
from collections import Counter
from functools import cached_property
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from . import __version__, common, deadline, feedback

_SEARCH = {'grafit_search', 'grafit_find_existing'}
_CONTRACTS = {'grafit_contracts', 'grafit_interfaces', 'grafit_breaking_changes'}
_BASELINES = {'confirmed', 'fixed', 'regression'}
_SELECTORS = ('project', 'tool', 'category', 'file', 'line', 'symbol', 'node_id', 'question', 'rank', 'kind')
_BUDGET_MS = 12_000


def _manual(case):
    category, tool = case['category'], case['tool']
    if category == 'stale_index':
        return ''
    if category == 'parse_error':
        return '' if case['file'] else 'Для проверки парсера нужен файл.'
    if tool in _CONTRACTS and category in ('false_positive', 'false_negative', 'unsupported'):
        return '' if case['file'] and case['line'] else 'Для проверки контракта нужны файл и строка.'
    if category == 'false_negative' and tool == 'grafit_explain':
        return '' if case['file'] and case['symbol'] else 'Для точного поиска нужны файл и символ.'
    if category in ('ranking', 'false_negative', 'false_positive') and tool in _SEARCH:
        if not (case['file'] or case['node_id'] or case['symbol']):
            return 'Нужен ожидаемый файл, символ или node_id.'
        if not case['question']:
            return 'Не сохранён исходный запрос для проверки выдачи.'
        return ''
    return 'Нужна ручная проверка: нет однозначного критерия для этого инструмента и категории.'


def corpus(project=''):
    """Адресуемые через verify сценарии без экспорта исходников, запросов и селекторов."""
    keys = ('id', 'project', 'tool', 'category', 'status', 'version', 'rank', 'kind')
    items = [{k: case[k] for k in keys} for case in feedback.cases(project)
             if case['status'] != 'closed' and not _manual(case)
             and any(h['status'] in _BASELINES for h in case['history'])]
    return {'total': len(items), 'items': items}


def _result(reproduced, reason, **details):
    return {'reproduced': reproduced, 'reason': reason, **details}


def _source(root, file):
    from . import _task_copies, contracts
    if (not file or ':' in file or '\\' in file or common.is_sensitive(file)
            or any(p in ('', '.', '..') or contracts._PRIVATE.search(p) for p in file.split('/'))):
        return None
    return _task_copies._source(root, file)


def _parse(case, text):
    from . import contracts
    file, line = case['file'], case['line']
    if case['category'] == 'parse_error':
        if file.endswith('.py') and case['tool'] not in _CONTRACTS:
            try:
                ast.parse(text)
            except SyntaxError as exc:
                return _result(True, f'Ошибка разбора Python, строка {exc.lineno}.')
            return _result(False, 'Python AST разобран без ошибок.')
        if not file.endswith(('.cs', '.ts', '.tsx', '.js')):
            return _result(None, 'Нет надёжной диагностики парсера для этого формата.')
        invalid = next((s for s in contracts._extract(file, text) if s.role == 'invalid'), None)
        if invalid:
            return _result(True, f'Парсер контрактов: несбалансированные скобки, строка {invalid.line}.')
        return _result(False, 'Парсер контрактов не обнаружил несбалансированных скобок.')

    if not contracts._eligible(file, ()):
        return _result(None, 'Файл вне области анализатора контрактов.')
    lines = text.splitlines()
    if line > len(lines) or not lines[line - 1].strip():
        return _result(None, 'В исходнике больше нет указанной строки.')
    sites = contracts._extract(file, text)
    if any(s.role == 'invalid' for s in sites):
        return _result(None, 'Неполный разбор файла; результат по контракту ненадёжен.')
    target = case['symbol']
    hits = [s for s in sites if s.line == line and s.role not in ('client', 'candidate')
            and (not target or target in (s.name, f'{s.method} {s.name}'))]
    if not hits and not (target and target in lines[line - 1] or '(' in lines[line - 1]):
        return _result(None, 'Место вызова контракта не удалось подтвердить в исходнике.')
    if len(hits) > 1:
        return _result(None, 'Несколько контрактов в одной строке; уточните symbol.')
    found = bool(hits)
    return _result(found == (case['category'] == 'false_positive'),
                   'Парсер выделил контракт в указанной строке.' if found else
                   'Парсер не выделил контракт в указанной строке.')


def _nodes(graph, case):
    from . import nav
    params, predicates = {}, []
    for field, key in (('source_file', 'file'), ('id', 'node_id')):
        if case[key]:
            params[key] = case[key]
            predicates.append(f'n.{field} = ${key}')
    if case['symbol']:
        name = nav._bare(case['symbol'])
        predicates.append('n.label IN $labels')
        params['labels'] = [name, name + '()', '.' + name, '.' + name + '()']
    query = 'MATCH (n:Entity) WHERE ' + ' AND '.join(predicates) + ' RETURN n.id, n.source_file, n.file_type LIMIT 2'
    return graph.query(query, params=params).result_set


class _Replay:
    def __init__(self, host, port):
        self.endpoint = host, port
        self.registry = common.load_registry()
        self.snapshots = {}

    @cached_property
    def db(self):
        return common.connect(*self.endpoint)

    @cached_property
    def model(self):
        from . import search
        cfg = common.load_config()
        if not cfg:
            raise ValueError('Нет модели')
        return search.get_embedder(cfg), cfg

    def check(self, case):
        from . import _archives, sources
        name, file = case['project'], case['file']
        path = self.registry.get(name)
        if not _archives.valid_root(path) or not Path(path).is_dir() or not common.source_path(path, '.'):
            return _result(None, 'Рабочий каталог проекта недоступен или не зарегистрирован.')
        root = Path(path)
        text = _source(root, file) if file else None
        if file and (text is None or not text.strip()):
            return _result(None, 'Исходник недоступен, пуст или небезопасен для чтения.')
        if case['category'] == 'parse_error' or (case['tool'] in _CONTRACTS and case['category'] != 'stale_index'):
            return _parse(case, text)
        if name not in self.snapshots:
            self.snapshots[name] = common.graph_freshness(name, root)
        snapshot = self.snapshots[name]
        meta = snapshot.get('graph') or {}
        if snapshot['state'] == 'unknown' or meta.get('root', path) != path:
            return _result(None, 'Свежесть графа для этого рабочего дерева неизвестна.')
        obsolete = meta.get('index_version', sources.INDEX_VERSION) != sources.INDEX_VERSION
        stale = obsolete or common.is_stale(snapshot)
        if file and not sources.indexed(file, common.load_ignore_patterns(root)):
            return _result(None, 'Файл вне области индексации проекта.')
        changed = file and file in (snapshot.get('changed') or ())
        if case['category'] == 'stale_index':
            if file and not obsolete:
                if stale and snapshot.get('changed') is None:
                    return _result(None, 'Нет данных об изменениях конкретного файла.')
                stale = bool(changed)
            return _result(stale, 'Индекс отстаёт от исходников.' if stale else 'Индекс актуален.')
        if stale or changed:
            return _result(None, 'Индекс устарел; перед проверкой выдачи обновите граф.')
        if self.endpoint[0] not in ('localhost', '127.0.0.1', '::1'):
            return _result(None, 'Повтор запроса разрешён только с локальным графом.')
        if name not in self.db.connection.execute_command('GRAPH.LIST'):
            return _result(None, 'Граф проекта не загружен.')
        return self._rank(self.db.select_graph(name), root, case, text, meta)

    def _rank(self, graph, root, case, text, meta):
        from . import decls, discovery, nav, offline, search
        name, symbol = case['project'], nav._bare(case['symbol'])
        nodes = _nodes(graph, case)
        if not case['file'] and len(nodes) != 1:
            return _result(None, 'Не удалось однозначно определить исходник в графе; укажите файл.')
        file = case['file'] or nodes[0][1]
        if text is None:
            text = _source(root, file)
        if not text:
            return _result(None, 'Не удалось подтвердить исходник ожидаемого узла.')
        if symbol:
            if file.endswith('.py'):
                try:
                    tree = ast.parse(text)
                except SyntaxError:
                    return _result(None, 'Объявление не проверено из-за ошибки разбора Python.')
                declared = any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                               and n.name == symbol for n in ast.walk(tree))
            else:
                declared = any(n == symbol for n, _ in decls.declarations(file, text))
            if not declared:
                return _result(None, 'Не удалось подтвердить объявление ожидаемого символа.')
        if case['node_id'] and not nodes:
            return _result(None, 'В графе нет node_id, соответствующего указанной цели.')
        if case['tool'] == 'grafit_explain':
            node = nav.resolve_node(graph, f'{file}:{symbol}')
            found = bool(node and node['match'] == 'exact' and nav._bare(node['label']) == symbol
                         and (not case['node_id'] or node['id'] == case['node_id']))
            return _result(not found, 'Найдено точное объявление.' if found else
                           'Объявление есть в исходнике, но не найдено по точному имени.', indexed=bool(nodes))
        unwanted = case['category'] == 'false_positive'
        if not nodes:
            if unwanted:
                return _result(None, 'Узел отсутствует в графе; исключение из выдачи не проверено.',
                               indexed=False, rank=None)
            return _result(True, 'Исходник подтверждён, ожидаемого узла в актуальном графе нет.',
                           indexed=False, rank=None)
        common.use_layers(name)
        # Для нежелательного результата выход из области поиска может быть самим исправлением.
        if not unwanted and not any(common.kind_matches(file, node[2], case['kind']) for node in nodes):
            return _result(None, 'Файл не входит в выбранную область поиска.')
        model, cfg = self.model
        common.check_vectors(name, cfg, meta)
        depth = max(20, case['rank'])
        # Изоляция offline не должна включать отсутствующий реранкер в обычном профиле.
        rerank = 'auto' if cfg.get('search', {}).get('reranker') or offline.has_reranker() else 'off'
        result = discovery.lookup(graph, name, case['question'], kind=case['kind'], k=depth, offset=0,
                                  embed=lambda q: search.embed_query(model, cfg, q), freshness=None,
                                  config=cfg, endpoint=self.endpoint, use_feedback=False, rerank=rerank)
        if result.get('strategy', {}).get('reranker') == 'unavailable':
            return _result(None, 'Реранкер недоступен; порядок результатов несопоставим.')
        rows = () if search.result_quality(result) == 'none' else result['rows'][:depth]
        rank = next((i for i, row in enumerate(rows, 1) if row[3] == file
                     and (not symbol or nav._bare(row[1]) == symbol)
                     and (not case['node_id'] or row[0] == case['node_id'])), None)
        position = f'позиция {rank}' if rank else f'нет среди первых {depth}'
        if unwanted:
            limit = case['rank']
            if not rows or (rank is None and len(rows) < limit and result.get('more')):
                return _result(None, 'Выдача пуста или неполна; исключение результата не подтверждено.',
                               indexed=True, rank=None)
            return _result(rank is not None and rank <= limit,
                           f'Проверено только присутствие в топ-{limit}: {position}. '
                           'Смысловая релевантность не оценивалась.', indexed=True, rank=rank)
        return _result(not rank or rank > case['rank'],
                       f"Исходник и узел подтверждены; {position}, ожидается топ-{case['rank']}.",
                       indexed=True, rank=rank)


def _worker():
    from redis.exceptions import RedisError
    host, port, cases = json.load(sys.stdin)
    replay = _Replay(host, port)
    with deadline.limit(_BUDGET_MS):
        for case in cases:
            try:
                deadline.remaining()
            except TimeoutError:
                break
            try:
                result = replay.check(case)
            except TimeoutError:
                result = _result(None, 'Исчерпан бюджет проверки.')
            except (OSError, ValueError, RuntimeError, ImportError, RedisError):
                result = _result(None, 'Ошибка чтения, анализа или локального сервиса. Проверьте grafit doctor.')
            print(json.dumps(result), flush=True)


def _batch(cases, host, port):
    # Изолируем offline и таймаут (включая регулярки, git и загрузку модели) от процесса MCP.
    # Селекторы передаются только через pipe, не через argv, журналы или временные файлы.
    args = [sys.executable, '-I', '-B', '-c', 'import sys; sys.path.insert(0, sys.argv[1]); '
            'from grafit.feedback_replay import _worker; _worker()', str(Path(__file__).resolve().parents[1])]
    env = dict(os.environ, GRAFIT_HOME=str(common.HOME.absolute()), GRAFIT_OFFLINE='1', GRAFIT_QUERY_CACHE='0',
               HF_HUB_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1', TRANSFORMERS_OFFLINE='1',
               GIT_OPTIONAL_LOCKS='0', GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='core.fsmonitor', GIT_CONFIG_VALUE_0='false')
    data = json.dumps([host, port, [{k: c[k] for k in _SELECTORS} for c in cases]]).encode()
    try:
        process = subprocess.run(args, input=data, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 timeout=_BUDGET_MS / 1000 + 1)
        output = process.stdout
        error = ('Не удалось завершить изолированную проверку.' if process.returncode
                 else 'Исчерпан бюджет проверки.')
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or b''
        error = 'Исчерпан бюджет проверки.'
    results = [json.loads(line) for line in output.split(b'\n')[:-1]]
    if len(results) < len(cases):
        results.append(_result(None, error))
    return results


def _previous(case):
    return next((h for h in reversed(case['history']) if h['status'] != 'unverified'), case)


def _older(version):
    return (bool(re.fullmatch(r'\d+\.\d+\.\d+', version)) and
            tuple(map(int, version.split('.'))) < tuple(map(int, __version__.split('.'))))


def _status(previous, reproduced):
    if reproduced is None:
        return 'unverified'
    if reproduced:
        return 'regression' if previous['status'] in ('fixed', 'regression') else 'confirmed'
    if previous['status'] == 'fixed' or (previous['status'] in _BASELINES and _older(previous['version'])):
        return 'fixed'
    return 'not_reproduced'


def verify(project='', issue_id='', *, upgrade=False, limit=30, host=None, port=None):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit: 1…100')
    cases = feedback.cases(project, issue_id) if feedback.enabled() else []
    cases = [c for c in cases if c['status'] != 'closed' and c['category'] != 'success' and
             (not upgrade or (not _manual(c) and _older(_previous(c)['version'])))]
    # Повторные вызовы добирают ещё не проверенные случаи, а не один и тот же префикс.
    cases.sort(key=lambda c: (bool(c['history'] and c['history'][-1]['version'] == __version__),
                              bool(_manual(c)), _previous(c)['status'] not in _BASELINES,
                              c['history'][-1]['ts'] if c['history'] else ''))
    selected = sorted(cases[:limit], key=lambda c: bool(_manual(c)))
    runnable = [c for c in selected if not _manual(c)]
    observations = _batch(runnable, host or os.getenv('GRAFIT_HOST', 'localhost'),
                          port or int(os.getenv('GRAFIT_PORT', '6399'))) if runnable else []
    if len(observations) == len(runnable):
        observations.extend(_result(None, _manual(c)) for c in selected[len(runnable):])
    results = []
    for case, observation in zip(selected, observations):
        previous = _previous(case)
        status = _status(previous, observation.pop('reproduced'))
        checked = feedback.record_check(case['id'], case['project'], status, observation.pop('reason'),
                                        version=__version__, expected_seq=case['seq'])
        if checked is not None:
            results.append(dict(checked, previous_version=previous['version'], previous_status=previous['status'],
                                **observation))
    counts = Counter(row['status'] for row in results)
    return dict(version=__version__, checked=len(results), results=results, remaining=len(cases) - len(observations),
                superseded=len(observations) - len(results),
                confirmed=counts['confirmed'], fixed=counts['fixed'], regressions=counts['regression'],
                unverified=counts['unverified'], not_reproduced=counts['not_reproduced'])
