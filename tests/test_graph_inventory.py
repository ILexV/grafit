"""Изолированные проекты и команды реестра; никаких обращений к рабочей БД."""
import argparse
from datetime import datetime, timedelta
import json
import os
import subprocess
from types import SimpleNamespace

import pytest
from redis.exceptions import ResponseError

from grafit import cleanup, common, inventory, sources


@pytest.fixture
def store(tmp_path, monkeypatch):
    home = tmp_path / "state"
    home.mkdir()
    monkeypatch.setattr(common, "HOME", home)
    for attr, filename in (("META_PATH", "meta.json"), ("REGISTRY_PATH", "projects.json"),
                           ("CONFIG_PATH", "config.json")):
        monkeypatch.setattr(common, attr, home / filename)
    live = set()
    conn = SimpleNamespace(execute_command=lambda command: [key.encode() for key in live])
    db = SimpleNamespace(connection=conn, select_graph=lambda name: SimpleNamespace(delete=lambda: live.remove(name)))
    monkeypatch.setattr(common, "connect", lambda *args: db)
    return live, conn


def run(*words):
    parser = argparse.ArgumentParser()
    parser.set_defaults(host="localhost", port=6399)
    sub = parser.add_subparsers(dest="cmd", required=True)
    inventory.register(sub)
    listing = sub.add_parser("list")
    inventory.add_list_args(listing)
    listing.set_defaults(fn=inventory.list_projects)
    args = parser.parse_args(words)
    args.fn(args)


def register(name, root, days=0, **extra):
    common.register(name, root)
    extra.setdefault("ignore_sha", common.ignore_sha(common.load_ignore_patterns(root)))
    common.save_meta(name, root=str(root), built_at=(datetime.now() - timedelta(days=days)).isoformat(), **extra)


def test_ignore_drift_without_code_changes(store, tmp_path, capsys):
    store[0].add("demo")
    register("demo", tmp_path)
    ignore = tmp_path / ".graphifyignore"
    ignore.write_text("# comment only\n")
    run("list", "--stale", "--json")
    assert json.loads(capsys.readouterr().out)["projects"] == []

    ignore.write_text("generated/\n")
    run("list", "--drift", "--json")
    row, = json.loads(capsys.readouterr().out)["projects"]
    assert row["stale"] and row["reasons"] == ["ignore"]
    run("list", "--drift")
    assert "stale: ignore" in capsys.readouterr().out
    run("list", "--stale", "--json")
    assert [r["name"] for r in json.loads(capsys.readouterr().out)["projects"]] == ["demo"]


def test_listing_distinguishes_orphan_old_and_unreachable(store, tmp_path, capsys):
    live, conn = store
    live.update({"old", "gone", "foreign"})
    register("old", tmp_path, 35)
    register("gone", tmp_path / "gone")
    register("missing_in_db", tmp_path / "state")
    run("list", "--orphan", "--json")
    rows = json.loads(capsys.readouterr().out)["projects"]
    assert {r["name"] for r in rows} == {"gone", "foreign"}
    assert {r["name"]: r["orphan_reason"] for r in rows} == {"gone": "directory_unavailable", "foreign": "unregistered"}
    run("list", "--json")
    visible = json.loads(capsys.readouterr().out)
    assert {r["name"] for r in visible["projects"]} == {"old", "missing_in_db"}
    assert visible["hidden_orphans"] == 2
    from grafit import mcp_server
    assert json.loads(mcp_server.grafit_list_projects(output="json"))["projects"] == {"old": str(tmp_path)}
    assert live == {"old", "gone", "foreign"}
    assert inventory.valid_roots() == {"old": tmp_path, "missing_in_db": tmp_path / "state"}
    run("list", "--all", "--stale", "--json")
    stale = {r["name"]: r["reasons"] for r in json.loads(capsys.readouterr().out)["projects"]}
    assert stale == {"old": ["age"], "foreign": ["no_meta"], "missing_in_db": ["no_graph"]}

    def offline(*args):
        raise ConnectionError

    conn.execute_command = offline
    run("list", "--stale", "--json", "--days", "40")
    report = json.loads(capsys.readouterr().out)
    assert report["database_available"] is False and report["projects"] == []


def test_drop_is_exact_and_preserves_sources_and_other_graphs(store, tmp_path, capsys):
    live, conn = store
    register("my_app", tmp_path)
    live.update({"my_app", "other"})
    code = tmp_path / "app.py"
    code.write_text("pass")
    manifest = sources.manifest_path("my_app")
    manifest.write_text("{}")
    run("drop", "my_app")
    assert "--apply" in capsys.readouterr().out and "my_app" in live and manifest.exists()
    for invalid in ("my-app", "other", "../my_app"):
        with pytest.raises(ValueError):
            run("drop", invalid, "--apply")
    with pytest.raises(ValueError):
        cleanup.drop("my_app", apply=True, port=6400)
    run("drop", "--graph", "my_app", "--apply")
    assert live == {"other"} and not common.load_registry() and not common.load_meta()
    assert not manifest.exists() and code.read_text() == "pass"


def test_drop_detects_newer_build_after_selection(store, tmp_path):
    live, conn = store
    register("demo", tmp_path)
    live.add("demo")

    def refresh(command):
        common.save_meta("demo", graph_revision="new")
        return live

    conn.execute_command = refresh
    with pytest.raises(RuntimeError, match="пропуск"):
        run("drop", "demo", "--apply")
    assert live == {"demo"} and common.load_meta()["demo"]["graph_revision"] == "new"


