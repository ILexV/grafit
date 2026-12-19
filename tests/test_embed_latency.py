"""Очередь HTTP-сервиса: изоляция, очередь против вычисления, отмена на границе пакета."""
import asyncio
import threading

import pytest
from starlette.exceptions import HTTPException

from grafit import embed_server as server
from grafit.embed_server import EmbedRequest


def test_saturated_background_reserves_interactive_slots_and_vice_versa(monkeypatch):
    calls = []
    monkeypatch.setattr(server, '_CAPACITY', {'interactive': 2, 'background': 1})
    monkeypatch.setattr(server, '_batch', lambda texts: calls.extend(texts) or [[t] for t in texts])

    async def run():
        queue = server._BatchQueue()
        queue.worker = asyncio.current_task()
        job = queue.submit(EmbedRequest(texts=['bg'], priority='background'))
        with pytest.raises(HTTPException) as full:
            queue.submit(EmbedRequest(texts=['bg2'], priority='background'))
        assert full.value.status_code == 503
        queries = [queue.submit(EmbedRequest(texts=[q])) for q in ('q1', 'q2')]
        with pytest.raises(HTTPException) as full:
            queue.submit(EmbedRequest(texts=['q3']))
        assert full.value.status_code == 503
        job.cancel()
        await asyncio.sleep(0)  # done-callback должен освободить место до запуска модели
        newer = queue.submit(EmbedRequest(texts=['bg3'], priority='background'))
        await queue._drain()
        assert await asyncio.gather(*queries, newer) == [[['q1']], [['q2']], [['bg3']]]

    asyncio.run(run())
    assert calls == ['q1', 'q2', 'bg3']


def test_fair_rotation_with_two_long_queries_and_background(monkeypatch):
    calls = []
    monkeypatch.setattr(server, '_batch', lambda texts: calls.extend(texts) or [[t] for t in texts])

    async def run():
        queue = server._BatchQueue()
        first, second = [queue.submit(EmbedRequest(texts=[t] * 20, priority='interactive', batch_size=1))
                         for t in ('a', 'b')]
        background = queue.submit(EmbedRequest(texts=['x'] * 3, priority='background', batch_size=1))
        assert await asyncio.gather(first, second, background) == [[['a']] * 20, [['b']] * 20, [['x']] * 3]

    asyncio.run(run())
    assert ''.join(calls).startswith('ababababx' * 3)


@pytest.mark.parametrize('client_timeout', [True, False])
def test_stale_query_expires_even_during_running_model_and_never_runs(monkeypatch, client_timeout):
    calls = []
    release = threading.Event()
    if not client_timeout:
        monkeypatch.setitem(server._WAIT_MS, 'interactive', 15)

    async def run():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def batch(texts):
            calls.extend(texts)
            loop.call_soon_threadsafe(started.set)
            assert release.wait(3)
            return [[1]]

        monkeypatch.setattr(server, '_batch', batch)
        queue = server._BatchQueue()
        monkeypatch.setattr(server, '_queue', queue)
        current = queue.submit(EmbedRequest(texts=['running'], priority='background'))
        try:
            await asyncio.wait_for(started.wait(), 2)
            query = EmbedRequest(texts=['late'], timeout_ms=15 if client_timeout else None)
            with pytest.raises(HTTPException) as expired:
                await asyncio.wait_for(server.embed(query), 1)
            assert expired.value.status_code == 504
            assert not queue.interactive
        finally:
            release.set()
        assert await current == [[1]]
        await queue.worker

    asyncio.run(run())
    assert calls == ['running']


def test_recovery_after_bad_background_batch_yields_to_query(monkeypatch):
    calls = []
    release = threading.Event()

    async def run():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def batch(texts):
            calls.append(texts)
            if 'bad' in texts:
                loop.call_soon_threadsafe(started.set)
                assert release.wait(3)
                raise ValueError('bad input')
            return [[text] for text in texts]

        monkeypatch.setattr(server, '_batch', batch)
        queue = server._BatchQueue()
        bad, good = [queue.submit(EmbedRequest(texts=[text], priority='background'))
                     for text in ('bad', 'abc')]
        try:
            await asyncio.wait_for(started.wait(), 2)
            query = queue.submit(EmbedRequest(texts=['new']))
        finally:
            release.set()
        assert await query == [['new']]
        with pytest.raises(ValueError, match='bad input'):
            await bad
        assert await good == [['abc']]

    asyncio.run(run())
    assert calls[:2] == [['bad', 'abc'], ['new']]


def test_client_deadline_discards_unstarted_parts_of_active_request(monkeypatch):
    release = threading.Event()
    calls = []

    async def run():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def batch(texts):
            calls.extend(texts)
            loop.call_soon_threadsafe(started.set)
            assert release.wait(3)
            return [[2]]

        monkeypatch.setattr(server, '_batch', batch)
        queue = server._BatchQueue()
        active = queue.submit(EmbedRequest(texts=['a', 'b', 'c'], batch_size=1, timeout_ms=150))
        try:
            await asyncio.wait_for(started.wait(), 2)
            with pytest.raises(HTTPException) as expired:
                await asyncio.wait_for(active, 1)
            assert expired.value.status_code == 504
        finally:
            release.set()
        peer = queue.submit(EmbedRequest(texts=['d']))
        assert await peer == [[2]]
        await queue.worker

    asyncio.run(run())
    assert calls == ['a', 'd']


def test_http_response_reports_queue_time_excluding_model(monkeypatch):
    async def run():
        loop = asyncio.get_running_loop()
        real_time = loop.time
        offset = 0

        def batch(texts):
            nonlocal offset
            offset += 5
            return [[1.0, 2.0]]

        monkeypatch.setattr(loop, 'time', lambda: real_time() + offset)
        monkeypatch.setattr(server, '_batch', batch)
        queue = server._BatchQueue()
        monkeypatch.setattr(server, '_queue', queue)
        queue.worker = asyncio.current_task()
        response = asyncio.create_task(server.embed(EmbedRequest(texts=['query'])))
        await asyncio.sleep(0)
        offset += .5
        await queue._drain()
        data = await response
        assert 500 <= data['queue_ms'] < 2000
        assert data['embeddings'] == [[1., 2.]] and data['dim'] == 2

    asyncio.run(run())
