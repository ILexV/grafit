"""Поиск grafit: вектор + full-text → RRF → имена, граф и BM25 по телу → реранкер.

Строка результата: 0=id 1=label 2=file_type 3=source_file 4=source_location
5=community_label 6=text 7=score (косинусная дистанция вектора; None — только лексика).
"""
from __future__ import annotations
import math
import os
from . import common, query_cache, ranking, telemetry

_RERANK_PREF = [
    "jinaai/jina-reranker-v2-base-multilingual",
    "BAAI/bge-reranker-v2-m3",
    "Xenova/ms-marco-MiniLM-L-6-v2",
]

_COLS = ("node.id, node.label, node.file_type, node.source_file, "
         "node.source_location, node.community_label, node.text, score")
_VEC_Q = (f"CALL db.idx.vector.queryNodes('Entity','embedding',$cand, vecf32($q)) "
          f"YIELD node, score RETURN {_COLS}")
_LEX_Q = (f"CALL db.idx.fulltext.queryNodes('Entity', $q) "
          f"YIELD node, score RETURN {_COLS} ORDER BY score DESC, node.id LIMIT $cand")
# Full-text считает snake_case одним словом: check* не находит app_check_role.
# Выбираем по индексированной сигнатуре, разбираем только имена функций из этого среза.
_SCRIPT_Q = ("CALL db.idx.fulltext.queryNodes('Entity', $q) YIELD node, score "
             "WITH node, score, [part IN split(replace(replace(toLower(node.label), '()', ''), "
             "'-', '_'), '_') WHERE part IN $terms] AS hits WHERE size(hits) > 0 "
             f"RETURN {_COLS} ORDER BY size(hits) DESC, score DESC, node.id LIMIT $cand")
_LINK_Q = ("MATCH (n:Entity)-[r:LINK]-(node:Entity) WHERE n.id IN $ids "
           "AND r.relation IN $rels RETURN DISTINCT r.relation, n.id, "
           "node.id, node.label, node.file_type, node.source_file, node.source_location, "
           "node.community_label, node.text ORDER BY n.id, node.id, r.relation LIMIT $lim")


def get_embedder(cfg, threads=4):
    # Общий сервис эмбеддингов (один контейнер на всех), иначе локальный fastembed.
    return common.make_embedder(cfg["model"], threads=threads)


def embed_query(model, cfg, question):
    """Вектор зависит от модели и точного текста, но не от версии графа или оценок."""
    def compute():
        t = ("query: " + question) if cfg["is_e5"] else question
        if isinstance(model, common.RemoteEmbedder):
            return next(model.embed([t], priority="interactive")).tolist()
        with telemetry.phase("embed"):
            return next(iter(model.embed([t]))).tolist()

    if not cfg.get("model"):
        return compute()
    key = (cfg, type(model).__name__, getattr(model, "url", None), question)
    return query_cache.cached("vector", key, compute)


def get_reranker(threads=4, model_name=None, prepared=False):
    from . import offline
    if offline.enabled() and not offline.has_reranker():
        return None, None
    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        sup = {m["model"] for m in TextCrossEncoder.list_supported_models()}
    except Exception:
        return None, None
    name = model_name or next((n for n in _RERANK_PREF if n in sup), None) or min(sup, default=None)
    if not name or name not in sup:
        return None, None
    options = offline.model_kwargs()
    if prepared:
        options.update(cache_dir=offline.cache(), local_files_only=True)
    return TextCrossEncoder(model_name=name, threads=threads, **options), name


def _lexical(graph, query, cand, kind):
    """Только токены, не сырой запрос с операторами RediSearch. Индекс необязателен."""
    if not query.lexical:
        return []
    from redis import ResponseError
    params = {"q": " | ".join(query.lexical), "cand": cand}
    try:
        rows = graph.query(_LEX_Q, params=params).result_set
    except ResponseError:
        return []  # старый граф без full-text: BM25 останется по векторному пулу
    if (kind == "automation" or query.script_files
            or query.concepts & {"script", "shell", "bash", "powershell", "install", "env"}):
        params = {"q": "@text:(bash|powershell|awk|jq) @text:(function)",
                  "terms": query.lexical, "cand": min(cand, 64)}
        try:
            scripts = graph.query(_SCRIPT_Q, params=params).result_set
        except ResponseError:
            scripts = []  # полевой поиск недоступен в старом индексе
        if scripts:
            rows = [*scripts, *rows]
    # Часто используемое имя в чужих телах может занять весь пул. Отдельная
    # выборка из поля label также находит составные имена по префиксу действия.
    names = sorted(query.identifiers)
    names.extend(w + "*" for w, term in query.alias.items()
                 if term in query.actions and w.isascii() and len(w) >= 3)
    if names:
        params = {"q": "@label:(" + " | ".join(names[:48]) + ")", "cand": min(cand, 64)}
        try:
            found = graph.query(_LEX_Q, params=params).result_set
        except ResponseError:
            return rows  # не все версии индекса поддерживают полевой поиск
        return [*found, *rows]
    return rows


