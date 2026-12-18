"""Навигация по графу: резолв символа, направленный обход, кратчайший путь.

Общее ядро для grafit_tests / grafit_impact / grafit_trace (и резолвера explain/find_path).
Чистый граф — без эмбеддингов. Направление рёбер (проверено на реальном графе):
  contains/method/defines : контейнер → член (файл → символ, класс → метод)
  calls / calls_ts         : caller → callee (AST / подтверждено компилятором TypeScript)
  calls_inferred           : предполагаемый вызов (например, реализация через DI)
  references/imports*     : потребитель → цель (A использует B)
  implements/inherits     : потомок → база
Поэтому «кто сломается при изменении X» = ВХОДЯЩИЕ в X (dependents);
«куда течёт поток из X» = ИСХОДЯЩИЕ из X.
"""
from __future__ import annotations
import re
from . import common

# Зависимостные рёбра: A -rel-> B означает «A зависит от B».
CALL_RELS = {"calls_ts", "calls_roslyn", "calls"}
_DOMAIN = common.DOTNET_RELATIONS | {r + "_inferred" for r in common.DOTNET_RELATIONS} | {
    "renders", "uses_hook", "subscribes_to", "selects_state", "reads_state", "writes_state",
    "reads_table", "writes_table", "reads_column", "writes_column",
}
DEPENDENCY_RELS = CALL_RELS | _DOMAIN | {"calls_inferred", "references", "imports", "imports_from",
                                        "re_exports", "implements", "inherits"}
# Контейнер → член (определение/вложенность).
CONTAINMENT_RELS = {"contains", "method", "defines"}
# Следование потоку вперёд (references шумные — opt-in отдельно).
FLOW_RELS = CALL_RELS | _DOMAIN | {"calls_inferred", "method", "contains", "may_rerender"}
# Выводные связи (по смыслу/LLM) — по умолчанию вне impact/trace.
SOFT_RELS = {"conceptually_related_to", "semantically_similar_to", "shares_data_with", "rationale_for"}

_FT_RANK = {"code": 0, "concept": 1, "rationale": 2, "document": 3}
_CONTRACT_RE = re.compile(r"(Dto|Contract|Request|Response|Command|Query|Payload)", re.I)


def _norm(s: str) -> str:
    """Нормализовать имя для сравнения: метод '.Foo()' и функция 'Foo()' == 'Foo'."""
    return (s or "").strip().lstrip(".").rstrip("()").lower()


_NODE_COLS = "RETURN n.id, n.label, n.file_type, n.source_file, n.source_location"
_FILE_SELECTOR = re.compile(r"(.+?)(?<!:):(?:L?(\d+):)?([^:]+)")


def _lookup(graph, symbol: str, limit: int):
    """(кандидаты, нормализованное имя, точечный селектор). Не ослабляем селектор
    при промахе: ни перехода на подстроку, ни повторного поиска по всему проекту."""
    symbol = symbol.strip()
    if symbol.startswith("@id:"):
        nid = symbol[4:]
        rows = graph.query(f"MATCH (n:Entity {{id:$id}}) {_NODE_COLS}",
                           params={"id": nid}).result_set if nid else []
        return rows, _norm(rows[0][1]) if rows else "", True

    sel = _FILE_SELECTOR.fullmatch(symbol)
    sf, line, label = sel.groups() if sel else (None, None, symbol)
    sn = _norm(label)
    if not sn:
        return [], sn, bool(sel)
    # Лимит подстрочного поиска не должен отрезать ни определения, ни reference-узлы.
    where = "toLower(n.label) IN $forms"
    params = {"forms": [sn, sn + "()", "." + sn, "." + sn + "()"]}
    if sf:
        where += " AND n.source_file = $sf"
        params["sf"] = sf.replace("\\", "/").removeprefix("./")
    rows = common.query_all(graph, f"MATCH (n:Entity) WHERE {where} {_NODE_COLS}", "n.id", params)
    if line:
        rows = [c for c in rows if (m := re.search(r"\d+", str(c[4]))) and int(m[0]) == int(line)]
    if sel:
        # Foo и foo могут быть разными объявлениями в одном модуле.
        same_case = [c for c in rows if _bare(c[1]) == _bare(label)]
        return same_case or rows, sn, True
    if not rows:
        rows = graph.query(
            "MATCH (n:Entity) WHERE toLower(n.label) = toLower($s) OR n.label CONTAINS $s "
            f"{_NODE_COLS} ORDER BY n.id LIMIT $lim",
            params={"s": symbol, "lim": limit}).result_set
    return rows, sn, False


# Рёбра «только потребление»: узел, у которого ВСЕ рёбра такие, — reference-фрагмент
# (per-file дубликат символа), а не его определение.
_REF_ONLY_RELS = {"references", "imports", "imports_from"}


