"""Проверки дельты. GRAFIT_TEST_DOCKER=1 — ещё и одноразовый FalkorDB без томов проекта."""
from __future__ import annotations

import json
import os
import subprocess
import time
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

from grafit import _archives, common, incremental, index


def test_degenerate_graph_and_mass_changes_require_rebuild():
    assert not incremental.fingerprint([{"id": "a"}, {"id": "a"}], [])
    assert not incremental.fingerprint([{"id": "a"}], [{"s": "a", "t": "b", "rel": "x", "w": 1}])
    assert incremental.plan(None, [{"id": "a"}], [], {"nodes": 5000, "edges": 0}) is None


def test_link_order_does_not_invalidate_nodes_but_weight_and_multiplicity_do():
    def digest(links):
        rows = [{"id": "a"}, {"id": "b"}]
        incremental.fingerprint(rows, links)
        return rows[0]["outgoing"]

    edge = {"s": "a", "t": "b", "rel": "calls", "w": 1}
    loop = {**edge, "t": "a"}
    assert digest([edge, loop]) == digest([loop, edge])
    assert digest([edge, loop]) != digest([edge, loop, edge])
    assert digest([edge, loop]) != digest([{**edge, "w": 2}, loop])


@pytest.fixture(scope="module")
def isolated_db():
    if os.environ.get("GRAFIT_TEST_DOCKER") != "1":
        pytest.skip("GRAFIT_TEST_DOCKER=1 для запуска в отдельном контейнере FalkorDB")
    from redis.exceptions import ConnectionError
    container = subprocess.check_output([
        "docker", "run", "--pull=never", "--rm", "-d", "-e", "BROWSER=0", "-p", "127.0.0.1::6379",
        "falkordb/falkordb:latest"], text=True).strip()
    try:
        address = subprocess.check_output(["docker", "port", container, "6379/tcp"], text=True).strip()
        host, port = address.split(":")
        assert host == "127.0.0.1"
        for _ in range(50):
            try:
                db = common.connect(host, int(port))
                if db.connection.ping():
                    break
            except ConnectionError:
                time.sleep(0.1)
        else:
            pytest.fail("Временный FalkorDB не запустился")
        yield db, host, int(port)
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=True, capture_output=True)


@pytest.fixture
def project(isolated_db, tmp_path, monkeypatch):
    db, host, port = isolated_db
    home = tmp_path / "home"
    monkeypatch.setattr(common, "HOME", home)
    for attr, filename in (("META_PATH", "meta.json"), ("REGISTRY_PATH", "registry.json"),
                           ("CONFIG_PATH", "config.json")):
        monkeypatch.setattr(common, attr, home / filename)
    monkeypatch.setattr(common, "_LAYERS", ContextVar("layers", default={}))
    monkeypatch.setattr(common, "make_embedder", lambda *a, **kw: pytest.fail("нет вектора в тестовом кэше"))
    common.save_config({"model": "local", "dim": 4, "fastembed": "1.0"})
    root = tmp_path / "project"
    out = root / "graphify-out"
    out.mkdir(parents=True)
    name = common.sanitize(tmp_path.name)
    connection = common.emb_redis(host, port)

    def load(nodes, edges, **options):
        (out / "graph.json").write_text(json.dumps({"nodes": nodes, "links": edges}))
        vectors = {common.text_hash("local\\01.0", common.node_texts(n, {}, root=root)[1]):
                   ([0., 1., 0., 0.] if n["label"] == "newlabel" else [1., 0., 0., 0.]) for n in nodes}
        common.emb_cache_put(connection, "local", vectors)
        try:
            return index.index_project(root, graph=name, host=host, port=port, **options)
        finally:
            common.release_load_lock()

    return db.select_graph(name), out, load


def _read_graph(graph):
    return (graph.query("MATCH (n:Entity) RETURN n.id,n.label,n.source_file,n.source_location,"
                        "n.community,n.community_label,n.text ORDER BY n.id").result_set,
            graph.query("MATCH (a)-[e:LINK]->(b) RETURN a.id,b.id,e.relation,e.weight "
                        "ORDER BY a.id,b.id,e.relation,e.weight").result_set)


