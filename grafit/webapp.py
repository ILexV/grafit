"""Separate local UI and token-only integration API. Both use the same HTTP contract."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
import re
import secrets

from . import common

_LOCAL = ('localhost', '127.0.0.1', '::1')
_STATIC = Path(__file__).with_name('static')
_HEADERS = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
            'Content-Security-Policy': "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'"}


def _grants(filename):
    from .web_service import Workspace
    path = Path(filename)
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 1 << 20 or common.is_sensitive(path.name):
        raise ValueError('Нужен обычный JSON-файл прав до 1 МиБ')
    config = json.loads(path.read_bytes())
    rules = config.get('workspaces') if isinstance(config, dict) else None
    if not isinstance(rules, dict) or not rules:
        raise ValueError('Укажи workspaces в файле прав')
    grants = {}
    for name, spec in rules.items():
        if not isinstance(spec, dict) or spec.keys() - {'projects', 'read_sha256', 'write_sha256'}:
            raise ValueError('Ожидаются projects, read_sha256, write_sha256')
        ws = Workspace(name, spec.get('projects'))
        for role in ('read', 'write'):
            hashes = spec.get(role + '_sha256', [])
            if not isinstance(hashes, list):
                raise ValueError('Ожидается список хешей токенов')
            for digest in hashes:
                if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest) or digest in grants:
                    raise ValueError('Хеш токена должен быть уникальным SHA-256 в hex')
                grants[digest] = ws, role
    if not grants:
        raise ValueError('Нет разрешённых клиентов API')
    return grants


async def _events(ws, after):
    """Each event has a durable workspace-local id. Reconnect with Last-Event-ID."""
    yield ': grafit\n\n'
    tick = 0
    while True:
        try:
            await asyncio.to_thread(ws.poll)
            batch = await asyncio.to_thread(ws.registry.events, after)
        except (PermissionError, OSError, ValueError):
            return
        for row in batch:
            after = row['id']
            yield f'id: {after}\ndata: {json.dumps(row, ensure_ascii=False)}\n\n'
        if not batch and tick % 10 == 9:
            yield ': keepalive\n\n'
        tick += 1
        await asyncio.sleep(1)


async def _body(request):
    if request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json':
        raise ValueError('JSON')
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > 65536:
            raise ValueError('Слишком большой запрос')
        buf.extend(chunk)
    body = json.loads(buf)
    if not isinstance(body, dict):
        raise ValueError('JSON object')
    return body


def create_app(*, ui=None, access=None):
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, FileResponse, StreamingResponse
    from starlette.routing import Route
    from redis.exceptions import RedisError
    from . import review_git

    if (ui is None) == (access is None):
        raise ValueError('Выбери локальный UI или интеграционный API')
    grants = _grants(access) if access is not None else {}
    cookie = secrets.token_urlsafe(32)
    workers = asyncio.Semaphore(4)

    def error(status, msg):
        return JSONResponse({'error': msg}, status_code=status, headers=_HEADERS)

    def local(request):
        # No proxy headers. In particular, a DNS name that resolves to localhost is not trusted.
        if (not request.client or request.client.host not in _LOCAL or request.url.hostname not in _LOCAL
                or request.headers.get('sec-fetch-site') not in (None, 'same-origin', 'none')):
            return False
        origin = request.headers.get('origin')
        return origin is None or origin == f'{request.url.scheme}://{request.headers.get("host")}'

    async def asset(request):
        if not local(request):
            return error(403, 'Только локальный доступ')
        filename = request.url.path[1:] or 'index.html'
        response = FileResponse(_STATIC / filename, headers=_HEADERS)
        if filename == 'index.html':
            response.set_cookie('grafit_ui', cookie, httponly=True, samesite='strict', path='/api/v1')
        return response

    async def api(request):
        if ui is not None:
            if not local(request) or not secrets.compare_digest(request.cookies.get('grafit_ui', '').encode(), cookie.encode()):
                return error(403, 'Открой Grafit в этом окне заново')
            if request.method != 'GET' and request.headers.get('x-grafit') != '1':
                return error(403, 'Нет подтверждения источника')
            ws, role = ui, 'local'
        else:
            auth = request.headers.get('authorization', '')
            scheme, _, token = auth.partition(' ')
            grant = grants.get(hashlib.sha256(token.encode()).hexdigest()) if token and scheme.lower() == 'bearer' else None
            if not grant:
                return error(401, 'Нужен Bearer-токен рабочего пространства')
            ws, role = grant
        route = request.path_params['route']
        try:
            if request.method == 'GET' and route == 'events':
                after = int(request.headers.get('last-event-id') or request.query_params.get('after', '0'))
                if not 0 <= after < 2**63:
                    raise ValueError
                await asyncio.to_thread(ws.validate)
                return StreamingResponse(_events(ws, after), media_type='text/event-stream',
                                         headers={**_HEADERS, 'X-Accel-Buffering': 'no'})
            if request.method == 'DELETE':
                if route != 'tasks' or 'task_id' not in request.path_params:
                    raise LookupError
                body = {'id': request.path_params['task_id']}
            else:
                body = await _body(request) if request.method == 'POST' else {}
            async with workers:
                data = await asyncio.to_thread(ws.dispatch, request.method, route, body, role)
            return JSONResponse(data, headers=_HEADERS)
        except PermissionError:
            return error(403, 'Нет доступа к операции или проекту')
        except (ValueError, KeyError, TypeError, RecursionError, review_git.GitError):
            return error(400, 'Некорректные параметры запроса, ревизия Git или недоступный граф')
        except LookupError:
            return error(404, 'Нет такой операции')
        except (OSError, RuntimeError, RedisError, SystemExit):
            return error(503, 'Не удалось выполнить операцию. Проверь grafit doctor и актуальность индекса.')
        except Exception as exc:
            # Do not return project paths or source fragments from third-party exceptions.
            logging.getLogger(__name__).error('HTTP %s: %s', route, type(exc).__name__)
            return error(500, 'Ошибка обработки запроса')

    routes = [Route('/api/v1/{route}', api, methods=['GET', 'POST']),
              Route('/api/v1/{route}/{task_id}', api, methods=['DELETE'])]
    if ui is not None:
        routes.extend(Route(path, asset) for path in ('/', '/index.html', '/app.js', '/style.css'))
    return Starlette(routes=routes)


def _run(args):
    import os
    import uvicorn
    from . import mcp_server
    from .web_service import Workspace
    mcp_server.HOST, mcp_server.PORT = args.host, args.port
    os.environ.update(GRAFIT_HOST=args.host, GRAFIT_PORT=str(args.port))
    tls = {}
    if args.cmd == 'ui':
        from . import inventory
        projects = args.project or sorted(inventory.valid_roots())
        app = create_app(ui=Workspace(args.workspace, projects))
    else:
        if bool(args.cert) != bool(args.key) or (args.listen not in _LOCAL and not args.cert):
            raise ValueError('Для внешнего API нужны --cert и --key, иначе слушай localhost')
        if args.cert:
            tls = {'ssl_certfile': args.cert, 'ssl_keyfile': args.key}
        app = create_app(access=args.access)
    uvicorn.run(app, host=args.listen, port=args.http_port, proxy_headers=False,
                access_log=False, limit_concurrency=64, **tls)


def register(sub):
    for name, description in (('ui', 'локальная веб-панель'), ('serve', 'HTTP API и SSE для оркестраторов')):
        p = sub.add_parser(name, help=description)
        p.add_argument('--http-port', '--port', dest='http_port', type=int, default=6402 if name == 'ui' else 6403)
        if name == 'ui':
            p.add_argument('--project', action='append', help='графы для показа, по умолчанию проекты с каталогом на диске')
            p.add_argument('--workspace', default='local')
            p.set_defaults(listen='127.0.0.1')
        else:
            p.add_argument('--listen', default='127.0.0.1')
            p.add_argument('--access', required=True, help='JSON: рабочие пространства и хеши токенов')
            p.add_argument('--cert')
            p.add_argument('--key')
        p.set_defaults(fn=_run)