def _neighborhood(graph, query, by_id, evidence, allowed):
    """Один шаг от лучших совпадений по структурным рёбрам, одним запросом на пул."""
    seeds = [nid for nid, e in evidence.items()
             if e.hits and not e.auxiliary and not _is_file_node(by_id[nid])]
    if not seeds:
        return {}
    seeds.sort(key=lambda i: (evidence[i].exact, len(evidence[i].name),
                              len(evidence[i].hits)), reverse=True)
    rows = graph.query(_LINK_Q, params={
        "ids": seeds[:12], "lim": 120,
        "rels": ["calls", "calls_ts", "calls_roslyn", "method", "defines", "contains", "implements", "inherits"],
    }).result_set
    links = {}
    for rel, src, *row in rows:
        nid = row[0]
        if nid == src:
            continue
        if nid not in evidence:
            if nid in by_id or not allowed(row):
                continue
            e = query.analyze(row)
            if not e.hits:  # соседство само по себе не повод включать узел в выдачу
                continue
            by_id[nid] = row
            evidence[nid] = e
        links.setdefault(nid, {})[src] = f"{rel} ↔ {by_id[src][1]}"
    return links


# Пороги косинусной ДИСТАНЦИИ (FalkorDB отдаёт distance = 1 - cos, меньше — ближе) для
# multilingual-e5-large: релевантное ~0.13–0.17, запросы «ни о чём» (рецепт борща в HR-коде,
# погода, набор букв) ~0.21–0.25. e5 сжимает шкалу, поэтому пороги узкие. Переопределяются env.
STRONG_DIST = float(os.environ.get("GRAFIT_STRONG_DIST", "0.175"))
NONE_DIST = float(os.environ.get("GRAFIT_NONE_DIST", "0.20"))
# «Сильное» требует ещё и ОТРЫВА лучшего от фона (медиана дистанций ближайших BG_POOL узлов
# того же kind): e5 сжимает шкалу, и случайный узел (Props, VALID_TABS) легко набирает 0.83.
# Калибровка на bi/hr/bpm (2026-10-12, 34 запроса): верный топ — отрыв 0.014–0.052, случайный
# топ (Props, VALID_TABS, From) — 0.008–0.0128; «ни о чём» отсекает абсолютный порог.
STRONG_GAP = float(os.environ.get("GRAFIT_STRONG_GAP", "0.013"))
BG_POOL = 40


# Минимальный пул векторного индекса: HNSW при малом k теряет верных соседей (см. dupes.POOL).
VEC_POOL = 240


def _thresholds(bg, project, language, config):
    """Текущий фон именно этого графа, среза и запроса. Не обучаемся на кликах."""
    limits = {"strong": STRONG_DIST, "none": NONE_DIST, "gap": STRONG_GAP}
    if not language:
        return limits
    model = config.get("model") or ""
    if bg is not None:
        # Не переносим узкую шкалу e5 на другие модели. На e5 даём фону
        # только небольшую поправку: даже явный выброс не делает шум релевантным.
        e5 = config.get("is_e5", not model or "e5" in model.lower())
        span = .012 if e5 else .55
        delta = max(-STRONG_DIST, -span, min(span, (bg - NONE_DIST) * (.25 if e5 else .9)))
        scale = max(1., (NONE_DIST + delta) / NONE_DIST) if NONE_DIST > 0 else 1.
        limits.update(none=NONE_DIST + delta,
                      strong=max(0., NONE_DIST + delta - (NONE_DIST - STRONG_DIST) * scale),
                      gap=STRONG_GAP * scale)
    selectors = {"project": project, "language": language, "model": model}
    profiles = config.get("search", {}).get("thresholds", ())
    for rule in sorted(profiles, key=lambda item: len(selectors.keys() & item.keys())):
        if (rule.get("project", project) == project and rule.get("model", model) == model
                and rule.get("language", language).casefold() == language.casefold()):
            limits.update({key: float(rule[key]) for key in limits if key in rule})
    if not (0 <= limits["strong"] < limits["none"] <= 2 and 0 <= limits["gap"] <= 2):
        raise ValueError("search.thresholds: 0 ≤ strong < none ≤ 2, 0 ≤ gap ≤ 2")
    return limits


