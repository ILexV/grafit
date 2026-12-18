"""Проверка публичного отчёта по реальным веткам и индексу без сервера FalkorDB."""
import json

import pytest

from grafit.insights import review_diff
from tests.test_insights import _Graph, _commit, _git, repo


def test_commit_branch_and_range_use_snapshots_even_after_dirty_checkout(repo):
    _commit(repo, **{"a.py": "def first(): pass\n"})
    _git(repo, "branch", "feature")
    _commit(repo, **{"main.py": "def main(): pass\n"})
    _git(repo, "branch", "upstream")
    _git(repo, "checkout", "-q", "feature")
    _commit(repo, **{"extra.py": "def extra(): pass\n"})
    _commit(repo, **{"a.py": "def second(): pass\n"})
    (repo / "a.py").write_text("def dirty(): pass\n")
    (repo / "extra.py").unlink()
    graph = _Graph()
    single = review_diff(graph, repo, "feature", mode="commit")
    assert single["changed_files"] == ["a.py"]
    assert single["renames"][0]["to"]["label"] == "second"
    assert review_diff(graph, repo, "feature~2", mode="commit")["files"][0]["status"] == "A"
    branch = review_diff(graph, repo, "upstream", mode="branch", head="feature")
    assert branch["changed_files"] == ["a.py", "extra.py"]
    assert "dirty" not in json.dumps(branch)
    direct = review_diff(graph, repo, "upstream", mode="range", head="feature")
    assert direct["changed_files"] == ["main.py", "a.py", "extra.py"]
    assert direct["files"][0]["status"] == "D"


def test_index_is_not_worktree_and_declared_consumers_are_preserved(repo):
    _commit(repo, **{"lib.py": "def read(x): return x\n", "caller.py": "from lib import read\nread(1)\n"})
    (repo / "lib.py").write_text("def read(\n    x, flag='PRIVATE'\n): return x\n")
    _git(repo, "add", "lib.py")
    (repo / "lib.py").write_text("def read(x): return x + 1\n")
    (repo / "other.py").write_text("def local(): pass\n")
    graph = _Graph(nodes=[("read", "read()", "code", "lib.py", "L1"),
                          ("use", "indirect()", "code", "external.py", "L1")],
                   edges=[("use", "calls", "read")])
    staged = review_diff(graph, repo, "HEAD", mode="staged")
    assert staged["changed_files"] == ["lib.py"]
    assert staged["signature_changes"][0]["unchanged_consumers"] == ["caller.py", "external.py"]
    assert "PRIVATE" not in json.dumps(staged)
    current = review_diff(graph, repo, "HEAD")
    assert current["changed_files"] == ["lib.py", "other.py"]
    assert not current["signature_changes"]


def test_move_across_pages_and_no_guess_when_identical_bodies(repo):
    _commit(repo, **{"old.py": "def parse(x): return x * 7\ndef one(): pass\ndef two(): pass\n"})
    (repo / "old.py").unlink()
    (repo / "new.py").write_text("def decode(x): return x * 7\ndef other(): pass\n")
    first = review_diff(_Graph(), repo, "HEAD", limit=1)
    assert first["changed_files"] == ["old.py"]
    assert [(r["kind"], r["from"]["label"], r["to"]["label"]) for r in first["renames"]] == [
        ("moved_renamed", "parse", "decode")]
    second = review_diff(_Graph(), repo, "HEAD", limit=1, offset=first["next_offset"])
    assert second["changed_files"] == ["new.py"] and second["next_offset"] is None
    assert second["renames"] == first["renames"]


def test_new_cycle_through_unchanged_files_without_old_cycle(repo):
    _commit(repo, **{"a.py": "import d\n", "b.py": "import c\n", "c.py": "import a\n",
                     "d.py": "import a\n", "e.py": "import a\n"})
    (repo / "a.py").write_text("import b\nimport d\n")
    (repo / "e.py").write_text("pass\n")
    result = review_diff(_Graph(), repo, "HEAD")
    assert result["new_cycles"] == [["a.py", "b.py", "c.py", "a.py"]]
    assert result["dependencies"]["added"] == [{"from": "a.py", "to": "b.py", "relation": "imports"}]
    assert result["dependencies"]["removed"] == [{"from": "e.py", "to": "a.py", "relation": "imports"}]
    assert "new_cycle" in result["side_effects"][0]["reasons"]


