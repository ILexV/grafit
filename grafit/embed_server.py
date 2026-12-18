"""Общая HTTP-сессия fastembed для индексации и интерактивного поиска."""
from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field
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


class EmbedRequest(BaseModel):
    texts: list[str]
    batch_size: int | None = Field(default=None, ge=0)
    priority: Literal["interactive", "background"] | None = None


class _Pending:
    def __init__(self, req, future):
        self.req = req
        self.future = future
        self.vectors = [None] * len(req.texts)
        # Длины в символах — дешёвая оценка числа токенов без повторной токенизации.
        self.order = sorted(range(len(req.texts)), key=lambda i: len(req.texts[i]))
        self.pos = 0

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
        self.interactive = deque()
        self.background = deque()
        self.worker = None
        self.tuner = BatchTuner(THREADS, False, BATCH_SIZE, RAM_MB, VRAM_MB)

    def submit(self, req):
        if len(self.interactive) + len(self.background) >= 128:
            from fastapi import HTTPException
            raise HTTPException(503, "Очередь эмбеддингов заполнена")
        future = asyncio.get_running_loop().create_future()
        if not req.texts:
            future.set_result([])
            return future
        urgent = req.priority == "interactive" or (not req.priority and len(req.texts) == 1)
        queue = self.interactive if urgent else self.background
        queue.append(_Pending(req, future))
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._drain())
        return future

    async def _drain(self):
        burst = 0
        # Небольшое окно только при переходе от простоя, не перед каждой порцией.
        await asyncio.sleep(.002)
        while self.interactive or self.background:
            urgent = self.interactive and (burst < 8 or not self.background)
            queue = self.interactive if urgent else self.background
            bucket = queue[0].bucket()
            limit = self.tuner.size(bucket)
            if urgent and self.background:
                limit = min(limit, 8 - burst)
            parts, count = [], 0
            while queue and count < limit:
                job = queue[0]
                if job.future.cancelled():
                    queue.popleft()
                    continue
                if job.bucket() != bucket or (job.req.batch_size and job.req.batch_size <= count):
                    break
                if job.req.batch_size:
                    limit = min(limit, job.req.batch_size)
                indices = job.take(bucket, limit - count)
                parts.append((queue.popleft(), indices))
                count += len(indices)
            if not parts:
                continue
            burst = burst + count if urgent else 0
            await self._run(queue, bucket, parts)

    async def _run(self, queue, bucket, parts):
        texts = [job.req.texts[i] for job, indices in parts for i in indices]
        start = time.perf_counter()
        try:
            vectors = await asyncio.to_thread(_batch, texts)
        except Exception as error:
            if len(parts) == 1:
                future = parts[0][0].future
                if not future.cancelled():
                    future.set_exception(error)
            else:
                # Изолируем ошибку конкретного клиента, остальные не теряют результаты.
                for part in parts:
                    if not part[0].future.cancelled():
                        await self._run(queue, bucket, [part])
            return
        self.tuner.record(bucket, len(texts), time.perf_counter() - start)
        cursor = 0
        for job, indices in parts:
            if not job.future.cancelled():
                for offset, index in enumerate(indices):
                    job.vectors[index] = vectors[cursor + offset]
                if job.pos < len(job.order):
                    queue.append(job)
                else:
                    job.future.set_result(job.vectors)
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
            "batch_by_length": _queue.tuner.sizes, "ram_mb": RAM_MB, "vram_mb": VRAM_MB}


async def embed(req: EmbedRequest):
    # Префиксы e5 (query:/passage:) добавляет клиент.
    vecs = await _queue.submit(req)
    return {"model": MODEL, "dim": (len(vecs[0]) if vecs else _dim), "embeddings": vecs}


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
