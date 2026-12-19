"""Параметры одного процесса fastembed; этот модуль также входит в Docker-образ."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import threading

MIB = 1024 ** 2
PROVIDERS = {"nvidia": "CUDAExecutionProvider", "amd": "ROCMExecutionProvider",
             "apple": "CoreMLExecutionProvider", "cpu": "CPUExecutionProvider"}


def cpu_count() -> int:
    """Лимит Docker --cpus не отражается в os.cpu_count()/sched_getaffinity."""
    count = os.cpu_count() or 1
    if hasattr(os, "sched_getaffinity"):
        count = min(count, len(os.sched_getaffinity(0)))
    quota = Path("/sys/fs/cgroup/cpu.max")
    if quota.is_file():
        ticks, period = quota.read_text().split()
        if ticks != "max":
            count = min(count, max(1, int(ticks) // int(period)))
    return max(1, count)


def tune_threads(requested: int) -> int:
    count = cpu_count()
    if requested:
        return min(requested, count)
    import psutil
    # Ограничиваемся физическими ядрами и не отбираем у других процессов уже
    # занятые ядра. Проба только при старте, никогда на пути отдельного запроса.
    physical = psutil.cpu_count(logical=False) or count
    free = round(physical * (1 - psutil.cpu_percent(interval=.1) / 100))
    return min(count, max(1, free), 8)


def enforce_ram(limit_mb: int) -> None:
    """В Docker участвует cgroup, на хосте ограничиваем RSS отдельного процесса.

    RLIMIT_AS обрезал бы адресное пространство драйвера, а не занятую RAM.
    После превышения нельзя оставлять работающую сессию с удерживаемой ареной.
    """
    if not limit_mb or os.environ.get("GRAFIT_EMBED_CONTAINER") == "1":
        return
    import psutil
    process = psutil.Process()

    def watch():
        import time
        while process.memory_info().rss <= limit_mb * MIB:
            time.sleep(0.2)
        logging.error("grafit-embed: превышен лимит RAM %s МиБ", limit_mb)
        os._exit(137)

    threading.Thread(target=watch, name="embed-ram", daemon=True).start()


def _provider(gpu, vram_mb, available):
    if gpu == "auto":
        gpu = next((key for key, name in PROVIDERS.items() if name in available), "cpu")
    name = PROVIDERS[gpu]
    if name not in available or (gpu == "apple" and vram_mb):
        # CoreML использует общую память: лимита GPU-арены у него нет.
        logging.warning("%s недоступен с указанными ограничениями, используется CPU", name)
        return PROVIDERS["cpu"]
    if gpu != "cpu" and vram_mb:
        return (name, {"gpu_mem_limit": vram_mb * MIB, "arena_extend_strategy": "kSameAsRequested"})
    return name


def load_model(model, threads, gpu, ram_mb, vram_mb):
    import fastembed
    import onnxruntime as ort
    from onnxruntime.capi import onnxruntime_pybind11_state as state

    if fastembed.__version__ != "0.8.0":
        raise RuntimeError("grafit-embed требует fastembed==0.8.0 для совместимости векторов")
    provider = _provider(gpu, vram_mb, ort.get_available_providers())
    name = provider if isinstance(provider, str) else provider[0]
    offline = os.getenv("HF_HUB_OFFLINE", "").upper() in ("1", "TRUE", "YES", "ON")

    def start(selected):
        encoder = fastembed.TextEmbedding(model_name=model, threads=threads, providers=[selected],
                                          local_files_only=offline, enable_cpu_mem_arena=not ram_mb)
        dim = len(next(iter(encoder.embed(["warmup"]))))
        return encoder, dim, encoder.model.model.get_providers()[0]

    if name == PROVIDERS["cpu"]:
        return start(name)
    try:
        if name == PROVIDERS["nvidia"] and hasattr(ort, "preload_dlls"):
            ort.preload_dlls()
        result = start(provider)
    except (state.Fail, state.RuntimeException, state.EPFail, OSError, RuntimeError) as exc:
        logging.warning("Ошибка загрузки %s (%s), используется CPU", name, type(exc).__name__)
    else:
        if result[2] != name:
            logging.warning("ONNX Runtime не активировал %s, используется %s", name, result[2])
        return result
    return start(PROVIDERS["cpu"])


class BatchTuner:
    """Подбор на реальных запросах без второго экземпляра модели или тестового трафика."""

    def __init__(self, threads, gpu, batch_size, ram_mb, vram_mb):
        self.limit = min(32, batch_size or (32 if gpu else 8 * threads))
        # До измерений избегаем больших скачков под низким лимитом памяти.
        if not batch_size:
            for budget in (ram_mb, vram_mb if gpu else 0):
                if budget:
                    self.limit = min(self.limit, max(1, budget // 128))
        # Квант нельзя прервать внутри ONNX. До первых измерений ограничиваем
        # его и для явного batch_size: это верхняя граница, не требование заполнить.
        self.initial = min(self.limit, 8 if gpu else max(4, min(8, 2 * threads)))
        self.sizes = {}
        self.rates = {}

    def size(self, bucket):
        return self.sizes.get(bucket, self.initial)

    def record(self, bucket, count, seconds):
        if seconds <= 0:
            return
        # Цель — около 250 мс на квант. Медленный неполный пакет тоже может
        # уменьшить квант; растим его только по полным пакетам той же длины.
        rate = count / seconds
        if seconds > .25:
            self.sizes[bucket] = max(1, count // 2)
        elif count != self.size(bucket):
            return
        elif seconds < .125 and rate > self.rates.get(bucket, 0) * 1.05:
            self.sizes[bucket] = min(self.limit, count * 2)
        self.rates[bucket] = rate
