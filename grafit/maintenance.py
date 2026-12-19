"""Read-only diagnostics and explicit, preview-first maintenance commands."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import zipfile
from importlib import metadata
from pathlib import Path
from urllib.parse import urlsplit

from . import _archives, _clients, _lifecycle, common, incremental, sources


def _errors():
    errors = (OSError, ValueError, TypeError, KeyError, ImportError, RuntimeError,
              subprocess.SubprocessError, zipfile.BadZipFile)
    try:
        from redis.exceptions import RedisError
    except ImportError:
        return errors
    return errors + (RedisError,)


def _object(path, problems):
    if path.is_symlink() or path.exists() and not path.is_file():
        raise ValueError(f'{path.name}: нужен обычный файл')
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_bytes())
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    problems.append(path.name)
    return {}


def _dimension(value):
    return type(value) is int and 0 < value <= 65536


def _model(value):
    return isinstance(value, str) and bool(value.strip())


def _url(value):
    if not isinstance(value, str):
        return False
    try:
        uri = urlsplit(value)
        return bool(uri.scheme in ('http', 'https') and uri.hostname and not uri.username
                    and not uri.password and not uri.query and not uri.fragment and uri.port != 0)
    except ValueError:
        return False


def _state():
    """Recover either side of the registry ↔ metadata relation, without following a new root."""
    problems = []
    reg = _object(common.REGISTRY_PATH, problems)
    meta = _object(common.META_PATH, problems)
    cfg = _object(common.CONFIG_PATH, problems)
    files = {p: data for p, data in ((common.CONFIG_PATH, cfg), (common.REGISTRY_PATH, reg),
                                    (common.META_PATH, meta)) if p.name in problems}
    for name in reg.keys() | meta.keys():
        if name != common.sanitize(name):
            raise ValueError('Недопустимое имя графа в реестре или метаданных')
        if name in meta and not isinstance(meta[name], dict):
            del meta[name]
            files[common.META_PATH] = meta
        entry = meta.get(name, {})
        root = entry.get('root')
        if not _archives.valid_root(reg.get(name)):
            if not _archives.valid_root(root):
                raise ValueError(f'{name}: нельзя определить корень проекта')
            reg[name] = root
            files[common.REGISTRY_PATH] = reg
        if root and root != reg[name]:
            raise ValueError(f'{name}: конфликт путей в projects.json и meta.json')
    if 'embed_url' in cfg and not _url(cfg['embed_url']):
        cfg.pop('embed_url')
        files[common.CONFIG_PATH] = cfg
    if reg or cfg or common.CONFIG_PATH in files:
        if not _model(cfg.get('model')):
            models = {e['model'] for e in meta.values() if _model(e.get('model'))}
            if len(models) > 1:
                raise ValueError('В графах разные модели; укажите model в config.json')
            from . import cli
            cfg['model'] = next(iter(models), cli.DEFAULT_EMBED_MODEL)
            files[common.CONFIG_PATH] = cfg
        model = cfg['model']
        dims = {e['dim'] for e in meta.values() if e.get('model') == model and _dimension(e.get('dim'))}
        if not _dimension(cfg.get('dim')) or (len(dims) == 1 and cfg['dim'] not in dims):
            if len(dims) == 1:
                cfg['dim'] = next(iter(dims))
            else:
                from fastembed import TextEmbedding
                supported = TextEmbedding.list_supported_models()
                cfg['dim'] = next((x['dim'] for x in supported if x['model'] == model), None)
                if not _dimension(cfg['dim']):
                    raise ValueError('Не удалось определить размерность модели')
            files[common.CONFIG_PATH] = cfg
        is_e5 = 'e5' in model.lower()
        if cfg.get('is_e5') is not is_e5:
            cfg['is_e5'] = is_e5
            files[common.CONFIG_PATH] = cfg
    return reg, meta, cfg, files


def _migration(entry, cfg):
    from . import cli
    version = entry.get('index_version', 0)
    if type(version) is int and version > sources.INDEX_VERSION:
        raise ValueError('Индекс создан более новой версией Grafit')
    return (version != sources.INDEX_VERSION or entry.get('model') != cfg.get('model') or
            entry.get('dim') != cfg.get('dim') or cfg.get('fastembed', cli.PINNED_FASTEMBED) != cli.PINNED_FASTEMBED)


def _problem(db, live, name, entry, cfg):
    if name not in live:
        return 'граф отсутствует'
    if _migration(entry, cfg):
        return 'требуется миграция'
    if not sources.manifest(name, entry):
        return 'нет актуального снимка исходников'
    graph = db.select_graph(name)
    revision = entry.get('graph_revision')
    if revision and not incremental.current(graph, revision):
        return 'не совпадает ревизия'
    for key, match in (('nodes', '(n:Entity)'), ('edges', '()-[n:LINK]->()')):
        count = graph.ro_query(f'MATCH {match} RETURN count(n)').result_set[0][0]
        if count != entry.get(key) or key == 'nodes' and not count:
            return f'не совпадает {key}'
    # A graph with intact data can still be missing an index.
    vector = graph.ro_query('MATCH (n:Entity) RETURN n.embedding LIMIT 1').result_set[0][0]
    if vector is None or len(vector) != cfg.get('dim'):
        return 'неверный размер вектора'
    from redis.exceptions import ResponseError
    try:
        graph.ro_query("CALL db.idx.fulltext.queryNodes('Entity','grafitdiagnostic') YIELD node RETURN node.id LIMIT 1")
        if not graph.ro_query("CALL db.idx.vector.queryNodes('Entity','embedding',1,vecf32($q)) "
                              'YIELD node RETURN node.id', params={'q': list(vector)}).result_set:
            return 'пустой векторный индекс'
    except ResponseError:
        return 'недоступен полнотекстовый или векторный индекс'
    return ''


def doctor(args):
    from . import _mcp_runtime, cli, installer, native, offline
    checks = []

    def report(component, status, message):
        checks.append(dict(component=component, status=status, message=message))

    report('python', 'ok' if (3, 10) <= sys.version_info[:2] < (3, 14) else 'error', sys.version.split()[0])
    for package in ('grafit-mcp', 'mcp', 'falkordb', 'fastembed', 'numpy', 'psutil'):
        try:
            version = metadata.version(package)
            compatible = package != 'fastembed' or version == cli.PINNED_FASTEMBED
            report(package, 'ok' if compatible else 'error', version)
        except metadata.PackageNotFoundError:
            report(package, 'error', 'не установлен')
    for command in ('grafit', 'grafit-mcp', 'graphify', 'git'):
        path = shutil.which(command)
        report('bin:' + command, 'ok' if path else 'warning', path or 'нет в PATH')
    report('mcp-runtime', *_mcp_runtime.check())
    try:
        reg, meta, cfg, files = _state()
        report('config', 'error' if files else 'ok', 'grafit repair: ' + ', '.join(p.name for p in files)
               if files else 'JSON корректен')
    except _errors() as exc:
        reg, meta, cfg = {}, {}, {}
        report('config', 'error', f'{type(exc).__name__}: проверьте config.json, projects.json, meta.json')
    try:
        stack = _lifecycle.containers()
        report('docker', 'ok' if shutil.which('docker') else 'warning',
               ', '.join(stack) or 'нет контейнеров Grafit; можно использовать native')
        for key, item in stack.items():
            report('docker:' + key, 'ok' if item['running'] else 'warning',
                   item['image'] + (' запущен' if item['running'] else ' остановлен'))
    except _errors():
        report('docker', 'warning', 'Docker недоступен')
    try:
        running = [key for key, item in native.status().items() if item['running']]
        report('native', 'ok', ', '.join(running) or 'не запущен')
    except _errors():
        report('native', 'error', 'не читается состояние процессов')
    try:
        url = offline.service_url(os.getenv('GRAFIT_EMBED_URL') or cfg.get('embed_url'))
        model = cfg.get('model') or cli.DEFAULT_EMBED_MODEL
        if url:
            health = common._probe_embed(url) if _url(url) else None
            ok = (isinstance(health, dict) and health.get('status') == 'ok' and health.get('model') == model
                  and health.get('dim') == cfg.get('dim', health.get('dim')) and
                  health.get('fastembed') == cfg.get('fastembed', cli.PINNED_FASTEMBED))
            report('model', 'ok' if ok else 'error', model if ok else 'сервис недоступен или несовместим с индексом')
        else:
            from fastembed import TextEmbedding
            info = next((x for x in TextEmbedding.list_supported_models() if x['model'] == model), {})
            ok = (bool(info) and info.get('dim') == cfg.get('dim', info.get('dim')) and
                  cfg.get('fastembed', cli.PINNED_FASTEMBED) == cli.PINNED_FASTEMBED and
                  (not offline.enabled() or offline.prepared_model() == model))
            report('model', 'ok' if ok else 'error', model + (' · offline' if offline.enabled() else ' · локальная, без загрузки весов'))
    except _errors():
        report('model', 'error', 'не удалось проверить модель')
    for root in _lifecycle.roots(reg) or [Path.cwd()]:
        active = []
        for client in _clients.FILES:
            try:
                if installer.unconfigure(root, client, apply=False)['configured']:
                    active.append(client)
            except _errors():
                report(f'mcp:{root.name}:{client}', 'error', 'повреждена конфигурация клиента')
        report('mcp:' + root.name, 'ok' if active else 'warning', ', '.join(active) or 'не настроен')
        try:
            rules = installer.instruction_status(root)
            status = rules['status']
            level = 'ok' if status == 'current' else 'error' if status == 'incompatible' else 'warning'
            report('instructions:' + root.name, level, '; '.join(rules['problems']) or
                   f"{status} · MCP {rules['mcp_version']}")
        except _errors():
            report('instructions:' + root.name, 'error', 'не удалось проверить инструкции')
    try:
        db = common.connect(args.host, args.port)
        live = _archives.live_graphs(db)
        report('graphs', 'ok', f'графов в БД: {len(live)}, в реестре: {len(reg)}')
    except _errors():
        db, live = None, set()
        report('graphs', 'error', 'FalkorDB недоступна: grafit up или grafit native start')
    missing = {name for name, root in reg.items() if not Path(root).is_dir()}
    foreign = live - reg.keys()
    if missing or foreign:
        report('orphans', 'warning', f'Недоступны каталоги: {len(missing)}, без регистрации: {len(foreign)}. '
               'grafit list --orphan; план очистки: grafit auto-cleanup')
    for name, root in reg.items():
        if name in missing:
            continue
        entry = meta.get(name, {})
        try:
            _archives.check_endpoint(entry, args)
            problem = _problem(db, live, name, entry, cfg) if db else 'БД недоступна'
            if problem:
                report('graph:' + name, 'error', problem)
            else:
                fresh = common.graph_freshness(name, Path(root))
                report('graph:' + name, 'warning' if common.is_stale(fresh) else 'ok', fresh['state'])
        except _errors():
            report('graph:' + name, 'error', 'ошибка проверки адреса или индекса')
    ok = all(c['status'] != 'error' for c in checks)
    if args.json:
        print(json.dumps(dict(ok=ok, checks=checks), ensure_ascii=False))
    else:
        for check in checks:
            print('{status:7} {component}: {message}'.format(**check))
    if not ok:
        raise SystemExit(1)


def _rebuild(name, root, entry, args, *, no_cache):
    from . import refresh
    if not root.is_dir() or common.project_root(root) != root:
        raise ValueError(f'{name}: нужен зарегистрированный локальный корень проекта')
    if common.source_path(root, 'graphify-out/graph.json') is None:
        raise ValueError(f'{name}: недопустимый путь graphify-out')

    def prepare():
        snapshot = sources.capture(name, root, common.load_ignore_patterns(root), meta={})
        if (args.cmd == 'repair' or snapshot.sha != entry.get('source_sha') or
                not (root / 'graphify-out/graph.json').is_file()):
            if not refresh.graphify_update(root, force=True):
                raise RuntimeError(f'{name}: ошибка graphify; старый граф сохранён')
        return snapshot

    if not refresh.load_coalesced(name, prepare=prepare, project=str(root), host=args.host, port=args.port,
                                  force=True, no_cache=no_cache, no_snippets=bool(entry.get('no_snippets'))):
        raise RuntimeError(f'{name}: идёт загрузка, повторите позже')


def _maintain(args):
    repair = args.cmd == 'repair'
    if args.config_only and args.graph:
        raise ValueError('--config-only и --graph несовместимы')
    reg, meta, cfg, files = _state()
    if args.graph and args.graph not in reg:
        raise ValueError('Нет графа в реестре')
    if files:
        if not repair:
            raise ValueError('Сначала восстановите настройки: grafit repair --config-only --apply')
        print('Исправить:', ', '.join(p.name for p in files))
        if args.apply:
            with common.metadata_lock():
                if _state() != (reg, meta, cfg, files):
                    raise RuntimeError('Настройки изменились во время проверки')
                _archives.publish(files)
    if args.config_only or not reg:
        return
    selected = [args.graph] if args.graph else sorted(reg)
    db = common.connect(args.host, args.port) if repair or args.apply else None
    live = _archives.live_graphs(db) if db else set()
    plan = []
    for name in selected:
        entry = meta.get(name, {})
        _archives.check_endpoint(entry, args)
        reason = 'несовместимый формат' if _migration(entry, cfg) else ''
        if repair and not reason:
            reason = _problem(db, live, name, entry, cfg)
        if reason:
            if db and name not in live and db.connection.exists(name):
                raise ValueError(f'{name}: ключ занят не графом')
            print(f'{name}: {reason} → полная переиндексация, версия {sources.INDEX_VERSION}')
            plan.append(name)
        else:
            print(f'{name}: изменений не требуется')
    if args.apply:
        from . import cli
        if cfg.get('fastembed', cli.PINNED_FASTEMBED) != cli.PINNED_FASTEMBED:
            if metadata.version('fastembed') != cli.PINNED_FASTEMBED:
                raise ValueError('Версия fastembed в установке не соответствует Grafit')
            if len(plan) != len(reg):
                raise ValueError('Смена fastembed требует миграции всех графов без --graph')
            # Indexing publishes the global fastembed version after the first graph.
            # Persist the outstanding work so an interrupted migration remains resumable.
            with common.metadata_lock():
                updated = common.load_meta()
                for name in plan:
                    updated.setdefault(name, {})['index_version'] = 0
                # The remote embedder must not silently rebuild using the old implementation.
                _archives.publish({common.META_PATH: updated,
                                   common.CONFIG_PATH: {**cfg, 'fastembed': cli.PINNED_FASTEMBED}})
        # Решение по исходному cfg, до смены глобальной версии. Смена только
        # схемы графа допускает проверенный перенос векторов прежней версии Grafit.
        from . import _index_cache
        for name in plan:
            entry = meta.get(name, {})
            reuse = (not repair and cfg.get('fastembed') == cli.PINNED_FASTEMBED
                     and _index_cache.legacy_compatible(cfg, entry, cfg['model'], args.host, args.port))
            _rebuild(name, Path(reg[name]), entry, args, no_cache=not reuse)


def _run(args):
    try:
        if hasattr(args, 'apply') and not args.apply:
            print('Предпросмотр. Для применения добавьте --apply.')
        if args.cmd != 'doctor':
            for path in (common.REGISTRY_PATH, common.META_PATH, common.CONFIG_PATH):
                if path.is_symlink() or path.exists() and not path.is_file():
                    raise ValueError(f'{path.name}: нужен обычный файл')
        args.action(args)
    except _errors() as exc:
        if isinstance(exc, (ValueError, RuntimeError, OSError, subprocess.SubprocessError, zipfile.BadZipFile)):
            raise SystemExit(f'grafit {args.cmd}: {exc}') from None
        raise SystemExit(f'grafit {args.cmd}: {type(exc).__name__}; проверьте формат данных и установку') from None


def register(sub):
    commands = {
        'doctor': (doctor, 'проверить установку, модели, службы, MCP и графы'),
        'update': (_lifecycle.update, 'обновить пакет, контейнеры и инструкции'),
        'migrate': (_maintain, 'перевести устаревшие графы на текущую версию индекса'),
        'repair': (_maintain, 'восстановить настройки и повреждённые индексы'),
        'backup': (_archives.backup, 'сохранить настройки и графы в защищённый правами доступа ZIP'),
        'restore': (_archives.restore, 'восстановить настройки и индексы из доверенного архива'),
        'uninstall': (_lifecycle.uninstall, 'удалить Grafit, сохранив данные по умолчанию'),
    }
    for cmd, (action, help_text) in commands.items():
        p = sub.add_parser(cmd, help=help_text, description=help_text)
        p.set_defaults(fn=_run, action=action, cmd=cmd, config_only=False)
        if cmd not in ('doctor', 'backup'):
            p.add_argument('--apply', action='store_true', help='применить изменения вместо предпросмотра')
        if cmd in ('restore', 'backup'):
            p.add_argument('archive', type=Path)
        if cmd in ('repair', 'backup'):
            p.add_argument('--config-only', action='store_true', help='не обращаться к графовой БД')
        if cmd in ('repair', 'migrate'):
            p.add_argument('--graph', help='ограничить одним зарегистрированным графом')
        if cmd == 'doctor':
            p.add_argument('--json', action='store_true')
        if cmd == 'update':
            group = p.add_mutually_exclusive_group()
            group.add_argument('--package-only', action='store_true', help='без Docker')
            group.add_argument('--containers-only', action='store_true', help='не менять пакет')
            p.add_argument('--skip-instructions', action='store_true', help='не изменять управляемые инструкции')
            p.add_argument('--auto-apply', action='store_true',
                           help='разрешить instructions --watch применять отложенные обновления')
            p.add_argument('--include', action=argparse.BooleanOptionalAction, default=None,
                           help='вынести инструкции в подключаемые файлы .grafit/')
        if cmd == 'uninstall':
            p.add_argument('--purge', action='store_true', help='также удалить настройки и данные Grafit')
