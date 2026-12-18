"""Индексация проекта: graphify graph.json → FalkorDB (вектор + full-text), эмбеддинги.

Малые изменения применяются одной транзакцией; для полной замены строится
временный граф. При полном кэше эмбеддингов модель в RAM не грузится.
"""
from __future__ import annotations
import json, os, subprocess, sys
from pathlib import Path
from shutil import which
from uuid import uuid4

from . import common, incremental, sources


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
    labels_p = common.source_path(root, "graphify-out/.graphify_labels.json")
    labels_sha = common.file_sha(labels_p) if labels_p and labels_p.exists() else ""
    cfg = common.load_config()
    compatible = (not no_cache and not force and prev.get("root") == str(root)
                  and prev.get("index_version") == sources.INDEX_VERSION
                  and prev.get("db_host") == host and prev.get("db_port") == port
                  and cfg and (model or cfg.get("model")) == prev.get("model") == cfg.get("model")
                  and prev.get("dim") == cfg.get("dim") and prev.get("no_snippets") == no_snippets)
    db = None
    previous = prev.get("graph_revision")
    if compatible and previous:
        db = common.connect(host, port)
        compatible = (db.connection.exists(name)
                      and incremental.current(db.select_graph(name), previous))
    if (compatible and not build and prev.get("labels_sha") == labels_sha
            and prev.get("graph_sha") == gsha and prev.get("ignore_sha") == isha
            and prev.get("source_sha") == snapshot.sha and sources.manifest(name, prev)):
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
    enrich.augment(root, nodes, links, files=snapshot.files)
    layers = common.configure_layers(root, nodes)
    comm_labels = json.loads(labels_p.read_text(encoding="utf-8")) if labels_sha else {}
    common.log(f"проект: {root}\nграф FalkorDB: '{name}'  ({len(nodes)} узлов, {len(links)} рёбер)")

    with common.metadata_lock():
        common.register(name, root)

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
    # Метка сообщества входит в full-text, но не в эмбеддинг: при повторной
    # кластеризации graphify меняет её даже у неизменившихся символов.
    sc = common.strip_control
    rows, passages = [], {}
    for n in nodes:
        txt, base = common.node_texts(n, comm_labels, root=root, cache=fcache, snippets=not no_snippets)
        passage = "passage: " + base if is_e5 else base
        key = common.text_hash(model_name, passage)
        passages[key] = passage
        rows.append({
            "id": sc(n["id"]), "label": sc(n.get("label", "")), "ft": sc(n.get("file_type", "")),
            "sf": sc(n.get("source_file", "")), "loc": sc(n.get("source_location") or ""),
            "comm": n.get("community"), "clabel": sc(comm_labels.get(str(n.get("community")), "")),
            "text": sc(txt), "key": key,
        })
    del fcache
    if db is None:
        db = common.connect(host, port)
    erows = [{"s": sc(l["source"]), "t": sc(l["target"]), "rel": sc(l.get("relation", "link")),
              "w": l.get("weight", 1.0)} for l in links]
    valid = incremental.fingerprint(rows, erows)
    revision = uuid4().hex
    patch = None
    if compatible and previous and valid:
        live = db.select_graph(name)
        patch = incremental.plan(live, rows, erows, prev)

    def vectors(batch_rows):
        # Для изменения одних связей не нужен даже Redis-кэш векторов.
        if not batch_rows:
            return {}, cfg["dim"], None
        cache, version = _embeddings(batch_rows, passages, host, port, model_name,
                                     switching or no_cache, threads, batch)
        size = len(cache[batch_rows[0]["key"]])
        if cfg and not switching and cfg.get("dim") != size:
            sys.exit(f"размерность {size} != config {cfg.get('dim')}; перезапусти с --model.")
        return cache, size, version

    if patch is not None:
        from redis import ResponseError
        emb_cache, dim, fe_used = vectors(patch.nodes)
        for r in patch.nodes:
            r["emb"] = list(emb_cache[r["key"]])
        try:
            patch.apply(live, previous, revision)
        except ResponseError as exc:
            if not str(exc).lower().startswith(("invalid input", "unsupported", "syntax error")):
                raise
            common.log("версия FalkorDB не поддерживает транзакцию — полная заливка")
            patch = None
    if patch is not None:
        cnt, rel = len(rows), len(erows)
        common.log(f"инкрементально: записано узлов {len(patch.nodes)}, удалено {len(patch.removed)}, "
                   f"рёбер +{len(patch.edges)}/−{len(patch.deleted_edges)}")
    else:
        emb_cache, dim, fe_used = vectors(rows)
        cnt, rel, revision = _replace(db, name, rows, erows, dim, emb_cache,
                                      revision if valid else "")

    # При неудачной смене модели читатели продолжают использовать прежний конфиг.
    if not cfg or switching:
        common.update_config(model=model_name, dim=dim, is_e5=is_e5)
    if fe_used:
        common.update_config(fastembed=fe_used)

    # метка свежести: на каком git-коммите построен граф (для grafit status / шапки ответов)
    snapshot.save(name)
    gi = snapshot.git
    common.save_meta(name, commit=gi.get("commit", ""), short=gi.get("short", ""),
                     committed_at=gi.get("committed_at", ""), branch=gi.get("branch", ""),
                     dirty_at_build=gi.get("dirty", False), built_at=common.now_iso(),
                     root=str(root), nodes=cnt, edges=rel, model=model_name, graph_sha=gsha,
                     ignore_sha=isha, source_sha=snapshot.sha, source_count=len(snapshot.files),
                     index_version=sources.INDEX_VERSION, layers=layers, no_snippets=no_snippets,
                     db_host=host, db_port=port, dim=dim, labels_sha=labels_sha,
                     graph_revision=revision, incremental=patch is not None)
    if gi.get("dirty"):
        common.log("рабочее дерево содержит незакоммиченные правки; сохранён снимок файлов на диске")

    common.log(f"✓ граф '{name}': {cnt} узлов, {rel} рёбер. Готово.")
    return {"graph": name, "nodes": cnt, "edges": rel, "dim": dim, "model": model_name,
            "incremental": patch is not None}