def _rel_map(graph, ids: list[str]) -> dict:
    """id → множество типов инцидентных рёбер (обе стороны). Запрос на пачку; пачки не больше
    common.PAGE — ответ FalkorDB обрезается на 10000 строк (скан дублей шлёт десятки тысяч id)."""
    out: dict = {}
    for i in range(0, len(ids), common.PAGE):
        rs = graph.query(
            "MATCH (n:Entity)-[r:LINK]-(m:Entity) WHERE n.id IN $ids "
            "RETURN n.id, collect(DISTINCT r.relation)",
            params={"ids": ids[i:i + common.PAGE]}).result_set
        out.update((row[0], set(row[1])) for row in rs)
    return out


def _is_fragment(c, relmap: dict) -> bool:
    """reference-фрагмент или стаб одноимённого символа (НЕ его определение).

    Стаб — placeholder graphify без source_file и без loc. Фрагмент — узел, чьи рёбра
    исключительно references/imports* (символ упомянут в чужом файле, но определён не тут).
    """
    _id, _label, _ft, sf, loc = c
    if not sf and not loc:
        return True
    rels = relmap.get(_id, set())
    return bool(rels) and rels <= _REF_ONLY_RELS


def resolve_node(graph, symbol: str, limit: int = 40) -> dict | None:
    """Найти узел по имени, предпочитая ОПРЕДЕЛЕНИЕ: точное → не-фрагмент → не-тест → код.

    Сравнение нормализованное ('.Foo()' == 'Foo()' == 'Foo'). Одноимённые reference-узлы
    (per-file дубликаты, что graphify плодит на каждый файл-потребитель) и стабы НЕ считаются
    равноправными кандидатами с определением: они штрафуются в ранжировании и не раздувают
    n_candidates/ambiguous. Селекторы @id:<id>, путь:имя, путь:строка:имя фиксируют
    конкретный узел. ids — стартовые узлы обратного обхода с учётом селектора.
    """
    rs, sn, scoped = _lookup(graph, symbol, limit)
    if not rs:
        return None
    relmap = _rel_map(graph, [c[0] for c in rs]) if len(rs) > 1 or not scoped else {}

    def key(c):
        _id, label, ft, sf, _loc = c
        return (0 if _norm(label) == sn else 1,
                1 if _is_fragment(c, relmap) else 0,
                1 if common.is_test_path(sf) else 0,
                _FT_RANK.get(ft, 4), 0 if _loc else 1, len(sf or ""))

    nid, label, ft, sf, loc = min(rs, key=key)
    exact = _norm(label) == sn
    exact_all = [c for c in rs if _norm(c[1]) == sn]
    if exact_all:
        real = [c for c in exact_all if not _is_fragment(c, relmap)]
        frags = len(exact_all) - len(real)
        defs = [c for c in real if not common.is_test_path(c[3])]
        others = defs
        n_candidates = max(1, len(real))
        ambiguous = len(defs) > 1
    else:  # резолв по подстроке — сохраняем прежнее поведение
        frags = 0
        others = rs
        n_candidates = len(rs)
        ambiguous = len(rs) > 1
    alternatives = [{"id": c[0], "label": c[1], "ft": c[2], "sf": c[3], "loc": c[4]}
                    for c in others if c[0] != nid and c[3]][:3]
    ids = [nid]
    if not scoped and exact:
        ids.extend(c[0] for c in sorted(exact_all, key=lambda c: common.is_test_path(c[3]))
                   if c[0] != nid)
    return {"id": nid, "label": label, "ft": ft, "sf": sf, "loc": loc,
            "scoped": scoped, "ids": ids,
            "match": "exact" if exact else "substring",
            "n_candidates": n_candidates, "fragments": frags,
            "ambiguous": ambiguous, "alternatives": alternatives}


def definition_ids(graph, symbol: str) -> list[str]:
    """ID ВСЕХ узлов с точным (нормализованным) именем символа — не-тест первыми.

    Для impact/tests объединяем зависимости по всем одноимённым узлам: один символ часто
    фрагментирован на несколько узлов (тип/энум/функция в разных файлах, в т.ч. тест-скоуп),
    и полнота важнее «канонического» узла. Для явного селектора или при совпадении
    только по подстроке — один выбранный узел.
    """
    best = resolve_node(graph, symbol)
    return best["ids"] if best else []


def _hop_query(direction: str) -> str:
    # in: предшественники (m -rel-> a); out: преемники (a -rel-> m). parent = узел из фронтира (a).
    if direction == "in":
        pat = "(m:Entity)-[r:LINK]->(a:Entity)"
    else:
        pat = "(a:Entity)-[r:LINK]->(m:Entity)"
    return (f"MATCH {pat} WHERE a.id IN $ids AND ($all OR r.relation IN $rels) "
            "RETURN a.id AS parent, r.relation AS rel, m.id, m.label, m.file_type, m.source_file")


# При нескольких рёбрах к одному узлу не теряем более сильное свидетельство.
_EDGE_ORDER = {"calls_ts": 0, "calls_roslyn": 0, "calls": 1, "references": 2, "imports": 3, "imports_from": 4,
               "calls_inferred": 9}