def match_quality(dist, bg=None, *, thresholds=None) -> str:
    """strong | weak | none — насколько лучший результат похож на запрос (по дистанции).
    bg — фон (медиана дистанций соседей): без отрыва от него совпадение не «сильное»."""
    if dist is None:
        return "weak"
    limits = thresholds or {"strong": STRONG_DIST, "none": NONE_DIST, "gap": STRONG_GAP}
    if dist <= limits["strong"] and (bg is None or bg - dist >= limits["gap"]):
        return "strong"
    return "weak" if dist < limits["none"] else "none"


def result_quality(res) -> str:
    """Вердикт по показанному лидеру; совместимость с сохранёнными результатами до гибрида."""
    return res.get("quality") or match_quality(res["best_dist"], res.get("bg_dist"))


def _quality(top, evidence, query, vdist, bg, limits):
    dist = vdist.get(top)
    quality = match_quality(dist, bg, thresholds=limits)
    if not query:
        return quality
    if not evidence:
        return "weak" if quality == "strong" else quality
    e = evidence[top]
    if e.origin >= 11 or (e.exact and not (query.frames or query.error)):
        return "strong"
    if e.origin:
        return "weak"
    if quality == "strong" and not query.supports(e, dist, bg):
        return "weak"
    if quality == "none" and (e.named_file or e.name or len(e.body) >= 2 or (e.body and len(query.concepts) == 1)):
        return "weak"
    return quality


def background(dists) -> float | None:
    """Фон выдачи: медиана дистанций ближайших BG_POOL кандидатов (None — мало данных)."""
    ds = sorted(d for d in dists if d is not None)[:BG_POOL]
    if len(ds) < 10:
        return None
    m = len(ds) // 2
    return ds[m] if len(ds) % 2 else (ds[m - 1] + ds[m]) / 2


def search(graph, qvec, question, **kw):
    """Строки результата (см. search_ex) — совместимый вход для CLI/eval."""
    return search_ex(graph, qvec, question, **kw)["rows"]


def search_ex(graph, qvec, question, k=8, cand=60, test_penalty=0.5,
              drop_generic=True, reranker=None, hybrid=True, rrf_c=60, lex_weight=0.4,
              kind="all", dedupe=True, hide_fragments=True, collapse=True, _vcand=None, *,
              project=None, freshness=None, config=None, endpoint=None, exclude=(),
              dictionary=None, language="", feedback_question=None, use_feedback=True, _pools=None) -> dict:
    """Поиск с фильтром по виду узлов, дедупом и скрытием reference-фрагментов.

    Фильтр kind отсёк всё → честно пустой rows (+ filtered_out — сколько кандидатов было
    до фильтра), а НЕ подмена неотфильтрованной выдачей. Дедуп: один узел на sf:loc (graphify
    кладёт file/class/reference-узлы на одну строку). В колонке score — косинусная дистанция
    вектора (None у узла, найденного только лексикой).
    collapse: файл-узел уступает место самому конкретному узлу того же файла (класс/метод), а из
    пары интерфейс↔реализация (тип или одноимённый член) остаётся реализация — contracts[id] =
    (label, sf) свёрнутого контракта.
    quality — вердикт для ПЕРВОЙ строки. scores[id] — итоговый ранг (больше лучше,
    не вероятность); reasons[id] — признаки ранжирования. hybrid=False — чистый вектор.

    project — имя графа для явных оценок feedback. Для общего кэша передать также
    freshness из common.graph_freshness, config модели и endpoint=(host, port).
    Без достоверного снимка или с произвольным реранкером результат не кэшируется."""
    votes = query_cache.confirmed(project, feedback_question or question) if use_feedback and project and hybrid else {}
    profile = (project, language, config or {})

    def compute():
        return _search(graph, qvec, question, k, cand, test_penalty, drop_generic, reranker,
                       hybrid, rrf_c, lex_weight, kind, dedupe, hide_fragments, collapse, _vcand,
                       votes, exclude, dictionary, profile, _pools)

    if (not project or not config or not endpoint or not freshness or reranker is not None
            or freshness.get("state") == "unknown" or not freshness.get("change_sha")
            or not freshness.get("graph") or k > 128):
        return compute()
    key = (project, endpoint, config, freshness["graph"], freshness["change_sha"],
           (freshness.get("live") or {}).get("commit"), question, qvec, votes,
           k, cand, test_penalty, drop_generic, hybrid, rrf_c, lex_weight, kind, dedupe,
           hide_fragments, collapse, _vcand, STRONG_DIST, NONE_DIST, STRONG_GAP,
           exclude, dictionary, language)
    return query_cache.cached("search", ("ranking-v3", key), compute)


