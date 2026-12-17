"""Снимки рабочего дерева, обновления на сохранении и безопасная очистка без живой БД."""
import json
import os
import subprocess
import sys
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

from grafit import cleanup, cli, common, refresh, sources


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "grafit"
    monkeypatch.setattr(common, "HOME", home)
    for attr, filename in (("META_PATH", "meta.json"), ("REGISTRY_PATH", "projects.json"),
                           ("CONFIG_PATH", "config.json")):
        monkeypatch.setattr(common, attr, home / filename)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("value = 1\n")
    (root / ".graphifyignore").write_text("gen/\n")
    (root / ".gitignore").write_text("ignored/\ngraphify-out/\n")
    return root


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True, env={"PATH": os.environ["PATH"],
                                                       "GIT_CONFIG_GLOBAL": os.devnull})


@pytest.fixture
def repo(project):
    _git(project, "init", "-q")
    _git(project, "add", "-A")
    _git(project, "commit", "-qm", "base")
    return project


def _publish(root):
    pats = common.load_ignore_patterns(root)
    snapshot = sources.capture("proj", root, pats)
    snapshot.save("proj")
    common.save_meta("proj", root=str(root), commit=snapshot.git.get("commit", ""),
                     source_sha=snapshot.sha, index_version=sources.INDEX_VERSION,
                     ignore_sha=common.ignore_sha(pats))
    return snapshot


def test_saved_untracked_revert_and_rename(repo):
    _publish(repo)
    added = repo / "новый файл.py"
    added.write_text("x = 1")
    for sub in ("ignored", "gen", "secrets", "graphify-out"):
        (repo / sub).mkdir()
        (repo / sub / "data.json").write_text("{}")
    (repo / "external.py").symlink_to(repo / "app.py")
    f = common.graph_freshness("proj")
    assert f["code_changed"] == [added.name] and common.is_stale(f)
    assert _publish(repo).files.keys() == {added.name, "app.py"}
    assert not refresh.plan("proj", repo)["stale"]
    added.unlink()
    _git(repo, "mv", "app.py", "moved.py")
    assert common.graph_freshness("proj")["code_changed"] == ["app.py", "moved.py", added.name]
    _publish(repo)
    _git(repo, "mv", "moved.py", "app.py")
    assert common.graph_freshness("proj")["code_changed"] == ["app.py", "moved.py"]


def test_dirty_snapshot_remembers_reversion_even_when_git_clean(repo):
    app = repo / "app.py"
    app.write_text("value = 2\n")
    _publish(repo)
    assert common.graph_freshness("proj")["changed"] == []
    _git(repo, "restore", "app.py")
    f = common.graph_freshness("proj")
    assert f["code_changed"] == ["app.py"] and common.is_stale(f)
    app.write_text("value = 2\n")
    _git(repo, "commit", "-qam", "already indexed")
    assert not common.is_stale(common.graph_freshness("proj"))


def test_hashes_without_git_distinguish_touch_from_backdated_save(project, monkeypatch):
    _publish(project)
    app = project / "app.py"
    original = app.stat().st_mtime_ns
    app.touch()
    assert not refresh.plan("proj", project)["stale"]
    app.write_text("value = 3\n")
    os.utime(app, ns=(original, original))
    assert refresh.plan("proj", project)["stale"]
    assert "app.py" in common.freshness_report("proj")
    _publish(project)
    monkeypatch.setattr(common, "file_sha", lambda path: pytest.fail(f"повторное чтение {path}"))
    assert not common.is_stale(common.graph_freshness("proj"))


def test_failed_extraction_keeps_snapshot_and_releases_lock(repo, monkeypatch):
    before = _publish(repo)
    (repo / "new.py").write_text("x = 2")
    monkeypatch.setattr(refresh, "graphify_update", lambda *a, **kw: False)
    with pytest.raises(RuntimeError, match="graphify update"):
        refresh.refresh_project(repo)
    assert common.load_meta()["proj"]["source_sha"] == before.sha
    assert common.graph_freshness("proj")["code_changed"] == ["new.py"]
    assert common.become_active_loader("proj")
    common.release_project_lock()


def test_watch_restarts_quiet_window_on_second_save_to_same_file(repo, monkeypatch):
    _publish(repo)
    app = repo / "app.py"
    app.write_text("value = 2\n")
    clock = SimpleNamespace(now=0)

    def tick(delay):
        clock.now += delay
        if clock.now == 1:
            app.write_text("value = 3\n")
        assert clock.now <= 3

    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=tick))
    monkeypatch.setattr(refresh, "refresh_project", lambda *a, **kw: (clock.now, app.read_text()))
    watch = refresh.watch_project(repo, debounce=2, interval=1)
    assert next(watch) == (3, "value = 3\n")


