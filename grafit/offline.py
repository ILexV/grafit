"""Постоянный локальный кэш fastembed. Никаких загрузок в автономном режиме."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from . import common


def _base() -> Path:
    return common.HOME / 'native'


def _flag() -> Path:
    return _base() / 'offline.json'


def enabled() -> bool:
    return os.environ.get('GRAFIT_OFFLINE', '').lower() in ('1', 'true', 'yes', 'on') or _flag().exists()


def cache() -> str:
    return str((_base() / 'models').absolute())


def model_kwargs() -> dict:
    return {'cache_dir': cache(), 'local_files_only': True} if enabled() else {}


def has_reranker() -> bool:
    path = _base() / 'prepared.json'
    return path.exists() and bool(json.loads(path.read_bytes()).get('reranker'))


def _local_http(url: str) -> bool:
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    return (parts.scheme in ('http', 'https') and not parts.username and not parts.password
            and parts.hostname in ('localhost', '127.0.0.1', '::1'))


def service_url(url: str | None) -> str | None:
    if url and enabled() and not _local_http(url):
        return None
    return url


def open_http(request, timeout: float):
    import urllib.request
    if not enabled():
        return urllib.request.urlopen(request, timeout=timeout)
    url = request if isinstance(request, str) else request.full_url
    if not _local_http(url):
        raise ValueError('Автономный режим: допустим только локальный HTTP-сервис')

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect).open(
        request, timeout=timeout)


def runtime_env() -> dict:
    env = {'FASTEMBED_CACHE_PATH': cache()}
    if enabled():
        env.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
                   PIP_NO_INDEX='1', UV_OFFLINE='1')
    return env


def require_local(host: str):
    if enabled() and host not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('Автономный режим: допустим только localhost')


def _warm(model: str, rerank: bool, local: bool) -> dict:
    from fastembed import TextEmbedding
    opts = dict(cache_dir=cache(), threads=1, local_files_only=local)
    embedder = TextEmbedding(model_name=model, **opts)
    dim = len(next(iter(embedder.embed(['query: Grafit']))))
    del embedder
    result = {'model': model, 'dim': dim, 'fastembed': common.fastembed_version(), 'reranker': None}
    if rerank:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        from .search import _RERANK_PREF
        supported = [m['model'] for m in TextCrossEncoder.list_supported_models()]
        if not supported:
            raise ValueError('fastembed не поддерживает реранкеры')
        name = next((n for n in _RERANK_PREF if n in supported), min(supported))
        ranker = TextCrossEncoder(model_name=name, **opts)
        next(iter(ranker.rerank('Grafit', ['Grafit'])))
        result['reranker'] = name
    return result


def prepare(model: str, rerank=True) -> dict:
    if enabled():
        raise ValueError('Сначала отключи автономный режим: grafit offline disable')
    result = _warm(model, rerank, local=False)
    common.atomic_json(_base() / 'prepared.json', result)
    return result


def enable() -> dict:
    manifest = _base() / 'prepared.json'
    if not manifest.is_file():
        raise ValueError('Сначала выполни grafit offline prepare при наличии сети')
    data = json.loads(manifest.read_bytes())
    cfg = common.load_config() or {}
    if cfg.get('model', data['model']) != data['model']:
        raise ValueError('Подготовленная модель не совпадает с текущим индексом')
    checked = _warm(data['model'], bool(data['reranker']), local=True)
    if checked != data:
        raise ValueError('Изменились модель или fastembed. Повтори grafit offline prepare')
    common.atomic_json(_flag(), checked)
    return checked


def prepared_model() -> str | None:
    if enabled():
        path = _flag() if _flag().is_file() else _base() / 'prepared.json'
        if path.is_file():
            return json.loads(path.read_bytes())['model']
    return None


def default_model() -> str:
    return (common.load_config() or {}).get('model') or common.pick_model()


def _run(args):
    try:
        if args.action == 'prepare':
            prepare(args.model or default_model(), not args.no_rerank)
        elif args.action == 'enable':
            enable()
        elif args.action == 'disable':
            _flag().unlink(missing_ok=True)
        manifest = _base() / 'prepared.json'
        print(json.dumps({'offline': enabled(), 'cache': cache(),
                          'prepared': json.loads(manifest.read_bytes()) if manifest.exists() else None}, indent=2))
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(f'grafit offline: {exc}')


def register(sub):
    parser = sub.add_parser('offline', help='подготовить модели и запретить загрузки из сети')
    actions = parser.add_subparsers(dest='action', required=True)
    prepare_parser = actions.add_parser('prepare', help='скачать модель и реранкер в постоянный кэш')
    prepare_parser.add_argument('--model')
    prepare_parser.add_argument('--no-rerank', action='store_true', help='подготовить только эмбеддер')
    for action in ('enable', 'disable', 'status'):
        actions.add_parser(action)
    parser.set_defaults(fn=_run)
