"""Индексация проекта: graphify graph.json → FalkorDB (вектор + full-text), эмбеддинги.

Идемпотентно, инкрементально (кэш эмбеддингов): перезаливка считает только
новые/изменённые узлы; при полном кэше модель в RAM не грузится.
"""
from __future__ import annotations
import json, os, subprocess, sys
from pathlib import Path
from shutil import which

from . import common, sources


def _have_graphify() -> bool:
    return which("graphify") is not None


def ensure_graph_json(project: Path, build: bool) -> Path:
    gj = common.source_path(project, "graphify-out/graph.json")
    if gj is None:
        sys.exit("недопустимый путь graphify-out/graph.json")
    if gj.exists():
        return gj
    if build and _have_graphify():
        common.log("graph.json нет — строю через graphify ...")
        subprocess.run(["graphify", "."], cwd=str(project), check=True)
        if gj.exists():
            return gj
    sys.exit(f"нет {gj}.\nПострой граф: `graphify .` в корне проекта "
             f"(или `grafit load --build`, если graphify установлен: uv tool install graphifyy).")


def drop_ignored(root, nodes, links, patterns):
    """Отбросить узлы из файлов под игнором и рёбра к ним → (nodes, links, сколько выкинуто).

    graphify при `update` пересобирает только код: doc-узлы (.md из LLM-извлечения) каталога,
    который позже добавили в .graphifyignore, остаются в graph.json навсегда (hr: 247 узлов
    .scratch/*.md). Фильтр на заливке убирает их из FalkorDB без полной пересборки graphify."""
    files = {n.get("source_file") for n in nodes}
    excluded = {sf for sf in files if sf and (common.source_path(root, sf) is None
                                               or common.node_ignored(root, sf, patterns))}
    if not excluded:
        return nodes, links, 0
    keep = [n for n in nodes if n.get("source_file") not in excluded]
    ids = {n["id"] for n in keep}
    links = [l for l in links if l.get("source") in ids and l.get("target") in ids]
    return keep, links, len(nodes) - len(keep)


