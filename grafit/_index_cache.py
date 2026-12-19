"""Общие результаты разбора файлов и приватные контрольные точки загрузчиков."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from itertools import islice
import json
import os
import sqlite3
import zlib

from cryptography.exceptions import InvalidTag

from . import common, query_cache, sources


def legacy_compatible(cfg, prev, model, host, port):
    """До 0.2 версия была только в config.json, не в метаданных отдельных графов."""
    dim = cfg.get("dim")
    if (cfg.get("model") != model or not cfg.get("fastembed")
            or type(dim) is not int or dim < 1
            or cfg.get("is_e5", "e5" in model.lower()) != ("e5" in model.lower())):
        return False
    expected = {"model": model, "fastembed": cfg["fastembed"], "dim": dim,
                "db_host": host, "db_port": port}
    return all(prev.get(k, v) == v for k, v in expected.items())


def _valid_vector(vector, dim):
    import numpy as np
    return (np.shape(vector) == (dim,) and np.isfinite(vector).all() and np.any(vector))


def migrate_vectors(conn, model, dim, missing, passages, embedder, batch, job):
    """Переносим только нужные поля. До успешной проверки пробы нет записей в Redis."""
    import numpy as np

    found = {}
    while keys := list(islice(missing, 512)):
        job.advance(job.done)
        old = {common.text_hash(model, passages[k]): k for k in keys}
        try:
            cached = common.emb_cache_get(conn, model, list(old))
        except ValueError:  # повреждены байты float32
            common.log("старый кэш эмбеддингов повреждён — пересчёт")
            return {}
        for legacy, vector in cached.items():
            if not _valid_vector(vector, dim):
                common.log("несовместимый вектор старого кэша — пересчёт")
                return {}
            found[old[legacy]] = vector
    if not found:
        return {}

    # Равномерная проба по всему набору, включая оба конца. При несовпадении
    # не доверяем ни одному полю, но заново полученные векторы уже пригодны.
    count = min(len(found), 8, max(2, (len(found) + 3) // 4))
    positions = {i * (len(found) - 1) // max(1, count - 1) for i in range(count)}
    sample = [k for i, k in enumerate(found) if i in positions]
    fresh = dict(zip(sample, embedder.embed([passages[k] for k in sample],
                                           batch_size=min(batch, count), parallel=None), strict=True))
    if not all(_valid_vector(v, dim) for v in fresh.values()):
        raise RuntimeError("некорректная контрольная выборка эмбеддингов")
    if not all(np.allclose(found[k], v, rtol=1e-4, atol=1e-5) for k, v in fresh.items()):
        common.log("контрольная выборка старого кэша не совпала — пересчёт")
        found = fresh
    else:
        job.migrated += len(found)
        common.log(f"перенесено эмбеддингов из старого кэша: {len(found)}, проверено: {count}")
    entries = iter(found.items())
    while chunk := dict(islice(entries, 512)):
        common.emb_cache_put(conn, model, chunk)
    return found


def _key(value) -> bytes:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).digest()


@contextmanager
def open_cache(project: str):
    directory = common.HOME / "index-cache"
    path = directory / "cache.db"
    # Создание ключа и схемы сериализовано с первым запуском в другом worktree.
    db = None
    try:
        with common.metadata_lock():
            cipher = query_cache._cipher(directory)
            if cipher is None or path.is_symlink():
                raise RuntimeError("небезопасный каталог или повреждённый ключ index-cache")
            db = sqlite3.connect(path, timeout=30)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS files (id INTEGER PRIMARY KEY, k BLOB UNIQUE, data BLOB);
                CREATE TABLE IF NOT EXISTS jobs (project TEXT PRIMARY KEY, stamp BLOB);
                CREATE TABLE IF NOT EXISTS vectors (project TEXT, k TEXT, data BLOB, PRIMARY KEY(project,k));
            """)
        yield Cache(project, db, cipher)
    finally:
        if db is not None:
            db.close()


