"""Сравнение компактных векторов с точным FP32-поиском без изменения индекса."""
from __future__ import annotations

import json
from pathlib import Path

from . import common


def compare(vectors, k=10):
    """Запросы остаются FP32, меняется только хранение документов; исключаем self-hit."""
    import numpy as np

    original = np.asarray(vectors, dtype=np.float32)
    if original.ndim != 2 or min(original.shape) < 1 or len(original) < 2:
        raise ValueError("Нужна матрица минимум из двух непустых векторов")
    if k <= 0:
        raise ValueError("k должен быть положительным")
    if not np.isfinite(original).all():
        raise ValueError("Векторы не должны содержать NaN или Inf")
    n, dim = original.shape
    k = min(k, n - 1)
    indices = np.linspace(0, n - 1, min(n, 128), dtype=int)
    def lengths(matrix):
        # Разница FP16/FP32 часто меньше машинного эпсилона FP32.
        return np.sqrt(np.einsum("ij,ij->i", matrix, matrix, dtype=np.float64))[:, None]

    norms = lengths(original)
    if not np.isfinite(norms).all() or not np.all(norms):
        raise ValueError("Для косинусного поиска нужны конечные ненулевые нормы")
    queries = original[indices] / norms[indices].astype(np.float32)

    def neighbors(matrix, lengths):
        scores = queries @ matrix.T
        scores /= lengths.T
        scores[np.arange(len(indices)), indices] = -np.inf
        # Одинаковые оценки разрешаются по исходной позиции для всех форматов.
        return np.argsort(-scores, axis=1, kind="stable")[:, :k]

    reference = neighbors(original, norms)
    formats = {"fp32": {"bytes": original.nbytes, "saved_pct": 0., "recall_at_k": 1.,
                        "top1_agreement": 1., "mean_cosine_loss": 0.}}

    def measure(name, restored, size):
        restored_norms = lengths(restored)
        if not np.isfinite(restored_norms).all() or not np.all(restored_norms):
            raise ValueError(f"Векторы не представимы в {name}")
        actual = neighbors(restored, restored_norms)
        hits = sum(len(set(a).intersection(b)) for a, b in zip(reference, actual))
        cosine = np.einsum("ij,ij->i", restored, original, dtype=np.float64)
        cosine /= restored_norms[:, 0] * norms[:, 0]
        formats[name] = {"bytes": size, "saved_pct": 100. * (1 - size / original.nbytes),
                         "recall_at_k": hits / (k * len(indices)),
                         "top1_agreement": float(np.mean(actual[:, 0] == reference[:, 0])),
                         "mean_cosine_loss": float(np.mean(1 - np.clip(cosine, -1, 1)))}

    fp16 = original.astype(np.float16)
    measure("fp16", fp16.astype(np.float32), fp16.nbytes)
    del fp16
    # Симметричная квантизация: индивидуальный масштаб FP32 тоже занимает место.
    scale = np.max(np.abs(original), axis=1, keepdims=True) / 127
    encoded = np.rint(original / scale).astype(np.int8)
    measure("int8", encoded * scale, encoded.nbytes + scale.nbytes)
    return {"vectors": n, "dim": dim, "queries": len(indices), "k": k, "formats": formats}


def _run(args):
    if not 2 <= args.limit <= 8192:
        raise SystemExit("--limit: от 2 до 8192")
    try:
        if args.input:
            import numpy as np
            data = np.load(args.input, allow_pickle=False, mmap_mode="r")
            if not isinstance(data, np.ndarray) or data.ndim != 2 or data.dtype.kind not in "fiu":
                raise ValueError("Нужен файл .npy с числовой матрицей")
            vectors = data[:args.limit]
        else:
            graph = common.connect(args.host, args.port).select_graph(common.graph_name(args.graph))
            rows = graph.query("MATCH (n:Entity) WHERE n.embedding IS NOT NULL "
                               "RETURN n.embedding ORDER BY n.id LIMIT $limit",
                               params={"limit": args.limit}).result_set
            vectors = [row[0] for row in rows]
        result = compare(vectors, args.k)
    except (ValueError, OSError) as exc:
        raise SystemExit(f"vector-bench: {exc}") from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))


def register(sub):
    parser = sub.add_parser("vector-bench", help="Объём и потери точности FP16/INT8 относительно FP32")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--graph", help="Граф FalkorDB (по умолчанию текущий проект)")
    source.add_argument("--input", type=Path, help="Локальная матрица .npy вместо графа")
    parser.add_argument("--limit", type=int, default=2048, help="Число векторов (2–8192)")
    parser.add_argument("--k", type=int, default=10, help="Глубина оценки recall@k")
    parser.set_defaults(fn=_run)
