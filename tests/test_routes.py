"""Маршруты по id и полнота обратного обхода без FalkorDB и эмбеддера."""
from types import SimpleNamespace

import pytest

from grafit import common, nav


class Graph:
    def __init__(self):
        self.nodes = {}
        self.edges = []

    def node(self, nid, label, sf, loc="L1"):
        self.nodes[nid] = (nid, label, "code", sf, loc)

    def query(self, q, params):
        p = params
        if "collect(DISTINCT r.relation)" in q:
            rows = [(nid, {r for a, r, b in self.edges if nid in (a, b)}) for nid in p["ids"]]
        elif "AS parent" in q:
            incoming = "(m:Entity)-[r:LINK]->(a:Entity)" in q
            rows = []
            for a, rel, b in self.edges:
                parent, child = (b, a) if incoming else (a, b)
                if parent in p["ids"] and (p["all"] or rel in p["rels"]):
                    rows.append((parent, rel, *self.nodes[child][:4]))
            rows.sort(key=lambda r: (r[0], r[2], r[1]))
        elif "file" in p:
            rows = [(nid, label, loc) for nid, label, _, sf, loc in self.nodes.values() if sf == p["file"]]
        elif "forms" in p:
            rows = [n for n in self.nodes.values() if n[1].lower() in p["forms"]
                    and ("sf" not in p or n[3] == p["sf"])]
        elif "id" in p:
            rows = [n for n in self.nodes.values() if n[0] == p["id"]]
        elif "names" in p:
            rows = [n for n in self.nodes.values() if n[1] in p["names"]]
        elif "s" in p:
            rows = [n for n in self.nodes.values() if p["s"] in n[1]][:p["lim"]]
        elif "base" in p:
            rows = [n[:2] for n in self.nodes.values() if n[1] == p["base"] and n[3] == p["sf"]]
        elif "shortestPath" in q:
            # Для тестов запасного маршрута достаточно графов с прямыми рёбрами.
            src, dst = (p["aids"], p["bids"]) if "aids" in p else ([p["a"]], [p["b"]])
            rows = []
            for a, rel, b in self.edges:
                if "<-[:LINK" in q:
                    a, b = b, a
                if a in src and b in dst:
                    rows.append(([self.nodes[a][1], self.nodes[b][1]], [rel]))
        else:
            raise AssertionError(q)
        if "__skip" in p:
            rows = rows[p["__skip"]:p["__skip"] + p["__lim"]]
        return SimpleNamespace(result_set=rows)


@pytest.fixture
def homonyms():
    graph = Graph()
    graph.node("other", ".Run()", "src/lib.ts", "L1234")
    graph.node("chosen:123", "Run()", "src/lib.ts", "L123-L130")
    graph.node("foreign", "Run", "app/lib.ts", "L123")
    graph.node("a", "a.test.ts", "src/a.test.ts")
    graph.node("b", "b.test.ts", "app/b.test.ts")
    graph.node("t", "Target", "src/t.ts")
    graph.edges = [("a", "calls", "chosen:123"), ("b", "calls_ts", "foreign"),
                   ("foreign", "calls", "t"), ("other", "calls", "t")]
    return graph


@pytest.mark.parametrize("selector", ["@id:chosen:123", "src/lib.ts:123:Run", "./src/lib.ts:L123:.Run()"])
def test_selector_keeps_one_identity_across_tools(homonyms, selector):
    r = nav.resolve_node(homonyms, selector)
    assert r["id"] == "chosen:123" and r["match"] == "exact"
    assert nav.definition_ids(homonyms, selector) == ["chosen:123"]
    assert [t["sf"] for t in nav.test_hits(homonyms, selector)] == ["src/a.test.ts"]
    impact = "\n".join(nav.format_impact(homonyms, "p", selector))
    assert "src/a.test.ts" in impact and "app/b.test.ts" not in impact
    # Ни поиск между инстансами, ни составной маршрут не должны подменять Run.
    target = nav.resolve_node(homonyms, "Target")
    assert nav.find_route(homonyms, r, target) is None
    assert nav.find_route(homonyms, target, r) is None


def test_path_only_and_misses_do_not_broaden(homonyms):
    assert nav.definition_ids(homonyms, "app/lib.ts:Run") == ["foreign"]
    assert set(nav.definition_ids(homonyms, "Run")) == {"foreign", "other", "chosen:123"}
    for selector in ("@id:Run", "missing.ts:Run", "src/lib.ts:12:Run", "app/lib.ts:Ru"):
        assert nav.resolve_node(homonyms, selector) is None
        assert nav.definition_ids(homonyms, selector) == []
    assert nav.resolve_node(homonyms, "Targ")["match"] == "substring"