def test_automatic_policy_requires_old_disappeared_copy_and_explicit_apply(store, tmp_path):
    live, _ = store
    for name in ("expired", "busy", "new", "present", "volume", "unknown", "other_server"):
        live.add(name)
        root = tmp_path / name
        if name == "present":
            root.mkdir()
        if name == "volume":
            root /= "project"
        register(name, root, 1 if name == "new" else 45)
    common.save_meta("unknown", built_at="unknown")
    common.save_meta("other_server", db_host="remote")
    common.request_rerun("busy")
    with pytest.raises(ValueError):
        run("auto-cleanup", "--days", "0", "--apply")
    run("auto-cleanup")
    assert "expired" in live and set(common.load_registry()) == live
    run("auto-cleanup", "--days", "30", "--apply")
    assert live == {"busy", "new", "present", "volume", "unknown", "other_server"}
    assert set(common.load_registry()) == live == set(common.load_meta())


def test_refresh_cleanup_requires_consent_and_the_same_endpoint(store, tmp_path, monkeypatch):
    from grafit import cli, refresh
    live, _ = store
    live.update({"expired", "unregistered"})
    register("expired", tmp_path / "expired", days=31)
    monkeypatch.setattr(refresh, "refresh_all_stale", lambda **kw: iter(()))
    def sweep(*args):
        monkeypatch.setattr("sys.argv", ["grafit", *args, "refresh", "--all-stale"])
        cli.main()
    run("auto-cleanup", "--enable")
    sweep()
    run("auto-cleanup", "--enable", "--apply")
    sweep("--port", "6402")
    monkeypatch.setattr("sys.argv", ["grafit", "refresh", "--all-stale", "--dry-run"])
    cli.main()
    run("auto-cleanup", "--disable", "--apply")
    sweep()
    assert live == {"expired", "unregistered"}
    run("auto-cleanup", "--enable", "--apply")
    sweep()
    assert live == {"unregistered"}
    assert not common.load_registry() and not common.load_meta()


def test_multi_project_scope_omits_copies_only_in_cross_project_search(store, tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: /work/owner/.git/worktrees/ticket\n")
    common.save_registry({"main": "/srv/main", "data_bus_release_0_6_0": "/srv/copy",
                          "ticket": str(checkout), "cache": "/home/alice/.cache/probe",
                          "probe": "/tmp/agentspace-claude-split.abc"})
    scope = list(common.load_registry())
    assert inventory.copy_kind("ticket", str(checkout)) == "worktree"
    assert inventory.copy_kind("data_bus_release_0_6_0", "/srv/copy") == "release"
    assert inventory.search_scope(scope) == ["main"]
    assert inventory.search_scope(scope, include_temporary=True) == scope
    assert inventory.search_scope(["probe"]) == ["probe"]
    with pytest.raises(ValueError, match="include_temporary"):
        inventory.search_scope(["probe", "ticket"])


def test_sizes_separate_shared_cache_and_graph_storage(store, tmp_path, capsys):
    live, conn = store
    live.update({"demo", "unsupported"})
    register("demo", tmp_path)
    (tmp_path / "graphify-out").mkdir()
    (tmp_path / "graphify-out/graph.json").write_bytes(b"abc")
    sources.manifest_path("demo").write_bytes(b"1234")
    cache = common.HOME / "query-cache"
    cache.mkdir()
    (cache / "entry").write_bytes(b"12345")
    (cache / "loop").symlink_to(tmp_path)

    def command(*args):
        if args == ("GRAPH.LIST",):
            return list(live)
        if args == ("GRAPH.MEMORY", "USAGE", "demo"):
            return [b"total_graph_sz_mb", 23, b"indices_sz_mb", 2]
        if args == ("MEMORY", "USAGE", "grafit:emb:model"):
            return 4567
        raise ResponseError("unsupported")

    conn.execute_command = command
    conn.scan_iter = lambda match, count: iter(["grafit:emb:model"])
    run("list", "--all", "--sizes", "--json")
    report = json.loads(capsys.readouterr().out)
    demo, unsupported = report["projects"]
    assert (demo["graph_mb"], demo["graph_json_bytes"], demo["manifest_bytes"]) == (23, 3, 4)
    assert unsupported["graph_mb"] is None
    assert report["caches"]["local_bytes"]["query-cache"] == 5
    assert report["caches"]["embeddings_bytes"] == {"grafit:emb:model": 4567}


def test_git_drift_distinguishes_mixed_docs_and_uncommitted_code(store, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, env={"PATH": os.environ["PATH"],
                              "GIT_CONFIG_GLOBAL": os.devnull}).stdout.decode().strip()

    def record(label):
        git("add", "-A")
        git("commit", "-qm", label)

    git("init", "-q")
    (root / "app.py").write_text("v = 1")
    record("base")
    register("demo", root, commit=git("rev-parse", "HEAD"))
    store[0].add("demo")
    (root / "README.md").write_text("a")
    record("docs")
    assert not inventory.inventory("localhost", 6399, stale=True)["projects"]
    (root / "README.md").write_text("b")
    (root / "app.py").write_text("v = 2")
    record("mixed")
    (root / "example\nΔ.py").write_text("v = 3")
    record("code")
    (root / "dirty.py").write_text("v = 4")
    row, = inventory.inventory("localhost", 6399, stale=True)["projects"]
    assert row["code_behind"] == row["docs_behind"] == 2
    assert row["code_files"] == 3 and row["docs_files"] == 1 and row["reasons"] == ["code"]
