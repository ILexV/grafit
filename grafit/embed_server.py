"""grafit-embed: HTTP-сервис эмбеддингов. Модель грузится ОДИН раз и отвечает всем.

Назначение: убрать N×копий модели в RAM (по копии на каждый MCP-процесс/агента).
Один контейнер держит `intfloat/multilingual-e5-large` в памяти, клиенты (MCP, `grafit
load`, `grafit query`) считают вектор по HTTP. Векторы идентичны локальному fastembed —
это та же модель/реализация, поэтому переиндексация не нужна.

Файл намеренно БЕЗ внутренних импортов grafit: он копируется в контейнер как одиночный
`server.py` (см. cli `_up` и Dockerfile.embed). Зависимости: fastembed, fastapi, uvicorn.

POST /embed: texts, batch_size, priority («interactive» для поиска, «background»
для индексации). Старые клиенты без priority: одиночный текст считается запросом.
Очередь общая для одного процесса uvicorn; модель работает с одной порцией за раз.

ENV:
  GRAFIT_EMBED_MODEL   модель fastembed (по умолч. intfloat/multilingual-e5-large)
  GRAFIT_EMBED_THREADS число потоков onnxruntime (0/пусто = по умолчанию fastembed)
"""
from __future__ import annotations

import asyncio
import os
from collections import deque
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field

MODEL = os.environ.get("GRAFIT_EMBED_MODEL", "intfloat/multilingual-e5-large")
_THREADS_RAW = os.environ.get("GRAFIT_EMBED_THREADS", "").strip()
THREADS = int(_THREADS_RAW) if _THREADS_RAW.isdigit() and int(_THREADS_RAW) > 0 else None

_model = None
_dim: int | None = None


def _load():
    """Лениво-идемпотентная загрузка модели + прогрев (фиксирует размерность)."""
    global _model, _dim
    if _model is None:
        from fastembed import TextEmbedding
        _model = TextEmbedding(model_name=MODEL, threads=THREADS)
        _dim = len(next(iter(_model.embed(["warmup"]))))
    return _model


class EmbedRequest(BaseModel):
    texts: list[str]
    batch_size: int | None = Field(default=64, ge=0)
    priority: Literal["interactive", "background"] | None = None


class _BatchQueue:
    """Одна модель; между порциями поиска пропускаем и фоновую работу без голодания."""

    def __init__(self):
        self.interactive = deque()
        self.background = deque()
        self.worker = None

    def submit(self, req):
        if len(self.interactive) + len(self.background) >= 128:
            from fastapi import HTTPException
            raise HTTPException(503, "Очередь эмбеддингов заполнена")
        urgent = req.priority == "interactive" or (not req.priority and len(req.texts) == 1)
        queue = self.interactive if urgent else self.background
        future = asyncio.get_running_loop().create_future()
        queue.append((req, future, []))
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._drain())
        return future

    async def _drain(self):
        burst = 0
        while self.interactive or self.background:
            if self.interactive and (burst < 8 or not self.background):
                queue = self.interactive
                burst += 1
            else:
                queue = self.background
                burst = 0
            req, future, vectors = queue.popleft()
            if future.cancelled():
                continue
            size = min(req.batch_size or 64, 16)
            start = len(vectors)
            texts = req.texts[start:start + size]
            try:
                part = await asyncio.to_thread(_batch, texts) if texts else []
            except Exception as exc:
                # Ошибка модели относится только к вызвавшему её запросу.
                if not future.cancelled():
                    future.set_exception(exc)
                continue
            if future.cancelled():
                continue
            vectors.extend(part)
            if len(vectors) < len(req.texts):
                queue.append((req, future, vectors))
            else:
                future.set_result(vectors)


def _batch(texts):
    vectors = [v.tolist() for v in _load().embed(texts, batch_size=len(texts), parallel=None)]
    if len(vectors) != len(texts):
        raise RuntimeError("Модель вернула неверное число эмбеддингов")
    return vectors


_queue = _BatchQueue()


def health():
    # fastembed-версия в health: клиент сверяет её с версией, на которой собран индекс,
    # и отказывается от сервиса при расхождении (вектора зависят от реализации).
    import fastembed
    return {"status": "ok" if _model is not None else "loading", "model": MODEL,
            "dim": _dim, "fastembed": getattr(fastembed, "__version__", None)}


async def embed(req: EmbedRequest):
    # Префиксы e5 ("query:"/"passage:") добавляет КЛИЕНТ — сервис эмбеддит текст как есть,
    # чтобы векторы совпадали с тем, что уже лежит в FalkorDB (кэш/индекс не ломаются).
    vecs = await _queue.submit(req)
    return {"model": MODEL, "dim": (len(vecs[0]) if vecs else _dim), "embeddings": vecs}


@lru_cache(maxsize=1)
def __getattr__(name):
    """uvicorn server:app; FastAPI нужен только при запуске HTTP, не для самой очереди."""
    if name != "app":
        raise AttributeError(name)
    from fastapi import FastAPI

    @asynccontextmanager
    async def lifespan(app):
        _load()
        yield

    app = FastAPI(title="grafit-embed", version="1.1", lifespan=lifespan)
    app.get("/health")(health)
    app.post("/embed")(embed)
    return app


def main():
    import uvicorn
    port = int(os.environ.get("GRAFIT_EMBED_PORT", "8080"))
    uvicorn.run(__getattr__("app"), host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
