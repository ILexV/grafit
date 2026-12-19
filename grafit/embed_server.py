"""Общая HTTP-сессия fastembed для индексации и интерактивного поиска."""
from __future__ import annotations

import asyncio
import os
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException
from starlette.requests import Request

from .embed_runtime import BatchTuner, PROVIDERS, enforce_ram, load_model, tune_threads


def _setting(name):
    value = int(os.getenv("GRAFIT_EMBED_" + name) or 0)
    if value < 0:
        raise ValueError(f"GRAFIT_EMBED_{name} не может быть отрицательным")
    return value


MODEL = os.environ.get("GRAFIT_EMBED_MODEL", "intfloat/multilingual-e5-large")
THREADS = tune_threads(_setting("THREADS"))
BATCH_SIZE = _setting("BATCH_SIZE")
RAM_MB = _setting("RAM_MB")
VRAM_MB = _setting("VRAM_MB")
GPU = os.environ.get("GRAFIT_EMBED_GPU", "cpu")
_model = None
_dim: int | None = None
_provider = None


def _load():
    global _model, _dim, _provider
    if _model is None:
        enforce_ram(RAM_MB)
        for key in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "RAYON_NUM_THREADS"):
            os.environ[key] = str(THREADS)
        _model, _dim, _provider = load_model(MODEL, THREADS, GPU, RAM_MB, VRAM_MB)
        _queue.tuner = BatchTuner(THREADS, _provider != PROVIDERS["cpu"], BATCH_SIZE, RAM_MB, VRAM_MB)
    return _model


# Лимиты независимы: фоновая загрузка не может занять последний слот поиска.
# Время очереди суммируется за все кванты, без работы самой модели.
_CAPACITY = {"interactive": 96, "background": 32}
_WAIT_MS = {"interactive": 2000, "background": 60000}
_BURST = 8


class EmbedRequest(BaseModel):
    texts: list[str] = Field(max_length=1024)
    batch_size: int | None = Field(default=None, ge=0)
    priority: Literal["interactive", "background"] | None = None
    timeout_ms: int | None = Field(default=None, gt=0, le=2_147_483_647)


class _Pending(asyncio.Future):
    def __init__(self, req, lane, queue):
        super().__init__()
        self.req = req
        self.lane = lane
        self.queue = queue
        self.queue_ms = 0.
        self.expires = (self.get_loop().time() + req.timeout_ms / 1000
                        if req.timeout_ms else float("inf"))
        self.timer = None
        self.solo = False
        self.vectors = [None] * len(req.texts)
        # Длины в символах — дешёвая оценка числа токенов без повторной токенизации.
        self.order = sorted(range(len(req.texts)), key=lambda i: len(req.texts[i]))
        self.pos = 0
        self.add_done_callback(self._cleanup)
        if req.texts:
            self.enqueue()
        else:
            self.set_result([])

    def _cleanup(self, _):
        self.queue.pop(self, None)
        if self.timer:
            self.timer.cancel()

    def _expire(self):
        if not self.done():
            self.set_exception(HTTPException(504, "Истекло время ожидания эмбеддингов"))

    def enqueue(self):
        if self.timer:
            self.timer.cancel()
        self.queued = self.get_loop().time()
        self.deadline = min(self.expires, self.queued + (_WAIT_MS[self.lane] - self.queue_ms) / 1000)
        self.timer = self.get_loop().call_at(self.deadline, self._expire)
        self.queue[self] = None

    def dispatch(self):
        self.queue.pop(self)
        self.timer.cancel()
        now = self.get_loop().time()
        self.queue_ms += (now - self.queued) * 1000
        # Таймер может ещё ждать своего хода после занятого event loop.
        if now >= self.deadline:
            self._expire()
        if self.done():
            return False
        if self.req.timeout_ms:
            self.timer = self.get_loop().call_at(self.expires, self._expire)
        return True

    def bucket(self):
        return max(1, len(self.req.texts[self.order[self.pos]])).bit_length()

    def take(self, bucket, room):
        start = self.pos
        end = min(len(self.order), start + room)
        while self.pos < end and self.bucket() == bucket:
            self.pos += 1
        return self.order[start:self.pos]