def _search(graph, qvec, question, k, cand, test_penalty, drop_generic, reranker,
            hybrid, rrf_c, lex_weight, kind, dedupe, hide_fragments, collapse, _vcand, votes,
            exclude, dictionary, profile, pools):
    # при фильтре/дедупе берём больше кандидатов — иначе они «съедят» top-k
    if _vcand:
        vcand = _vcand
    elif kind != "all":
        vcand = max(cand * 4, k * 30)   # docs/тесты/.scratch часто занимают большую часть топа
    elif dedupe or hide_fragments:
        vcand = max(cand, k * 8, VEC_POOL)
    else:
        vcand = cand
    vec_rows = common.vector_rows(graph, _VEC_Q, {"cand": vcand, "q": qvec})
    vec_rows.sort(key=lambda row: (row[7], row[0]))
    # У переформулировок меняется вектор, но не исходные имена, стек и full-text.
    # Кэш живёт только в одном lookup для одного проекта и фильтра.
    pools = {} if pools is None else pools
    if hybrid and "query" not in pools:
        pools["query"] = ranking.Query(question, dictionary)
    query = pools.get("query")
    if query and vcand not in pools:
        pools[vcand] = _lexical(graph, query, vcand, kind)
    lex_rows = pools.get(vcand, ())
    saturated = len(vec_rows) >= vcand or len(lex_rows) >= vcand
    if query and query.frames and len(vec_rows) >= vcand and "frames" not in pools:
        # Строка из стека может отсутствовать в обоих индексных топах. Не
        # обращаемся к путям клиента на диске; берём только данные графа.
        files = sorted({path.rsplit("/", 1)[-1] for path, _, _ in query.frames})
        pools["frames"] = graph.query(
            "MATCH (node:Entity) WHERE split(toLower(node.source_file), '/')[-1] IN $files "
            "RETURN node.id, node.label, node.file_type, node.source_file, node.source_location, "
            "node.community_label, node.text, null ORDER BY node.id LIMIT 512",
            params={"files": files}).result_set
    frames = pools.get("frames", ())
    empty = {"rows": [], "filtered_out": 0, "candidates": 0, "best_dist": None, "bg_dist": None,
             "contracts": {}, "copies": {}, "quality": "none", "scores": {}, "reasons": {},
             "qualities": {}, "thresholds": _thresholds(None, *profile), "more": saturated}
    if not vec_rows and not lex_rows and not frames:
        return empty

    by_id, vdist = {}, {}
    for r in vec_rows:
        by_id.setdefault(r[0], r)
        vdist.setdefault(r[0], r[7])
    for r in lex_rows:
        by_id.setdefault(r[0], r)
    for r in frames:
        by_id.setdefault(r[0], r)

    def allowed(row):
        return (not common.is_sensitive(row[3]) and not (drop_generic and common.is_generic(row[1]))
                and common.kind_matches(row[3], row[2], kind)
                and not (exclude and ranking.excluded(row, exclude)))

    ids = [nid for nid, row in by_id.items() if allowed(row)]
    widen = kind != "all" and not _vcand and len(vec_rows) >= vcand
    if not ids and not widen:
        return {**empty, "filtered_out": len(by_id), "candidates": len(by_id)}
    evidence, links = {}, {}
    if query and query.lexical:
        evidence = {nid: query.analyze(by_id[nid]) for nid in ids}
        links = _neighborhood(graph, query, by_id, evidence, allowed)
        ids = list(evidence)

    # Взвешенный RRF, нормированный на вклад лидера вектора. Одна запись на
    # индекс: найденное и по label, и по text имя не получает две порции баллов.
    scores = dict.fromkeys(ids, 0.0)
    reasons = {nid: [] for nid in ids}
    for pool, weight, source in ((vec_rows, 1., "вектор"), (lex_rows, lex_weight, "full-text")):
        ranked = dict.fromkeys(r[0] for r in pool if r[0] in scores)
        for i, nid in enumerate(ranked):
            scores[nid] += weight * rrf_c / (rrf_c + i)
            reasons[nid].append(f"{source} №{i + 1}")
    if evidence:
        with telemetry.phase("ranking"):
            query.rerank(evidence, scores, reasons, links)
    for nid in ids:
        if nid in votes:
            # Одна оценка сдвигает близкие результаты, но не заменяет точное имя,
            # не меняет дистанцию и не возвращает узел, отсечённый фильтром.
            delta = .12 if votes[nid] else -.12
            scores[nid] += delta
            reasons[nid].append(f"явная оценка: {delta:+.2f}")
        if common.is_test_path(by_id[nid][3]):
            scores[nid] *= 1 - test_penalty
    order = sorted(ids, key=lambda nid: (-scores[nid], nid))

    if hide_fragments or dedupe:
        need = max(k * 4, BG_POOL) if k <= 64 else k + 128
        order = _prune(graph, order, by_id, need, dedupe, hide_fragments, scores)
        saturated |= len(order) >= need and len(ids) > len(order)
    # фон — по очищенному списку: дубли одной строки и фрагменты тянули бы медиану к топу
    bg = background(vdist.get(nid) for nid in order)
    contracts: dict = {}
    copies: dict = {}
    if collapse:
        order = _collapse_files(order, by_id, scores)
        saturated |= len(order) > k * 3
        order, contracts = _collapse_contracts(graph, order[:k * 3], by_id, scores, evidence)
        order, copies = _collapse_copies(order, by_id)

    if len(order) < k and widen:
        # фильтр съел почти весь пул — один повторный проход с пулом вчетверо шире
        return _search(graph, qvec, question, k, cand, test_penalty, drop_generic, reranker,
                       hybrid, rrf_c, lex_weight, kind, dedupe, hide_fragments, collapse, vcand * 4,
                       votes, exclude, dictionary, profile, pools)
    if reranker is not None and len(order) > 1:
        pool = order[:max(k * 4, 30)]
        _cross_rank(reranker, question, [by_id[nid] for nid in pool], scores, reasons, test_penalty)
        order.sort(key=lambda nid: -scores[nid])

    shown = order[:k]
    rows = [tuple(by_id[nid][:7]) + (vdist.get(nid),) for nid in shown]
    limits = _thresholds(bg, *profile)
    qualities = {nid: _quality(nid, evidence, query, vdist, bg, limits) for nid in shown}
    return {"rows": rows, "filtered_out": len(by_id) - len(ids), "candidates": len(by_id),
            "best_dist": rows[0][7] if rows else None, "bg_dist": bg,
            "quality": qualities[shown[0]] if shown else "none", "qualities": qualities,
            "thresholds": limits, "more": saturated or len(order) > k,
            "scores": {nid: scores[nid] for nid in shown},
            "reasons": {nid: reasons[nid] for nid in shown},
            "contracts": {nid: contracts[nid] for nid in shown if nid in contracts},
            "copies": {nid: copies[nid] for nid in shown if nid in copies}}


