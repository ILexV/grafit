"""Изолированные проверки пакетирования, выбора ускорителя и потери точности."""
import argparse
import asyncio
import json
import subprocess
from types import SimpleNamespace

import numpy as np
import pytest

from grafit import common, embed_runtime, embed_server, hardware, offline, vector_bench
from grafit.embed_server import EmbedRequest


def test_queue_coalesces_clients_and_restores_individual_order(monkeypatch):
    calls = []

    def batch(texts):
        calls.append(texts)
        return [[int(t)] for t in texts]

    monkeypatch.setattr(embed_server, '_batch', batch)

    async def run():
        queue = embed_server._BatchQueue()
        first = queue.submit(EmbedRequest(texts=['1000', '2', '3']))
        second = queue.submit(EmbedRequest(texts=['4', '5000']))
        empty = queue.submit(EmbedRequest(texts=[]))
        assert await first == [[1000], [2], [3]]
        assert await second == [[4], [5000]]
        assert await empty == []

    asyncio.run(run())
    assert calls == [['2', '3', '4'], ['1000', '5000']]


def test_combined_failure_does_not_poison_peer_or_worker(monkeypatch):
    def batch(texts):
        if 'bad' in texts:
            raise ValueError('input rejected')
        return [[int(t)] for t in texts]

    monkeypatch.setattr(embed_server, '_batch', batch)

    async def run():
        queue = embed_server._BatchQueue()
        failed = queue.submit(EmbedRequest(texts=['bad']))
        peer = queue.submit(EmbedRequest(texts=['123']))
        with pytest.raises(ValueError, match='input rejected'):
            await failed
        assert await peer == [[123]]
        assert await queue.submit(EmbedRequest(texts=['8'])) == [[8]]

    asyncio.run(run())


def test_disconnected_client_does_not_consume_model_work(monkeypatch):
    calls = []
    monkeypatch.setattr(embed_server, '_batch', lambda texts: calls.extend(texts) or [[1]])

    async def run():
        async def disconnect():
            return {'type': 'http.disconnect'}

        queue = embed_server._BatchQueue()
        monkeypatch.setattr(embed_server, '_queue', queue)
        # Блокируем обработку независимо от скорости event loop.
        queue.worker = asyncio.current_task()
        request = SimpleNamespace(receive=disconnect)
        await embed_server._http_embed(EmbedRequest(texts=['cancelled']), request)
        peer = queue.submit(EmbedRequest(texts=['remaining']))
        await queue._drain()
        assert await peer == [[1]]

    asyncio.run(run())
    assert calls == ['remaining']


def test_tuning_uses_measured_throughput_per_length_and_respects_manual_cap():
    tuner = embed_runtime.BatchTuner(4, False, 0, 0, 0)
    short = tuner.size(5)
    tuner.record(5, short, .1)
    assert tuner.size(5) > short and tuner.size(10) == short
    tuner.record(5, tuner.size(5), 1.3)
    assert tuner.size(5) == short
    fixed = embed_runtime.BatchTuner(4, True, 3, 0, 0)
    fixed.record(5, 3, .01)
    assert fixed.size(5) == 3


def test_threads_account_for_load_and_explicit_override(monkeypatch):
    import psutil
    monkeypatch.setattr(embed_runtime, 'cpu_count', lambda: 6)
    monkeypatch.setattr(psutil, 'cpu_count', lambda logical: 8)
    monkeypatch.setattr(psutil, 'cpu_percent', lambda interval: 75)
    assert embed_runtime.tune_threads(0) == 2
    assert embed_runtime.tune_threads(4) == 4
    assert embed_runtime.tune_threads(12) == 6


