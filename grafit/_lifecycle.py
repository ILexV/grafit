"""Package managers, project integrations and the two local `grafit up` containers."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from importlib import metadata
from pathlib import Path
from uuid import uuid4

from . import _archives, _clients, _upgrade, common, sources

_PACKAGE = 'grafit-mcp'
_VOLUMES = {'grafit-falkordb': ('grafit-falkordb', '/data'),
            'grafit-embed': ('grafit-embed-cache', '/root/.cache/fastembed')}


def roots(registry):
    from . import installer
    paths = {Path(p) for p in registry.values() if _archives.valid_root(p) and Path(p).is_dir()}
    return sorted(paths.union(installer.installed_roots()))


def _package_command(remove=False):
    prefix = Path(sys.prefix)
    if (prefix / 'uv-receipt.toml').is_file() and prefix.name == _PACKAGE:
        return ['uv', 'tool', 'uninstall' if remove else 'upgrade', _PACKAGE]
    if (prefix / 'pipx_metadata.json').is_file() and prefix.name == _PACKAGE:
        return ['pipx', 'uninstall' if remove else 'upgrade', _PACKAGE]
    package = metadata.distribution(_PACKAGE)
    info = json.loads(package.read_text('direct_url.json') or '{}')
    if not remove and info.get('dir_info', {}).get('editable'):
        raise ValueError('Редактируемая установка: обновите исходники сами, затем update --containers-only')
    if (package.read_text('INSTALLER') or '').strip() == 'uv':
        return ['uv', 'pip', 'uninstall' if remove else 'install', '--python', sys.executable,
                *([] if remove else ['--upgrade']), _PACKAGE]
    action = ['uninstall', '-y'] if remove else ['install', '--upgrade']
    return [sys.executable, '-m', 'pip', *action, _PACKAGE]


def _docker(*args, timeout=15):
    return subprocess.run(['docker', *args], text=True, capture_output=True,
                          check=True, timeout=timeout).stdout.strip()


def containers():
    """Read selected fields only: never dump credentials from container environments."""
    if not shutil.which('docker'):
        return {}
    endpoint = _docker('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}', timeout=4)
    if not endpoint.startswith(('unix://', 'npipe://')) or os.environ.get('DOCKER_HOST'):
        raise ValueError('Grafit управляет только локальным Docker')
    names = set(_docker('ps', '-a', '--format', '{{.Names}}', timeout=4).splitlines())
    found = {}
    for name in names.intersection(_VOLUMES):
        fields = ['.Id', '.Config.Image', '.State.Running', '.Mounts', '.HostConfig.PortBindings',
                  '.HostConfig.NetworkMode', '.HostConfig.RestartPolicy.Name',
                  'index .Config.Labels "grafit.embed.config"',
                  'index .Config.Labels "com.docker.compose.project"']
        template = '[' + ','.join('{{json (' + field + ')}}' for field in fields) + ']'
        cid, image, running, mounts, ports, network, restart, config, compose = json.loads(
            _docker('inspect', '--type=container', '--format', template, name))
        volume, target = _VOLUMES[name]
        expected_image = (image == 'falkordb/falkordb:latest' if name == 'grafit-falkordb' else
                          image in {'grafit-embed:local', 'grafit-embed:nvidia', 'grafit-embed:amd'})
        owned = (expected_image and not compose and network in ('default', 'bridge') and
                 restart == 'unless-stopped' and len(mounts) == 1 and
                 mounts[0].get('Name') == volume and mounts[0].get('Destination') == target)
        found[name] = dict(id=cid, image=image, running=running, owned=owned,
                           ports=ports or {}, settings=json.loads(config) if config else {})
    return found


def _compatible(cfg, meta):
    from . import cli
    if not (3, 10) <= sys.version_info[:2] < (3, 14):
        raise ValueError('Нужен Python 3.10–3.13')
    if metadata.version('fastembed') != cli.PINNED_FASTEMBED:
        raise ValueError('Установленная версия fastembed несовместима с Grafit')
    if cfg.get('fastembed', cli.PINNED_FASTEMBED) != cli.PINNED_FASTEMBED:
        raise ValueError('Перед заменой контейнеров переиндексируйте графы: grafit migrate --apply')
    for name, m in meta.items():
        if m.get('index_version', 0) > sources.INDEX_VERSION:
            raise ValueError(f'{name}: граф от более новой версии Grafit')
        if m.get('index_version') != sources.INDEX_VERSION:
            print(f'{name}: требуется grafit migrate --apply')


def _wait_ready(probe, timeout):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if probe():
            return
        time.sleep(1)
    raise RuntimeError('Контейнер не прошёл проверку готовности')


def _replace(name, container, start, probe, timeout):
    """Retain the stopped original until the replacement actually serves requests."""
    cid = container['id']
    if container['running']:
        _docker('stop', cid, timeout=90)
    try:
        _docker('rename', cid, name + '-previous-' + uuid4().hex)
        try:
            start()
            _wait_ready(probe, timeout)
            if not container['running']:
                _docker('stop', name, timeout=90)
        except BaseException:
            replacement = containers().get(name)
            if replacement and replacement['owned']:
                _docker('rm', '-f', replacement['id'], timeout=90)
            _docker('rename', cid, name)
            raise
    except BaseException:
        if container['running']:
            _docker('start', cid)
        raise
    _docker('rm', cid)


def _update_containers(args, cfg):
    from . import cli
    if args.host not in {'localhost', '127.0.0.1', '::1'} or os.environ.get('DOCKER_HOST'):
        raise ValueError('Автообновление только для локального Docker')
    stack = containers()
    for name, item in stack.items():
        if not item['owned']:
            raise ValueError(f'{name}: сторонняя конфигурация; обновите её отдельно (--package-only)')
        ports = ({'6379/tcp': args.port, '3000/tcp': cli.UI_PORT} if name == cli.CONTAINER
                 else {'8080/tcp': cli.EMBED_PORT})
        if item['ports'] != {p: [{'HostIp': '127.0.0.1', 'HostPort': str(v)}] for p, v in ports.items()}:
            raise ValueError(f'{name}: нестандартные порты, автоматическая замена отменена')
        print(f'{name}: обновить образ, сохранить том, параметры и состояние запуска')
    embed = stack.get(cli.EMBED_CONTAINER)
    url = f'http://127.0.0.1:{cli.EMBED_PORT}'
    if embed:
        settings = dict(threads=0, batch_size=0, ram_mb=0, vram_mb=0, gpu='cpu')
        settings.update(embed['settings'])
        model = cfg.get('model') or settings.get('model') or cli.DEFAULT_EMBED_MODEL
        if (settings.get('model', model) != model or cfg.get('embed_url', url) != url or
                settings['gpu'] not in ('cpu', 'nvidia', 'amd')):
            raise ValueError('Сервис и конфигурация эмбеддингов отличаются; обновите их отдельно')
        settings['model'] = model
    if not args.apply:
        return
    if stack and getattr(args, 'containers_only', False):
        _upgrade.gate(Path(sys.executable), Path.cwd())
    db = stack.get(cli.CONTAINER)
    if db:
        _docker('pull', cli.IMAGE, timeout=1800)
        existing = set()
        if db['running']:
            existing.update(_docker('exec', db['id'], 'redis-cli', '-e', 'GRAPH.LIST').splitlines())
            if _docker('exec', db['id'], 'redis-cli', 'SAVE', timeout=600) != 'OK':
                raise RuntimeError('Не удалось сохранить графы перед обновлением')

        def start():
            _docker('run', '-d', '--name', cli.CONTAINER, '--restart', 'unless-stopped',
                    '-p', f'127.0.0.1:{args.port}:6379', '-p', f'127.0.0.1:{cli.UI_PORT}:3000',
                    '-v', 'grafit-falkordb:/data', cli.IMAGE)

        def ready():
            try:
                result = _docker('exec', cli.CONTAINER, 'redis-cli', '-e', 'GRAPH.LIST')
                return not result.startswith(('LOADING', 'ERR')) and existing.issubset(result.splitlines())
            except subprocess.CalledProcessError:
                return False

        _replace(cli.CONTAINER, db, start, ready, 300)
    if embed:
        def healthy():
            status = common._probe_embed(url, timeout=2) or {}
            return (status.get('status') == 'ok' and status.get('model') == model and
                    status.get('fastembed') == cli.PINNED_FASTEMBED and
                    status.get('dim') == cfg.get('dim', status.get('dim')))

        def rebuild():
            from . import hardware
            # Reuse the original Docker parameters exactly, without GPU auto-selection
            # or any changes to the user's embed_url.
            hardware._docker_embed(settings, rebuild=True)

        _replace(cli.EMBED_CONTAINER, embed, rebuild, healthy, 300)


def _instructions(apply, *, auto_apply=False, include=None):
    from . import installer
    for root in roots(common.load_registry()):
        result = installer.update_instructions(root, include=include)
        if result['preview']:
            print(root, result['preview'], sep='\n', flush=True)
        if apply and result['changed']:
            applied = installer.update_instructions(root, apply=True, auto_apply=auto_apply, include=include)
            if applied['blocked']:
                print(root, applied['preview'].splitlines()[-1], flush=True)


def after_update(args):
    from . import __version__
    if getattr(args, 'candidate', __version__) != __version__:
        raise ValueError('Установлена не проверенная версия Grafit; службы и инструкции не изменены')
    cfg, meta = common.load_config() or {}, common.load_meta()
    _compatible(cfg, meta)
    if not args.package_only:
        if args.apply:
            with _archives.locked(common.load_registry()):
                _update_containers(args, cfg)
        else:
            _update_containers(args, cfg)
    if not args.skip_instructions:
        _instructions(args.apply, auto_apply=getattr(args, 'auto_apply', False), include=getattr(args, 'include', None))
    if args.apply and not getattr(args, 'containers_only', False):
        import sqlite3
        from . import feedback_replay
        try:
            report = feedback_replay.verify(upgrade=True, host=args.host, port=args.port)
        except (OSError, ValueError, sqlite3.Error):
            print('Не удалось проверить замечания после установки. Повторите grafit feedback verify.')
        else:
            if report['checked']:
                print('Проверка замечаний:', json.dumps(report, ensure_ascii=False))


def update(args):
    from . import offline
    if offline.enabled():
        raise ValueError('Отключите автономный режим перед обновлением')
    if args.containers_only:
        after_update(args)
        return
    command = _package_command()
    print('Пакет:', ' '.join(command), flush=True)
    print('До установки: временная среда, readiness --smoke и регрессия при заданном '
          'GRAFIT_REGRESSION_CORPUS или GRAFIT_REGRESSION_PROJECT.')
    if not args.apply:
        after_update(args)
        return
    _compatible(common.load_config() or {}, common.load_meta())
    candidate = _upgrade.install(command, _PACKAGE)
    # Import the newly installed version, including its templates and compatibility pins.
    payload = {k: getattr(args, k) for k in ('host', 'port', 'package_only', 'skip_instructions', 'apply')}
    payload.update(candidate=candidate, auto_apply=getattr(args, 'auto_apply', False),
                   include=getattr(args, 'include', None))
    subprocess.run([sys.executable, '-c',
                    'import json,sys,types; from grafit._lifecycle import after_update; '
                    'after_update(types.SimpleNamespace(**json.loads(sys.argv[1])))', json.dumps(payload)],
                   cwd=sys.prefix, check=True)


def _unhook(root, apply):
    from . import claude_hook, refresh
    if (root / '.git').is_dir() and common.project_root(root) == root:
        hook = refresh.hooks_dir(root) / 'post-commit'
        if (hook.is_file() and hook.resolve().is_relative_to(root) and not hook.is_symlink()
                and refresh.strip_blocks(hook.read_text(encoding='utf-8'))[1]):
            print(f'{hook}: снять хук Grafit')
            if apply:
                refresh.hook_install(root, uninstall=True)
    settings = common.source_path(root, '.claude/settings.local.json')
    if settings and settings.is_file() and common.project_root(root) == root:
        entries = json.loads(settings.read_bytes()).get('hooks', {}).get('PostToolUse', [])
        if claude_hook._strip_ours(entries)[1]:
            print(f'{settings}: снять хук Grafit')
            if apply:
                claude_hook.install(root, uninstall=True)


def uninstall(args):
    from . import _instruction_guard, installer, native
    command = _package_command(remove=True)
    registry = common.load_registry()
    stack = containers()
    if os.environ.get('DOCKER_HOST') or any(not c['owned'] for c in stack.values()):
        raise ValueError('Неизвестная конфигурация Docker: удалите контейнеры Grafit вручную')
    print('Пакет:', ' '.join(command))
    print('Контейнеры:', ', '.join(stack) or 'нет', '· остановить нативные сервисы Grafit')
    # Never recursively remove GRAFIT_HOME: it can point at an arbitrary user directory.
    home = common.HOME.absolute()
    runtime = home / 'native'
    if runtime.is_symlink():
        raise ValueError('Каталог native не должен быть ссылкой')
    if args.purge:
        if (home.resolve() != home or home in (Path('/'), Path.home()) or
                not all(n == common.sanitize(n) for n in registry)):
            raise ValueError('Недопустимый путь или реестр для --purge')
        print(f'Удалить настройки, реестр, манифесты, native в {home} и тома Grafit')
    else:
        print('Данные, настройки и тома останутся на диске')
    projects = roots(registry)
    if args.apply:
        for root in projects:
            active = _instruction_guard.active_tasks(root)
            if active:
                raise ValueError(f'{root}: проект занят; удаление отменено: ' + ', '.join(active))
    for root in projects:
        for client in _clients.FILES:
            change = installer.unconfigure(root, client, apply=args.apply)
            if change['preview']:
                print(root, change['preview'], sep='\n')
            if change['deferred']:
                raise ValueError(f'{root}: проект занят; удаление остановлено')
            for conflict in change['conflicts']:
                print(f'{root}: оставлено без изменения: {conflict}')
        _unhook(root, args.apply)
    if not args.apply:
        return
    with _archives.locked(registry):
        if (home / 'native').is_dir():
            native.stop()
        for item in stack.values():
            if item['running']:
                _docker('stop', item['id'], timeout=90)
            _docker('rm', item['id'])
        if args.purge:
            if shutil.which('docker'):
                volumes = set(_docker('volume', 'ls', '--format', '{{.Name}}').splitlines())
                for volume, _ in _VOLUMES.values():
                    if volume in volumes:
                        _docker('volume', 'rm', volume)
            for file in [common.CONFIG_PATH, common.REGISTRY_PATH, common.META_PATH,
                         *(sources.manifest_path(name) for name in registry)]:
                file.unlink(missing_ok=True)
            if runtime.is_dir():
                for name in ('grafit.rdb', 'prepared.json', 'offline.json', 'db.log', 'embed.log',
                             'db.json', 'embed.json', 'services.lock'):
                    (runtime / name).unlink(missing_ok=True)
                models = runtime / 'models'
                if models.is_dir() and not models.is_symlink() and home == Path.home() / '.grafit':
                    shutil.rmtree(models)
                elif models.exists():
                    print(f'Нестандартный кэш моделей сохранён: {models}')
    subprocess.run(command, check=True)