def _cross_rank(reranker, question, pool, scores, reasons, test_penalty):
    docs = [ranking.body_text(r[1], r[3], r[6]) or r[1] for r in pool]
    cross = list(map(float, reranker.rerank(question, docs)))
    if len(cross) != len(pool) or not all(map(math.isfinite, cross)):
        raise ValueError("Реранкер вернул некорректные оценки")
    lo, hi = min(cross), max(cross)
    if hi > lo:
        for row, score in zip(pool, cross):
            penalty = test_penalty if common.is_test_path(row[3]) else 0.
            scores[row[0]] += 2 * (score - lo) / (hi - lo) * (1 - penalty)
            reasons[row[0]].append("кросс-энкодер")


def _is_file_node(r) -> bool:
    sf = r[3] or ""
    return bool(sf) and r[1] == sf.rsplit("/", 1)[-1]


def _collapse_files(order, by_id, scores):
    """Файл-узел (label = имя файла) и узел из того же файла — один результат: на место файла
    встаёт первый (самый релевантный) конкретный узел этого файла. Файл без пары — остаётся."""
    out, used, represented = [], set(), set()
    for i, nid in enumerate(order):
        if nid in used:
            continue
        r = by_id[nid]
        if _is_file_node(r):
            if r[3] in represented:
                continue
            twin = next((x for x in order[i + 1:] if x not in used
                         and by_id[x][3] == r[3] and not _is_file_node(by_id[x])), None)
            if twin:
                scores[twin] = scores[nid]
                nid = twin
        represented.add(r[3])
        used.add(nid)
        out.append(nid)
    return out


