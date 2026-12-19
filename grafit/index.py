"""Индексация проекта: graphify graph.json → FalkorDB (вектор + full-text), эмбеддинги.

Малые изменения применяются одной транзакцией; для полной замены строится
временный граф. При полном кэше эмбеддингов модель в RAM не грузится.
"""
from __future__ import annotations
from contextlib import contextmanager, nullcontext
from importlib import metadata
from itertools import islice
import json, subprocess, sys
from pathlib import Path
from shutil import which
from uuid import uuid4

from . import _index_cache, common, incremental, pipeline, sources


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


def _selected(cfg, model, allow_chosen):
    return model or (allow_chosen and cfg.get("chosen_model")) or cfg.get("model")


def _installed_version():
    try:
        return metadata.version("fastembed")
    except metadata.PackageNotFoundError:
        return None


def index_project(project=None, graph=None, host="localhost", port=6399, model=None,
                  no_snippets=False, no_cache=False, threads=4, batch=0, build=False, force=False,
                  snapshot: sources.Snapshot | None = None, *, allow_chosen=True, job=None):
    root = common.project_root(Path(project) if project else None)
    name = common.graph_name(graph, root)
    if batch < 0 or threads < 1:
        raise ValueError("--batch должен быть ≥ 0, --threads ≥ 1")
    with pipeline.job(name) if job is None else nullcontext(job) as current:
        try:
            with _index_cache.open_cache(name) as cache:
                return _index(root, name, host, port, model, no_snippets, no_cache, threads, batch,
                              build, force, snapshot, allow_chosen, current, cache)
        finally:
            common.release_load_lock()