def _embeddings(rows, passages, host, port, model_name, no_cache, threads, batch):
    """Читаем и считаем только векторы, которые действительно будут записаны."""
    cache_conn = common.emb_redis(host, port)
    hashes = [r["key"] for r in rows]
    emb_cache = {} if no_cache else common.emb_cache_get(cache_conn, model_name, hashes)
    missing = {h: passages[h] for h in hashes if h not in emb_cache}
    reused = sum(1 for h in hashes if h in emb_cache)
    common.log(f"эмбеддинги: из кэша {reused}, считаю заново {len(missing)} из {len(rows)}")
    if not missing:
        return emb_cache, None
    os.environ.setdefault("OMP_NUM_THREADS", str(threads))
    try:
        emb = common.make_embedder(model_name, threads=threads)
    except Exception as ex:
        sys.exit(f"модель '{model_name}' недоступна: {ex}")
    # Сохраняем порциями, чтобы после прерывания не пересчитывать всё с нуля.
    new = {}
    for h, v in zip(missing, emb.embed(list(missing.values()), batch_size=batch, parallel=None)):
        new[h] = emb_cache[h] = v
        if len(new) >= 50:
            common.emb_cache_put(cache_conn, model_name, new)
            new = {}
    common.emb_cache_put(cache_conn, model_name, new)
    if isinstance(emb, common.RemoteEmbedder):
        version = (common._probe_embed(common.embed_url() or "") or {}).get("fastembed")
    else:
        version = common.fastembed_version()
    return emb_cache, version


def _replace(db, name, rows, erows, dim, emb_cache, revision):
    """Первая, принудительная или большая заливка. До RENAME живой граф не меняем."""
    tmp = name + "__building"
    g_db = db.select_graph(tmp)
    from redis import ResponseError
    try:
        g_db.delete()   # остаток прерванной заливки
    except ResponseError as exc:
        if "empty key" not in str(exc).lower():
            raise
    for i in range(0, len(rows), 200):
        batch = rows[i:i + 200]
        for row in batch:
            row["emb"] = list(emb_cache[row.pop("key")])
        g_db.query("UNWIND $rows AS r CREATE (n:Entity {" + incremental.NODE_PROPERTIES + "})",
                   params={"rows": batch})
        for row in batch:
            del row["emb"]

    g_db.query(f"CREATE VECTOR INDEX FOR (n:Entity) ON (n.embedding) "
               f"OPTIONS {{dimension:{dim}, similarityFunction:'cosine'}}")
    g_db.query("CREATE INDEX FOR (n:Entity) ON (n.id)")
    g_db.query("CALL db.idx.fulltext.createNodeIndex('Entity', 'label', 'text')")
    for i in range(0, len(erows), 500):
        g_db.query("UNWIND $rows AS r " + incremental.CREATE_EDGES,
                   params={"rows": erows[i:i + 500]})

    cnt = g_db.query("MATCH (n:Entity) RETURN count(n)").result_set[0][0]
    rel = g_db.query("MATCH ()-[r:LINK]->() RETURN count(r)").result_set[0][0]
    if revision and cnt == len(rows) and rel == len(erows):
        g_db.query("CREATE (:GrafitRevision {token:$token})", params={"token": revision})
    else:
        revision = ""
    db.connection.execute_command("RENAME", tmp, name)
    return cnt, rel, revision