def expand(graph, start_ids, direction: str = "out", rels=None,
           max_hops: int = 2, node_cap: int | None = 40, stop_id: str | None = None):
    """Послойный BFS с фильтром relation и направлением. Возвращает (rows, truncated).

    rows: список {hop, parent, rel, id, label, file_type, source_file}; узлы дедуплицированы
    (BFS-дерево). truncated=True, если упёрлись в node_cap (не молчим — вызывающий печатает +N).
    direction: 'out' | 'in' | 'both'.
    """
    rels = list(rels or [])
    all_rels = not rels
    frontier = list(start_ids)
    seen = set(frontier)
    inferred = set()
    out = []
    truncated = False
    dirs = ["in", "out"] if direction == "both" else [direction]
    for hop in range(1, int(max_hops) + 1):
        if not frontier:
            break
        nextf = []
        for d in dirs:
            rsq = common.query_all(graph, _hop_query(d), "parent, m.id, rel",
                                   {"ids": frontier, "rels": rels, "all": all_rels})
            rsq.sort(key=lambda row: (row[0] in inferred, _EDGE_ORDER.get(row[1], 5)))
            for parent, rel, nid, label, ft, sf in rsq:
                if nid in seen:
                    continue
                if node_cap is not None and len(out) >= node_cap:
                    truncated = True
                    break
                seen.add(nid)
                nextf.append(nid)
                if parent in inferred or common.relation_kind(rel) == "inferred":
                    inferred.add(nid)
                out.append({"hop": hop, "parent": parent, "rel": rel, "id": nid,
                            "label": label, "file_type": ft, "source_file": sf,
                            "direction": d, "inferred": nid in inferred})
                if nid == stop_id:
                    return out, False
            if truncated:
                break
        if truncated:
            break
        frontier = nextf
    return out, truncated


def shortest_path(graph, a_id: str, b_id: str, max_hops: int = 6):
    """Кратчайший направленный путь a→b или a←b. Возвращает (labels, rels) или None.

    rels[i] = {"rel": <тип ребра>, "bridge": False} связывает labels[i]→labels[i+1].
    FalkorDB: shortestPath только в WITH/RETURN и только направленный — пробуем оба
    направления и берём короче.
    """
    h = int(max_hops)
    best = None
    for arrow in (f"-[:LINK*..{h}]->", f"<-[:LINK*..{h}]-"):
        sp = f"shortestPath((a){arrow}(b))"
        rs = graph.query(
            f"MATCH (a:Entity {{id:$a}}), (b:Entity {{id:$b}}) "
            f"RETURN [n IN nodes({sp}) | n.label], [r IN relationships({sp}) | r.relation]",
            params={"a": a_id, "b": b_id}).result_set
        if rs and rs[0][0]:
            labels = rs[0][0]
            rels = [{"rel": r, "bridge": False, "reverse": arrow.startswith("<")}
                    for r in (rs[0][1] or [])]
            if best is None or len(labels) < len(best[0]):
                best = (labels, rels)
    return best


# --- convention-деривация (Tier 4): рёбра по конвенциям имён, которых нет в графе.
#     Делается на query-time (стор не засоряем); помечается '(by naming)' / inferred.
#     Узлы существуют, но graphify не связал их (DI/MediatR/тест-naming/интерфейс↔impl).

def _bare(label: str) -> str:
    """Имя без ведущих точек и хвостовых скобок, регистр сохранён ('.Foo()' -> 'Foo')."""
    return (label or "").strip().lstrip(".").rstrip("()")


def _conv_names(label: str) -> list[tuple[str, str]]:
    """Кандидаты (relation, target_label) по конвенциям имён для символа label."""
    base = _bare(label)
    if not base:
        return []
    out = [("tested_by", base + "Tests"), ("tested_by", base + "Test")]
    if base.endswith(("Command", "Query")):
        out.append(("handled_by", base + "Handler"))      # LoginCommand -> LoginCommandHandler
    if base.endswith("Handler"):
        out.append(("handles", base[:-len("Handler")]))   # LoginCommandHandler -> LoginCommand
    if len(base) > 1 and base[0] == "I" and base[1].isupper():
        out.append(("impl_of", base[1:]))                  # IJwtTokenService -> JwtTokenService
    else:
        out.append(("impl_of", "I" + base))                # JwtTokenService -> IJwtTokenService
    return out


