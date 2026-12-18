"""Проходы настоящего загрузчика без модели, сети, Git и внешнего FalkorDB."""
from __future__ import annotations

import argparse
import json
from contextvars import ContextVar
from functools import partial
import multiprocessing
import os
from types import SimpleNamespace

import pytest

from grafit import common, enrich, index, pipeline, refresh


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("GRAFIT_HOME", str(home))
    monkeypatch.setenv("GRAFIT_MAX_LOADS", "1")
    monkeypatch.delenv("GRAFIT_BACKGROUND", raising=False)
    monkeypatch.setattr(common, "HOME", home)
    for attr, filename in (("META_PATH", "meta.json"), ("REGISTRY_PATH", "projects.json"),
                           ("CONFIG_PATH", "config.json")):
        monkeypatch.setattr(common, attr, home / filename)
    monkeypatch.setattr(common, "_LAYERS", ContextVar("test_layers", default={}))
    common.save_config({"model": "local", "dim": 2, "fastembed": "1.0"})
    return home


def _project(root, *, absolute=False):
    out = root / "graphify-out"
    out.mkdir(parents=True)
    nodes = []
    for name in ("one", "two", "three"):
        file = root / (name + ".py")
        file.write_text(f"def {name}(): return 'private_{name}'\n")
        nodes.append(dict(id=name, label=name, source_file=str(file) if absolute else file.name,
                          source_location="L1", file_type="code"))
    (out / "graph.json").write_text(json.dumps({"nodes": nodes}))
    return root


class _Database:
    def __init__(self):
        self.connection = self
        self.live = {}
        self.pending = []
        self.reject = False

    def select_graph(self, name):
        return self

    def delete(self):
        self.pending.clear()

    def query(self, cypher, params=None):
        if cypher.startswith("UNWIND"):
            self.pending.extend(dict(row) for row in params["rows"])
        return SimpleNamespace(result_set=[[0 if "count(r)" in cypher else len(self.pending)]])

    def execute_command(self, command, tmp, name):
        assert command == "RENAME" and tmp != name
        if self.reject:
            raise ConnectionError("swap")
        self.live[name] = list(self.pending)


class _Model:
    def __init__(self):
        self.calls = []
        self.fail_at = None

    def embed(self, texts, **options):
        self.calls.append(texts)
        if len(self.calls) == self.fail_at:
            raise ConnectionError("interrupted")
        return [[1.0, 0.5] for text in texts]


def _offline(monkeypatch):
    db, model = _Database(), _Model()
    monkeypatch.setattr(common, "connect", lambda *args: db)
    monkeypatch.setattr(common, "emb_redis", lambda *args: None)
    monkeypatch.setattr(common, "make_embedder", lambda *args, **kw: model)
    monkeypatch.setattr(common, "fastembed_version", lambda: "1.0")
    monkeypatch.setattr(index, "_installed_version", lambda: "1.0")
    return db, model


def test_resume_after_interrupted_refresh_without_redis(home, monkeypatch):
    root = _project(home.parent / "p")
    db, model = _offline(monkeypatch)
    runs = []
    monkeypatch.setattr(refresh, "graphify_update", lambda root, force: runs.append(root))
    model.fail_at = 2
    with pytest.raises(ConnectionError, match="interrupted"):
        refresh.refresh_project(root, index_kw={"batch": 1})
    assert not db.live and not common.load_meta()
    assert pipeline.progress()[0]["state"] == "failed"
    first = model.calls[0][0]
    model.calls.clear()
    model.fail_at = None
    refresh.refresh_project(root, index_kw={"batch": 2})
    assert runs == [root]
    assert pipeline.progress()[0]["resumed"] == 1
    assert [len(chunk) for chunk in model.calls] == [2] and first not in model.calls[0]
    assert {row["id"] for row in db.live["p"]} == {"one", "two", "three"}
    assert common.load_meta()["p"]["fastembed"] == "1.0"
    assert all(b"private_one" not in f.read_bytes() for f in home.rglob("*") if f.is_file())


@pytest.mark.parametrize("change", ["source", "model", "implementation", "no_cache"])
def test_checkpoint_is_not_reused_for_incompatible_load(home, monkeypatch, change):
    root = _project(home.parent / "p")
    db, model = _offline(monkeypatch)
    model.fail_at = 2
    with pytest.raises(ConnectionError):
        index.index_project(root, batch=1)
    if change == "source":
        (root / "three.py").write_text("value = 22")
    elif change == "model":
        common.update_config(chosen_model="different")
    elif change == "implementation":
        common.update_config(fastembed="2.0")
        monkeypatch.setattr(common, "fastembed_version", lambda: "2.0")
    model.calls.clear()
    model.fail_at = None
    index.index_project(root, no_cache=change == "no_cache")
    assert pipeline.progress()[0]["resumed"] == 0
    assert len(model.calls[0]) == 3 and len(db.live["p"]) == 3