def _index(root, name, host, port, model, no_snippets, no_cache, threads, batch,
           build, force, snapshot, allow_chosen, job, cache):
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
    cfg = common.load_config() or {}
    model_name = _selected(cfg, model, allow_chosen) or common.pick_model()
    switching = bool(cfg.get("model") and cfg["model"] != model_name)
    compatible = (not no_cache and not force and prev.get("root") == str(root)
                  and prev.get("index_version") == sources.INDEX_VERSION
                  and prev.get("db_host") == host and prev.get("db_port") == port
                  and model_name == prev.get("model") == cfg.get("model")
                  and (prev.get("fastembed") or None) == (cfg.get("fastembed") or None)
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
        cache.finish()
        job.begin("skipped")
        return {"graph": name, "skipped": True, "graph_sha": gsha}

    # До семафора заливок каждый процесс готовит свой граф, держа только замок проекта.
    job.begin("analyzing")
    g = json.loads(gj.read_text(encoding="utf-8"))
    nodes, links, dropped = drop_ignored(root, g["nodes"], g.get("links") or g.get("edges") or [], pats)
    if dropped:
        common.log(f"пропущено узлов из игнорируемых файлов (.graphifyignore + умолчания "
                   f"{', '.join(common.default_ignore()) or '—'}): {dropped}")
    del g
    for node in nodes:
        sf = node.get("source_file")
        if sf and Path(sf).is_absolute():
            node["source_file"] = Path(sf).relative_to(root).as_posix()
    from . import enrich
    enrich.augment(root, nodes, links, files=snapshot.files)
    if not nodes:
        sys.exit(f"граф '{name}' пуст после фильтрации, предыдущий граф оставлен без изменений")
    layers = common.configure_layers(root, nodes)
    comm_labels = json.loads(labels_p.read_text(encoding="utf-8")) if labels_sha else {}
    common.log(f"проект: {root}\nграф FalkorDB: '{name}'  ({len(nodes)} узлов, {len(links)} рёбер)")

    with common.metadata_lock():
        common.register(name, root)

    is_e5 = "e5" in model_name.lower()
    common.log(f"модель эмбеддингов: {model_name}{' (e5)' if is_e5 else ''}")
    if switching:
        common.log(f"смена модели (было {cfg['model']}) — ОСТАЛЬНЫЕ проекты надо перезалить!")

    # В 0.2 разделитель — два символа «\» и «0». Не менять: это уже ключи Redis.
    version = (None if no_cache else cfg.get("fastembed")) or _installed_version()
    if not version:
        raise RuntimeError("не удалось определить версию fastembed для кэша эмбеддингов")
    namespace = f"{model_name}\\0{version}"
    migrate = not no_cache and _index_cache.legacy_compatible(cfg, prev, model_name, host, port)
    # Метка сообщества входит в full-text, но не в эмбеддинг: при повторной
    # кластеризации graphify меняет её даже у неизменившихся символов.
    sc = common.strip_control
    rows, passages = [], {}
    for n, txt, base in cache.texts(root, nodes, snapshot, comm_labels, not no_snippets,
                                    job, allow_cache=not no_cache):
        passage = "passage: " + base if is_e5 else base
        key = common.text_hash(namespace, passage)
        passages[key] = passage
        rows.append({
            "id": sc(n["id"]), "label": sc(n.get("label", "")), "ft": sc(n.get("file_type", "")),
            "sf": sc(n.get("source_file", "")), "loc": sc(n.get("source_location") or ""),
            "comm": n.get("community"), "clabel": sc(comm_labels.get(str(n.get("community")), "")),
            "text": sc(txt), "key": key,
        })
    del nodes
    erows = [{"s": sc(l["source"]), "t": sc(l["target"]), "rel": sc(l.get("relation", "link")),
              "w": l.get("weight", 1.0)} for l in links]
    del links
    valid = incremental.fingerprint(rows, erows, job=job)
    cache.checkpoint(str(root), host, port, model_name, version, cfg.get("dim"), no_snippets,
                     snapshot.sha, gsha, isha, labels_sha, reset=no_cache)
    job.begin("waiting")
    common.acquire_load_lock()
    if db is None:
        db = common.connect(host, port)

    def current_config():
        latest = common.load_config() or {}
        selected = _selected(latest, model, allow_chosen)
        if ((selected and selected != model_name)
                or latest.get("model") not in (cfg.get("model"), model_name)
                or latest.get("fastembed") not in (cfg.get("fastembed"), version)):
            raise RuntimeError("модель изменилась во время индексации; повтори загрузку")
        return latest

    current_config()
    job.begin("planning")
    revision = uuid4().hex
    patch = None
    if compatible and previous and valid:
        live = db.select_graph(name)
        patch = incremental.plan(live, rows, erows, prev)

    def vectors(batch_rows):
        # Для изменения одних связей не нужен даже Redis-кэш векторов.
        if not batch_rows:
            return {}, cfg["dim"], None
        return _embeddings(batch_rows, passages, host, port, model_name, no_cache,
                           min(threads, job.cpu) if job.cpu else threads, batch, cache, job, version,
                           cfg.get("dim") if not switching else None, switching=switching, migrate=migrate)

    @contextmanager
    def publish():
        # Под коротким RMW-замком повторно проверяем выбор модели. Никогда не
        # меняем активную конфигурацию, если транзакция или RENAME не прошли.
        with common.metadata_lock():
            latest = current_config()
            if latest.get("model") == model_name and latest.get("dim") not in (None, dim):
                raise RuntimeError("размерность модели изменилась во время индексации")
            yield
            updated = dict(latest, model=model_name, dim=dim, is_e5=is_e5)
            if fe_used:
                updated["fastembed"] = fe_used
            if latest != updated:
                common.save_config(updated)

    if patch is not None:
        from redis import ResponseError
        emb_cache, dim, fe_used = vectors(patch.nodes)
        for r in patch.nodes:
            r["emb"] = list(emb_cache[r["key"]])
        changes = (len(patch.nodes) + len(patch.signatures) + len(patch.removed)
                   + len(patch.edges) + len(patch.deleted_edges))
        job.begin("writing", changes)
        try:
            with publish():
                patch.apply(live, previous, revision)
        except ResponseError as exc:
            if not str(exc).lower().startswith(("invalid input", "unsupported", "syntax error")):
                raise
            common.log("версия FalkorDB не поддерживает транзакцию — полная заливка")
            patch = None
    if patch is not None:
        cnt, rel = len(rows), len(erows)
        job.done = changes
        common.log(f"инкрементально: записано узлов {len(patch.nodes)}, удалено {len(patch.removed)}, "
                   f"рёбер +{len(patch.edges)}/−{len(patch.deleted_edges)}")
    else:
        emb_cache, dim, fe_used = vectors(rows)
        stage = name + "__building"
        job.begin("writing", len(rows) + len(erows))
        cnt, rel, revision = _build_graph(db, stage, rows, erows, dim, emb_cache,
                                          revision if valid else "", job=job)
        job.begin("publishing", job.total, job.total)
        with publish():
            db.connection.execute_command("RENAME", stage, name)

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
                     fastembed=fe_used or cfg.get("fastembed") or "",
                     graph_revision=revision, incremental=patch is not None)
    cache.finish()
    if gi.get("dirty"):
        common.log("рабочее дерево содержит незакоммиченные правки; сохранён снимок файлов на диске")

    common.log(f"✓ граф '{name}': {cnt} узлов, {rel} рёбер. Готово.")
    return {"graph": name, "nodes": cnt, "edges": rel, "dim": dim, "model": model_name,
            "incremental": patch is not None}