def convention_links(graph, label: str, canonical: bool = False) -> list[dict]:
    """Существующие узлы, связанные с label по конвенции имён (точное имя, без LLM/graphify).

    canonical=True сворачивает цель к ОПРЕДЕЛЕНИЮ: для display (impact/tests) `*Handler`
    handles только каноническую `*Command`, не её reference-фрагменты в controller/validator.
    Для bridging (поиск путей) остаётся False — там нужны file-scoped инстансы цели.
    """
    cands = _conv_names(label)
    if not cands:
        return []
    names = list({t for _, t in cands})
    rs = common.query_all(graph, f"MATCH (n:Entity) WHERE n.label IN $names {_NODE_COLS}",
                          "n.id", {"names": names})
    relmap = _rel_map(graph, [r[0] for r in rs]) if canonical else {}
    bylabel: dict = {}
    for nid, lbl, ft, sf, loc in rs:
        bylabel.setdefault(lbl, []).append((nid, lbl, ft, sf, loc))
    out, seen = [], set()
    self_bare = _bare(label)
    for rel, tgt in cands:
        nodes = bylabel.get(tgt, [])
        if canonical:  # отбросить reference-фрагменты/стабы; если определения нет — не теряем связь
            defs = [c for c in nodes if not _is_fragment(c, relmap)]
            nodes = defs or nodes
        for nid, lbl, ft, sf, _loc in nodes:
            if _bare(lbl) == self_bare or nid in seen:
                continue
            seen.add(nid)
            out.append({"rel": rel, "id": nid, "label": lbl, "file_type": ft, "source_file": sf})
    return out


def impact_category(label: str, sf: str, ft: str) -> str:
    """Категория зависимого узла для impact: tests|frontend|docs|contract|backend|other."""
    if common.is_test_path(sf):
        return "tests"
    if ft in ("document", "concept", "rationale"):
        return "docs"
    layer = common.layer_of(sf)
    if layer == "frontend":
        return layer
    if _CONTRACT_RE.search(label or "") or _CONTRACT_RE.search(sf or ""):
        return "contract"
    return layer or "other"


# --- форматтеры (чистые строко-строители; используют MCP и CLI; шапку свежести
#     добавляет вызывающий) ---

def resolved_hdr(name: str, verb: str, r: dict) -> str:
    amb = ""
    if r["n_candidates"] > 1:
        amb = f" · {r['n_candidates']} опред." + (" ⚠ неоднозначно" if r["ambiguous"] else "")
    elif r.get("fragments"):
        amb = f" · +{r['fragments']} reference-узлов"
    hdr = f"[{name}] {verb}: {r['label']} ({r['ft']}, {r['sf']}:{r['loc']}){amb}"
    alts = r.get("alternatives") or []
    if r.get("ambiguous") and alts:
        items = "; ".join(f"{a['label']} ({a['ft']}, {a['sf']}:{a.get('loc')}, @id:{a.get('id')})"
                          for a in alts)
        scope = "все одноимённые узлы" if len(r.get("ids", ())) > 1 else "один узел"
        hdr += (f"\n  обход: {scope}; основной @id:{r['id']}; ещё кандидаты: {items}"
                " — уточни @id:<id> или путь:строка:символ")
    return hdr


def _mark(rel: str):
    if rel == "calls_roslyn":
        return "─", " (подтверждено Roslyn)"
    if rel == "calls_ts":
        return "─", " (подтверждено компилятором TypeScript)"
    if rel == "calls":
        return "─", " (AST)"
    if common.relation_kind(rel) == "inferred":
        return "⋯", " (inferred)"
    return "─", ""


def render_tree(root_id, root_label, rows, max_lines: int = 40) -> list[str]:
    children: dict = {}
    for x in rows:
        children.setdefault(x["parent"], []).append(x)
    lines = [f"  {root_label}"]

    def walk(nid, depth):
        for c in children.get(nid, []):
            if len(lines) >= max_lines + 1:
                return
            mk, inf = _mark(c["rel"])
            lines.append("  " * (depth + 1) + f"{mk} {c['rel']} → {c['label']}{inf}")
            walk(c["id"], depth + 1)

    walk(root_id, 0)
    return lines


def test_hits(graph, symbol: str | dict, max_hops: int = 3) -> list[dict]:
    """Одна лучшая связь на тестовый файл. Ищем ПОТРЕБИТЕЛЕЙ, не соседей в обе
    стороны: тест зависимости не тестирует сам символ. Идём до max_hops даже если
    на первом уровне уже есть тесты. Учитываем и импорты содержащего файла."""
    r = resolve_node(graph, symbol) if isinstance(symbol, str) else symbol
    if not r:
        return []
    rows, _ = expand(graph, r.get("ids") or [r["id"]], "in", DEPENDENCY_RELS | CONTAINMENT_RELS,
                     max_hops=max_hops, node_cap=None)
    byfile = {}
    for row in rows:
        sf = row["source_file"]
        if not common.is_test_path(sf):
            continue
        confidence = "inferred" if row["inferred"] else "direct" if row["hop"] == 1 else "indirect"
        if sf not in byfile or (byfile[sf]["confidence"] == "inferred" and confidence != "inferred"):
            byfile[sf] = {"sf": sf, "depth": row["hop"], "relation": row["rel"],
                          "label": row["label"], "confidence": confidence}
    for c in convention_links(graph, r["label"], canonical=True):
        sf = c["source_file"]
        if c["rel"] == "tested_by" and sf and sf not in byfile:
            byfile[sf] = {"sf": sf, "depth": 1, "relation": "tested_by", "label": c["label"],
                          "confidence": "inferred"}
    return sorted(byfile.values(), key=lambda t: (t["confidence"] == "inferred", t["depth"], t["sf"]))


