"""Малая правка графа за одну транзакцию FalkorDB. База сравнения — сам граф.

Отпечатки живут рядом с данными, а не в ещё одном файле: при остановке процесса
между записью в БД и публикацией meta.json несовпадение ревизий запрещает skip.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, field

from . import common

# Один запрос без разбиения на транзакции. Большие изменения дешевле и безопаснее
# залить в отдельный граф, не удерживая блокировку читателей на время всей сборки.
MAX_NODES = 200
MAX_EDGES = 1000

NODE_PROPERTIES = (
    "id:r.id, label:r.label, file_type:r.ft, source_file:r.sf, source_location:r.loc, "
    "community:r.comm, community_label:r.clabel, text:r.text, embedding:vecf32(r.emb), "
    "grafit_hash:r.digest, grafit_links:r.outgoing"
)
CREATE_EDGES = (
    "MATCH (a:Entity {id:r.s}), (b:Entity {id:r.t}) "
    "CREATE (a)-[:LINK {relation:r.rel, weight:r.w}]->(b)"
)


def _digest(value) -> str:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return hashlib.blake2b(payload.encode(), digest_size=16).hexdigest()


def fingerprint(rows: list[dict], edges: list[dict], *, job=None) -> bool:
    """До добавления векторов: их ключ уже учитывает модель и весь текст эмбеддинга."""
    if job:
        job.begin("fingerprinting", len(rows) + len(edges))
    ids = {r["id"] for r in rows}
    valid = len(ids) == len(rows) and all(isinstance(i, str) and i for i in ids)
    outgoing = defaultdict(list)
    for i, e in enumerate(edges, 1):
        if job and i % 1024 == 0:
            job.advance(i)
        if e["s"] not in ids or e["t"] not in ids:
            valid = False
        outgoing[e["s"]].append(_digest((e["t"], e["rel"], e["w"])))
    for i, r in enumerate(rows, 1):
        r["digest"] = _digest(r)
        group = outgoing.get(r["id"])
        r["outgoing"] = _digest(sorted(group)) if group else ""
        if job and (i % 1024 == 0 or i == len(rows)):
            job.advance(len(edges) + i)
    return valid


def current(graph, revision: str) -> bool:
    """Маркер отдельной метки не попадает в поиск и обходы :Entity."""
    return graph.ro_query("MATCH (v:GrafitRevision) RETURN v.token").result_set == [[revision]]


@dataclass
class Patch:
    removed: list[str] = field(default_factory=list)
    nodes: list[dict] = field(default_factory=list)
    signatures: list[dict] = field(default_factory=list)
    deleted_edges: list[int] = field(default_factory=list)
    edges: list[dict] = field(default_factory=list)

    def apply(self, graph, previous: str, revision: str) -> None:
        """Агрегации разделяют фазы: следующая выполняется один раз, а не для каждой строки.

        Сначала убираем связи (включая входящие), затем вершины. Защита ревизией
        находится в самом запросе. Исключение сервера откатывает его целиком.
        """
        clauses = ["MATCH (v:GrafitRevision {token:$previous})"]
        params = {"previous": previous, "revision": revision}
        for key, data, action in (
            ("deleted", self.deleted_edges, "MATCH ()-[e:LINK]->() WHERE id(e) IN $deleted DELETE e"),
            ("removed", self.removed, "MATCH (n:Entity) WHERE n.id IN $removed DELETE n"),
            ("nodes", self.nodes, "UNWIND $nodes AS r MERGE (n:Entity {id:r.id}) "
                                  "SET n = {" + NODE_PROPERTIES + "}"),
            ("signatures", self.signatures, "UNWIND $signatures AS r MATCH (n:Entity {id:r.id}) "
                                            "SET n.grafit_links = r.outgoing"),
            ("edges", self.edges, "UNWIND $edges AS r " + CREATE_EDGES),
        ):
            if data:
                params[key] = data
                clauses.extend((action, "WITH v, count(*) AS affected"))
        clauses.append("SET v.token = $revision RETURN v.token")
        if graph.query(" ".join(clauses), params=params).result_set != [[revision]]:
            raise RuntimeError("ревизия графа изменилась во время индексации")


def plan(graph, rows: list[dict], edges: list[dict], meta: dict) -> Patch | None:
    """Сверяем только id и отпечатки. Рёбра читаем лишь у изменившихся источников."""
    if abs(len(rows) - meta["nodes"]) > MAX_NODES or abs(len(edges) - meta["edges"]) > MAX_EDGES:
        return None
    state = common.query_all(graph, "MATCH (n:Entity) RETURN n.id, n.grafit_hash, n.grafit_links", "n.id")
    old = {ident: (digest, outgoing) for ident, digest, outgoing in state}
    if len(old) != len(state) or len(old) != meta["nodes"]:
        return None
    patch = Patch()
    sources = set()
    for r in rows:
        ident = r["id"]
        digest, outgoing = old.pop(ident, (None, ""))
        if digest != r["digest"]:
            patch.nodes.append(r)
        elif outgoing != r["outgoing"]:
            patch.signatures.append({"id": ident, "outgoing": r["outgoing"]})
        if outgoing != r["outgoing"]:
            sources.add(ident)
    patch.removed = list(old)
    sources.update(i for i, (_, outgoing) in old.items() if outgoing)
    if len(patch.removed) + len(patch.nodes) + len(patch.signatures) > min(MAX_NODES, max(8, len(rows) // 4)):
        return None
    if sources:
        # По id ребра удаляем ровно лишние экземпляры, сохраняя параллельные связи,
        # петли и даже неизменные рёбра узла с тысячами потребителей.
        existing = defaultdict(list)
        for s, t, rel, weight, eid in common.query_all(
                graph, "MATCH (a:Entity)-[e:LINK]->(b:Entity) WHERE a.id IN $sources "
                       "RETURN a.id, b.id, e.relation, e.weight, id(e)", "id(e)", {"sources": list(sources)}):
            existing[s, t, rel, weight].append(eid)
        for e in edges:
            if e["s"] not in sources:
                continue
            ids = existing.get((e["s"], e["t"], e["rel"], e["w"]))
            if ids:
                ids.pop()
            else:
                patch.edges.append(e)
        patch.deleted_edges = [eid for ids in existing.values() for eid in ids]
    added, deleted = len(patch.edges), len(patch.deleted_edges)
    if added + deleted > MAX_EDGES or meta["edges"] + added - deleted != len(edges):
        return None
    return patch