def _embeddings(rows, passages, host, port, model_name, no_cache, threads, batch,
                cache, job, version, dim, *, switching, migrate):
    """Записываем только полностью полученные пакеты, до перехода к следующему."""
    hashes = dict.fromkeys(r["key"] for r in rows)
    vectors = {}
    if not no_cache:
        cache.restore(hashes, vectors)
    restored = len(vectors)
    job.resumed = restored
    conn = common.emb_redis(host, port)
    if not (no_cache or switching) and restored < len(hashes):
        vectors.update(common.emb_cache_get(conn, model_name, [k for k in hashes if k not in vectors]))
    if vectors:
        dim = dim or len(next(iter(vectors.values())))
        if not dim or any(len(v) != dim for v in vectors.values()):
            raise RuntimeError("неверная размерность кэшированных векторов; повтори с --no-cache")
    job.begin("embedding", len(hashes), len(vectors))
    common.log(f"эмбеддинги: восстановлено {restored}, из Redis {len(vectors) - restored}, "
               f"осталось {len(hashes) - len(vectors)} из {len(hashes)} уникальных")
    if len(vectors) == len(hashes):
        return vectors, dim, version
    try:
        emb = common.make_embedder(model_name, threads=threads)
    except Exception as ex:
        sys.exit(f"модель '{model_name}' недоступна: {ex}")
    if isinstance(emb, common.RemoteEmbedder):
        health = common._probe_embed(emb.url) or {}
        if health.get("model") != model_name:
            raise RuntimeError("модель сервиса изменилась или сервис недоступен")
        actual = health.get("fastembed")
        batch = min(batch or 128, 1024)
        if health.get("dim") is not None and dim and health["dim"] != dim:
            raise RuntimeError("несовместимая размерность модели сервиса")
        migrate = migrate and health.get("status") == "ok" and health.get("dim") == dim
    else:
        actual = common.fastembed_version()
        batch = batch or 16
        # Если настроенный сервис недоступен или несовместим, локальный fallback
        # не является подтверждением его прежнего пространства векторов.
        migrate = migrate and not common.embed_url()
    if actual != version:
        raise RuntimeError(f"несовместимая версия fastembed: {actual} вместо {version}; повтори с --no-cache")
    if migrate and conn is not None:
        missing = (k for k in hashes if k not in vectors)
        vectors.update(_index_cache.migrate_vectors(conn, model_name, dim, missing, passages, emb, batch, job))
        job.advance(len(vectors))
    missing = (k for k in hashes if k not in vectors)
    while keys := list(islice(missing, batch)):
        job.advance(len(vectors))
        chunk = emb.embed([passages[k] for k in keys], batch_size=batch, parallel=None)
        new = dict(zip(keys, chunk, strict=True))
        dim = dim or len(next(iter(new.values())))
        if not dim or any(len(v) != dim for v in new.values()):
            raise RuntimeError(f"несовместимая размерность эмбеддингов, ожидается {dim}")
        cache.save(new)
        common.emb_cache_put(conn, model_name, new)
        vectors.update(new)
        job.advance(len(vectors))
    return vectors, dim, actual


def _build_graph(db, stage, rows, erows, dim, emb_cache, revision, *, job=None):
    """Запись в закрытый ключ. Публикацией управляет загрузчик или транзакция restore."""
    g_db = db.select_graph(stage)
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
        if job:
            job.advance(i + len(batch))

    g_db.query(f"CREATE VECTOR INDEX FOR (n:Entity) ON (n.embedding) "
               f"OPTIONS {{dimension:{dim}, similarityFunction:'cosine'}}")
    g_db.query("CREATE INDEX FOR (n:Entity) ON (n.id)")
    g_db.query("CREATE FULLTEXT INDEX FOR (n:Entity) ON (n.label, n.text)")
    for i in range(0, len(erows), 500):
        g_db.query("UNWIND $rows AS r " + incremental.CREATE_EDGES,
                   params={"rows": erows[i:i + 500]})
        if job:
            job.advance(len(rows) + min(i + 500, len(erows)))

    cnt = g_db.query("MATCH (n:Entity) RETURN count(n)").result_set[0][0]
    rel = g_db.query("MATCH ()-[r:LINK]->() RETURN count(r)").result_set[0][0]
    if revision and cnt == len(rows) and rel == len(erows):
        g_db.query("CREATE (:GrafitRevision {token:$token})", params={"token": revision})
    else:
        revision = ""
    return cnt, rel, revision