def format_tests(graph, name: str, symbol: str, max_hops: int = 3) -> list[str]:
    r = resolve_node(graph, symbol)
    if not r:
        return [f"[{name}] символ '{symbol}' не найден"]
    out = [resolved_hdr(name, "tests", r)]
    kinds = {"direct": "прямой", "indirect": "косвенный", "inferred": "предположительный"}
    hits = test_hits(graph, r, max_hops)
    for t in hits:
        rel, confidence = t["relation"], t["confidence"]
        mark = "⋯" if confidence == "inferred" else "─"
        note = " (by naming)" if rel == "tested_by" else _mark(rel)[1]
        out.append(f"  {mark} {kinds[confidence]} · {rel}{note} ({t['depth']} hop)  "
                   f"{t['label']}  ({t['sf']})")
    if not hits:
        out.append(f"тестовых связей ≤{max_hops} hops не найдено")
    return out


def impact_rows(graph, resolved: dict, max_hops: int = 2) -> list[dict]:
    """Все потребители в порядке обхода, затем конвенции. Общий порядок для JSON и текста."""
    ids = resolved.get("ids") or [resolved["id"]]
    deps, _ = expand(graph, ids, "in", DEPENDENCY_RELS, max_hops=max_hops, node_cap=None)
    seen = {d["id"] for d in deps}
    for c in convention_links(graph, resolved["label"], canonical=True):
        if c["id"] not in seen:
            c.update(parent=resolved["id"], direction="naming", inferred=True, hop=1)
            deps.append(c)
    for d in deps:
        d["category"] = impact_category(d["label"], d["source_file"], d["file_type"])
    return deps


def format_impact(graph, name: str, symbol: str, max_hops: int = 2,
                  offset: int = 0, limit: int = 40) -> list[str]:
    r = resolve_node(graph, symbol)
    if not r:
        return [f"[{name}] символ '{symbol}' не найден"]
    ids = r.get("ids") or [r["id"]]
    deps = impact_rows(graph, r, max_hops)
    defs, _ = expand(graph, ids, "in", CONTAINMENT_RELS, max_hops=1, node_cap=None)
    out = [resolved_hdr(name, "impact", r)]
    if defs:
        out.append("определён в:  " + " · ".join(f"{d['label']} ({d['rel']})" for d in defs))
    if not deps:
        return out + [f"зависимостей ≤{max_hops} hops не найдено"]

    # Единая стабильная страница по всем категориям, включая конвенции. Сначала
    # ближайшие зависимости: не тратим всю первую страницу на одну большую группу.
    offset, limit = max(0, int(offset)), max(1, int(limit))
    total = len(deps)
    page = deps[offset:offset + limit]
    out.append(f"зависят (≤{max_hops} hops): показано {len(page)} из {total}, offset={offset}, limit={limit}")
    groups: dict = {}
    for d in page:
        cat = "naming" if d["direction"] == "naming" else d["category"]
        groups.setdefault(cat, []).append(d)
    for cat in ("tests", "frontend", "backend", "contract", "docs", "other", "naming"):
        items = groups.get(cat)
        if not items:
            continue
        title = "по конвенции (by naming)" if cat == "naming" else cat
        out.append(f"  {title} ({len(items)}):")
        for d in items:
            mark, note = _mark(d["rel"])
            if d.get("inferred") and mark != "⋯":
                mark, note = "⋯", note + " (inferred path)"
            hops = f" · {d['hop']} hop" if cat != "naming" else ""
            out.append(f"    {mark} {d['rel']}{note}{hops}  {d['label']}  ({d['source_file']})")
    if offset + len(page) < total:
        out.append(f"далее: offset={offset + len(page)}, limit={limit}")
    return out


# Конвенции, по которым можно ДОСТРОИТЬ маршрут, когда прямого ребра нет:
# interface↔impl (направление меняется на интерфейсе) и Command↔Handler (MediatR — реального
# ребра mediator.Send(LoginCommand)→LoginCommandHandler в графе нет).
_ROUTING_RELS = {"impl_of", "handles", "handled_by"}
# как назвать мост в выводе — по направлению прохода: Command→Handler = handled_by,
# Handler→Command = handles (не схлопывать в одно, иначе теряется семантика направления)
_BRIDGE_LABEL = {"impl_of": "impl_of", "handles": "handles", "handled_by": "handled_by"}


def _route_alts(graph, node: dict) -> list[tuple]:
    """Сам узел + его routing-алиасы по конвенции (id, label, bridge_rel|None)."""
    alts = [(node["id"], node["label"], None)]
    for c in convention_links(graph, node["label"]):
        if c["rel"] in _ROUTING_RELS:
            alts.append((c["id"], c["label"], _BRIDGE_LABEL[c["rel"]]))
    return alts


def _file_node(graph, sf: str):
    """Узел-файл для символа (его source_file). Import-рёбра живут на файле, не на символе."""
    if not sf:
        return None
    base = sf.rsplit("/", 1)[-1]
    rs = graph.query(
        "MATCH (f:Entity {source_file:$sf}) WHERE f.label = $base RETURN f.id, f.label LIMIT 1",
        params={"sf": sf, "base": base}).result_set
    return (rs[0][0], rs[0][1]) if rs else None


