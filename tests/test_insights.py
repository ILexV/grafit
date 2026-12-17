"""Аналитика без FalkorDB: синтетические связи, реальные деревья и история Git."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from grafit import common, insights


class _Graph:
    def __init__(self, *, nodes=(), edges=(), answers=None):
        self.nodes = {row[0]: row for row in nodes}
        self.edges = edges
        self.answers = answers or {}

    def query(self, q, params=None):
        p = params or {}
        if "files" in p:
            rows = [(sf, nid, label, loc) for nid, label, _, sf, loc in self.nodes.values() if sf in p["files"]]
        elif "id" in p:
            rows = [self.nodes[p["id"]]]
        elif "AS parent" in q:
            rows = [(target, rel, *self.nodes[source][:4]) for source, rel, target in self.edges
                    if target in p["ids"] and rel in p["rels"]]
        elif "names" in p:
            rows = [node for node in self.nodes.values() if node[1] in p["names"]]
        elif "collect(DISTINCT r.relation)" in q and "ids" in p:
            rows = []
        else:
            for pattern, values in self.answers.items():
                if pattern in q:
                    rows = values
                    break
            else:
                raise AssertionError(q)
        start = p.get("__skip", 0)
        return SimpleNamespace(result_set=rows[start:start + p.get("__lim", len(rows))])


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "PATH": "/usr/bin:/bin"})


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    _git(tmp_path, "init", "-q")
    return tmp_path


def _commit(root, **files):
    for name, contents in files.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(contents)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "message-not-for-export")


def test_risk_counts_consumers_not_tests_or_inferred_edges():
    graph = _Graph(nodes=[("a", "parse()", "code", "core/parser.ts", "L2"),
                          ("b", "useData()", "code", "client/hooks.ts", "L2"),
                          ("c", "service()", "code", "lib/service.ts", "L5"),
                          ("t", "test()", "code", "tests/parser.ts", "L1"),
                          ("d", "parse()", "code", "other/parser.ts", "L1")],
                   edges=[("b", "calls_ts", "a"), ("c", "calls_inferred", "a"), ("t", "calls", "a")])
    report = insights.risk(graph, "@id:a")
    assert report["direct"] == 1 and report["direct_tests"] == 1
    assert {d["id"]: d["inferred"] for d in report["dependents"]} == {"c": True, "b": False}
    assert report["tests"][0]["sf"] == "tests/parser.ts"
    assert insights.risk(graph, "@id:d")["level"] == "unknown"


def test_review_tracks_deletions_in_both_index_and_worktree(repo):
    _commit(repo, **{"a.py": "def keep():\n    return 1\n\ndef remove():\n    return 2\n",
                     "b.py": "def vanished():\n    return 5\n", "tests/old.py": "def test_old(): pass\n"})
    (repo / "a.py").write_text("def keep():\n    return 1\n")
    _git(repo, "add", "a.py")
    (repo / "b.py").unlink()
    (repo / "tests/old.py").unlink()
    (repo / "new.py").write_text("def introduced():\n    return 3\n")
    graph = _Graph(nodes=[("r", "remove()", "code", "a.py", "L4"),
                          ("k", "keep()", "code", "a.py", "L1"),
                          ("c", "client()", "code", "client.py", "L1"),
                          ("t", "test_client()", "code", "tests/client.py", "L1"),
                          ("x", "test_old()", "code", "tests/old.py", "L1"),
                          ("v", "vanished()", "code", "another.py", "L1"),
                          ("wrong", "test_unrelated()", "code", "tests/unrelated.py", "L1")],
                   edges=[("c", "calls", "r"), ("t", "calls", "c"), ("x", "calls", "r"), ("wrong", "calls", "v")])
    report = insights.review_diff(graph, repo, "HEAD")
    changes = {f["sf"]: [(s["label"], s["change"]) for s in f["symbols"]] for f in report["files"]}
    assert changes["a.py"] == [("remove", "deleted")]
    assert changes["b.py"] == [("vanished", "deleted")]
    assert changes["new.py"] == [("introduced", "added")]
    assert [d["label"] for d in report["dependents"]] == ["client()"]
    assert [(t["sf"], t["confidence"]) for t in report["tests"]] == [("tests/client.py", "indirect")]
    assert "vanished" in report["unresolved_symbols"]


def test_review_zero_width_hunk_does_not_blame_neighbor(repo):
    _commit(repo, **{"a.py": "def first():\n    return 1\n\ndef last():\n    return 2\n"})
    (repo / "a.py").write_text("def first():\n    return 1\n\ndef inserted():\n    return 4\n\ndef last():\n    return 2\n")
    result = insights.review_diff(_Graph(), repo, "HEAD")
    assert [s["label"] for s in result["files"][0]["symbols"]] == ["inserted"]


def test_git_scope_rejects_options_symlinks_and_private_paths(repo):
    _commit(repo, **{"src/x.py": "def useful(): pass\n", ".graphifyignore": "generated/\n"})
    (repo / "link.py").symlink_to("src/x.py")
    (repo / "generated").mkdir()
    (repo / "generated/temp.py").write_text("def skip(): pass\n")
    assert insights.review_diff(_Graph(), repo, "HEAD")["files"] == []
    for base in ("--output=other", "HEAD:src/x.py", "HEAD..HEAD", "HEAD\0"):
        assert "error" in insights.review_diff(_Graph(), repo, base)
    for file in ("../other", "/tmp/file", ":(glob)*", "link.py", ".env.local", "secrets/a.py", "src"):
        assert "error" in insights.history(repo, file, 10)


def test_history_uses_literal_path_and_full_commits_without_message(repo):
    target = "src/[a] word.ts"
    _commit(repo, **{target: "1", "other.ts": "1", "server/data/private.json": "{}"})
    _commit(repo, **{"src/a word.ts": "unrelated"})
    _commit(repo, **{target: "2", "other.ts": "2", "also.ts": "3"})
    result = insights.history(repo, target, 5)
    assert len(result["commits"]) == 2
    assert result["cochanges"] == [{"sf": "other.ts", "commits": 2}, {"sf": "also.ts", "commits": 1}]
    assert "message-not-for-export" not in json.dumps(result)
    assert insights.history(repo, target, 1)["cochanges"][0]["commits"] == 1


def test_dead_code_excludes_reference_fragments_framework_and_generated(monkeypatch):
    monkeypatch.setattr(common, "PAGE", 2)
    rows = [("a", "_obsolete()", "lib/a.py", "L1", ["contains"]),
            ("b", "used()", "lib/b.py", "L2", ["defines"]),
            ("ref", ".Used()", "other/c.py", "", ["calls_ts"]),
            ("main", "main()", "lib/a.py", "L3", ["defines"]),
            ("obj", "Generated()", "obj/file.cs", "L3", ["defines"]),
            ("handler", "OrderHandler", "lib/a.cs", "L3", ["contains"]),
            ("test", "check()", "tests/test.py", "L1", ["defines"]),
            ("z", "obsolete()", "lib/z.py", "L3", ["method"])]
    graph = _Graph(answers={"OPTIONAL MATCH": rows})
    first = insights.dead_code(graph, 1, 0)
    assert first["total"] == 2 and first["items"][0]["id"] == "a"
    second = insights.dead_code(graph, 1, first["next_offset"])
    assert second["items"][0]["id"] == "z" and second["next_offset"] is None


def test_architecture_counts_direction_and_includes_isolated_modules():
    graph = _Graph(answers={"DISTINCT n.source_file": [(sf,) for sf in (
        "src/a.py", "src/b.py", "api/x.py", "tests/test.py", "tools/run.py")],
        "AS src": [("src/a.py", "src/b.py", "calls", 3), ("src/a.py", "api/x.py", "imports", 1),
                   ("src/b.py", "api/x.py", "calls", 2), ("tests/test.py", "api/x.py", "calls", 7)]})
    report = insights.architecture(graph, 1)
    assert report["dependencies"] == [{"from": "src", "to": "api", "count": 3,
                                       "relations": {"imports": 1, "calls": 2}, "bidirectional": False}]
    mods = {m["module"]: m for m in report["modules"]}
    assert mods["src"]["internal"] == 3 and mods["tools"]["in"] == 0 and mods["api"]["in"] == 3


def test_health_compares_real_counts_and_missing_untracked_files(repo, monkeypatch):
    _commit(repo, **{"lib.py": "def useful(): pass\n", "README.md": "not code"})
    (repo / "new.py").write_text("def new(): pass\n")
    monkeypatch.setattr(common, "graph_freshness", lambda _: {
        "state": "dirty", "graph": {"nodes": 4, "edges": 3, "root": str(repo)}})
    graph = _Graph(answers={"count(n.embedding)": [(3, 3, 2)], "count(DISTINCT n)": [(2,)],
                            "r.relation AS rel": [("calls_ts", 1), ("calls_inferred", 2)],
                            "sum(CASE": [("lib.py", 2, 1), ("", 1, 1)]})
    report = insights.health(graph, "project")
    assert report["file_coverage"]["missing_examples"] == ["new.py"]
    assert report["structural_edges"] == 1 and report["inferred_edges"] == 2
    assert report["isolated"] == report["missing_embeddings"] == report["code_without_file"] == 1
    assert report["code_without_location"] == 2 and str(repo) not in json.dumps(report)
