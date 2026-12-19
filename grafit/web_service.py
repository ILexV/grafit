"""Workspace-scoped HTTP operations. Only local UI can change host settings."""
from __future__ import annotations

from collections import Counter
from functools import cached_property, lru_cache
import hashlib
import json
from pathlib import Path
import re
from threading import Lock
import time

from . import common, contracts, pipeline

_INDEX_FIELDS = ('nodes', 'edges', 'short', 'built_at', 'model')


def _roots(projects):
    registry = common.load_registry()
    if not isinstance(projects, list) or not projects:
        raise ValueError('Укажи непустой список проектов Grafit')
    result = {}
    for name in projects:
        if not isinstance(name, str) or name not in registry or name != common.graph_name(name) or name in result:
            raise ValueError('Нужны уникальные зарегистрированные имена графов')
        path = Path(registry[name])
        if (not path.is_absolute() or not path.is_dir() or path.resolve() != path or
                path in (Path.home(), Path(path.anchor)) or common.is_sensitive(str(path))):
            raise ValueError(f'Недопустимый корень проекта {name}')
        result[name] = path
    return result


@lru_cache(maxsize=1)
def _models():
    from fastembed import TextEmbedding
    return sorted({m['model'] for m in TextEmbedding.list_supported_models()})


def _resources():
    from . import hardware
    import psutil
    ram = psutil.virtual_memory()
    return {'cpu': psutil.cpu_percent(interval=0.05), 'ram_percent': ram.percent,
            'ram_used_mb': (ram.total - ram.available) >> 20, 'ram_total_mb': ram.total >> 20,
            'gpu': hardware.gpu_metrics()}


def _granted_graphs(roots, *, required):
    from . import mcp_server, workspace
    # HTTP grants name specific graphs. An alias at the same path is not a substitute.
    granted = workspace.Roots(adapter={})
    granted.update(roots)
    granted.preferred = {name: name for name in roots}
    return mcp_server._workspace_graphs(granted, required=required)


def _quality_index(name, root):
    """Compare with the granted working tree; a DB outage must not hide local diagnostics."""
    from redis.exceptions import RedisError
    from . import insights, inventory
    fresh = common.graph_freshness(name, root)
    meta = fresh.get('graph') or {}
    index = {k: meta.get(k) for k in _INDEX_FIELDS}
    index.update(state=fresh['state'], reason=fresh.get('reason'), stale=common.is_stale(fresh),
                 behind=fresh.get('behind'), coverage=None, **inventory.drift(fresh, root))
    try:
        graph = _granted_graphs({name: root}, required=False).get(name)
        if graph is None:
            return {**index, 'availability': 'missing'}
        rows = common.query_all(graph, "MATCH (n:Entity) WHERE n.file_type = 'code' "
                                "RETURN DISTINCT n.source_file AS sf", 'sf')
    except (RedisError, OSError, ValueError):
        return {**index, 'availability': 'unavailable'}
    coverage = insights._file_coverage(root, {sf for sf, in rows if insights._visible(sf)})
    if coverage:
        index['coverage'] = {k: coverage[k] for k in ('expected', 'indexed', 'missing', 'percent', 'scope')}
    return {**index, 'availability': 'loaded'}


_SIGNAL_LABELS = {
    'reformulation': 'Переформулировка запроса', 'repeated_reformulation': 'Серия переформулировок',
    'prod_to_all': 'Расширение поиска с основного кода на все файлы',
    'empty_then_exact': 'Поиск по имени после пустой выдачи', 'repeated_pagination': 'Частые переходы по страницам',
    'repeated_context': 'Повторный запрос контекста', 'slow': 'Медленный вызов',
    'budget_exceeded': 'Превышен бюджет проверки', 'reuse': 'Новый вызов найденной функции',
    'reuse_inferred': 'Возможное переиспользование кода',
}
_FEEDBACK_ERRORS = {
    'file_missing': 'Файл не найден', 'graph_not_loaded': 'Граф не загружен',
    'graph_unavailable': 'Граф недоступен', 'incompatible_vectors': 'Несовместимые векторы',
    'embedding_failed': 'Ошибка векторизации', 'graph_query_failed': 'Ошибка запроса к графу',
    'git_comparison_failed': 'Ошибка сравнения Git', 'project_scan_failed': 'Ошибка сканирования проекта',
}