def file_imports(graph, sf: str, exclude_id: str | None = None, limit: int = 6):
    """Исходящие import-рёбра ФАЙЛА символа: (file_label, rel, target_label, target_sf).

    imports/imports_from в графе висят на файл-узле, а не на функции/компоненте — поэтому
    у function node в explain не видно, что импортирует его файл. Для code-символа
    подтягиваем это явно. Пусто, если файл-узел не найден или это сам узел.
    """
    fn = _file_node(graph, sf)
    if not fn or fn[0] == exclude_id:
        return []
    rs = graph.query(
        "MATCH (f:Entity {id:$id})-[r:LINK]->(m:Entity) "
        "WHERE r.relation IN ['imports', 'imports_from'] "
        "RETURN DISTINCT r.relation, m.label, m.source_file LIMIT $lim",
        params={"id": fn[0], "lim": limit}).result_set
    return [(fn[1], rel, lbl, msf) for rel, lbl, msf in rs]


def _endpoint_alts(graph, node: dict) -> list[tuple]:
    """routing-алиасы + узел-файл символа (для файл-уровневых рёбер вроде imports)."""
    alts = _route_alts(graph, node)
    fn = _file_node(graph, node.get("sf"))
    if fn and fn[0] != node["id"] and all(fn[0] != a[0] for a in alts):
        alts.append((fn[0], fn[1], "in_file"))
    return alts


def _instances(graph, node: dict) -> list[str]:
    """Повторная склейка по метке недопустима для явно выбранного узла."""
    if node.get("scoped"):
        return [node["id"]]
    if node.get("ids") and node.get("match") == "exact":
        return node["ids"]
    return definition_ids(graph, node["label"])


def _instance_path(graph, a: dict, b: dict, max_hops: int = 6):
    """Кратчайший РЕАЛЬНЫЙ направленный путь между любыми инстансами символов a и b.

    Резолвер целит в каноническое определение, но реальное ребро (references/imports/…)
    часто идёт к/от file-scoped фрагмента того же имени. Кросс-произведение инстансов
    считается на сервере (shortestPath по спискам id). Рёбра реальные → bridge=False,
    путь чистый directed (не составной). Возвращает (labels, rels) или None.
    """
    aids, bids = _instances(graph, a), _instances(graph, b)
    if not aids or not bids or len(aids) == len(bids) == 1:
        return None
    h = int(max_hops)
    best = None
    for arrow in (f"-[:LINK*..{h}]->", f"<-[:LINK*..{h}]-"):
        sp = f"shortestPath((a){arrow}(b))"
        rs = graph.query(
            f"MATCH (a:Entity), (b:Entity) WHERE a.id IN $aids AND b.id IN $bids AND a.id <> b.id "
            f"WITH {sp} AS p WHERE p IS NOT NULL "
            f"RETURN [n IN nodes(p) | n.label], [r IN relationships(p) | r.relation] "
            f"ORDER BY length(p) LIMIT 1",
            params={"aids": aids, "bids": bids}).result_set
        if rs and rs[0][0]:
            labels = rs[0][0]
            rels = [{"rel": r, "bridge": False, "reverse": arrow.startswith("<")}
                    for r in (rs[0][1] or [])]
            if best is None or len(labels) < len(best[0]):
                best = (labels, rels)
    return best


def bridged_path(graph, a: dict, b: dict, max_hops: int = 6):
    """Путь a→b; если прямого нет — мостит концы через convention-алиасы (impl_of/handled_by).

    Закрывает кейсы, где ребро не извлечено или меняет направление:
      Handler→IFoo, но Foo→implements→IFoo  → мост impl_of на конце-impl;
      AuthController→LoginCommand, но Command→Handler ребра нет → мост handled_by на конце-handler.
    Возвращает (path_labels|None, bridge_label|None). bridge_label — типы достроенных переходов.
    """
    direct = shortest_path(graph, a["id"], b["id"], max_hops)
    if direct:
        return direct
    a_alts, b_alts = _endpoint_alts(graph, a), _endpoint_alts(graph, b)
    # чистый convention-хоп: алиас одного конца — это сам другой конец (Command↔Handler рядом)
    for aid, _l, arel in a_alts:
        if arel and aid == b["id"]:
            return [a["label"], b["label"]], [{"rel": arel, "bridge": True}]
    for bid, _l, brel in b_alts:
        if brel and bid == a["id"]:
            return [a["label"], b["label"]], [{"rel": brel, "bridge": True}]
    # односторонний мост: ровно один конец заменяем алиасом (иначе получается зигзаг)
    best = None  # (labels, rels)
    for aid, _l, arel in a_alts:
        for bid, _l2, brel in b_alts:
            if (arel is None) == (brel is None):
                continue  # 0 или 2 алиаса — пропускаем
            p = shortest_path(graph, aid, bid, max_hops)
            if not p:
                continue
            plabels, prels = p
            if arel:
                labels = [a["label"]] + plabels
                rels = [{"rel": arel, "bridge": True}] + prels
            else:
                labels = plabels + [b["label"]]
                rels = prels + [{"rel": brel, "bridge": True}]
            if best is None or len(labels) < len(best[0]):
                best = (labels, rels)
    if best:
        return best
    # instance-aware: реальное направленное ребро к/от file-scoped инстансу того же символа
    # (чище, чем compose: directed, без пометки «составной»). До compose, после конвенций.
    return _instance_path(graph, a, b, max_hops)


