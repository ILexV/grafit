"""Eval-харнесс: recall@5/@10, MRR@10 по золотому набору; сравнение конфигураций.

Совпадение: ожидаемая подстрока входит в source_file ИЛИ label (без регистра).
Золотой набор — JSON [{"q": "...", "expect": ["substr", ...]}, ...].
"""
from __future__ import annotations
import json
from pathlib import Path
from . import common, dupes, nav, search

DEFAULT_GOLDEN = Path(__file__).resolve().parent / "data" / "golden.example.json"


def _matches(row, expects):
    sf = (row[3] or "").lower(); lbl = (row[1] or "").lower()
    return any(e in sf or e in lbl for e in expects)


def _evaluate(graph, embed_fn, gold, opts):
    rec5 = rec10 = mrr = 0
    misses = []
    for item in gold:
        q, exp = item["q"], [e.lower() for e in item["expect"]]
        rows = search.search(graph, embed_fn(q), q, k=10, **opts)
        ranks = [i + 1 for i, r in enumerate(rows) if _matches(r, exp)]
        if ranks:
            mrr += 1 / ranks[0]; rec10 += 1
            if ranks[0] <= 5:
                rec5 += 1
        else:
            misses.append(q)
    n = len(gold) or 1
    return rec5 / n, rec10 / n, mrr / n, misses


def rank_metrics(ranks):
    """Ранги от единицы; отсутствие ожидаемого определения тоже входит в знаменатель."""
    n = len(ranks)
    return {"queries": n,
            "recall@5": sum(r is not None and r <= 5 for r in ranks) / n if n else None,
            "mrr@10": sum(1 / r for r in ranks if r and r <= 10) / n if n else None}


def quality_report(graph, embed_fn, gold):
    """Эталон по полным путям. Пропавшие узлы не превращаются в успешные проверки."""
    misses, ranks = [], []
    for item in gold["queries"]:
        q = item["q"]
        result = search.search_ex(graph, embed_fn(q), q, k=10, kind=item.get("kind", "prod"))
        rows = result["rows"] if search.result_quality(result) != "none" else ()
        rank = next((i for i, r in enumerate(rows, 1)
                     if f"{r[3]}:{nav._bare(r[1])}" == item["expect"]), None)
        if rank is None or rank > 5:
            misses.append({"question": q, "rank": rank})
        ranks.append(rank)
    metrics = rank_metrics(ranks)
    for key in ("calls", "tests", "non_duplicates"):
        found = checked = 0
        cases = gold.get(key, [])
        cache = {}
        for src, dest in cases:
            if src not in cache:
                node = nav.resolve_node(graph, src)
                hits = None
                if node and key == "tests":
                    hits = {t["sf"] for t in nav.test_hits(graph, src)}
                elif node and key == "calls":
                    rows, _ = nav.expand(graph, [node["id"]], "out", {"calls", "calls_ts"}, 1, 1000)
                    hits = {r["id"] for r in rows}
                elif node:
                    res = dupes.similar(graph, src, k=10)
                    if res is not None:
                        hits = {r[0] for r in res["candidates"]}
                cache[src] = hits
            hits = cache[src]
            target = {"id": dest} if key == "tests" else nav.resolve_node(graph, dest)
            if hits is None or not target:
                misses.append({"missing": [src, dest]})
                continue
            checked += 1
            if target["id"] in hits:
                found += 1
            if (target["id"] in hits) == (key == "non_duplicates"):
                misses.append({key: [src, dest]})
        metrics[key] = {"checked": checked, "expected": len(cases)}
        if key == "non_duplicates":
            metrics[key]["false_positive_rate"] = found / checked if checked else None
        else:
            metrics[key]["recall"] = found / len(cases) if cases else None
    return {"metrics": metrics, "misses": misses}


def run_eval(graph=None, golden=None, host="localhost", port=6399, threads=4):
    cfg = common.load_config()
    if not cfg:
        raise SystemExit("config нет — сначала `grafit load` хотя бы для одного проекта")
    gold = json.loads(Path(golden or DEFAULT_GOLDEN).read_text(encoding="utf-8"))
    name = common.graph_name(graph)
    common.use_layers(name)
    g = common.connect(host, port).select_graph(name)

    embedder = search.get_embedder(cfg, threads=threads)
    qcache: dict = {}

    def embed_fn(q):
        if q not in qcache:
            qcache[q] = search.embed_query(embedder, cfg, q)
        return qcache[q]

    if isinstance(gold, dict):
        report = quality_report(g, embed_fn, gold)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return report

    reranker, rname = search.get_reranker(threads=threads)
    configs = [
        ("чистый вектор", dict(hybrid=False, drop_generic=False, test_penalty=0.0, reranker=None)),
        ("+фильтр+штраф", dict(hybrid=False, drop_generic=True, test_penalty=0.5, reranker=None)),
        ("+гибрид RRF", dict(hybrid=True, drop_generic=True, test_penalty=0.5, reranker=None)),
        ("+реранк", dict(hybrid=True, drop_generic=True, test_penalty=0.5, reranker=reranker)),
    ]
    print(f"граф '{name}', золотых запросов: {len(gold)}, реранкер: {rname}")
    print(f"{'конфигурация':<18} {'recall@5':>9} {'recall@10':>10} {'MRR@10':>8}")
    last_misses = []
    for cname, opts in configs:
        r5, r10, mrr, misses = _evaluate(g, embed_fn, gold, opts)
        print(f"{cname:<18} {r5:>9.2f} {r10:>10.2f} {mrr:>8.3f}")
        last_misses = misses
    if last_misses:
        print("\nпромахи:")
        for q in last_misses:
            print(f"  ✗ {q}")