def _signal_label(signal):
    from . import telemetry
    if signal.startswith('parser_partial_'):
        ext = signal.removeprefix('parser_partial_')
        return 'Неполный разбор: ' + ('другие файлы' if ext == 'other' else ext)
    if signal.startswith(('error_', 'cross_project_error_')):
        code = signal.partition('error_')[2]
        prefix = 'В нескольких проектах: ' if signal.startswith('cross_project_') else ''
        return prefix + telemetry._REASONS.get(code, _FEEDBACK_ERRORS.get(code, code))
    return _SIGNAL_LABELS.get(signal, signal)


class Workspace:
    def __init__(self, name, projects):
        if not isinstance(name, str) or not re.fullmatch(r'[\w.-]{1,80}', name):
            raise ValueError('Некорректное имя рабочего пространства')
        self.name = name
        self.roots = _roots(projects)
        self._lock = Lock()
        self._last_poll = 0
        self._preview = {}

    @cached_property
    def registry(self):
        from .coordination import Registry
        key = json.dumps([self.name, sorted((k, str(p)) for k, p in self.roots.items())]).encode()
        folder = common.HOME / 'workspaces'
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        return Registry(folder / (hashlib.sha256(key).hexdigest() + '.sqlite'), self.roots)

    def validate(self):
        # Refuse changes to the operator's grant until the server is restarted.
        registry, meta = common.load_registry(), common.load_meta()
        for name, path in self.roots.items():
            built = meta.get(name) or {}
            if (registry.get(name) != str(path) or path.resolve() != path or
                    (built.get('root') and built['root'] != str(path))):
                raise PermissionError('Изменился корень проекта')

    def poll(self):
        with self._lock:
            if time.monotonic() - self._last_poll >= 2:
                self.validate()
                self.registry.poll()
                self._last_poll = time.monotonic()

    def status(self, admin):
        cfg = common.load_config() or {}
        meta = common.load_meta()
        projects = [{'name': name, **{k: meta.get(name, {}).get(k) for k in _INDEX_FIELDS}}
                    for name in self.roots]
        data = {'workspace': self.name, 'projects': projects,
                'indexing': [{k: v for k, v in item.items() if k in
                              ('project', 'state', 'done', 'total', 'speed', 'eta', 'stage')}
                             for item in pipeline.progress() if item['project'] in self.roots]}
        if admin:
            data.update(resources=_resources(), model=cfg.get('model', ''), models=_models(),
                        chosen_model=cfg.get('chosen_model') or cfg.get('model', ''), paused=pipeline.is_paused())
        return data

    def project_map(self):
        edges = Counter((r['source']['project'], r['target']['project'], r['relation'])
                        for r in contracts.links(self.roots) if r['source']['project'] != r['target']['project'])
        return {'nodes': [{'name': name} for name in self.roots],
                'edges': [{'source': a, 'target': b, 'label': label, 'count': count}
                          for (a, b, label), count in sorted(edges.items())]}

    def settings(self, route, body):
        if route == 'pause':
            if not isinstance(body.get('paused'), bool):
                raise ValueError('paused: boolean')
            pipeline.set_paused(body['paused'])
            return {'paused': pipeline.is_paused()}
        apply = body.get('apply', False)
        instructions = body.get('instructions', True)
        if not isinstance(apply, bool) or not isinstance(instructions, bool):
            raise ValueError('apply и instructions: boolean')
        if route == 'configure':
            from . import installer
            project, client = body.get('project'), body.get('client')
            if project not in self.roots or client not in ('claude', 'omp', 'opencode', 'codex'):
                raise ValueError('Выбери доступный проект и клиент')
            include = body.get('include')
            if include is not None and (not instructions or not isinstance(include, bool)):
                raise ValueError('include: boolean при обновлении инструкций')
            def run(commit):
                plan = installer.configure(self.roots[project], client, apply=commit,
                                           instructions=instructions, include=include)
                plan.pop('root', None)
                return plan
            key = route, project, client, instructions, include
        else:
            model = body.get('model')
            if model not in _models():
                raise ValueError('Модель не поддерживается установленным fastembed')
            def run(commit):
                if commit:
                    common.update_config(chosen_model=model)
                return {'message': f'{model}: для смены модели нужно заново проиндексировать все проекты. '
                                   'Запусти grafit refresh --all-stale. Активные векторы не изменены.'}
            key = route, model
        with self._lock:
            preview = run(False)
            if preview.get('blocked'):
                # Never authorize or enqueue a blocked plan from the web UI, even on a stale apply.
                self._preview.pop(key, None)
                return preview
            fingerprint = hashlib.sha256(json.dumps(preview, sort_keys=True).encode()).digest()
            if not apply:
                self._preview[key] = fingerprint, time.monotonic()
                return preview
            prior, ts = self._preview.pop(key, (None, 0))
            if prior != fingerprint or time.monotonic() - ts > 300:
                raise ValueError('Обнови предпросмотр перед применением')
            return run(True)

    def _feedback(self, data):
        from . import feedback
        name = data.get('project', '')
        if not isinstance(name, str) or (name and name not in self.roots) or 'projects' in data:
            raise PermissionError
        view = data.get('view', 'issues')
        if view not in ('issues', 'tasks'):
            raise ValueError('Неизвестный вид отчёта')
        fields = ('agent', 'version') if view == 'tasks' else ('agent', 'version', 'category', 'status')
        if data.keys() - {'project', 'days', 'offset', 'limit', 'view', *fields}:
            raise ValueError('Неизвестный фильтр')
        filters = {key: data[key] for key in fields if key in data}
        days, offset, limit = data.get('days', 0), data.get('offset', 0), data.get('limit', 20)
        if (not all(isinstance(v, str) for v in filters.values())
                or not all(type(v) is int for v in (days, offset, limit))
                or days < 0 or offset < 0 or not 1 <= limit <= 50):
            raise ValueError('Некорректный фильтр или страница')
        # An empty project means this workspace, never the whole machine's feedback store.
        scope = [name] if name else list(self.roots)
        if view == 'tasks':
            return feedback.tasks(scope, days=days, offset=offset, limit=limit, **filters)
        summary = feedback.summary(scope, days=days, **filters)
        return {'enabled': feedback.enabled(), 'offset': offset, 'limit': limit, 'summary': summary,
                'signal_labels': {key: _signal_label(key) for key in summary['implicit']},
                **feedback.issues(scope, days=days, offset=offset, limit=limit, **filters)}

    def dispatch(self, method, route, data, role):
        self.validate()
        if method == 'GET':
            if route == 'status':
                return self.status(role == 'local')
            if route == 'map':
                return self.project_map()
            if route == 'tasks':
                self.poll()
                return self.registry.snapshot()
        elif route == 'tasks':
            if role not in ('local', 'write'):
                raise PermissionError
            if method == 'DELETE':
                return self.registry.remove(data['id'])
            if data.get('project') not in self.roots:
                raise PermissionError
            return self.registry.upsert(data)
        elif method == 'POST':
            if route in ('pause', 'model', 'configure', 'quality', 'feedback'):
                if role != 'local':
                    raise PermissionError
                if route == 'feedback':
                    return self._feedback(data)
                if route == 'quality':
                    from . import analytics, readiness
                    name = data.get('project')
                    if not isinstance(name, str) or name not in self.roots or data.keys() != {'project'}:
                        raise PermissionError
                    root = self.roots[name]
                    access = readiness.role_access(root)
                    summary = analytics.dashboard([name], access=access)
                    fields = ('calls', 'errors', 'errors_by_tool', 'error_reasons', 'latency',
                              'degradation', 'degraded', 'usefulness', 'window_bytes', 'logging')
                    return {'project': name, 'metrics': {k: summary[k] for k in fields},
                            'roles': readiness.role_summary(root, access=access), 'index': _quality_index(name, root)}
                return self.settings(route, data)
            return self.analysis(route, data)
        raise LookupError

    def analysis(self, route, data):
        from . import mcp_server as m
        name = data.pop('project', None)
        if not isinstance(name, str) or name not in self.roots:
            raise PermissionError
        names = data.pop('projects', [])
        if not isinstance(names, list) or len(names) > 8 or not all(isinstance(n, str) and n in self.roots for n in names):
            raise PermissionError
        if names and route not in ('flow', 'architecture', 'contracts', 'search', 'orchestrate'):
            raise ValueError('Укажи только project')
        roots = {n: self.roots[n] for n in [name, *names]}
        if len(roots) > 8:
            raise ValueError('До 8 проектов за запрос')
        if route == 'orchestrate':
            from . import orchestration
            if not isinstance(data.get('offline', False), bool):
                raise ValueError('offline: boolean')
            graphs = {} if data.get('offline') else _granted_graphs(roots, required=False)
            return orchestration.analyze(roots, graphs, data['tasks'], architecture=data.get('architecture'),
                                         limit=data.get('limit', 30))
        if route == 'flow':
            from . import flow
            source = data['source']
            if not isinstance(source, str) or not isinstance(data.get('reverse', False), bool):
                raise ValueError('source: str, reverse: boolean')
            graphs = {} if source.startswith('field:') else _granted_graphs(roots, required=True)
            return flow.trace(graphs, roots, name, source, reverse=data.get('reverse', False),
                              hops=data.get('hops', 4), limit=data.get('limit', 60))
        if route == 'architecture':
            from . import architecture_checks
            return architecture_checks.analyze(roots, query=data.get('query', ''), kinds=data.get('kinds'),
                                               limit=data.get('limit', 100), offset=data.get('offset', 0))
        if route == 'contracts':
            rows = contracts.links(roots, data.get('query', ''))
            return {'total': len(rows), **m.reports.page(rows, data.get('offset', 0), data.get('limit', 50))}
        # Narrow HTTP interface, not arbitrary MCP dispatch. No paths to specs, files or settings.
        handlers = {'search': (m.grafit_search, 'question offset k kind exclude rewrite language'),
                    'dupes': (m.grafit_dupes, 'kind threshold offset limit pairs'),
                    'review': (m.grafit_review_diff, 'base head offset limit mode'),
                    'health': (m.grafit_health, ''), 'impact': (m.grafit_impact, 'symbol max_hops offset limit'),
                    'tests': (m.grafit_tests, 'symbol max_hops'), 'risk': (m.grafit_risk, 'symbol'),
                    'plan': (m.grafit_change_plan, 'question k')}
        if route not in handlers:
            raise LookupError
        handler, keys = handlers[route]
        if data.keys() - set(keys.split()):
            raise ValueError('Неизвестные аргументы')
        if route == 'search':
            data.update(snippet=True, neighbors=0, output='json')
        if route in ('impact', 'tests') and not 1 <= data.get('max_hops', 2) <= 6:
            raise ValueError('max_hops: 1…6')
        if route == 'dupes' and not 0 <= data.get('threshold', 0.06) <= 1:
            raise ValueError('threshold: [0, 1]')
        if route == 'review' and 'mode' not in data and data.get('head'):
            data['mode'] = 'range'
        if route in ('dupes', 'impact', 'tests'):
            data['output'] = 'json'
        if len(roots) > 1:
            data['projects'] = list(roots)
        else:
            data['project'] = name
        out = m._validated(handler)(**data)
        return json.loads(out) if isinstance(out, str) else out
