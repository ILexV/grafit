"""Приоритет HTTP-поиска во время индексации без модели и сетевого сервера."""
import asyncio
import io
import json
import threading
import urllib.request

import pytest

from grafit import common, embed_server, search
from grafit.embed_server import EmbedRequest


def test_query_cache_and_http_priority_across_clients(tmp_path, monkeypatch):
    monkeypatch.setattr(common, 'HOME', tmp_path)
    monkeypatch.delenv('GRAFIT_QUERY_CACHE', raising=False)
    requests = []

    def send(request, timeout):
        req = EmbedRequest(**json.loads(request.data))
        requests.append(req)
        return io.BytesIO(json.dumps({'embeddings': [[len(requests)]]}).encode())

    monkeypatch.setattr(urllib.request, 'urlopen', send)
    cfg = {'model': 'local', 'is_e5': True, 'fastembed': 'v1'}
    first = common.RemoteEmbedder('http://localhost', 'local')
    other = common.RemoteEmbedder('http://localhost', 'local')
    assert search.embed_query(first, cfg, 'private-text') == [1.]
    assert search.embed_query(other, cfg, 'private-text') == [1.]
    assert search.embed_query(other, {**cfg, 'fastembed': 'v2'}, 'private-text') == [2.]
    assert next(other.embed(['passage: private-text'])).tolist() == [3.]
    assert requests[0].texts == ['query: private-text']
    assert [r.priority for r in requests] == ['interactive', 'interactive', 'background']
    assert all(b'private-text' not in p.read_bytes() for p in (tmp_path / 'query-cache').iterdir())


def test_query_interrupts_large_reindex_at_batch_boundary(monkeypatch):
    calls = []
    release = threading.Event()

    async def scenario():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def batch(texts):
            calls.append(texts)
            if len(calls) == 1:
                loop.call_soon_threadsafe(started.set)
                assert release.wait(timeout=3)
            return [[int(t)] for t in texts]

        monkeypatch.setattr(embed_server, '_batch', batch)
        queue = embed_server._BatchQueue()
        texts = list(map(str, range(65)))
        index = queue.submit(EmbedRequest(texts=texts, priority='background'))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            query = queue.submit(EmbedRequest(texts=['99'], priority='interactive'))
        finally:
            release.set()
        assert await query == [[99]]
        assert await index == [[i] for i in range(65)]
        assert calls[1] == ['99'] and len(calls[0]) < len(texts)

    asyncio.run(scenario())


def test_old_client_fifo_background_progress_and_failure_isolation(monkeypatch):
    calls = []

    def batch(texts):
        calls.extend(texts)
        if texts == ['broken']:
            raise ValueError('bad input')
        return [[int(t)] for t in texts]

    monkeypatch.setattr(embed_server, '_batch', batch)

    async def scenario():
        queue = embed_server._BatchQueue()
        background = queue.submit(EmbedRequest(texts=['42'], priority='background'))
        cancelled = queue.submit(EmbedRequest(texts=['cancelled']))
        cancelled.cancel()
        broken = queue.submit(EmbedRequest(texts=['broken']))
        queries = [queue.submit(EmbedRequest(texts=[str(i)])) for i in range(12)]
        with pytest.raises(ValueError, match='bad input'):
            await broken
        assert await background == [[42]]
        assert await asyncio.gather(*queries) == [[[i]] for i in range(12)]
        assert calls[0] == 'broken' and 0 < calls.index('42') < calls.index('11')
        assert [t for t in calls if t not in ('42', 'broken')] == list(map(str, range(12)))

    asyncio.run(scenario())
