"""Собственные процессы Redis + FalkorDB и uvicorn, без Docker и системных служб."""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

from . import common, offline

_EMBED_PORT = 6401
_HOST = '127.0.0.1'


def _home() -> Path:
    return (common.HOME / 'native').absolute()


def _state(service: str) -> Path:
    return _home() / f'{service}.json'


@contextlib.contextmanager
def _lock():
    import fcntl
    _home().mkdir(mode=0o700, parents=True, exist_ok=True)
    with (_home() / 'services.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _binaries() -> tuple[str, str]:
    module = os.getenv('GRAFIT_FALKOR_MODULE')
    server = os.getenv('GRAFIT_REDIS_SERVER')
    if not module:
        if not importlib.util.find_spec('redislite'):
            raise RuntimeError('Нужен grafit-mcp[native] (Python ≥ 3.12) или GRAFIT_FALKOR_MODULE')
        import redislite
        module = getattr(redislite, '__falkordb_module__', '')
        server = server or redislite.__redis_executable__
    server = shutil.which(server or 'redis-server')
    if not server or not Path(module).is_file():
        raise RuntimeError('Укажи GRAFIT_REDIS_SERVER (redis-server) и GRAFIT_FALKOR_MODULE (falkordb.so)')
    return str(Path(server).absolute()), str(Path(module).resolve())


def _require(*packages):
    missing = [p for p in packages if not importlib.util.find_spec(p)]
    if missing:
        raise RuntimeError(f"Нужен grafit-mcp[native]; отсутствуют: {', '.join(missing)}")


def _identity(service: str):
    """Запись PID не даёт права остановить переиспользовавший его процесс."""
    path = _state(service)
    if not path.exists():
        return None, {}
    _require('psutil')
    import psutil
    data = json.loads(path.read_bytes())
    try:
        proc = psutil.Process(data['pid'])
        if (proc.create_time() == data['created'] and proc.status() != psutil.STATUS_ZOMBIE
                and proc.exe() == data['exe'] and Path(proc.cwd()) == _home().resolve()):
            return proc, data
    except psutil.NoSuchProcess:
        pass
    return None, {}


def status() -> dict:
    result = {}
    for service in ('db', 'embed'):
        proc, state = _identity(service)
        result[service] = dict(running=bool(proc), pid=state.get('pid'), port=state.get('port'),
                               model=state.get('model'))
    return result


def _stop(service):
    proc, _ = _identity(service)
    if proc:
        import psutil
        try:
            proc.terminate()  # Redis сохраняет RDB при SIGTERM. Не применять SIGKILL.
            proc.wait(timeout=60)
        except psutil.NoSuchProcess:
            pass
        except psutil.TimeoutExpired:
            raise RuntimeError(f'{service}: остановка ещё не завершена, проверь grafit native status') from None
    _state(service).unlink(missing_ok=True)


def stop_embed() -> dict:
    if _state('embed').exists():
        with _lock():
            _stop('embed')
    return status()['embed']


def stop() -> dict:
    if _state('embed').exists() or _state('db').exists():
        with _lock():
            _stop('embed')
            _stop('db')
    return status()


def _ready(service: str, port: int, model: str | None):
    if service == 'embed':
        health = common._probe_embed(f'http://{_HOST}:{port}', timeout=1)
        return health if health and health.get('status') == 'ok' and health.get('model') == model else None
    import redis
    try:
        with redis.Redis(host=_HOST, port=port, socket_connect_timeout=1, socket_timeout=1) as client:
            client.execute_command('GRAPH.LIST')
            return True
    except (redis.ConnectionError, redis.TimeoutError, redis.BusyLoadingError):
        return None


def wait_for_services(port: int, model: str | None):
    """docker run -d возвращает управление до появления слушающих сокетов."""
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if _ready('db', port, None) and (not model or _ready('embed', _EMBED_PORT, model)):
            return
        time.sleep(.5)
    raise RuntimeError('Службы не готовы к индексации, проверь grafit doctor')


def _hardware(env: dict) -> dict:
    return {key: env.get('GRAFIT_EMBED_' + key) for key in ('GPU', 'THREADS', 'BATCH_SIZE', 'RAM_MB', 'VRAM_MB')}


def _launch(service, port, cmd, env, model=None):
    import psutil
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((_HOST, port))  # Не присоединяться к чужой БД или серверу модели.
    log = _home() / f'{service}.log'
    with log.open('ab') as out:
        child = subprocess.Popen(cmd, cwd=_home(), env=env, start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    success = False
    try:
        proc = psutil.Process(child.pid)
        state = {'pid': proc.pid, 'created': proc.create_time(), 'port': port,
                 'model': model, 'exe': proc.exe()}
        if service == 'embed':
            state['hardware'] = _hardware(env)
        common.atomic_json(_state(service), state)
        # Первое скачивание весов может занять несколько минут. Повторный запуск использует кэш.
        deadline = time.monotonic() + (1200 if service == 'embed' and not offline.enabled() else 120)
        while time.monotonic() < deadline and child.poll() is None:
            ready = _ready(service, port, model)
            if ready and child.poll() is None:
                success = True
                return ready
            time.sleep(.2)
        raise RuntimeError(f'{service}: запуск не удался, журнал: {log}')
    except psutil.NoSuchProcess:
        raise RuntimeError(f'{service}: процесс завершился, журнал: {log}') from None
    finally:
        if not success:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=60)
            _state(service).unlink(missing_ok=True)


def _embed(env: dict[str, str], rebuild: bool):
    _require('psutil', 'uvicorn', 'fastapi')
    model = env['GRAFIT_EMBED_MODEL']
    port = _EMBED_PORT
    proc, state = _identity('embed')
    if proc and rebuild:
        _stop('embed')
        proc = None
    if proc:
        if state['model'] != model or state.get('hardware') != _hardware(env):
            raise ValueError('Изменились модель или параметры оборудования: используй --rebuild-embed')
        health = _ready('embed', port, model)
        if not health:
            raise RuntimeError('Сервис эмбеддингов не отвечает: проверь grafit native status')
    else:
        command = [sys.executable, '-m', 'uvicorn', 'grafit.embed_server:app', '--host', _HOST,
                   '--port', str(port), '--no-access-log']
        health = _launch('embed', port, command, {**os.environ, **env, **offline.runtime_env()}, model)
    config = common.load_config() or {}
    if not config.get('model'):
        config.update(model=model, is_e5='e5' in model.lower(), dim=health['dim'], fastembed=health['fastembed'])
    config['embed_url'] = f'http://{_HOST}:{port}'
    common.atomic_json(common.CONFIG_PATH, config)
    return status()['embed']


def start_embed(env: dict[str, str], rebuild=False) -> dict:
    with _lock():
        return _embed(env, rebuild)


def start(args) -> dict:
    from . import hardware
    _require('psutil')
    server, module = _binaries()
    if not 1 <= args.port <= 65535:
        raise ValueError('Некорректный порт FalkorDB')
    command = [server, '--bind', _HOST, '--port', str(args.port), '--daemonize', 'no',
               '--dir', str(_home()), '--dbfilename', 'grafit.rdb', '--loadmodule', module]
    env = None
    if not args.no_embed:
        env = hardware.embed_env(args.embed_model or offline.default_model(), args.gpu, args.threads,
                                 args.batch_size, args.ram_mb, args.vram_mb)
    with _lock():
        proc, state = _identity('db')
        if proc and state['port'] != args.port:
            raise ValueError('БД уже запущена на другом порту: grafit native status')
        if not proc:
            _launch('db', args.port, command, os.environ.copy())
        if env:
            try:
                _embed(env, args.rebuild_embed)
            except (Exception, KeyboardInterrupt):
                if not proc:
                    _stop('db')
                raise
        return status()


def install(model: str, rerank=True) -> dict:
    """Проверить бинарники из native extra, установить веса в постоянный кэш."""
    _require('psutil', 'uvicorn', 'fastapi')
    server, module = _binaries()
    with _lock():
        installed = offline.prepare(model, rerank)
    return dict(redis=server, falkordb=module, cache=offline.cache(), **installed)


def _run(args):
    try:
        if args.action == 'install':
            result = install(args.embed_model or offline.default_model(), not args.no_rerank)
        elif args.action == 'start':
            result = start(args)
        else:
            result = stop() if args.action == 'stop' else status()
        print(json.dumps(result, indent=2, ensure_ascii=False))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f'grafit native: {exc}')


def options(parser):
    parser.add_argument('--embed-model', '--model')
    parser.add_argument('--gpu', choices=('auto', 'cpu', 'nvidia', 'amd', 'apple'), default='auto')
    for opt in ('--threads', '--batch-size', '--ram-mb', '--vram-mb'):
        parser.add_argument(opt, type=int, default=0)
    parser.add_argument('--no-embed', action='store_true', help='только FalkorDB')
    parser.add_argument('--rebuild-embed', action='store_true', help='перезапустить процесс с новыми настройками')


def register(sub):
    parser = sub.add_parser('native', help='управление локальными службами без Docker (grafit-mcp[native])')
    actions = parser.add_subparsers(dest='action', required=True)
    setup = actions.add_parser('install', help='проверить бинарники и установить модели')
    setup.add_argument('--embed-model', '--model')
    setup.add_argument('--no-rerank', action='store_true')
    options(actions.add_parser('start'))
    actions.add_parser('stop')
    actions.add_parser('status')
    parser.set_defaults(fn=_run)