def test_failed_model_switch_keeps_live_graph_and_retries_from_checkpoint(home, monkeypatch):
    root = _project(home.parent / "p")
    db, model = _offline(monkeypatch)
    index.index_project(root)
    old, meta = db.live["p"], common.load_meta()
    common.update_config(chosen_model="e5-new")
    assert refresh.plan("p", root)["stale"]
    assert not refresh.plan("p", root, allow_chosen=False)["stale"]
    db.reject = True
    with pytest.raises(ConnectionError, match="swap"):
        refresh.refresh_project(root)
    assert db.live["p"] == old and common.load_meta() == meta
    assert common.load_config()["model"] == "local"
    assert all(text.startswith("passage: ") for text in model.calls[-1])
    db.reject = False
    model.calls.clear()
    refresh.refresh_project(root)
    assert not model.calls and pipeline.progress()[0]["resumed"] == 3
    assert common.load_meta()["p"]["model"] == common.load_config()["model"] == "e5-new"


def test_identical_worktree_files_reuse_analysis_not_changed_snippets(home, monkeypatch):
    a = _project(home.parent / "a")
    b = _project(home.parent / "b", absolute=True)
    db, _ = _offline(monkeypatch)
    index.index_project(a)
    (b / "one.py").write_text("def one(): return 42")
    index.index_project(b)
    assert {r["project"]: r["reused_files"] for r in pipeline.progress()} == {"a": 0, "b": 2}
    assert "private_one" in db.live["a"][0]["text"]
    assert "return 42" in db.live["b"][0]["text"]
    assert db.live["b"][0]["sf"] == "one.py"
    assert db.live["b"][1]["text"] == db.live["a"][1]["text"]


def test_pause_excludes_wait_from_rate_and_eta(home, monkeypatch):
    clock = SimpleNamespace(now=0)

    def unpause(_):
        assert pipeline.progress()[0]["state"] == "paused"
        clock.now += 60
        pipeline.set_paused(False)

    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: clock.now,
                                                        time=lambda: clock.now, sleep=unpause))
    with pipeline.job("p") as job:
        job.begin("embedding", 100, 20)
        clock.now += 2
        pipeline.set_paused(True)
        job.advance(40)
        row = pipeline.progress()[0]
        assert row["percent"] == 40 and row["speed"] == 10 and row["eta"] == 6
    assert not pipeline.is_paused()


def test_cli_limits_confine_only_worker_resources(home, monkeypatch, capsys):
    import resource
    parser = argparse.ArgumentParser()
    pipeline.register(parser.add_subparsers())
    args = parser.parse_args(["indexing", "limits", "--cpu", "1", "--ram-mb", "8192", "--json"])
    args.fn(args)
    assert json.loads(capsys.readouterr().out)["limits"]["cpu"] == 1
    previous = os.getenv("OMP_NUM_THREADS")
    state = SimpleNamespace(cap=(resource.RLIM_INFINITY, resource.RLIM_INFINITY))
    monkeypatch.setattr(resource, "getrlimit", lambda k: state.cap)
    monkeypatch.setattr(resource, "setrlimit", lambda k, cap: setattr(state, "cap", cap))
    with pipeline.job("p") as job:
        assert job.cpu == 1 and os.getenv("OMP_NUM_THREADS") == "1"
        assert state.cap[0] == 8192 << 20
    assert state.cap[0] == resource.RLIM_INFINITY and os.getenv("OMP_NUM_THREADS") == previous


def _overlap(item, embedding, analyzed, **options):
    """В spawned worker B должен войти в augment при занятом слоте загрузки A."""
    name, root = item
    with pytest.MonkeyPatch.context() as changes:
        _, model = _offline(changes)
        if name == "a":
            embed = model.embed

            def synchronize(texts, **kw):
                embedding.set()
                assert analyzed.wait(5), "подготовка B заблокирована эмбеддингами A"
                return embed(texts, **kw)

            changes.setattr(model, "embed", synchronize)
        else:
            augment = enrich.augment

            def synchronize(*args, **kw):
                assert embedding.wait(5), "A не получил слот заливки"
                augment(*args, **kw)
                analyzed.set()

            changes.setattr(enrich, "augment", synchronize)
        return refresh.refresh_project(root, graph=name, **options)


def test_all_stale_overlaps_analysis_with_embedding_under_one_load_slot(home, monkeypatch):
    for name in ("a", "b"):
        root = _project(home.parent / name)
        common.save_meta(name, root=str(root))
    pipeline.limits(jobs=2)
    with multiprocessing.get_context("spawn").Manager() as manager:
        monkeypatch.setattr(refresh, "_refresh_one", partial(_overlap, embedding=manager.Event(),
                                                              analyzed=manager.Event()))
        result = list(refresh.refresh_all_stale(skip_graphify=True))
    assert len(result) == 2 and all("залит" in s for s in result)
    assert {name: m["nodes"] for name, m in common.load_meta().items()} == {"a": 3, "b": 3}