def test_load_same_graph_json_tracks_changed_body_and_upgrades_old_graph(repo, monkeypatch):
    out = repo / "graphify-out"
    out.mkdir()
    graph = out / "graph.json"
    graph.write_text(json.dumps({"nodes": [{"id": "app", "label": "value", "source_file": "app.py",
                                            "file_type": "code", "source_location": "L1"}]}))
    common.save_meta("proj", root=str(repo), commit=common.git_info(repo)["commit"],
                     graph_sha=common.file_sha(graph), ignore_sha=common.ignore_sha(common.load_ignore_patterns(repo)))
    assert refresh.plan("proj", repo)["stale"]
    published = []
    rows = []

    def query(q, params=None):
        if params:
            rows.extend(params["rows"])
        return SimpleNamespace(result_set=[[len(rows)]])

    target = SimpleNamespace(query=query, delete=rows.clear)
    db = SimpleNamespace(select_graph=lambda name: target,
                         connection=SimpleNamespace(execute_command=lambda *a: published.append(list(rows))))
    common.save_config({"model": "test", "dim": 1})
    monkeypatch.setattr(common, "_LAYERS", ContextVar("test_layers", default={}))
    monkeypatch.setattr(common, "connect", lambda *a: db)
    monkeypatch.setattr(common, "emb_redis", lambda *a: None)
    monkeypatch.setattr(common, "emb_cache_get", lambda c, m, hashes: {h: [1.0] for h in hashes})
    monkeypatch.setattr(refresh, "graphify_update", lambda *a, **kw: True)
    refresh.load_coalesced("proj", project=repo)
    refresh.load_coalesced("proj", project=repo)
    assert len(published) == 1
    (repo / "app.py").write_text("value = 7\n")
    refresh.refresh_project(repo)
    assert len(published) == 2 and "value = 7" in published[-1][0]["text"]
    assert not refresh.plan("proj", repo)["stale"]
    sources.manifest_path("proj").unlink()
    assert refresh.plan("proj", repo)["stale"]


def test_cleanup_cli_dry_by_default_only_registered_missing_paths(project, monkeypatch, capsys):
    gone = str(project.parent / "gone")
    link = project.parent / "broken"
    link.symlink_to(gone)
    registry = {"live": str(project), "gone": gone, "broken": str(link), "invalid": "relative",
                "conflict": gone, "moved": gone, "busy": gone}
    common.save_registry(registry)
    common.save_meta("gone", root=gone)
    common.save_meta("conflict", root=str(project))
    common.save_meta("unregistered", root=gone)
    common.request_rerun("busy")
    deleted = []
    db = SimpleNamespace(connection=SimpleNamespace(execute_command=lambda cmd: [*registry, "unregistered"]),
                         select_graph=lambda name: SimpleNamespace(delete=lambda: deleted.append(name)))
    monkeypatch.setattr(common, "connect", lambda *a: db)
    monkeypatch.setattr(sys, "argv", ["grafit", "cleanup"])
    cli.main()
    assert "gone:" in capsys.readouterr().out and not deleted and common.load_registry() == registry
    monkeypatch.setattr(sys, "argv", ["grafit", "cleanup", "--apply", "--graph", "gone"])
    cli.main()
    assert deleted == ["gone"] and common.load_registry() == {k: v for k, v in registry.items() if k != "gone"}
    assert set(common.load_meta()) == {"unregistered", "conflict"}


def test_cleanup_rechecks_path_and_keeps_metadata_on_db_error(project, monkeypatch):
    gone = project.parent / "gone"
    common.save_registry({"gone": str(gone)})
    common.save_meta("gone", root=str(gone))

    def delete():
        raise ConnectionError("offline")

    db = SimpleNamespace(connection=SimpleNamespace(execute_command=lambda cmd: ["gone"]),
                         select_graph=lambda name: SimpleNamespace(delete=delete))
    monkeypatch.setattr(common, "connect", lambda *a: db)
    with pytest.raises(ConnectionError):
        list(cleanup.cleanup_stale(apply=True))
    db.connection.execute_command = lambda cmd: gone.mkdir() or ["gone"]
    assert "пропуск" in next(cleanup.cleanup_stale(apply=True))
    assert common.load_registry() == {"gone": str(gone)} and "gone" in common.load_meta()