def _logical_neighbors(graph, label: str, fanout: int = 300):
    """Соседи ЛОГИЧЕСКОГО символа label: реальные рёбра ОТ ВСЕХ узлов с этой меткой
    (обе стороны — схлопывает фрагменты graphify в один символ) + convention-рёбра.

    Возвращает [(neighbor_label, rel, bridge_bool)]. Generic-хабы и semantic/soft-рёбра
    отфильтрованы, иначе BFS уходит через 'string'/'Task' и conceptually_related_to.
    Запрос по n.label (не по id) — именно это объединяет canonical-определение и
    per-file reference-узлы одного имени.
    """
    rs = graph.query(
        "MATCH (n:Entity) WHERE n.label = $L MATCH (n)-[r:LINK]-(m:Entity) "
        "WHERE m.label <> $L RETURN DISTINCT r.relation, m.label LIMIT $lim",
        params={"L": label, "lim": fanout}).result_set
    out = [(mlabel, rel, False) for rel, mlabel in rs
           if rel not in SOFT_RELS and not common.is_generic(mlabel)]
    for c in convention_links(graph, label):
        if c["rel"] in _ROUTING_RELS:
            out.append((c["label"], _BRIDGE_LABEL[c["rel"]], True))
    return out


def _id_path(graph, a: dict, b: dict, max_hops: int, *, calls_only: bool):
    """BFS по id без склейки меток. Для trace — строго caller → callee;
    для составного маршрута с явными селекторами — реальные рёбра в обе стороны."""
    rels = CALL_RELS if calls_only else DEPENDENCY_RELS | CONTAINMENT_RELS
    rows, _ = expand(graph, [a["id"]], "out" if calls_only else "both", rels,
                     max_hops=max_hops, node_cap=None, stop_id=b["id"])
    if not rows or rows[-1]["id"] != b["id"]:
        return None
    by_id = {x["id"]: x for x in rows}
    labels, edges = [], []
    cur = b["id"]
    while cur != a["id"]:
        row = by_id[cur]
        labels.append(row["label"])
        edges.append({"rel": row["rel"], "bridge": False, "reverse": row["direction"] == "in"})
        cur = row["parent"]
    labels.append(a["label"])
    labels.reverse()
    edges.reverse()
    return labels, edges