def test_ts_dependency_and_signature_deltas(repo):
    _commit(repo, **{"src/a.ts": "export function sum(x: number) { return x; }\n",
                     "src/b.ts": "import {sum} from './a';\nsum(42);\n"})
    (repo / "src/a.ts").write_text("import './b';\nexport function sum(x: number, y: number) { return x+y; }\n")
    result = review_diff(_Graph(), repo, "HEAD")
    assert result["new_cycles"] == [["src/a.ts", "src/b.ts", "src/a.ts"]]
    assert result["signature_changes"][0]["unchanged_consumers"] == ["src/b.ts"]


def test_ts_strings_and_comments_do_not_add_cycles(repo):
    _commit(repo, **{"a.ts": "export const note = '';\n", "b.ts": "import './a';\n"})
    (repo / "a.ts").write_text("export const note = \"import './b'\";\n// import './b'\n")
    result = review_diff(_Graph(), repo, "HEAD")
    assert not result["new_cycles"] and not result["dependencies"]["added"]


def test_pagination_and_test_discovery_after_32_ids(repo):
    _commit(repo, **{"base.py": "pass\n"})
    for i in range(63):
        (repo / f"file{i:02}.py").write_text(f"def action{i}(): return {i}\n")
    graph = _Graph(nodes=[(str(i), f"action{i}()", "code", f"file{i:02}.py", "L1") for i in range(60)] + [
        ("d", "test_late()", "code", "tests/test_late.py", "L2"),
        ("c", "action62Tests", "code", "tests/late.cs", "L1")], edges=[("d", "calls", "59")])
    first = review_diff(graph, repo, "HEAD")
    assert first["next_offset"] == 60 and not first["truncated"]["test_lookups"]
    assert first["tests"][0]["sf"] == "tests/test_late.py"
    last = review_diff(graph, repo, "HEAD", offset=first["next_offset"])
    assert first["changed_files"] + last["changed_files"] == [f"file{i:02}.py" for i in range(63)]
    assert last["tests"][0]["sf"] == "tests/late.cs" and last["next_offset"] is None


def test_scope_denials_spec_evidence_and_noncode_side_effects(repo):
    _commit(repo, **{"scope.txt": "src/**/*.py\n!src/private/*\nsrc/private/**\n",
                     "spec.md": "AC-1: `src/task.py` `apply` PRIVATE\n- [x] CONFIDENTIAL\n",
                     "src/task.py": "pass\n", "src/private/b.py": "pass\n"})
    (repo / "src/task.py").write_text("def apply(): pass\n")
    (repo / "src/private/b.py").unlink()
    (repo / "release.md").write_text("SIDE EFFECT")
    result = review_diff(_Graph(), repo, "HEAD", scope="scope.txt", spec="spec.md")
    compliance = result["compliance"]
    assert compliance["scope"]["violations"] == ["src/private/b.py", "release.md"]
    assert compliance["spec"]["matched_files"] == ["src/task.py"]
    assert [c["status"] for c in compliance["spec"]["criteria"]] == ["evidence_only", "needs_review"]
    assert {x["sf"] for x in result["side_effects"]} == {"release.md", "src/private/b.py"}
    assert not any(s in json.dumps(result) for s in ("PRIVATE", "CONFIDENTIAL", "SIDE EFFECT"))


def test_project_scripts_and_filters_are_not_executed(repo):
    _commit(repo, **{"a.py": "pass\n", ".gitattributes": "*.py filter=custom diff=custom\n"})
    for option in ("core.fsmonitor", "diff.custom.command", "diff.custom.textconv", "filter.custom.clean"):
        _git(repo, "config", option, "touch CALLED; cat")
    (repo / "a.py").write_text("open('CALLED','w')\ndef changed(): pass\n")
    result = review_diff(_Graph(), repo, "HEAD")
    assert not (repo / "CALLED").exists()
    assert result["files"][0]["symbols"][0]["label"] == "changed"


@pytest.mark.parametrize("arg", [{"mode": "range", "head": "--output=BAD"}, {"mode": "invalid"},
                                  {"offset": -1}, {"limit": 201}, {"scope": "../scope.txt"},
                                  {"scope": "link.txt"}, {"spec": "secrets/spec.md"}, {"spec": "/tmp/spec.md"}])
def test_reject_unsafe_requests(repo, arg):
    _commit(repo, **{"scope.txt": "**\n", "secrets/spec.md": "PRIVATE\n"})
    (repo / "link.txt").symlink_to("scope.txt")
    assert "error" in review_diff(_Graph(), repo, "HEAD", **arg)