class _BatchQueue:
    """Один запуск модели на несколько клиентов; после 8 поисков обслуживаем фон."""

    def __init__(self):
        self.interactive = OrderedDict()
        self.background = OrderedDict()
        self.running = {"interactive": 0, "background": 0}
        self.worker = None
        self.tuner = BatchTuner(THREADS, False, BATCH_SIZE, RAM_MB, VRAM_MB)

    def submit(self, req):
        lane = req.priority or ("interactive" if len(req.texts) == 1 else "background")
        queue = self.interactive if lane == "interactive" else self.background
        if not req.texts:
            return _Pending(req, lane, queue)
        if len(queue) + self.running[lane] >= _CAPACITY[lane]:
            raise HTTPException(503, "Очередь эмбеддингов заполнена", headers={"Retry-After": "1"})
        if sum(map(len, req.texts)) > 1 << 20:
            raise HTTPException(413, "Слишком большой пакет эмбеддингов")
        future = _Pending(req, lane, queue)
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._drain())
        return future

    async def _drain(self):
        burst = 0
        # Небольшое окно только при переходе от простоя, не перед каждой порцией.
        await asyncio.sleep(.002)
        while self.interactive or self.background:
            urgent = bool(self.interactive) and (burst < _BURST or not self.background)
            queue = self.interactive if urgent else self.background
            first = next(iter(queue))
            bucket = first.bucket()
            limit = self.tuner.size(bucket)
            if urgent:
                limit = min(limit, _BURST - burst if self.background else _BURST)
            parts, count = [], 0
            while queue and count < limit:
                job = next(iter(queue))
                if job.bucket() != bucket or (job.req.batch_size and job.req.batch_size <= count):
                    break
                if job.solo and parts:
                    break
                if not job.dispatch():
                    continue
                if job.req.batch_size:
                    limit = min(limit, job.req.batch_size)
                indices = job.take(bucket, limit - count)
                parts.append((job, indices))
                count += len(indices)
                if job.solo:
                    break
            if not parts:
                continue
            burst = burst + count if urgent else 0
            self.running[first.lane] = len(parts)
            try:
                await self._run(bucket, parts)
            finally:
                self.running[first.lane] = 0

    async def _run(self, bucket, parts):
        texts = [job.req.texts[i] for job, indices in parts for i in indices]
        start = time.perf_counter()
        try:
            vectors = await asyncio.to_thread(_batch, texts)
        except Exception as error:
            if len(parts) == 1:
                job = parts[0][0]
                if not job.done():
                    job.set_exception(error)
            else:
                # Повторяем раздельно, но через очередь: ошибка фона не блокирует поиск.
                for job, indices in parts:
                    if not job.done():
                        job.pos -= len(indices)
                        job.solo = True
                        job.enqueue()
            return
        self.tuner.record(bucket, len(texts), time.perf_counter() - start)
        cursor = 0
        for job, indices in parts:
            if job.get_loop().time() >= job.expires:
                job._expire()
            if not job.done():
                for offset, index in enumerate(indices):
                    job.vectors[index] = vectors[cursor + offset]
                if job.pos < len(job.order):
                    job.enqueue()
                else:
                    job.set_result(job.vectors)
            cursor += len(indices)


def _batch(texts):
    vectors = [v.tolist() for v in _load().embed(texts, batch_size=len(texts), parallel=None)]
    if len(vectors) != len(texts):
        raise RuntimeError("Модель вернула неверное число эмбеддингов")
    return vectors


_queue = _BatchQueue()


def health():
    import fastembed
    return {"status": "ok" if _model is not None else "loading", "model": MODEL,
            "dim": _dim, "fastembed": fastembed.__version__, "provider": _provider,
            "threads": THREADS, "batch_size": _queue.tuner.initial,
            "batch_by_length": _queue.tuner.sizes, "ram_mb": RAM_MB, "vram_mb": VRAM_MB,
            "queue": {lane: {"waiting": len(getattr(_queue, lane)), "running": _queue.running[lane],
                              "capacity": capacity, "max_wait_ms": _WAIT_MS[lane]}
                      for lane, capacity in _CAPACITY.items()}}


async def embed(req: EmbedRequest):
    # Префиксы e5 (query:/passage:) добавляет клиент.
    pending = _queue.submit(req)
    vecs = await pending
    import fastembed
    return {"model": MODEL, "dim": (len(vecs[0]) if vecs else _dim), "embeddings": vecs,
            "fastembed": fastembed.__version__, "queue_ms": round(pending.queue_ms, 3)}


async def _http_embed(req: EmbedRequest, request: Request):
    # ASGI не отменяет обработчик автоматически при закрытии сокета. FastAPI уже
    # прочитал тело; после него receive ожидает отключения без активного опроса.
    response = asyncio.create_task(embed(req))
    disconnect = asyncio.create_task(request.receive())
    try:
        await asyncio.wait((response, disconnect), return_when=asyncio.FIRST_COMPLETED)
        if not response.done() and disconnect.result()["type"] == "http.disconnect":
            response.cancel()
            return None
        return await response
    finally:
        disconnect.cancel()
        response.cancel()
        await asyncio.gather(disconnect, response, return_exceptions=True)


@lru_cache(maxsize=1)
def __getattr__(name):
    if name != "app":
        raise AttributeError(name)
    from fastapi import FastAPI

    @asynccontextmanager
    async def lifespan(app):
        _load()
        yield

    app = FastAPI(title="grafit-embed", version="1.2", lifespan=lifespan)
    app.get("/health")(health)
    app.post("/embed")(_http_embed)
    return app


def main():
    import uvicorn
    port = int(os.environ.get("GRAFIT_EMBED_PORT", "8080"))
    uvicorn.run(__getattr__("app"), host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