def compose_path(graph, a: dict, b: dict, max_hops: int = 6, label_cap: int = 2000):
    """Tier-3 fallback: собрать путь a→b, трактуя одноимённые узлы как ОДИН логический
    символ (схлопывание фрагментов). Двунаправленный BFS по нормализованным меткам через
    реальные рёбра (обе стороны, по всем инстансам метки) + convention-рёбра.

    Включается только когда прямой и одномостовой пути не нашлись: длинные backend-flows
    (Controller→Command→Handler→Service) рвутся на стыке, где символ фрагментирован на
    canonical-определение и per-file reference-узлы. Двунаправленный обход (встреча
    посередине) держит латентность в узде на плотном графе. Слабее по направлению —
    переходы помечаются composed (направление приблизительное). Возвращает (labels, rels)|None.
    """
    if a.get("scoped") or b.get("scoped"):
        return _id_path(graph, a, b, max_hops, calls_only=False)
    start_n, goal_n = _norm(a["label"]), _norm(b["label"])
    if start_n == goal_n:
        return None
    # parent_f[x]=(prev,label,rel,bridge): ребро prev─rel→x; parent_b[x]: ребро x─rel→prev
    # (prev ближе к цели). Оба в forward-ориентации (start→goal) для единой сборки.
    parent_f = {start_n: (None, a["label"], None, False)}
    parent_b = {goal_n: (None, b["label"], None, False)}
    front_f = [(start_n, a["label"])]
    front_b = [(goal_n, b["label"])]
    visited = 0
    for _ in range((int(max_hops) + 1) // 2):
        for front, parent, other in ((front_f, parent_f, parent_b),
                                     (front_b, parent_b, parent_f)):
            nextf = []
            for cur_n, cur_label in front:
                visited += 1
                if visited > label_cap:
                    return None
                for nlabel, rel, bridge in _logical_neighbors(graph, cur_label):
                    nn = _norm(nlabel)
                    if nn in parent:
                        continue
                    parent[nn] = (cur_n, nlabel, rel, bridge)
                    if nn in other:
                        return _compose_join(parent_f, parent_b, nn)
                    nextf.append((nn, nlabel))
            front[:] = nextf
        if not front_f and not front_b:
            break
    return None


def _compose_join(parent_f, parent_b, meet):
    """Сшить forward-половину (start→meet) и backward-половину (meet→goal) в (labels, rels)."""
    chain = []
    cur = meet
    while cur is not None:                       # meet → start
        prev_n, label, rel, bridge = parent_f[cur]
        chain.append((label, rel, bridge))
        cur = prev_n
    chain.reverse()                              # start → meet
    labels = [c[0] for c in chain]
    rels = [{"rel": c[1], "bridge": c[2], "composed": True} for c in chain[1:]]
    cur = meet
    while parent_b[cur][0] is not None:          # meet → goal
        prev_n, _lbl, rel, bridge = parent_b[cur]
        rels.append({"rel": rel, "bridge": bridge, "composed": True})
        labels.append(parent_b[prev_n][1])
        cur = prev_n
    return labels, rels


def find_route(graph, a: dict, b: dict, max_hops: int = 6):
    """Лучший путь a→b: прямой → одномостовой → составной (canonical fallback)."""
    return bridged_path(graph, a, b, max_hops) or compose_path(graph, a, b, max_hops)


def render_path(name: str, path) -> str:
    """Однострочный путь с типом каждого перехода: ─rel→ структурное ребро,
    ⋯rel→ производный переход (by-naming мост, in_file или составной canonical-хоп)."""
    labels, rels = path
    s = labels[0]
    notes = {}
    for i, r in enumerate(rels):
        rel = r["rel"]
        mark, note = _mark(rel)
        if r.get("bridge"):
            mark = "⋯"
        elif note:
            notes[rel] = note
        arrow = f"←{rel}{mark}" if r.get("reverse") else f"{mark}{rel}→"
        s += f"  {arrow}  {labels[i + 1]}"
    derived = list(dict.fromkeys(r["rel"] for r in rels if r.get("bridge")))
    suffix = f"   (⋯ производные: {', '.join(derived)})" if derived else ""
    if notes:
        suffix += "   " + " · ".join(rel + note for rel, note in notes.items())
    if any(r.get("composed") for r in rels):
        suffix += "   (составной путь — направление приблизительное)"
    return f"[{name}] {s}{suffix}"


def related_hint(graph, node_id: str, label: str, limit: int = 8) -> list[str]:
    """Fallback (#6): связанные символы, когда прямого пути/потока нет — конвенции +
    ближайшие references/imports в обе стороны. Чтобы ответ не был просто «не найдено»."""
    lines = []
    for c in convention_links(graph, label)[:limit]:
        lines.append(f"  ⋯{c['rel']}→ {c['label']}  ({c['source_file']})  (by naming)")
    rows, _ = expand(graph, [node_id], "both",
                     DEPENDENCY_RELS, max_hops=1, node_cap=limit)
    for x in rows[:limit]:
        mark, note = _mark(x["rel"])
        edge = f"{mark}{x['rel']}→" if x["direction"] == "out" else f"←{x['rel']}{mark}"
        lines.append(f"  {edge} {x['label']}  ({x['source_file']}){note}")
    return lines


def format_trace(graph, name: str, source: str, max_hops: int = 4,
                 target: str = "", with_references: bool = False) -> list[str]:
    rs = resolve_node(graph, source)
    if not rs:
        return [f"[{name}] источник '{source}' не найден"]
    if target:
        rt = resolve_node(graph, target)
        if not rt:
            return [f"[{name}] цель '{target}' не найдена"]
        calls = _id_path(graph, rs, rt, max_hops, calls_only=True)
        if calls:
            return [render_path(name, calls)]
        path = find_route(graph, rs, rt, max_hops=max_hops)
        if not path:
            out = [f"[{name}] путь {rs['label']} → {rt['label']} не найден (≤{max_hops})"]
            hint = related_hint(graph, rs["id"], rs["label"])
            if hint:
                out.append("связи с источником (НЕ поток вызовов):")
                out.extend(hint)
            return out
        return [f"[{name}] НЕ поток вызовов: направленной цепочки вызовов ≤{max_hops} не найдено. "
                "Связь в графе:", render_path(name, path)]
    rels = set(FLOW_RELS) | ({"references"} if with_references else set())
    rows, trunc = expand(graph, [rs["id"]], "out", rels, max_hops=max_hops)
    out = [f"[{name}] trace ↓ {rs['label']} ({'/'.join(sorted(rels))}, ≤{max_hops})"]
    if not rows:
        if rs["n_candidates"] > 1:
            out.append(f"  (у '{source}' {rs['n_candidates']} одноимённых узлов — уточни символ/класс)")
        else:
            out.append("  (исходящих flow-связей нет)")
        hint = related_hint(graph, rs["id"], rs["label"])
        if hint:
            out.append("связано (не прямой flow):")
            out.extend(hint)
        return out
    out.extend(render_tree(rs["id"], rs["label"], rows))
    if trunc:
        out.append("  (+обход усечён — сузь символ или уменьши hops)")
    return out
