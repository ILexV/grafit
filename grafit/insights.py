"""Аналитика графа и рабочего дерева. Наружу идут факты, не исходники и не сообщения Git."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from pathlib import Path
import re
import subprocess

from . import common, decls, dupes, nav


_DEPS = nav.DEPENDENCY_RELS | {"re_exports", "calls_inferred"}
_TEST_ORDER = {"direct": 0, "indirect": 1, "inferred": 2}


def _visible(sf: str) -> bool:
    return bool(sf and sf.isprintable() and not common.is_sensitive(sf))


def _dependents(graph, ids: list[str]) -> tuple[list[dict], bool]:
    if not ids:
        return [], False
    rows, truncated = nav.expand(graph, ids, "in", _DEPS, max_hops=2, node_cap=200)
    out = []
    for r in rows:
        sf = r["source_file"]
        if not _visible(sf) or r["file_type"] != "code" or common.is_test_path(sf):
            continue
        out.append({"id": r["id"], "label": r["label"], "sf": sf, "via": r["parent"],
                    "relation": r["rel"], "depth": r["hop"], "inferred": r["inferred"],
                    "category": nav.impact_category(r["label"], sf, r["file_type"])})
    return out, truncated


def _best_tests(hits: list[dict]) -> list[dict]:
    tests = {}
    for hit in sorted(hits, key=lambda h: (_TEST_ORDER[h["confidence"]], h["depth"], h["sf"])):
        if _visible(hit["sf"]):
            tests.setdefault(hit["sf"], hit)
    return list(tests.values())


def risk(graph, symbol: str) -> dict:
    """Риск по наблюдаемому радиусу изменения. Не вероятность поломки и не coverage."""
    node = nav.resolve_node(graph, symbol) if symbol.strip() else None
    if not node or not _visible(node["sf"]) or node["ft"] != "code":
        return {"error": "Символ кода не найден"}
    target = {k: node[k] for k in ("id", "label", "sf", "loc")}
    if node.get("ambiguous") or node.get("match") == "substring":
        return {"level": "unknown", "symbol": target,
                "reasons": ["Нет однозначного точного совпадения. Уточни путь, строку или @id."],
                "alternatives": [a for a in node.get("alternatives", []) if _visible(a.get("sf"))]}
    deps, truncated = _dependents(graph, node["ids"])
    tests = _best_tests(nav.test_hits(graph, node, max_hops=3))
    direct = [d for d in deps if d["depth"] == 1 and not d["inferred"]]
    files = {d["sf"] for d in direct}
    contract = nav.impact_category(node["label"], node["sf"], node["ft"]) == "contract"
    reasons = [f"Прямых структурных зависимых узлов: {len(direct)}, файлов: {len(files)}; "
               f"всего зависимых узлов кода до двух переходов: {len(deps)}."]
    if contract:
        reasons.append("Имя или путь похожи на контракт; проверь внешних потребителей.")
    direct_tests = sum(t["confidence"] == "direct" for t in tests)
    reasons.append(f"Прямых тестовых файлов: {direct_tests}. Связь в графе не измеряет покрытие.")
    if truncated:
        reasons.append("Обход усечён: числа — нижняя граница.")
    if len(files) >= 5 or len(direct) >= 10 or (contract and direct):
        level = "high"
    elif deps or contract or truncated:
        level = "medium" if contract or truncated or not direct_tests or len(files) != 1 else "low"
    else:
        level = "unknown"
        reasons.append("Нет видимых потребителей; динамические вызовы и внешние клиенты могут отсутствовать.")
    return {"symbol": target, "level": level, "reasons": reasons, "direct": len(direct),
            "direct_files": len(files), "direct_tests": direct_tests, "dependents": deps,
            "tests": tests, "truncated": truncated}


_ENTRY = re.compile(r"^(?:__.*__|init|constructor|startup|bootstrap|render|mount|setup|teardown|"
                    r"test_.*|on[A-Z].*|(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)|"
                    r".*(?:Controller|Handler|Endpoint|Middleware|Validator|Listener|Subscriber))$")


def dead_code(graph, limit: int, offset: int) -> dict:
    """Кандидаты без использования. Содержит/объявляет — не использование, рекурсия тоже."""
    if not 1 <= limit <= 200 or offset < 0:
        return {"error": "limit должен быть от 1 до 200, offset — неотрицательным"}
    rows = common.query_all(graph, "MATCH (n:Entity) WHERE n.file_type = 'code' "
                            "OPTIONAL MATCH (m:Entity)-[r:LINK]->(n) WHERE m.id <> n.id "
                            "RETURN n.id, n.label, n.source_file, n.source_location, "
                            "collect(DISTINCT r.relation)", "n.id")
    # graphify может направить вызов на одноимённый reference-узел, а не определение.
    used = {nav._norm(label) for _, label, _, _, rels in rows if _DEPS.intersection(rels)}
    items = []
    for nid, label, sf, loc, rels in rows:
        if not loc or not _visible(sf) or not common.kind_matches(sf, "code", "prod"):
            continue
        bare = nav._bare(label).rsplit(".", 1)[-1]
        if (not bare.isidentifier() or nav._norm(label) in used or dupes.is_noise_label(label)
                or not dupes.is_symbol_node(label, sf) or dupes.is_interface_member(label, sf)
                or _ENTRY.fullmatch(bare) or sf.lower().endswith((".g.cs", ".designer.cs", ".d.ts"))):
            continue
        # Нужен признак объявления, иначе это может быть изолированный стаб или литерал.
        if not nav.CONTAINMENT_RELS.intersection(rels):
            continue
        items.append({"id": nid, "label": label, "sf": sf, "loc": loc,
                      "confidence": "medium" if bare.startswith("_") else "low"})
    items.sort(key=lambda x: (x["confidence"] != "medium", x["sf"], x["label"], x["id"]))
    end = offset + limit
    return {"total": len(items), "offset": offset, "items": items[offset:end],
            "next_offset": end if end < len(items) else None,
            "reason": "Есть объявление, но нет входящих вызовов, импортов или ссылок даже по имени.",
            "warning": "Это кандидаты, не доказательство. Проверь публичный API, DI, рефлексию и обратные вызовы."}


def architecture(graph, depth: int) -> dict:
    """Каталоги продукта до depth. Стрелка A → B означает «A зависит от B»."""
    if not 1 <= depth <= 20:
        return {"error": "Глубина каталога должна быть от 1 до 20"}
    files = common.query_all(graph, "MATCH (n:Entity) WHERE n.file_type = 'code' "
                             "RETURN DISTINCT n.source_file AS sf", "sf")
    modules, by_file = {}, {}
    for (sf,) in files:
        if not _visible(sf) or not common.kind_matches(sf, "code", "prod"):
            continue
        name = "/".join(sf.removeprefix("./").split("/")[:-1][:depth]) or "."
        by_file[sf] = name
        mod = modules.setdefault(name, {"module": name, "files": 0, "internal": 0, "in": 0, "out": 0})
        mod["files"] += 1
    pairs = defaultdict(Counter)
    edges = common.query_all(graph, "MATCH (a:Entity)-[r:LINK]->(b:Entity) "
                             "WHERE a.file_type = 'code' AND b.file_type = 'code' AND r.relation IN $rels "
                             "RETURN a.source_file AS src, b.source_file AS dst, r.relation AS rel, count(r)",
                             "src, dst, rel", {"rels": sorted(_DEPS)})
    for src, dst, rel, count in edges:
        a, b = by_file.get(src), by_file.get(dst)
        if not a or not b:
            continue
        if a == b:
            modules[a]["internal"] += count
            continue
        modules[a]["out"] += count
        modules[b]["in"] += count
        pairs[a, b][rel] += count
    links = [{"from": a, "to": b, "count": sum(rels.values()), "relations": dict(rels),
              "bidirectional": (b, a) in pairs} for (a, b), rels in pairs.items()]
    links.sort(key=lambda x: (-x["count"], x["from"], x["to"]))
    return {"depth": depth, "modules": [modules[m] for m in sorted(modules)], "dependencies": links,
            "scope": "Продуктовый код; from зависит от to. Счётчики — рёбра графа, не число вызовов в рантайме."}


class _GitError(Exception):
    pass


def _git(root: Path, *args: str) -> bytes:
    """Не передаём ошибки Git клиенту: они могут содержать пути и фрагменты исходников."""
    try:
        return subprocess.run(["git", "--no-pager", "--no-optional-locks", "--literal-pathspecs",
                               "-C", str(root), *args], check=True, timeout=15, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        raise _GitError from None


def _names(data: bytes):
    for raw in data.split(b"\0"):
        if raw:
            yield raw.decode("utf-8", "replace")


def _safe_file(root: Path, sf: str) -> Path | None:
    if not _visible(sf) or "\\" in sf or sf.startswith(("/", ":")) or ".." in sf.split("/"):
        return None
    return common.source_path(root, sf)


_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv", "--no-renames", "--relative", "--ignore-submodules=all")


def history(root: Path, file: str, limit: int) -> dict:
    """--full-diff ограничивает коммиты по пути, но не обрезает список соседних файлов."""
    if not 1 <= limit <= 100:
        return {"error": "limit должен быть от 1 до 100"}
    path = _safe_file(root, file)
    if not path or path.is_dir() or Path(file).as_posix() != file:
        return {"error": "Нужен безопасный относительный путь к файлу проекта"}
    try:
        raw = _git(root, "log", *_DIFF_FLAGS, "--no-merges", "--no-notes", "--no-show-signature",
                   "--full-diff", "--name-only", "-z", "--format=%x00%x00%H%x00%cI", f"-n{limit}", "--", file)
    except _GitError:
        return {"error": "История Git недоступна"}
    commits, together = [], Counter()
    # Два NUL отделяют коммиты: в имени файла не бывает даже одного. LF после заголовка
    # принадлежит Git, а пробелы по краям имён файлов убирать нельзя.
    for block in raw.split(b"\0\0"):
        if not block:
            continue
        header = block.lstrip(b"\0").split(b"\0", 2)
        if len(header) < 3:  # например, изменился только исключённый подмодуль
            continue
        sha, date, names = header
        changed = set(_names(names.removeprefix(b"\n")))
        if file not in changed:
            continue
        changed.remove(file)
        others = [sf for sf in changed if _safe_file(root, sf)]
        together.update(others)
        commits.append({"commit": sha.decode("ascii"), "date": date.decode("ascii"), "other_files": len(others)})
    related = [{"sf": sf, "commits": n} for sf, n in sorted(together.items(), key=lambda p: (-p[1], p[0]))]
    return {"file": file, "commits": commits, "cochanges": related[:50], "cochanges_total": len(related),
            "scope": "Последние коммиты без слияний по этому пути, без перехода через переименования."}


_BASE = re.compile(r"[\w][\w./^~-]{0,199}")
_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)
_MAX_SOURCE = 2 * 1024 * 1024
_MAX_FILES = 60
_MAX_TEST_LOOKUPS = 32


def _changes(root: Path, commit: str) -> dict[str, str]:
    raw = _git(root, "diff", *_DIFF_FLAGS, "--name-status", "-z", commit, "--", ".")
    parts = iter(_names(raw))
    changes = {sf: status for status, sf in zip(parts, parts)}
    for sf in _names(_git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", ".")):
        # После git rm --cached на диске может остаться новая версия того же пути.
        changes[sf] = "M" if sf in changes else "?"
    return changes


def _intersects(ranges, start, end):
    # Диапазоны git diff -U0 упорядочены и не пересекаются. Нулевая сторона
    # вставки/удаления не должна задевать соседнее объявление.
    i = bisect_right(ranges, (end, float("inf")))
    return i > 0 and ranges[i - 1][1] >= start


def _source_symbols(sf: str, data: bytes, ranges) -> dict:
    if b"\0" in data or not decls.supported(sf):
        return {}
    text = data.decode("utf-8", "replace")
    return {name: (line, _intersects(ranges, line, end)) for name, line, end in
            decls.spans(decls.declarations(sf, text), text.splitlines())}


def _file_changes(root: Path, commit: str, sf: str, path: Path, status: str, nodes: list) -> dict:
    item = {"sf": sf, "status": status, "symbols": []}
    if not decls.supported(sf) and not any(dupes.is_symbol_node(label, sf) for _, label, _ in nodes):
        for nid, label, _ in nodes:
            if label in (sf, path.name):
                item["file_id"] = nid
                break
        return item
    if status != "D" and (not path.is_file() or path.stat().st_size > _MAX_SOURCE):
        return {**item, "warning": "Файл недоступен или слишком велик"}
    blob = f"{commit}:./{sf}"
    if status not in ("A", "?") and int(_git(root, "cat-file", "-s", blob)) > _MAX_SOURCE:
        return {**item, "warning": "Базовая версия слишком велика"}
    before, after = [], []
    if status in ("A", "?"):
        after.append((1, _MAX_SOURCE))
    elif status == "D":
        before.append((1, _MAX_SOURCE))
    else:
        patch = _git(root, "diff", *_DIFF_FLAGS, "--no-color", "-U0", commit, "--", sf)
        for a, n, b, m in _HUNK.findall(patch):
            for line, count, target in ((a, n, before), (b, m, after)):
                size = int(count or 1)
                if size:
                    target.append((int(line), int(line) + size - 1))
    old, new = {}, {}
    if decls.supported(sf):
        if status not in ("A", "?"):
            old = _source_symbols(sf, _git(root, "cat-file", "blob", blob), before)
        if status != "D":
            new = _source_symbols(sf, path.read_bytes(), after)
    # Сопоставляем по имени в пределах файла: после сдвига строк номер в графе
    # может указывать на другую функцию. Для остальных языков — интервалы графа.
    indexed = defaultdict(list)
    locations = []
    for nid, label, loc in nodes:
        if label in (sf, path.name):
            item["file_id"] = nid
            continue
        if not dupes.is_symbol_node(label, sf):
            continue
        name = nav._bare(label).rsplit(".", 1)[-1]
        indexed[name].append(nid)
        lines = re.findall(r"\d+", str(loc or ""))
        if lines:
            locations.append((int(lines[0]), int(lines[1]) if len(lines) > 1 else 0, name, nid))
    for name in sorted(old.keys() | new.keys()):
        a, old_hit = old.get(name, (None, False))
        b, new_hit = new.get(name, (None, False))
        if len(indexed.get(name, ())) <= 1 and (old_hit or new_hit):
            item["symbols"].append({"label": name, "old_line": a, "new_line": b,
                                    "change": "deleted" if not b else "added" if not a else "modified",
                                    "ids": indexed.get(name, [])})
    locations.sort()
    for i, (line, end, name, nid) in enumerate(locations):
        if len(indexed[name]) == 1 and (name in old or name in new):
            continue
        end = end or (locations[i + 1][0] - 1 if i + 1 < len(locations) else _MAX_SOURCE)
        if _intersects(before, line, end) or _intersects(after, line, end):
            item["symbols"].append({"label": name, "graph_line": line, "ids": [nid],
                                    "change": "deleted" if status == "D" else "possible"})
    return item


def review_diff(graph, root: Path, base: str) -> dict:
    """База → рабочее дерево, включая индекс, удаления и новые неигнорируемые файлы."""
    if not _BASE.fullmatch(base) or ".." in base:
        return {"error": "Укажи один Git-коммит, ветку или тег"}
    root = root.resolve()
    try:
        commit = _git(root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip().decode("ascii")
        changes = _changes(root, commit)
    except _GitError:
        return {"error": "Git-репозиторий или базовый коммит недоступен"}
    patterns = common.load_ignore_patterns(root)
    paths = {sf: p for sf in changes if not sf.startswith("graphify-out/")
             and (Path(sf).suffix in common.CODE_EXTENSIONS or decls.supported(sf))
             and not common.is_ignored(sf, patterns) and (p := _safe_file(root, sf))}
    files = sorted(paths, key=lambda sf: (common.is_test_path(sf), changes[sf] != "D", sf))[:_MAX_FILES]
    by_file = defaultdict(list)
    if files:
        rows = common.query_all(graph, "MATCH (n:Entity) WHERE n.file_type = 'code' AND n.source_file IN $files "
                                "RETURN n.source_file, n.id, n.label, n.source_location", "n.id",
                                {"files": files + [str(root / sf) for sf in files]})
        for sf, nid, label, loc in rows:
            by_file[sf.removeprefix(str(root) + "/")].append((nid, label, loc))
    items, ids, missing, hits = [], [], [], []
    for sf in files:
        status = changes[sf]
        try:
            item = _file_changes(root, commit, sf, paths[sf], status, by_file[sf])
        except (_GitError, OSError):
            item = {"sf": sf, "status": status, "symbols": [], "warning": "Версии файла недоступны"}
        items.append(item)
        if common.is_test_path(sf):
            if status != "D":
                hits.append({"sf": sf, "relation": "changed", "depth": 0, "confidence": "direct"})
            continue
        for change in item["symbols"]:
            ids.extend(change["ids"])
            if not change["ids"]:
                missing.append(change["label"])
        if "file_id" in item:
            ids.append(item["file_id"])
    ids = list(dict.fromkeys(ids))
    deps, truncated = _dependents(graph, ids)
    for nid in ids[:_MAX_TEST_LOOKUPS]:
        hits.extend({**hit, "via": nid} for hit in nav.test_hits(graph, "@id:" + nid, max_hops=3))
    # Если граф уже перестроен после удаления, не подменяем удалённое определение
    # одноимённым из другого файла. Остаётся только явно обозначенная гипотеза.
    missing = list(dict.fromkeys(missing))
    for name in missing[:max(0, _MAX_TEST_LOOKUPS - len(ids))]:
        for link in nav.convention_links(graph, name):
            if link["rel"] == "tested_by" and link["source_file"]:
                hits.append({"sf": link["source_file"], "via": name, "depth": 1,
                             "relation": "tested_by", "confidence": "inferred"})
    tests = _best_tests([h for h in hits if changes.get(h["sf"].removeprefix(str(root) + "/")) != "D"])
    return {"base": commit, "files": items, "code_files": len(paths), "excluded": len(changes) - len(paths),
            "dependents": deps, "tests": tests, "unresolved_symbols": missing,
            "truncated": {"files": len(paths) > len(files), "dependents": truncated,
                          "test_lookups": len(ids) + len(missing) > _MAX_TEST_LOOKUPS},
            "scope": "Изменения кода до рабочего дерева. Переименование = удаление + добавление. "
                     "Границы объявлений приблизительны; possible — оценка по строкам графа."}


def _file_coverage(root: Path, graph_files: set[str]) -> dict | None:
    try:
        files = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", ".")
    except _GitError:
        return None
    patterns = common.load_ignore_patterns(root)
    expected = {sf for sf in _names(files) if common.is_graph_code(sf, patterns)
                and (p := _safe_file(root, sf)) and p.is_file()}
    indexed = {sf.removeprefix(str(root) + "/").removeprefix("./") for sf in graph_files}
    missing = expected - indexed
    return {"expected": len(expected), "indexed": len(expected) - len(missing), "missing": len(missing),
            "missing_examples": sorted(missing)[:20],
            "scope": "Файлы кода Git и неотслеживаемые вне игнора; наличие узла не гарантирует полноту AST."}


def health(graph, name: str) -> dict:
    """Сравнить фактическое содержимое БД с метаданными сборки и файлами проекта."""
    fresh = common.graph_freshness(name)
    meta = fresh.get("graph") or {}
    nodes, unique, embeddings = graph.query(
        "MATCH (n:Entity) RETURN count(n), count(DISTINCT n.id), count(n.embedding)").result_set[0]
    connected = graph.query("MATCH (n:Entity)-[:LINK]-(:Entity) RETURN count(DISTINCT n)").result_set[0][0]
    relations = dict(common.query_all(graph, "MATCH ()-[r:LINK]->() RETURN r.relation AS rel, count(r)", "rel"))
    edges = sum(relations.values())
    structural = sum(n for rel, n in relations.items() if common.relation_kind(rel) == "structural")
    groups = common.query_all(graph, "MATCH (n:Entity) WHERE n.file_type = 'code' "
                              "RETURN n.source_file AS sf, count(n), "
                              "sum(CASE WHEN coalesce(n.source_location, '') = '' THEN 1 ELSE 0 END)", "sf")
    files = {sf for sf, _, _ in groups if _visible(sf)}
    coverage = _file_coverage(Path(meta["root"]), files) if meta.get("root") else None
    warnings = []
    if not nodes or not files:
        warnings.append("Нет индексированных файлов кода.")
    if meta.get("nodes", nodes) != nodes or meta.get("edges", edges) != edges:
        warnings.append("Число узлов или рёбер не совпадает с метаданными сборки.")
    if embeddings < nodes:
        warnings.append("Не у всех узлов есть вектор поиска.")
    if coverage is None:
        warnings.append("Полноту относительно рабочего дерева проверить не удалось.")
    elif coverage["missing"]:
        warnings.append("В рабочем дереве есть файлы кода без узлов графа.")
    return {"freshness": fresh.get("state", "unknown"), "nodes": nodes, "edges": edges,
            "duplicate_or_missing_ids": nodes - unique, "missing_embeddings": nodes - embeddings,
            "isolated": nodes - connected, "structural_edges": structural, "inferred_edges": edges - structural,
            "relations": relations, "code_nodes": sum(n for _, n, _ in groups), "code_files": len(files),
            "test_files": sum(common.is_test_path(sf) for sf in files),
            "code_without_file": sum(n for sf, n, _ in groups if not sf),
            "code_without_location": sum(n for _, _, n in groups), "file_coverage": coverage,
            "warnings": warnings}
