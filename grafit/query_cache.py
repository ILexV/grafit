"""Общий для клиентов одного GRAFIT_HOME кэш поиска и чтение явных оценок.

Два набора по 512 слотов с прямой адресацией, каждый до 64 КиБ. Коллизия
вытесняет запись, но не даёт ложного попадания: полный хеш ключа аутентифицирован.
На диске нет открытых запросов, векторов, кода или ответов. Ключ AES-GCM локальный,
его удаление сбрасывает кэш. GRAFIT_QUERY_CACHE=0 полностью отключает кэш.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import time
from functools import lru_cache
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import common, sources

_VERSION = 2  # менять при изменении формата, алгоритма ранжирования или эмбеддингов
_TTL = 900
_MAX_BYTES = 64 * 1024
_JOURNAL_BYTES = 1024 * 1024
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK if hasattr(os, 'O_NOFOLLOW') else None


def _cipher(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = directory.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        return None
    path = directory / 'key'
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        with os.fdopen(os.open(path, _READ), 'rb') as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_size != 32:
                return None
            key = f.read(32)
    else:
        key = AESGCM.generate_key(bit_length=256)
        with os.fdopen(fd, 'wb') as f:
            f.write(key)
    return AESGCM(key) if len(key) == 32 else None


def _read(path, cipher, digest):
    with os.fdopen(os.open(path, _READ), 'rb') as f:
        st = os.fstat(f.fileno())
        if (not stat.S_ISREG(st.st_mode) or not 28 < st.st_size <= _MAX_BYTES
                or not 0 <= time.time() - st.st_mtime < _TTL):
            return None
        data = f.read(st.st_size)
    return json.loads(cipher.decrypt(data[:12], data[12:], digest))


def _write(path, cipher, digest, value):
    raw = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
    if len(raw) + 28 > _MAX_BYTES:
        return
    nonce = os.urandom(12)
    data = cipher.encrypt(nonce, raw, digest)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(nonce)
            f.write(data)
            f.close()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def cached(namespace, key, compute):
    """Вернуть вектор или результат поиска; сбой кэша не скрывает ошибку compute."""
    return cached_many(namespace, [key], lambda _: [compute()])[0]


def cached_many(namespace, keys, compute):
    """Одна пачка compute(индексы промахов), включая случай частичного попадания."""
    directory = common.HOME / 'query-cache'
    cipher = None
    if _READ is not None and os.environ.get('GRAFIT_QUERY_CACHE') != '0':
        try:
            cipher = _cipher(directory)
        except OSError:
            pass
    if cipher is None:
        return list(compute(range(len(keys))))
    values = [None] * len(keys)
    misses = {}
    for i, key in enumerate(keys):
        raw = json.dumps((_VERSION, sources.INDEX_VERSION, namespace, key), sort_keys=True,
                         ensure_ascii=False, separators=(',', ':')).encode()
        digest = hashlib.sha256(raw).digest()
        slot = int.from_bytes(digest[:2], 'big') % 512
        path = directory / (f'search.{slot}' if namespace == 'search' else f'vector.{slot}')
        try:
            value = _read(path, cipher, digest)
        except (OSError, InvalidTag, ValueError):
            value = None
        if value is None:
            misses[i] = path, digest
            continue
        if namespace == 'search':
            value['rows'] = list(map(tuple, value['rows']))
            value['contracts'] = {k: tuple(v) for k, v in value['contracts'].items()}
            value['copies'] = {k: list(map(tuple, v)) for k, v in value['copies'].items()}
        values[i] = value
    if misses:
        for i, value in zip(misses, compute(misses.keys()), strict=True):
            values[i] = value
            path, digest = misses[i]
            try:
                _write(path, cipher, digest, value)
            except OSError:
                pass  # другой процесс или недоступный диск не должны ломать поиск
    return values


@lru_cache(maxsize=1)
def _journal(path, signature):
    """Последняя валидная оценка пары запрос/узел в ограниченном хвосте журнала."""
    votes = {}
    with os.fdopen(os.open(path, _READ), 'rb') as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            return votes
        if st.st_size > _JOURNAL_BYTES:
            f.seek(st.st_size - _JOURNAL_BYTES - 1)
            f.readline(_JOURNAL_BYTES + 1)  # не читать обрезанную строку
        data = f.read(_JOURNAL_BYTES)
    for line in data.splitlines():
        try:
            r = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(r, dict) or type(r.get('useful')) is not bool:
            continue
        project, query, node = r.get('project'), r.get('query_hash'), r.get('node_id')
        if (isinstance(project, str) and isinstance(query, str) and len(query) == 64
                and isinstance(node, str) and 0 < len(node) <= 1024):
            votes.setdefault((project, query), {})[node] = r['useful']
    return votes


def confirmed(project, question):
    """Только явная разметка reports.feedback; клики и история запросов не учитываются."""
    if _READ is None:
        return {}
    path = common.HOME / 'feedback.jsonl'
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return {}
        votes = _journal(path, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    except OSError:
        return {}
    query = hashlib.sha256(' '.join(question.casefold().split()).encode()).hexdigest()
    return votes.get((project, query), {})