def test_offline_gpu_warmup_failure_reuses_pinned_local_weights(monkeypatch):
    import fastembed
    import onnxruntime as ort
    calls = []

    def open_model(**kwargs):
        calls.append(kwargs)
        if kwargs['providers'][0] == 'CUDAExecutionProvider':
            raise RuntimeError('driver error')
        session = SimpleNamespace(get_providers=lambda: ['CPUExecutionProvider'])
        return SimpleNamespace(model=SimpleNamespace(model=session), embed=lambda texts: [[1., 2.]])

    monkeypatch.setenv('HF_HUB_OFFLINE', '1')
    monkeypatch.setattr(fastembed, 'TextEmbedding', open_model)
    monkeypatch.setattr(ort, 'get_available_providers', lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider'])
    monkeypatch.setattr(ort, 'preload_dlls', lambda: None, raising=False)
    _, dim, provider = embed_runtime.load_model('pinned', 2, 'nvidia', 0, 0)
    assert dim == 2 and provider == 'CPUExecutionProvider'
    assert [c['providers'] for c in calls] == [['CUDAExecutionProvider'], ['CPUExecutionProvider']]
    assert all(c['model_name'] == 'pinned' and c['local_files_only'] for c in calls)


def test_gpu_metrics_and_runtime_support_are_separate(monkeypatch):
    import onnxruntime as ort
    monkeypatch.setattr(hardware.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(hardware, '_probe', lambda cmd: 'GPU X, 432, 2048, 17\nGPU Y, 0, 1024, [N/A]')
    monkeypatch.setattr(hardware, '_sysfs', lambda path: '')
    monkeypatch.setattr(ort, 'get_available_providers', lambda: ['CPUExecutionProvider'])
    devices = hardware.gpu_metrics()
    assert devices[0] == dict(vendor='nvidia', name='GPU X', used_mb=432, total_mb=2048, utilization=17)
    assert devices[1]['utilization'] is None
    assert hardware.embed_env('pinned', 'auto')['GRAFIT_EMBED_GPU'] == 'cpu'
    monkeypatch.setattr(ort, 'get_available_providers', lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider'])
    assert hardware.embed_env('pinned', 'auto')['GRAFIT_EMBED_GPU'] == 'nvidia'


def test_apple_shared_memory_cannot_silently_ignore_vram_cap(monkeypatch):
    monkeypatch.setattr(hardware.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(hardware.platform, 'machine', lambda: 'arm64')
    monkeypatch.setattr(hardware, '_probe', lambda cmd: 'Apple M4' if cmd[0] == 'sysctl' else '')
    assert hardware.gpu_metrics()[0]['vendor'] == 'apple'
    providers = ['CoreMLExecutionProvider', 'CPUExecutionProvider']
    assert embed_runtime._provider('apple', 0, providers) == 'CoreMLExecutionProvider'
    assert embed_runtime._provider('apple', 256, providers) == 'CPUExecutionProvider'


@pytest.mark.parametrize(('vendor', 'name'), [('nvidia', 'CUDAExecutionProvider'), ('amd', 'ROCMExecutionProvider')])
def test_onnx_arena_and_unavailable_provider_fallback(vendor, name):
    provider, options = embed_runtime._provider(vendor, 3072, [name, 'CPUExecutionProvider'])
    assert provider == name and options['gpu_mem_limit'] == 3072 * 1024 ** 2
    assert embed_runtime._provider(vendor, 3072, ['CPUExecutionProvider']) == 'CPUExecutionProvider'


def test_docker_gpu_failure_falls_back_without_losing_limits_or_model(monkeypatch):
    monkeypatch.setattr(hardware.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(hardware, 'detect', lambda: {'native': [], 'docker': ['nvidia']})
    monkeypatch.setattr(hardware, '_container', lambda: None)
    monkeypatch.setattr(hardware, '_image', lambda config, rebuild: (config['gpu'], 'digest'))
    monkeypatch.setattr(hardware, 'cpu_count', lambda: 8)
    calls, saved = [], {}

    def run(cmd, check):
        calls.append(cmd)
        if '--gpus' in cmd:
            raise subprocess.CalledProcessError(125, cmd)

    monkeypatch.setattr(hardware.subprocess, 'run', run)
    monkeypatch.setattr(common, 'update_config', lambda **kw: saved.update(kw))
    args = SimpleNamespace(threads=3, batch_size=7, ram_mb=6000, vram_mb=4096)
    hardware.up_embed('local-model', False, 'auto', args)
    assert len(calls) == 2 and calls[1][-1] == 'cpu'
    for call in calls:
        assert call[call.index('--cpus') + 1] == '3'
        assert call[call.index('--memory') + 1] == '6000m'
        assert 'GRAFIT_EMBED_BATCH_SIZE=7' in call and 'GRAFIT_EMBED_MODEL=local-model' in call
        assert 'GRAFIT_EMBED_VRAM_MB=4096' in call and '--pull=never' in call
    assert saved == {'embed_url': 'http://127.0.0.1:6401'}


def test_offline_does_not_rebuild_for_foreign_image(monkeypatch):
    monkeypatch.setattr(offline, 'enabled', lambda: True)
    monkeypatch.setattr(hardware, '_probe', lambda cmd: 'different-digest')
    monkeypatch.setattr(hardware.subprocess, 'run', lambda *a, **kw: pytest.fail('network or mutation'))
    with pytest.raises(RuntimeError, match='Офлайн'):
        hardware._image(dict(gpu='cpu', model='pinned'), False)


def test_vector_comparison_counts_scale_and_measures_lost_neighbors(tmp_path, capsys):
    # После квантования все три вектора совпадут, хотя ближайшие соседи разные.
    vectors = np.array([[1., 0., 0., 0., 0., 0.], [1., .003, 0., 0., 0., 0.],
                        [1., .0029, 0., 0., 0., 0.]], dtype=np.float32)
    path = tmp_path / 'sample.npy'
    np.save(path, vectors)
    ap = argparse.ArgumentParser()
    hardware.register(ap.add_subparsers())
    args = ap.parse_args(['vector-bench', '--input', str(path), '--k', '1'])
    args.fn(args)
    formats = json.loads(capsys.readouterr().out)['formats']
    assert formats['fp32']['bytes'] == vectors.nbytes
    assert formats['fp16']['bytes'] == vectors.nbytes // 2
    assert formats['int8']['bytes'] == vectors.size + len(vectors) * 4
    assert formats['int8']['recall_at_k'] < formats['fp32']['recall_at_k']
    assert formats['int8']['mean_cosine_loss'] > formats['fp16']['mean_cosine_loss']
    np.testing.assert_array_equal(np.load(path), vectors)


@pytest.mark.parametrize('vectors', [[[0., 0.], [1., 2.]], [[float('nan')], [1.]]])
def test_undefined_cosine_not_reported_as_perfect_recall(vectors):
    with pytest.raises(ValueError):
        vector_bench.compare(vectors)