def _collapse_copies(order, by_id):
    """Копии одной функции по разным файлам — одна строка (dupes.collapse_copies)."""
    from . import dupes
    return dupes.collapse_copies([(nid, by_id[nid][1], by_id[nid][3], by_id[nid][4], by_id[nid][6])
                                  for nid in order])


def _collapse_contracts(graph, order, by_id, scores, evidence):
    """Интерфейс/база и реализация в одной выдаче — один результат: остаётся реализация (код,
    который делает работу) на месте лучшего из двух; контракт — пометкой. Типы — по рёбрам
    implements/inherits или конвенции IFoo↔Foo, члены — одноимённые с родственными владельцами."""
    from . import dupes
    if len(order) < 2:
        return order, {}
    own = dupes.owners(graph, order)
    typ = {nid: (own[nid] if nid in own else by_id[nid][1]) for nid in order
           if nid in own or (by_id[nid][2] == "code" and not by_id[nid][1].endswith(")")
                             and not _is_file_node(by_id[nid]))}
    if len(typ) < 2:
        return order, {}
    sup = dupes.supertypes(graph, list(typ.values()))

    # Ищем только подходящие имена, без квадратичного перебора на глубоких страницах.
    index = {}
    keys = {}
    for nid, label in typ.items():
        member = dupes.member_name(by_id[nid][1]) if nid in own else None
        keys[nid] = key = (dupes.type_name(label), member)
        index.setdefault(key, []).append(nid)
    drop, notes, pos = set(), {}, {nid: i for i, nid in enumerate(order)}
    for a, (name, member) in keys.items():
        if a in drop:
            continue
        for parent in sorted({"i" + name, *sup.get(name, ())}):
            for b in index.get((parent, member), ()):
                if a == b or b in drop:
                    continue
                if evidence and (evidence[b].origin > evidence[a].origin or
                                 (evidence[b].exact and not evidence[a].exact)):
                    continue  # явно запрошенный интерфейс не подменяем реализацией
                drop.add(b)
                notes[a] = (by_id[b][1], by_id[b][3])
                pos[a] = min(pos[a], pos[b])
                scores[a] = max(scores[a], scores[b])
    kept = sorted((nid for nid in order if nid not in drop), key=lambda n: pos[n])
    return kept, notes


def _prune(graph, order, by_id, need, dedupe, hide_fragments, scores):
    """Оставить по одному узлу на sf:loc и выкинуть reference-фрагменты/стабы (символ упомянут
    в чужом файле, но определён не тут) — их цитата ведёт не туда. Набирает до need узлов."""
    from . import nav
    out, seen = [], {}
    pos = 0
    while pos < len(order) and len(out) < need:
        chunk = order[pos:pos + max(need * 2, 20)]
        pos += len(chunk)
        relmap = nav._rel_map(graph, chunk) if hide_fragments else {}
        for nid in chunk:
            r = by_id[nid]
            if hide_fragments and nav._is_fragment((nid, r[1], r[2], r[3], r[4]), relmap):
                continue
            key = (r[3], r[4])
            if dedupe and r[3] and r[4] and key in seen:
                i = seen[key]          # на одной строке файл-узел уступает конкретному узлу
                if _is_file_node(by_id[out[i]]) and not _is_file_node(r):
                    scores[nid] = scores[out[i]]
                    out[i] = nid
                continue
            seen[key] = len(out)
            out.append(nid)
    return out


def neighbors(graph, node_id, limit=6):
    """Соседи узла С НАПРАВЛЕНИЕМ: (direction 'out'|'in', rel, label, source_file).

    out = node→m (исходящее), in = m→node (входящее) — чтобы не путать «A imports B»
    с «B imports A». Слоты делятся между направлениями (исходящим приоритет).
    """
    def fetch(arrow):
        rs = graph.query(
            f"MATCH (n:Entity {{id:$id}}){arrow}(m:Entity) "
            f"RETURN DISTINCT r.relation, m.label, m.source_file LIMIT $lim",
            params={"id": node_id, "lim": limit}).result_set
        return rs

    out_rows = [("out", rel, lbl, sf) for rel, lbl, sf in fetch("-[r:LINK]->")]
    in_rows = [("in", rel, lbl, sf) for rel, lbl, sf in fetch("<-[r:LINK]-")]
    keep_out = limit if not in_rows else max(1, (limit + 1) // 2)
    res = out_rows[:keep_out]
    res += in_rows[: limit - len(res)]
    return res
