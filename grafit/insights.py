"""Аналитика графа и рабочего дерева. Наружу идут факты, не исходники и не сообщения Git."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from pathlib import Path
import re

from . import common, decls, dupes, nav, review_git, review_graph, review_scope, signals
from .review_git import DIFF_FLAGS as _DIFF_FLAGS, GitError as _GitError, MAX_SOURCE as _MAX_SOURCE, git as _git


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


def _names(data: bytes):
    for raw in data.split(b"\0"):
        if raw:
            yield raw.decode("utf-8", "replace")


def _safe_file(root: Path, sf: str) -> Path | None:
    if not _visible(sf) or "\\" in sf or sf.startswith(("/", ":")) or ".." in sf.split("/"):
        return None
    return common.source_path(root, sf)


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


_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)
_MAX_PAGE_SYMBOLS = 4096


def _intersects(ranges, start, end):
    # Диапазоны git diff -U0 упорядочены и не пересекаются. Нулевая сторона
    # вставки/удаления не должна задевать соседнее объявление.
    i = bisect_right(ranges, (end, float("inf")))
    return i > 0 and ranges[i - 1][1] >= start


def _file_changes(root: Path, diff: review_git.Comparison, sf: str, nodes: list, old, new) -> dict:
    status = diff.changes[sf]
    item = {"sf": sf, "status": status, "symbols": []}
    indexed = defaultdict(list)
    locations = []
    for nid, label, loc in nodes:
        if label in (sf, Path(sf).name):
            item["file_id"] = nid
            continue
        if not dupes.is_symbol_node(label, sf):
            continue
        name = nav._bare(label).rsplit(".", 1)[-1]
        indexed[name].append(nid)
        lines = re.findall(r"\d+", str(loc or ""))
        if lines:
            locations.append((int(lines[0]), int(lines[1]) if len(lines) > 1 else 0, name, nid))
    if decls.supported(sf):
        if old is None:
            item["warning"] = "Версии недоступны, двоичные или превышают лимит анализа"
            return item
        item["approximate"] = old.approximate or new.approximate
        for name in sorted(old.definitions.keys() | new.definitions.keys()):
            a, b = old.definitions.get(name), new.definitions.get(name)
            if a and b and (a.body, a.signature) == (b.body, b.signature):
                continue
            item["symbols"].append({"label": name, "old_line": a.line if a else None,
                                    "new_line": b.line if b else None,
                                    "change": "deleted" if not b else "added" if not a else "modified",
                                    "signature_changed": bool(a and b and a.signature != b.signature),
                                    "ids": indexed.get(name, [])})
        locations = [loc for loc in locations if loc[2] not in old.definitions and loc[2] not in new.definitions]
    if not locations:
        return item
    # Для остальных языков и неизвестных объявлений — те же границы diff, что у снимков.
    before, after = [], []
    if status in ("A", "?"):
        after.append((1, _MAX_SOURCE))
    elif status == "D":
        before.append((1, _MAX_SOURCE))
    else:
        patch = _git(root, *diff.args, "--no-color", "-U0", "--", sf)
        for a, n, b, m in _HUNK.findall(patch):
            for line, count, target in ((a, n, before), (b, m, after)):
                size = int(count or 1)
                if size:
                    target.append((int(line), int(line) + size - 1))
    locations.sort()
    for i, (line, end, name, nid) in enumerate(locations):
        end = end or (locations[i + 1][0] - 1 if i + 1 < len(locations) else _MAX_SOURCE)
        if _intersects(before, line, end) or _intersects(after, line, end):
            item["symbols"].append({"label": name, "graph_line": line, "ids": [nid],
                                    "change": "deleted" if status == "D" else "possible"})
    return item


def _review_tests(graph, ids: list, labels: dict, missing: list) -> tuple[list, bool]:
    """Один обход со всеми корнями страницы вместо обрыва на 32-м символе."""
    hits = []
    rows, partial = nav.expand(graph, ids, "in", nav.DEPENDENCY_RELS | nav.CONTAINMENT_RELS,
                               max_hops=3, node_cap=5000)
    origins = {}
    for row in rows:
        via = origins[row["id"]] = origins.get(row["parent"], row["parent"])
        sf = row["source_file"]
        if common.is_test_path(sf):
            confidence = "inferred" if row["inferred"] else "direct" if row["hop"] == 1 else "indirect"
            hits.append({"sf": sf, "depth": row["hop"], "relation": row["rel"], "label": row["label"],
                         "confidence": confidence, "via": via})
    # Для неразрешённых имён не подбираем другой одноимённый символ из графа.
    candidates = {}
    for nid in [*ids, *missing]:
        for relation, name in nav._conv_names(labels.get(nid, nid)):
            if relation == "tested_by":
                candidates.setdefault(name, nid)
    if candidates:
        rows = common.query_all(graph, f"MATCH (n:Entity) WHERE n.label IN $names {nav._NODE_COLS}",
                                "n.id", {"names": list(candidates)})
        for _, label, _, sf, _ in rows:
            if sf:
                hits.append({"sf": sf, "depth": 1, "relation": "tested_by", "label": label,
                             "confidence": "inferred", "via": candidates[label]})
    return hits, partial


def _signatures(graph, items, root, changes, before, dependencies):
    signatures = [(f["sf"], s) for f in items for s in f["symbols"] if s.get("signature_changed")]
    ids = [nid for _, s in signatures for nid in s["ids"]]
    consumers = defaultdict(set)
    if ids:
        rows = common.query_all(graph, nav._hop_query("in"), "parent, m.id, rel",
                                {"ids": ids, "all": False, "rels": sorted(_DEPS)})
        for parent, _, _, _, ft, sf in rows:
            if ft == "code" and _visible(sf):
                sf = sf.removeprefix(str(root) + "/").removeprefix("./")
                if sf not in changes and _safe_file(root, sf):
                    consumers[parent].add(sf)
    calls = defaultdict(set)
    for edge in dependencies["before"]:
        if edge["relation"] == "calls_inferred" and edge["from"] not in changes:
            calls[edge["to"]].add(edge["from"])
    report = []
    for sf, s in signatures:
        clients = {src for src in calls[sf] if s["label"] in before[src].calls}
        for nid in s["ids"]:
            clients.update(consumers[nid])
        report.append({"sf": sf, "label": s["label"], "unchanged_consumers": sorted(clients)[:100],
                       "consumers_total": len(clients)})
    return report


def review_diff(graph, root: Path, base: str, *, mode: str = "worktree", head: str = "",
                offset: int = 0, limit: int = 60, scope: str = "", spec: str = "", project: str = "") -> dict:
    """Страница видимых файлов. commit — первый родитель, branch — общий предок, range — две границы."""
    if not 1 <= limit <= 200 or offset < 0:
        return {"error": "limit должен быть от 1 до 200, offset — неотрицательным"}
    root = root.resolve()
    try:
        diff = review_git.compare(root, base, mode, head)
        changes = diff.changes
        patterns = common.load_ignore_patterns(root)
        visible = {sf: p for sf in changes if not sf.startswith("graphify-out/")
                   and not common.is_ignored(sf, patterns) and (p := _safe_file(root, sf))}
        paths = {sf: p for sf, p in visible.items() if Path(sf).suffix in common.CODE_EXTENSIONS or decls.supported(sf)}
        ordered = sorted(visible, key=lambda sf: (sf not in paths, common.is_test_path(sf), changes[sf] != "D", sf))
        page = ordered[offset:offset + limit]
        files = [sf for sf in page if sf in paths]
        recent = signals.recent(project, root) if project and mode == "worktree" else None
        preferred = recent[2] if recent else ()
        sources, partial = (review_git.sources(root, diff, paths, files, patterns, preferred=preferred)
                            if files else ({}, False))
    except (_GitError, OSError):
        return {"error": "Сравнение Git недоступно или слишком велико"}
    except ValueError as exc:
        return {"error": str(exc)}
    before, after = review_graph.snapshots(sources)
    page_set = set(files)
    dependencies, cycles, limited = review_graph.dependencies(before, after, changes, page_set)
    renames, rename_limit = review_graph.renames(before, after, page_set)
    by_file, labels = defaultdict(list), {}
    if files and graph is not None:
        rows = common.query_all(graph, "MATCH (n:Entity) WHERE n.file_type = 'code' AND n.source_file IN $files "
                                "RETURN n.source_file, n.id, n.label, n.source_location", "n.id",
                                {"files": files + [str(root / sf) for sf in files]})
        for sf, nid, label, loc in rows:
            by_file[sf.removeprefix(str(root) + "/")].append((nid, label, loc))
            labels[nid] = label
    items, ids, missing, hits = [], [], [], []
    remaining = _MAX_PAGE_SYMBOLS
    overflow = False
    for sf in files:
        status = changes[sf]
        try:
            item = _file_changes(root, diff, sf, by_file[sf], before.get(sf), after.get(sf))
        except (_GitError, OSError):
            item = {"sf": sf, "status": status, "symbols": [], "warning": "Версии файла недоступны"}
        if len(item["symbols"]) > remaining:
            overflow = True
            item["symbols_total"] = len(item["symbols"])
            del item["symbols"][remaining:]
        remaining -= len(item["symbols"])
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
    missing = list(dict.fromkeys(missing))
    deps, truncated = _dependents(graph, ids)
    related, lookup_limit = _review_tests(graph, ids, labels, missing) if graph is not None else ([], bool(files))
    hits.extend(related)
    tests = _best_tests([h for h in hits if changes.get(h["sf"].removeprefix(str(root) + "/")) != "D"])
    signatures = _signatures(graph, items, root, changes, before, dependencies)
    try:
        compliance, effects = review_scope.check(root, scope, spec, page, items, changes, signatures, cycles)
    except ValueError as exc:
        return {"error": str(exc)}
    end = offset + limit
    reuse = ({"reuse": signals.reuse(project, root, before, after, files, partial, recent)}
             if recent else {})
    return {**reuse, "base": diff.base, "head": diff.head, "mode": mode, "offset": offset, "limit": limit,
            "total": len(visible), "next_offset": end if end < len(visible) else None,
            "changed_files": page, "files": items, "code_files": len(paths), "excluded": len(changes) - len(paths),
            "dependents": deps, "tests": tests[:1000], "tests_total": len(tests), "unresolved_symbols": missing,
            "renames": renames, "dependencies": dependencies, "new_cycles": cycles,
            "signature_changes": signatures, "compliance": compliance, "side_effects": effects,
            "truncated": {"files": end < len(visible), "dependents": truncated, "symbols": overflow,
                          "test_lookups": lookup_limit or overflow, "tests": len(tests) > 1000,
                          "dependencies": partial or limited, "renames": partial or rename_limit},
            "scope": "Факты на странице; possible — оценка по строкам. Тесты и потребители — по текущему "
                     "индексу и статическим связям. Неизменённый файл клиента не доказывает поломку."}


_LOCALE_DIRS = {"locale", "locales", "localization", "localizations", "translations", "i18n", "l10n", "langs"}
_LOCALE_NAME = re.compile(r"(?:^|[._-])[a-z]{2}(?:[-_][a-z]{4})?(?:[-_][a-z]{2}|-\d{3})?$")
_CONFIG_EXT = {".sln", ".slnx", ".csproj", ".fsproj", ".vbproj", ".gradle", ".tfvars", ".hcl"}
_NON_CODE = {"config", "locale", "data_json"}


def _file_type(sf):
    path = Path(sf.lower())
    if path.suffix == ".json":
        if _LOCALE_DIRS.intersection(path.parts[:-1]) or _LOCALE_NAME.search(path.stem):
            return "locale"
        if (path.stem.startswith(("appsettings", "tsconfig", "jsconfig", "launchsettings", "package", "settings"))
                or "config" in path.stem or {"config", "configs", "configuration"}.intersection(path.parts[:-1])):
            return "config"
        return "data_json"
    if path.suffix in _CONFIG_EXT:
        return "config"
    if common.is_test_path(sf):
        return "tests"
    return "sql" if path.suffix == ".sql" else "code"


def _coverage_counts(expected, indexed):
    missing = expected - indexed
    return {"expected": len(expected), "indexed": len(expected) - len(missing), "missing": len(missing),
            "percent": round(100 * (1 - len(missing) / len(expected)), 2) if expected else None,
            "missing_examples": sorted(missing)[:20]}


def _file_coverage(root: Path, graph_files: set[str]) -> dict | None:
    try:
        files = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", ".")
    except _GitError:
        return None
    patterns = common.load_ignore_patterns(root)
    indexed = {sf.removeprefix(str(root) + "/").removeprefix("./") for sf in graph_files}
    types, extensions, code = defaultdict(set), defaultdict(set), set()
    for sf in _names(files):
        if not common.is_graph_code(sf, patterns) or not (p := _safe_file(root, sf)) or not p.is_file():
            continue
        kind = _file_type(sf)
        types[kind].add(sf)
        extensions[Path(sf).suffix.lower()].add(sf)
        if kind not in _NON_CODE:
            code.add(sf)
    return {**_coverage_counts(code, indexed),
            "by_type": {k: _coverage_counts(types[k], indexed) for k in sorted(types)},
            "by_extension": {k: _coverage_counts(extensions[k], indexed) for k in sorted(extensions)},
            "scope": "Итог: код, тесты и SQL. Конфигурация, локализация и прочие JSON показаны отдельно "
                     "по имени и пути. Файлы Git и неотслеживаемые поддерживаемых типов вне игнора; "
                     "наличие узла не гарантирует полноту AST."}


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
    file_types = Counter()
    code_nodes = code_without_location = 0
    for sf, count, no_location in groups:
        if sf:
            if sf not in files:
                continue
            kind = _file_type(sf)
            file_types[kind] += 1
            if kind in _NON_CODE:
                continue
        code_nodes += count
        code_without_location += no_location
    code_files = sum(count for kind, count in file_types.items() if kind not in _NON_CODE)
    warnings = []
    if not nodes or not code_files:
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
            "relations": relations, "code_nodes": code_nodes,
            "code_files": code_files, "test_files": file_types["tests"], "indexed_by_type": dict(file_types),
            "code_without_file": sum(n for sf, n, _ in groups if not sf),
            "code_without_location": code_without_location,
            "file_coverage": coverage,
            "warnings": warnings}