def index_project(project=None, graph=None, host="localhost", port=6399, model=None,
                  no_snippets=False, no_cache=False, threads=4, batch=16, build=False, force=False,
                  snapshot: sources.Snapshot | None = None):
    root = common.project_root(Path(project) if project else None)
    name = common.graph_name(graph, root)
    gj = ensure_graph_json(root, build)

    # Тело функции может поменяться без изменений AST в graph.json. Для пропуска должны
    # совпасть также исходники, фильтры и версия обогащения графа.
    gsha = common.file_sha(gj)
    pats = common.load_ignore_patterns(root)
    isha = common.ignore_sha(pats)
    prev = common.load_meta().get(name) or {}
    snapshot = snapshot or sources.capture(name, root, pats, meta=prev)
    if (not no_cache and not build and not force and prev.get("root") == str(root)
            and prev.get("index_version") == sources.INDEX_VERSION
            and prev.get("db_host") == host and prev.get("db_port") == port
            and prev.get("graph_sha") == gsha and prev.get("ignore_sha") == isha
            and prev.get("source_sha") == snapshot.sha and sources.manifest(name, prev)
            and (not model or model == prev.get("model")) and prev.get("no_snippets") == no_snippets):
        common.log(f"✓ граф '{name}': граф и исходники не изменились — пропуск (--force чтобы перезалить).")
        return {"graph": name, "skipped": True, "graph_sha": gsha}

    # Глобальный замок: сериализует заливки РАЗНЫХ проектов (post-commit-хуки бьют одновременно),
    # общий эмбед-сервис не любит N заливок сразу. `_load` отпускает его между проходами rerun.
    common.acquire_load_lock()

    g = json.loads(gj.read_text(encoding="utf-8"))
    nodes, links, dropped = drop_ignored(root, g["nodes"], g.get("links") or g.get("edges") or [], pats)
    if dropped:
        common.log(f"пропущено узлов из игнорируемых файлов (.graphifyignore + умолчания "
                   f"{', '.join(common.default_ignore()) or '—'}): {dropped}")
    if not nodes:
        sys.exit(f"граф '{name}' пуст после фильтрации, предыдущий граф оставлен без изменений")
    from . import enrich
    enrich.augment(root, nodes, links)
    layers = common.configure_layers(root, nodes)
    labels_p = common.source_path(root, "graphify-out/.graphify_labels.json")
    comm_labels = json.loads(labels_p.read_text(encoding="utf-8")) if labels_p and labels_p.exists() else {}
    common.log(f"проект: {root}\nграф FalkorDB: '{name}'  ({len(nodes)} узлов, {len(links)} рёбер)")

    with common.metadata_lock():
        common.register(name, root)

    cfg = common.load_config()
    if model:
        model_name = model
        switching = bool(cfg and cfg.get("model") != model_name)
    elif cfg:
        model_name, switching = cfg["model"], False
    else:
        model_name, switching = common.pick_model(), False
    is_e5 = "e5" in model_name.lower()
    common.log(f"модель эмбеддингов: {model_name}{' (e5)' if is_e5 else ''}")
    if switching:
        common.log(f"⚠ смена модели (было {cfg['model']}) — ОСТАЛЬНЫЕ проекты надо перезалить!")

    fcache: dict = {}
    # clean_texts хранится как свойство узла `text` (full-text индекс/выдача) — с меткой
    # сообщества, поведение поиска без изменений. Текст для ЭМБЕДДИНГА/кэша считаем отдельно
    # БЕЗ метки сообщества: graphify регенерирует её при каждой пересборке (недетерминированная
    # кластеризация), иначе ключ кэша «плавал» бы у всех узлов и кэш промахивался целиком.
    pairs = [common.node_texts(n, comm_labels, root=root, cache=fcache, snippets=not no_snippets)
             for n in nodes]
    clean_texts = [p[0] for p in pairs]
    embed_base = [p[1] for p in pairs]
    embed_texts = ["passage: " + t for t in embed_base] if is_e5 else embed_base

    # кэш эмбеддингов в Redis/FalkorDB: чтение пропускаем при смене модели / --no-cache,
    # запись новых векторов делаем всегда (атомарно по ключу — безопасно при параллельных load)
    cache_conn = common.emb_redis(host, port)
    hashes = [common.text_hash(model_name, t) for t in embed_texts]
    emb_cache = {} if (switching or no_cache) else common.emb_cache_get(cache_conn, model_name, hashes)
    missing = {}
    for h, t in zip(hashes, embed_texts):
        if h not in emb_cache and h not in missing:
            missing[h] = t
    reused = sum(1 for h in hashes if h in emb_cache)
    common.log(f"эмбеддинги: из кэша {reused}, считаю заново {len(missing)} из {len(embed_texts)}")
    fe_used = None
    if missing:
        # эмбеддер ТОЛЬКО при промахах: общий сервис (модель в RAM один раз) или локальный
        # fastembed; threads/parallel ограничивают RAM onnxruntime в локальном режиме
        os.environ.setdefault("OMP_NUM_THREADS", str(threads))
        try:
            emb = common.make_embedder(model_name, threads=threads)
        except Exception as ex:
            sys.exit(f"модель '{model_name}' недоступна: {ex}")
        # Пишем кэш ИНКРЕМЕНТАЛЬНО батчами, а не одним вызовом в конце: если заливку
        # убьёт преемпция/таймаут на середине (большой граф считается долго), посчитанные
        # вектора уже в Redis — следующий load продолжит с места, а не с нуля. Без этого
        # большой проект при частых коммитах не сходится (каждый прогон считает заново).
        new = {}
        for h, v in zip(missing.keys(),
                        emb.embed(list(missing.values()), batch_size=batch, parallel=None)):
            new[h] = v
            emb_cache[h] = v
            if len(new) >= 50:
                common.emb_cache_put(cache_conn, model_name, new)
                new = {}
        common.emb_cache_put(cache_conn, model_name, new)   # остаток
        # версия fastembed, которой реально посчитаны новые вектора (эталон для make_embedder)
        if isinstance(emb, common.RemoteEmbedder):
            fe_used = (common._probe_embed(common.embed_url() or "") or {}).get("fastembed")
        else:
            fe_used = common.fastembed_version()
    if fe_used:
        common.update_config(fastembed=fe_used)
    embs = [list(emb_cache[h]) for h in hashes]
    dim = len(embs[0])
    if not cfg or switching:
        # merge: не затереть embed_url, если общий сервис уже сконфигурирован
        common.update_config(model=model_name, dim=dim, is_e5=is_e5)
    elif cfg.get("dim") != dim:
        sys.exit(f"размерность {dim} != config {cfg.get('dim')}; перезапусти с --model.")

    db = common.connect(host, port)
    # Строим в ОТДЕЛЬНЫЙ временный граф и подменяем живой атомарно (RENAME, ниже): читатели
    # MCP всё время видят ЦЕЛЫЙ граф — старый до подмены, новый сразу после, без окна пустоты.
    # Живой граф не удаляется, поэтому преемпция безопасна: убитая заливка портит лишь temp.
    tmp = name + "__building"
    try:
        db.select_graph(tmp).delete()   # подчистить остаток прошлой прерванной заливки
    except Exception:
        pass
    g_db = db.select_graph(tmp)

    # strip_control на границе записи: FalkorDB-парсер параметров отвергает строки с
    # сырыми управляющими байтами (см. common.strip_control). Чистим все строковые поля,
    # чтобы краш не зависел от того, откуда пришёл текст (исходник, label, метка сообщества).
    sc = common.strip_control
    rows = [{
        "id": sc(n["id"]), "label": sc(n.get("label", "")), "ft": sc(n.get("file_type", "")),
        "sf": sc(n.get("source_file", "")), "loc": sc(n.get("source_location") or ""),
        "comm": n.get("community"), "clabel": sc(comm_labels.get(str(n.get("community")), "")),
        "text": sc(txt), "emb": e,
    } for n, e, txt in zip(nodes, embs, clean_texts)]
    for i in range(0, len(rows), 200):
        g_db.query(
            "UNWIND $rows AS r CREATE (n:Entity {id:r.id, label:r.label, file_type:r.ft, "
            "source_file:r.sf, source_location:r.loc, community:r.comm, "
            "community_label:r.clabel, text:r.text, embedding: vecf32(r.emb)})",
            params={"rows": rows[i:i + 200]})

    try:
        g_db.query(f"CREATE VECTOR INDEX FOR (n:Entity) ON (n.embedding) "
                   f"OPTIONS {{dimension:{dim}, similarityFunction:'cosine'}}")
    except Exception as ex:
        common.log(f"vector index: {ex}")
    try:
        g_db.query("CREATE INDEX FOR (n:Entity) ON (n.id)")
    except Exception:
        pass
    try:
        g_db.query("CALL db.idx.fulltext.createNodeIndex('Entity', 'label', 'text')")
    except Exception as ex:
        common.log(f"fulltext index: {ex}")

    erows = [{"s": sc(l["source"]), "t": sc(l["target"]), "rel": sc(l.get("relation", "link")),
              "w": l.get("weight", 1.0)} for l in links]
    for i in range(0, len(erows), 500):
        g_db.query(
            "UNWIND $rows AS r MATCH (a:Entity {id:r.s}), (b:Entity {id:r.t}) "
            "CREATE (a)-[:LINK {relation:r.rel, weight:r.w}]->(b)",
            params={"rows": erows[i:i + 500]})

    cnt = g_db.query("MATCH (n:Entity) RETURN count(n)").result_set[0][0]
    rel = g_db.query("MATCH ()-[r:LINK]->() RETURN count(r)").result_set[0][0]

    # Атомарная подмена: RENAME перезаписывает живой граф собранным temp одним шагом
    # (Redis-операция). До этой строки запросы шли к старому графу, после — к новому.
    db.connection.execute_command("RENAME", tmp, name)

    # метка свежести: на каком git-коммите построен граф (для grafit status / шапки ответов)
    snapshot.save(name)
    gi = snapshot.git
    common.save_meta(name, commit=gi.get("commit", ""), short=gi.get("short", ""),
                     committed_at=gi.get("committed_at", ""), branch=gi.get("branch", ""),
                     dirty_at_build=gi.get("dirty", False), built_at=common.now_iso(),
                     root=str(root), nodes=cnt, edges=rel, model=model_name, graph_sha=gsha,
                     ignore_sha=isha, source_sha=snapshot.sha, source_count=len(snapshot.files),
                     index_version=sources.INDEX_VERSION, layers=layers, no_snippets=no_snippets,
                     db_host=host, db_port=port)
    if gi.get("dirty"):
        common.log("рабочее дерево содержит незакоммиченные правки; сохранён снимок файлов на диске")

    common.log(f"✓ граф '{name}': {cnt} узлов, {rel} рёбер. Готово.")
    return {"graph": name, "nodes": cnt, "edges": rel, "dim": dim, "model": model_name}