class Cache:
    def __init__(self, project, db, cipher):
        self.project, self.db, self.cipher = project, db, cipher
        self.stamp = None

    def _seal(self, raw, key):
        nonce = os.urandom(12)
        return nonce + self.cipher.encrypt(nonce, raw, key)

    def _open(self, data, key):
        return self.cipher.decrypt(data[:12], data[12:], key)

    def texts(self, root, nodes, snapshot, labels, snippets, job, *, allow_cache):
        """Код из снимка + фактические входы node_texts, без имени проекта и inode.

        Путь относительно корня важен: он входит в текст и определяет слой. Модель
        здесь ещё не применяется. Изменение соседнего файла не сбрасывает всё дерево.
        """
        groups = {}
        for node in nodes:
            groups.setdefault(node.get("source_file") or "", []).append(node)
        pending = []
        wrote_files = False
        done = 0
        job.begin("texts", len(nodes))
        for sf, group in groups.items():
            entry = snapshot.files.get(sf) if allow_cache and snippets else None
            key = None
            texts = None
            if entry:
                key = _key(("texts-v1", sources.INDEX_VERSION, sf, entry[0], common.layer_of(sf),
                            [(n.get("label"), n.get("source_location"), n.get("file_type"),
                              n.get("embedded_language"), n.get("no_snippet"),
                              labels.get(str(n.get("community")))) for n in group]))
                hit = self.db.execute("SELECT data FROM files WHERE k=?", (key,)).fetchone()
                if hit:
                    try:
                        texts = json.loads(zlib.decompress(self._open(hit[0], key)))
                    except (InvalidTag, ValueError, zlib.error):
                        pass  # утерян ключ или повреждён отдельный блок: пересчитать
            if texts is not None:
                job.reused_files += 1
            else:
                lines = {}
                texts = [common.node_texts(n, labels, root=root, cache=lines, snippets=snippets) for n in group]
                if key and sources._entry(root, sf, snapshot.files) == entry:
                    raw = zlib.compress(json.dumps(texts, ensure_ascii=False).encode(), level=1)
                    if len(raw) <= 256 << 10:
                        pending.append((key, self._seal(raw, key)))
                        wrote_files = True
                        if len(pending) >= 64:
                            self._flush(pending)
            for node, (text, base) in zip(group, texts, strict=True):
                yield node, text, base
            done += len(group)
            if done == len(nodes) or done // 128 != (done - len(group)) // 128:
                job.advance(done)
        if pending:
            self._flush(pending)
        # Бюджет относится к общим результатам, не вытесняет идущие загрузки.
        if wrote_files:
            with self.db:
                size = self.db.execute("SELECT coalesce(sum(length(data)),0) FROM files").fetchone()[0]
                if size > 128 << 20:
                    self.db.execute("DELETE FROM files WHERE id IN (SELECT id FROM (SELECT id, "
                                    "sum(length(data)) OVER (ORDER BY id DESC) AS size FROM files) WHERE size>?)",
                                    (112 << 20,))

    def _flush(self, pending):
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO files(k,data) VALUES(?,?)", pending)
        pending.clear()

    def checkpoint(self, *identity, reset=False):
        self.stamp = _key(("vectors-v1", sources.INDEX_VERSION, self.project, identity))
        with self.db:
            if reset or self.db.execute("SELECT stamp FROM jobs WHERE project=?", (self.project,)).fetchone() != (self.stamp,):
                self.db.execute("DELETE FROM vectors WHERE project=?", (self.project,))
                self.db.execute("INSERT OR REPLACE INTO jobs VALUES(?,?)", (self.project, self.stamp))

    def restore(self, wanted, result):
        import numpy as np
        for key, data in self.db.execute("SELECT k,data FROM vectors WHERE project=?", (self.project,)):
            if key in wanted and key not in result:
                try:
                    raw = self._open(data, self.stamp + key.encode())
                    result[key] = np.frombuffer(raw, dtype="float32")
                except (InvalidTag, ValueError):
                    continue

    def save(self, batch):
        import numpy as np
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO vectors VALUES(?,?,?)", (
                (self.project, key, self._seal(np.asarray(vec, dtype="float32").tobytes(),
                                               self.stamp + key.encode())) for key, vec in batch.items()))

    def finish(self):
        with self.db:
            self.db.execute("DELETE FROM vectors WHERE project=?", (self.project,))
            self.db.execute("DELETE FROM jobs WHERE project=?", (self.project,))
