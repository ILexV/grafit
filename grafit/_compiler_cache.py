"""Локальное состояние компиляторов. Каталог не может принадлежать исследуемому проекту."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import zlib

from cryptography.exceptions import InvalidTag

from . import common, query_cache


_MAX_ENTRY = 16 << 20
_MAX_TOTAL = 512 << 20


def directory(root: Path) -> Path | None:
    if not hasattr(os, 'O_NOFOLLOW'):
        return None
    path = common.HOME / 'compiler-cache'
    try:
        if path.resolve().is_relative_to(root):
            return None
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = path.lstat()
        if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077:
            return path.resolve()
    except OSError:
        pass
    return None


def toolchain(*paths: Path) -> str:
    """Не продолжать сеанс после замены компилятора или поставляемого с grafit помощника."""
    h = hashlib.sha256()
    for path in paths:
        st = path.stat()
        h.update(repr((str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)).encode())
    return h.hexdigest()


class Snapshots:
    """Снимки Roslyn: только связи и позиции объявлений, без текстов C# и абсолютных путей."""

    def __init__(self, root):
        self.path = directory(root)
        self.cipher = None
        if self.path:
            try:
                self.cipher = query_cache._cipher(self.path)
            except OSError:
                pass

    def get(self, key):
        if not self.cipher:
            return None
        try:
            path = self.path / (key.hex() + '.part')
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
                st = os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode) or not 28 < st.st_size <= _MAX_ENTRY:
                    return None
                data = f.read(st.st_size)
            raw = self.cipher.decrypt(data[:12], data[12:], key)
            return json.loads(zlib.decompress(raw))
        except (OSError, InvalidTag, ValueError, zlib.error):
            return None

    def store(self, updates):
        if not self.cipher:
            return
        try:
            for key, value in updates:
                raw = json.dumps(value, separators=(',', ':'), ensure_ascii=False).encode()
                packed = zlib.compress(raw, level=1)
                if len(packed) + 28 > _MAX_ENTRY:
                    continue
                nonce = os.urandom(12)
                with tempfile.NamedTemporaryFile(dir=self.path, delete=False) as f:
                    try:
                        f.write(nonce)
                        f.write(self.cipher.encrypt(nonce, packed, key))
                        f.close()
                        os.replace(f.name, self.path / (key.hex() + '.part'))
                    finally:
                        Path(f.name).unlink(missing_ok=True)
            entries = []
            total = 0
            for path in self.path.glob('*.part'):
                st = path.lstat()
                if stat.S_ISREG(st.st_mode):
                    entries.append((st.st_mtime_ns, path, st.st_size))
                    total += st.st_size
            if total > _MAX_TOTAL or len(entries) > 2048:
                for count, (_, path, size) in enumerate(sorted(entries), start=1):
                    path.unlink(missing_ok=True)
                    total -= size
                    if total <= _MAX_TOTAL * 3 // 4 and len(entries) - count <= 1536:
                        break
        except OSError:
            pass  # Сбой записи или параллельное вытеснение не меняют результат анализа.