def test_delta_matches_rebuild_preserves_other_records_and_indexes(project):
    graph, out, load = project
    nodes = [{"id": i, "label": i, "community": 1} for i in ("old", "keep", "drop", "hub")]
    link = {"source": "hub", "target": "keep", "relation": "calls", "weight": 1}
    before = [link, link, {**link, "target": "old"}, {**link, "source": "drop"},
              {**link, "source": "old", "target": "old"}]
    assert not load(nodes, before)["incremental"]
    assert load(nodes, before)["skipped"]
    graph.query("MATCH (n:Entity {id:'hub'})-[r:LINK]->(:Entity {id:'keep'}) "
                "SET n.marker = true, r.marker = true")
    updated = [{"id": "moved", "label": "relocated", "source_file": "moved.py"},
               {"id": "keep", "label": "newlabel", "source_location": "L4"}, nodes[-1]]
    after = [link, {**link, "weight": 3}, {**link, "target": "moved", "relation": "imports"},
             {**link, "source": "moved", "target": "moved"}]
    assert load(updated, after)["incremental"]
    assert graph.query("MATCH (n:Entity {id:'hub'})-[r:LINK]->() WHERE r.marker = true "
                       "RETURN n.marker, count(r)").result_set == [[True, 1]]
    state = _read_graph(graph)
    assert graph.query("CALL db.idx.fulltext.queryNodes('Entity', 'newlabel') YIELD node "
                       "RETURN node.id").result_set == [["keep"]]
    assert graph.query("CALL db.idx.vector.queryNodes('Entity','embedding',1,vecf32([0,1,0,0])) "
                       "YIELD node RETURN node.id").result_set == [["keep"]]
    assert not load(updated, after, force=True)["incremental"]
    assert state == _read_graph(graph)
    (out / ".graphify_labels.json").write_text('{"1":"новая метка"}')
    assert load(updated, after)["incremental"]
    assert graph.query("MATCH (n:Entity {id:'hub'}) RETURN n.community_label").result_set == [["новая метка"]]
    assert load(updated, [link])["incremental"]
    assert _read_graph(graph)[1] == [["hub", "keep", "calls", 1]]


def test_restored_graph_preserves_indexes_and_accepts_next_delta(project, isolated_db, tmp_path):
    graph, out, load = project
    db, host, port = isolated_db
    nodes = [{"id": "a", "label": "newlabel"}, {"id": "b", "label": "caller"}]
    links = [{"source": "b", "target": "a", "relation": "calls", "weight": 2}]
    name = load(nodes, links)["graph"]
    common.save_registry({name: str(out.parent)})
    expected = _read_graph(graph)
    args = SimpleNamespace(host=host, port=port, archive=tmp_path / "snapshot.zip",
                           config_only=False, apply=True)
    _archives.backup(args)
    load(nodes[1:], [])
    _archives.restore(args)
    assert _read_graph(graph) == expected
    assert graph.query("CALL db.idx.fulltext.queryNodes('Entity','newlabel') YIELD node "
                       "RETURN node.id").result_set == [["a"]]
    assert graph.query("CALL db.idx.vector.queryNodes('Entity','embedding',1,vecf32([0,1,0,0])) "
                       "YIELD node RETURN node.id").result_set == [["a"]]
    assert not any(key.startswith("grafit_restore_") for key in _archives.live_graphs(db))
    assert load(nodes, [])["incremental"]
    assert _read_graph(graph) == (expected[0], [])


def test_body_only_change_and_new_ignore_survive_evicted_vectors(project, monkeypatch):
    graph, out, load = project
    root = out.parent
    path = root / "file.py"
    path.write_text("value = 1")
    nodes = [{"id": "app", "label": "value", "source_file": "file.py", "source_location": "L1"},
             {"id": "gone", "label": "generated", "source_file": "generated/file.py"}]
    links = [{"source": "app", "target": "gone"}]
    load(nodes, links)
    path.write_text("value = 2")
    assert load(nodes, links)["incremental"]
    assert "value = 2" in graph.query("MATCH (n:Entity {id:'app'}) RETURN n.text").result_set[0][0]
    (root / ".graphifyignore").write_text("generated/\n")
    monkeypatch.setattr(common, "emb_cache_get", lambda *a: {})
    assert load(nodes, links)["incremental"]
    assert graph.query("MATCH (n:Entity) RETURN n.id").result_set == [["app"]]
    assert _read_graph(graph)[1] == []


def test_failure_rolls_back_earlier_deletes_and_stale_revision_forces_rebuild(project):
    from redis import ResponseError
    graph, _, load = project
    nodes = [{"id": i, "label": i} for i in ("first", "second")]
    links = [{"source": "first", "target": "second"}]
    load(nodes, links)
    state = _read_graph(graph)
    revision = graph.query("MATCH (v:GrafitRevision) RETURN v.token").result_set[0][0]
    eid = graph.query("MATCH ()-[r:LINK]->() RETURN id(r)").result_set[0][0]
    patch = incremental.Patch(removed=["first"], deleted_edges=[eid],
                              nodes=[{"id": "second", "label": "changed", "emb": ["bad"]}])
    with pytest.raises(ResponseError):
        patch.apply(graph, revision, "failed")
    assert _read_graph(graph) == state
    assert incremental.current(graph, revision)
    # Остановка между выполненной транзакцией и сохранением meta.json.
    incremental.Patch(removed=["first"], deleted_edges=[eid]).apply(graph, revision, "interrupted")
    assert not load(nodes, links)["incremental"]
    assert _read_graph(graph) == state
