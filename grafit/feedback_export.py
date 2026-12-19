"""Обезличенная сводка. Передача по сети — только по явному согласию в CLI."""
from __future__ import annotations

import hashlib
import http.client
import json
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from . import common, feedback, offline

MODES = ('local', 'export', 'remote')
_INTERVAL = 24 * 60 * 60
_gate = threading.Lock()
_next_check = 0.0


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError('Некорректные настройки обратной связи')
    return value


def _url(endpoint: str):
    if isinstance(endpoint, str) and endpoint.isascii() and all(32 < ord(c) < 127 for c in endpoint):
        url = urlsplit(endpoint)
        if (url.scheme == 'https' and url.hostname and url.port != 0 and url.username is None
                and not any(c in endpoint for c in ('?', '#', '\\')) and not url.path.startswith('//')):
            return url
    raise ValueError('Нужен HTTPS endpoint без учётных данных, query или fragment')


def config(mode: str | None = None, endpoint: str = '') -> dict:
    global _next_check
    path = common.HOME / 'feedback-config.json'
    if mode is None:
        if endpoint:
            raise ValueError('Для отправки нужно явно указать --mode remote и --endpoint')
        saved = _read(path)
        mode, endpoint = saved.get('mode', 'local'), saved.get('endpoint', '')
    else:
        if mode not in MODES or (mode != 'remote' and endpoint):
            raise ValueError('--endpoint допустим только для --mode remote')
        if mode == 'remote':
            _url(endpoint)
        common.atomic_json(path, dict(mode=mode, endpoint=endpoint))
        _next_check = 0.0
    return dict(mode=mode, endpoint=endpoint, enabled=feedback.enabled(), offline=offline.enabled())


def aggregate(**filters) -> dict:
    """Только фиксированные поля и числовые значения, даже при расширении локальной схемы."""
    from .feedback_signals import SIGNAL_CODES

    data = feedback.summary(**filters)
    result = {}
    for key in ('reports', 'issues', 'confirmed', 'fixed', 'regressions', 'tasks'):
        value = data[key]
        if type(value) is not int or value < 0:
            raise ValueError('Некорректный счётчик обратной связи')
        result[key] = value
    score = data['average_usefulness']
    result['average_usefulness'] = score if type(score) in (int, float) and 1 <= score <= 5 else None
    for group, allowed in (('by_category', feedback.CATEGORIES), ('by_status', feedback.STATUSES),
                           ('implicit', SIGNAL_CODES)):
        counts = data[group]
        result[group] = {key: counts[key] for key in allowed
                         if type(counts.get(key)) is int and counts[key] > 0}
    return result


def _endpoint() -> str:
    options = config()
    if options['mode'] != 'remote' or not options['enabled'] or options['offline']:
        raise ValueError('Отправка отключена: нужны --mode remote, включённый сбор и доступ к сети')
    _url(options['endpoint'])
    return options['endpoint']


def _post(endpoint: str, body: bytes) -> None:
    # Direct TLS connection: no ambient proxy credentials, cookies or HTTP redirects.
    url = _url(endpoint)
    conn = http.client.HTTPSConnection(url.hostname, url.port or 443, timeout=5)
    try:
        conn.request('POST', url.path or '/', body, {'Content-Type': 'application/json'})
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                raise RuntimeError(f'Сервер обратной связи вернул HTTP {response.status}')
    except http.client.HTTPException as exc:
        raise RuntimeError('Ошибка HTTP при отправке обратной связи') from exc
    finally:
        conn.close()


def send(*, automatic: bool = False) -> dict:
    """One delivery per changed snapshot and endpoint, shared by all MCP processes."""
    import fcntl

    endpoint = _endpoint()
    destination = hashlib.sha256(endpoint.encode()).hexdigest()
    path = common.HOME / 'feedback-delivery.json'
    with path.with_suffix('.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return dict(sent=False, reason='busy')
        state = _read(path)
        if state.get('destination') != destination:
            state = dict(destination=destination)
        now = time.time()
        if automatic and 'checked' in state and 0 <= now - state['checked'] < _INTERVAL:
            return dict(sent=False, reason='throttled')
        # Reserve the interval before the request: a failing server must not cause an MCP retry storm.
        state['checked'] = now
        common.atomic_json(path, state)
        data = aggregate()
        if not (data['reports'] or data['tasks'] or data['implicit']):
            return dict(sent=False, reason='empty')
        body = json.dumps(data, sort_keys=True, separators=(',', ':')).encode()
        digest = hashlib.sha256(body).hexdigest()
        if digest == state.get('delivered'):
            return dict(sent=False, reason='unchanged')
        if _endpoint() != endpoint:  # Consent may have been withdrawn during aggregation.
            return dict(sent=False, reason='changed')
        _post(endpoint, body)
        common.atomic_json(path, dict(state, delivered=digest))
        return dict(sent=True, reason='sent')


def _background() -> None:
    try:
        send(automatic=True)
    except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError):
        # Remote delivery is optional. `feedback send` exposes the error to the operator.
        pass


def maybe_send() -> None:
    """MCP fast path: no thread for local/export; no DB, network or waiting on another sender."""
    global _next_check
    now = time.monotonic()
    if now < _next_check or not feedback.enabled() or not _gate.acquire(blocking=False):
        return
    try:
        if now < _next_check:
            return
        _next_check = now + 60
        options = config()
        if options['mode'] == 'remote' and not options['offline']:
            _url(options['endpoint'])
            threading.Thread(target=_background, name='grafit-feedback', daemon=True).start()
    except (OSError, ValueError, RuntimeError):
        pass
    finally:
        _gate.release()