def test_test_hits_keep_deep_consumers_beyond_first_forty(monkeypatch):
    monkeypatch.setattr(common, "PAGE", 7)
    g = Graph()
    g.node("z", "zoomAt()", "zoomPan.ts")
    g.node("direct", "zoomPan.test.ts", "zoomPan.test.ts")
    g.node("hook", "useZoomPan.ts", "useZoomPan.ts")
    g.node("viewer", "DiagramViewer.tsx", "DiagramViewer.tsx")
    g.node("atlas", "atlas-gestures.test.tsx", "atlas-gestures.test.tsx")
    g.node("byname", "zoomAtTests", "test/zoomAtTests.cs")
    g.node("dep", "clamp", "clamp.ts")
    g.node("unrelated", "clamp.test.ts", "clamp.test.ts")
    g.edges = [("direct", "calls", "z"), ("direct", "calls_ts", "z"),
               ("hook", "imports", "z"), ("viewer", "imports_from", "hook"),
               ("atlas", "imports_from", "viewer"), ("z", "calls", "dep"),
               ("unrelated", "calls", "dep"), ("viewer", "imports", "atlas")]
    for i in range(50):
        g.node(str(i), f"Caller{i}", f"c{i}.ts")
        g.edges.append((str(i), "calls", "z"))
    hits = nav.test_hits(g, "zoomAt")
    assert [(h["sf"], h["depth"], h["relation"], h["confidence"]) for h in hits] == [
        ("zoomPan.test.ts", 1, "calls_ts", "direct"),
        ("atlas-gestures.test.tsx", 3, "imports_from", "indirect"),
        ("test/zoomAtTests.cs", 1, "tested_by", "inferred"),
    ]
    assert "atlas-gestures" not in "\n".join(nav.format_tests(g, "p", "zoomAt", max_hops=2))
    assert "atlas-gestures.test.tsx" in "\n".join(nav.format_tests(g, "p", "zoomAt"))


def test_heuristic_step_is_not_laundered_by_a_real_import():
    g = Graph()
    g.node("s", "Handler", "server/handler.ts")
    g.node("d", "Dispatch", "server/dispatch.ts")
    g.node("t", "test", "dispatch.spec.ts")
    g.edges = [("d", "calls_inferred", "s"), ("t", "imports", "d")]
    hit, = nav.test_hits(g, "Handler")
    assert hit["confidence"] == "inferred" and hit["depth"] == 2
    assert "inferred" in "\n".join(nav.format_impact(g, "p", "Handler"))


def test_impact_pages_include_every_consumer_and_conventions(monkeypatch):
    monkeypatch.setattr(common, "PAGE", 8)
    g = Graph()
    g.node("s", "Work", "server/src/work.ts")
    g.node("t", "WorkTests", "test/WorkTests.cs")
    for i in range(51):
        nid = f"n{i:02d}"
        g.node(nid, f"caller_{i:02d}", f"server/src/{nid}.ts")
        g.edges.append((nid, "calls_ts", "s"))
    pages = ["\n".join(nav.format_impact(g, "p", "Work", offset=i, limit=19)) for i in (0, 19, 38)]
    assert "backend (19)" in pages[0] and "далее: offset=19" in pages[0]
    assert "далее: offset=38" in pages[1] and "далее:" not in pages[2]
    assert "14 из 52" in pages[2] and "WorkTests" in pages[2]
    for i in range(51):
        assert sum(page.count(f"caller_{i:02d}") for page in pages) == 1


def test_trace_prefers_forward_calls_over_shorter_import_and_di():
    g = Graph()
    for nid in ("Source", "Bridge", "Target"):
        g.node(nid, nid, nid + ".ts")
    g.edges = [("Source", "imports", "Target"), ("Source", "calls_inferred", "Target"),
               ("Source", "calls", "Bridge"), ("Bridge", "calls_ts", "Target")]
    trace = "\n".join(nav.format_trace(g, "p", "Source", target="Target"))
    assert "─calls→  Bridge  ─calls_ts→" in trace
    assert "AST" in trace and "компилятор" in trace and "imports" not in trace
    limited = "\n".join(nav.format_trace(g, "p", "Source", max_hops=1, target="Target"))
    assert "НЕ поток вызовов" in limited and "imports" in limited
    tree = "\n".join(nav.format_trace(g, "p", "Source"))
    assert "⋯ calls_inferred" in tree and "(inferred)" in tree


def test_reverse_call_is_not_a_forward_trace():
    g = Graph()
    g.node("a", "Source", "a.ts")
    g.node("b", "Target", "b.ts")
    g.edges = [("b", "calls_ts", "a")]
    trace = "\n".join(nav.format_trace(g, "p", "Source", target="Target"))
    assert "НЕ поток вызовов" in trace and "←calls_ts─" in trace
