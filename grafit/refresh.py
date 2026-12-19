"""Автообновление графов: `grafit refresh` (graphify update без LLM → load) и
`grafit hook install` (фоновый refresh в post-commit после graphify-блока).

Конкуренцию держат существующие замки: per-project flock + один отложенный rerun
(«ровно один догоняющий проход на проект») и глобальный семафор заливок (GRAFIT_MAX_LOADS).
"""
from __future__ import annotations
import hashlib, json, os, re, shutil, subprocess, sys, time
from pathlib import Path

from . import common, pipeline, sources

log = common.log


def _stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# --- заливка с coalescing (общая для `grafit load` и refresh) ---

def load_coalesced(name: str, prepare=None, **index_kw) -> bool:
    """`grafit load` с «ровно одним отложенным проходом на проект»: если заливка этого графа
    уже идёт — не плодим второй процесс и не убиваем активный, лишь помечаем rerun (False).
    Активный загрузчик после своего прохода видит пометку и делает догоняющий проход.

    Пометку ставим ДО попытки взять замок, а активный проверяет её ПОСЛЕ того, как отпустил
    замок: иначе триггер, пришедший в миг между «пометок нет» и выходом активного, терялся
    (dwh 12.10 — повтор ушёл в rerun, который никто не подхватил). prepare() — перед каждым
    проходом (refresh: graphify update, если код новее graph.json), иначе догоняющий проход
    заливал бы тот же graph.json и пропускался."""
    from . import index
    common.request_rerun(name)
    if not common.become_active_loader(name):
        log(f"[grafit] заливка '{name}' уже идёт — отложен один повторный проход (rerun)")
        return False
    while True:
        try:
            while True:
                common.take_rerun(name)
                with pipeline.job(name) as job:
                    if prepare:
                        job.begin("graphify")
                        snapshot = prepare()
                        if isinstance(snapshot, sources.Snapshot):
                            index_kw["snapshot"] = snapshot
                    index.index_project(graph=name, job=job, **index_kw)
                    _extraction_path(name).unlink(missing_ok=True)
                if not common.rerun_pending(name):
                    break
                log(f"[grafit] во время заливки '{name}' пришли изменения — ещё один проход")
        finally:
            common.release_project_lock()
        if not common.rerun_pending(name) or not common.become_active_loader(name):
            return True                  # пометки нет / её подхватил другой активный загрузчик
        log(f"[grafit] '{name}': изменения пришли при отпускании замка — ещё один проход")


# --- что нужно обновить ---

def ignore_changed(name: str, root: Path) -> bool:
    """Шаблоны игнора (.graphifyignore + умолчания grafit) сменились с прошлой заливки — граф
    надо перезалить: узлы из игнорируемых файлов отбрасывает load (index.drop_ignored), полная
    пересборка graphify для этого не нужна. Граф, залитый до учёта игнора, тоже сюда попадает."""
    m = common.load_meta().get(name)
    if not m:
        return False
    return m.get("ignore_sha") != common.ignore_sha(common.load_ignore_patterns(root))


def graph_json_outdated(root: Path, gj: Path, code_changed: list[str] | None) -> bool:
    """graph.json старше изменённых файлов кода → graphify его ещё не пересобрал."""
    if not gj.exists():
        return True
    if code_changed is None:
        return True
    gm = gj.stat().st_mtime
    for rel in code_changed:
        p = root / rel
        try:
            if p.stat().st_mtime > gm:
                return True
        except OSError:
            return True          # файл удалён — его узлы ещё в графе
    return False


def wait_graph_rebuild(gj: Path, base: float, timeout: float, settle: float = 6.0) -> bool:
    """Ждать, пока graphify-хук перепишет graph.json (mtime > base) и файл перестанет меняться
    settle секунд. False — не дождались за timeout (graphify упал/не запускался)."""
    t0 = time.time()
    prev, stable_since = None, None
    while time.time() - t0 < timeout:
        try:
            m = gj.stat().st_mtime
        except OSError:
            m = 0
        if m > base:
            if m == prev:
                if stable_since and time.time() - stable_since >= settle:
                    return True
            else:
                stable_since = time.time()
            prev = m
        time.sleep(2)
    return False


# Каталоги, которые незачем обходить в поиске невалидных имён (тяжёлые и не код проекта).
_WALK_SKIP = {b".git", b"node_modules", b"bin", b"obj", b"dist", b"graphify-out", b".venv"}


def non_utf8_paths(root: Path, limit: int = 50) -> list[bytes]:
    """Пути (относительно root, байтами), чьё имя — невалидный UTF-8 (имя обрезано посреди
    кириллической буквы: '\\udcd1' после декодирования). graphify на таком пути падает целиком
    ('surrogates not allowed') и оставляет needs_update — bi, .scratch/…/out-q/*.json."""
    out = []
    for dp, dns, fns in os.walk(bytes(root)):
        dns[:] = [d for d in dns if d not in _WALK_SKIP]
        for n in dns + fns:
            try:
                n.decode("utf-8")
            except UnicodeDecodeError:
                out.append(os.path.relpath(os.path.join(dp, n), bytes(root)))
                if len(out) >= limit:
                    return out
    return out


# Обёртка запуска graphify его же интерпретатором: detect() без файлов с невалидным UTF-8 в
# пути. `graphify update` не принимает --exclude, а править .graphifyignore проекта grafit не
# должен. Если внутренности graphify сменятся (нет detect) — запускаемся как есть.
_SKIP_BAD_PATHS = """\
import sys
try:
    import graphify.detect as _d
    _orig = _d.detect
    def _detect(*a, **k):
        r = _orig(*a, **k)
        for kind, fs in (r.get("files") or {}).items():
            keep = []
            for f in fs:
                try:
                    str(f).encode("utf-8")
                    keep.append(f)
                except UnicodeEncodeError:
                    print("[grafit] пропуск файла с невалидным UTF-8 в имени: %r" % (f,), file=sys.stderr)
            r["files"][kind] = keep
        return r
    _d.detect = _detect
except Exception as ex:
    print("[grafit] обёртка graphify не применена: %r" % (ex,), file=sys.stderr)
from graphify.__main__ import main
sys.argv = ["graphify"] + sys.argv[1:]
main()
"""


def _graphify_python(exe: str) -> str | None:
    """Интерпретатор, которым запущен graphify (из shebang его скрипта), или None."""
    try:
        with open(exe, "rb") as f:
            first = f.readline().decode("utf-8", "replace").strip()
    except OSError:
        return None
    py = first[2:].strip().split()[0] if first.startswith("#!") and first[2:].strip() else ""
    return py if "python" in os.path.basename(py) and os.path.exists(py) else None


def graphify_update(root: Path, force: bool = False, no_cluster: bool = False) -> bool:
    """`graphify update .` — пере-экстракция КОДА без LLM. PYTHONHASHSEED=0 — детерминированная
    кластеризация (как в graphify-хуке), иначе метки сообществ «плавают» от прогона к прогону.
    Файлы с невалидным UTF-8 в имени пропускаются с предупреждением, а не роняют всю сборку."""
    exe = shutil.which("graphify")
    if not exe:
        log("[grafit refresh] graphify не найден в PATH — пропускаю пересборку graph.json")
        return False
    args = ["update", "."] + (["--force"] if force else []) + (["--no-cluster"] if no_cluster else [])
    cmd = [exe] + args
    bad = non_utf8_paths(Path(root))
    if bad:
        shown = ", ".join(b.decode("utf-8", "replace") for b in bad[:5])
        log(f"[grafit refresh] ⚠ {len(bad)}{'+' if len(bad) >= 50 else ''} путей с невалидным UTF-8 "
            f"в имени — graphify пропустит их ({shown}{' …' if len(bad) > 5 else ''}); "
            f"переименуй или добавь в .graphifyignore")
        py = _graphify_python(exe)
        if py:
            cmd = [py, "-c", _SKIP_BAD_PATHS] + args
        else:
            log("[grafit refresh] интерпретатор graphify не найден — запускаю как есть (может упасть)")
    env = {**os.environ, "PYTHONHASHSEED": "0"}
    log(f"[grafit refresh] {root}: {' '.join(args)}")
    r = subprocess.run(cmd, cwd=str(root), env=env)
    if r.returncode != 0:
        log(f"[grafit refresh] graphify update завершился с кодом {r.returncode}")
    return r.returncode == 0


def plan(name: str, root: Path, min_commits: int = 1, *, allow_chosen=True, model=None) -> dict:
    """Нужно ли обновлять граф проекта и как: {stale, why, graphify, force, f}."""
    f = common.graph_freshness(name, root)
    gj = root / "graphify-out" / "graph.json"
    ign = ignore_changed(name, root)
    meta = f.get("graph", {})
    upgrade = bool(meta) and meta.get("index_version") != sources.INDEX_VERSION
    stale = common.is_stale(f, min_commits) or ign or upgrade or f.get("reason") == "no_meta"
    code = f.get("code_changed")
    why = []
    if f.get("docs_changed"):
        stale = True
        why.append(f"изменено документов: {len(f['docs_changed'])}")
    if meta.get("model"):
        from .index import _selected
        cfg = common.load_config() or {}
        selected = _selected(cfg, model, allow_chosen)
        if selected and (selected != meta["model"] or selected != cfg.get("model")
                         or (cfg.get("fastembed") or None) != (meta.get("fastembed") or None)
                         or cfg.get("dim") != meta.get("dim")):
            stale = True
            why.append("изменилась модель эмбеддингов")
    if f.get("reason") == "no_meta":
        why.append("нет метаданных сборки")
    elif f.get("reason") == "missing_manifest":
        why.append("нет снимка исходников")
    if upgrade:
        why.append("обновилась версия индекса")
    if code:
        why.append(f"изменено файлов кода: {len(code)}")
    elif code is None and f["state"] not in ("fresh", "unknown"):
        why.append(f"состояние {f['state']}, список изменений недоступен")
    if ign:
        why.append("сменились шаблоны игнора — перезалить без узлов из игнорируемых файлов")
    # mtime недостаточно: checkout, копирование с сохранением времени, переименование.
    rebuild = bool(code or ign or (upgrade and meta.get("dirty_at_build"))
                   or graph_json_outdated(root, gj, code))
    return {"stale": stale, "why": "; ".join(why) or "актуален", "f": f, "ignored": ign,
            "graphify": rebuild, "force": False}


def _extraction_path(name):
    return common.HOME / "index-progress" / (common.sanitize(name) + ".extract")


def _extract(name, root, snapshot, patterns, force):
    """После обрыва не перезапускать graphify поверх уже полученного graph.json."""
    path = _extraction_path(name)
    graph = common.source_path(root, "graphify-out/graph.json")
    identity = dict(version=sources.INDEX_VERSION, source=snapshot.sha, ignore=common.ignore_sha(patterns),
                    root=hashlib.sha256(os.fsencode(root)).hexdigest())
    if not force and graph and graph.is_file() and path.exists() and not path.is_symlink():
        try:
            prior = json.loads(path.read_bytes())
        except (OSError, ValueError):
            prior = None
        if prior == dict(identity, graph=common.file_sha(graph)):
            log(f"[grafit refresh] {name}: graphify уже выполнен до остановки")
            return
    if graphify_update(root, force=force) is False:
        raise RuntimeError(f"{name}: graphify update не выполнен, предыдущий граф сохранён")
    graph = common.source_path(root, "graphify-out/graph.json")
    if graph and graph.is_file():
        common.atomic_json(path, dict(identity, graph=common.file_sha(graph)))


def refresh_project(root: Path, *, min_commits: int = 1, after_hook: bool = False,
                    skip_graphify: bool = False, dry_run: bool = False, wait_timeout: float = 660,
                    index_kw: dict | None = None, graph: str | None = None) -> str:
    """Обновить граф одного проекта. after_hook — вызов из post-commit: graph.json пересобирает
    graphify-хук, мы только ждём его и заливаем (сами graphify не запускаем — не гоняться)."""
    root = common.project_root(root)
    name = common.graph_name(graph, root)
    kw = {"project": str(root), "host": "localhost", "port": 6399}
    kw.update(index_kw or {})
    kw["allow_chosen"] = (not after_hook and os.environ.get("GRAFIT_BACKGROUND") != "1"
                          and kw.get("allow_chosen", True))
    selection = dict(allow_chosen=kw["allow_chosen"], model=kw.get("model"))
    p = plan(name, root, min_commits, **selection)
    if not p["stale"]:
        return f"{name}: {p['why']} — пропуск"
    if dry_run:
        rebuild = p["graphify"] and not (skip_graphify or after_hook)
        act = ("graphify update" + (" --force" if p["force"] else "") + " + load") if rebuild else "load"
        return f"{name}: {p['why']} → {act}"
    kw.setdefault("no_snippets", p.get("f", {}).get("graph", {}).get("no_snippets", False))
    gj = root / "graphify-out" / "graph.json"
    if after_hook:
        # База — время коммита: graph.json новее него ⇒ уже пересобран после этого коммита.
        try:
            base = float(subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%ct"],
                                        capture_output=True, text=True).stdout.strip()) - 1
        except ValueError:
            base = time.time() - 5
        if not wait_graph_rebuild(gj, base, wait_timeout):
            return f"{name}: graph.json не пересобран за {int(wait_timeout)}s — предыдущий граф сохранён"
    prepare = None
    if not (after_hook or skip_graphify):
        # graphify update — под тем же замком проекта, что и load: два refresh одного проекта
        # (несколько чатов стартовали MCP) не пишут graph.json одновременно. Перед КАЖДЫМ
        # проходом, в т.ч. догоняющим: код, закоммиченный во время заливки, иначе не попадёт.
        first = True

        def prepare():
            nonlocal first
            current = p if first else plan(name, root, min_commits, **selection)
            first = False
            meta = current.get("f", {}).get("graph", {})
            patterns = common.load_ignore_patterns(root)
            snapshot = sources.capture(name, root, patterns, meta=meta)
            old_sha = meta.get("source_sha")
            if current["graphify"] or (old_sha and snapshot.sha != old_sha):
                _extract(name, root, snapshot, patterns, current["force"])
            return snapshot
    done = load_coalesced(name, prepare=prepare, **kw)
    return f"{name}: {'залит' if done else 'обновление уже идёт — поставлен rerun'} ({p['why']})"


def watch_project(root: Path, *, debounce: float = 2, interval: float = 1,
                  graph: str | None = None, index_kw: dict | None = None):
    """Явный foreground-watch. Новый хеш даже того же файла начинает паузу заново."""
    import math
    if not (math.isfinite(interval) and interval > 0 and math.isfinite(debounce) and debounce >= 0):
        raise ValueError("--interval должен быть > 0, --debounce ≥ 0 (секунды)")
    root = common.project_root(root)
    name = common.graph_name(graph, root)
    pending = None
    index_kw = {**(index_kw or {}), "allow_chosen": False}
    while True:
        if pipeline.is_paused():
            time.sleep(interval)
            continue
        if not root.is_dir():
            raise FileNotFoundError(f"каталог проекта недоступен: {root}")
        p = plan(name, root, allow_chosen=False)
        if not p["stale"]:
            pending = None
        else:
            patterns = common.load_ignore_patterns(root)
            sha = p["f"].get("change_sha") or sources.capture(name, root, patterns).sha
            token = (sha, common.ignore_sha(patterns))
            if pending != token:
                pending = token
                deadline = time.monotonic() + debounce
            if time.monotonic() >= deadline:
                yield refresh_project(root, graph=name, index_kw=index_kw)
                pending = None
        time.sleep(interval)


# --- фоновый refresh при старте MCP-сервера ---

DEBOUNCE_S = 600


def spawn_background(root=None, debounce: float = DEBOUNCE_S):
    """Запустить `grafit refresh <проект>` отдельным процессом и не ждать (старт `grafit mcp`).

    Только для проекта, уже залитого в grafit (есть в meta.json): незнакомый каталог не
    индексируем. Не чаще раза в debounce секунд на проект — несколько чатов, открытых разом,
    не плодят процессы. Отключение: GRAFIT_MCP_REFRESH=0. → Popen или None."""
    if os.environ.get("GRAFIT_MCP_REFRESH", "1") == "0":
        return None
    try:
        root = common.project_root(root)
        name = common.graph_name(None, root)
        if name not in common.load_meta():
            return None
        stamp = common.HOME / f"refresh.{common.sanitize(name)}.stamp"
        if stamp.exists() and time.time() - stamp.stat().st_mtime < debounce:
            return None
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        logp = Path.home() / ".cache" / "grafit-refresh.log"
        logp.parent.mkdir(parents=True, exist_ok=True)
        out = open(logp, "a", encoding="utf-8")
        cmd = [sys.executable, "-m", "grafit.cli", "refresh", str(root)]
        return subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                cwd=str(root), start_new_session=True, close_fds=True,
                                env={**os.environ, "GRAFIT_BACKGROUND": "1"})
    except Exception as ex:          # фон — best effort: MCP-сервер должен стартовать всегда
        log(f"[grafit mcp] фоновый refresh не запущен: {ex!r}")
        return None


def _refresh_one(item, **options):
    name, root = item
    try:
        return refresh_project(root, graph=name, **options)
    except SystemExit as ex:
        return f"{name}: ошибка — {ex}"
    except Exception as ex:
        return f"{name}: ошибка — {ex!r}"


def refresh_all_stale(min_commits: int = 1, dry_run: bool = False, index_kw: dict | None = None,
                      skip_graphify: bool = False):
    """Подготовка следующего проекта параллельна расчёту эмбеддингов предыдущего."""
    from functools import partial
    items = []
    for name, m in sorted(common.load_meta().items()):
        root = Path(m.get("root") or "")
        if not m.get("root") or not root.is_dir():
            log(f"{name}: корень {m.get('root')!r} не найден — пропуск")
            continue
        items.append((name, root))
    run = partial(_refresh_one, min_commits=min_commits, dry_run=dry_run,
                  skip_graphify=skip_graphify, index_kw=index_kw)
    workers = min(len(items), pipeline.limits()["jobs"])
    if dry_run or workers < 2:
        yield from map(run, items)
        return
    # У каждого процесса свои дескрипторы flock, настройки окружения и лимиты.
    # spawn не наследует сокеты FalkorDB и потоки уже загруженной модели.
    from concurrent.futures import ProcessPoolExecutor
    import multiprocessing
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        yield from pool.map(run, items)


# --- post-commit хук ---

_START_RE = re.compile(r"^\s*#.*grafit-hook-start")
_END_RE = re.compile(r"^\s*#.*grafit-hook-end")
_GRAPHIFY_END_RE = re.compile(r"^\s*#\s*graphify-hook-end")
_LOOSE_RE = re.compile(r"\bgrafit\s+(load|refresh)\b")


def hook_block(grafit_bin: str) -> str:
    """grafit-блок post-commit: фоновый `grafit refresh --after-hook` (ждёт graphify, заливает).
    Дубли гасит сам grafit (flock на проект + один rerun) — pgrep-проверки не нужны."""
    return f"""# --- grafit-hook-start (ставит `grafit hook install`; после graphify-блока) ---
# Фоном: дождаться пересборки graph.json graphify-хуком → залить в FalkorDB (grafit refresh).
# Дубли гасит сам grafit (flock на проект + один отложенный rerun); коммит не ждёт.
if [ "${{GRAFIT_SKIP_HOOK:-0}}" != "1" ]; then
    _GRAFIT_BIN='{grafit_bin}'
    [ -x "$_GRAFIT_BIN" ] || _GRAFIT_BIN=$(command -v grafit 2>/dev/null)
    if [ -n "$_GRAFIT_BIN" ]; then
        _GRAFIT_LOG="${{HOME}}/.cache/grafit-refresh.log"
        mkdir -p "$(dirname "$_GRAFIT_LOG")"
        _GRAFIT_ROOT=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
        echo "[grafit hook] фоновый grafit refresh (log: $_GRAFIT_LOG)"
        ( ulimit -v 8000000 2>/dev/null; exec nohup nice -n 10 "$_GRAFIT_BIN" refresh "$_GRAFIT_ROOT" --after-hook ) \\
            >>"$_GRAFIT_LOG" 2>&1 </dev/null &
    fi
fi
# --- grafit-hook-end ---
"""


def hooks_dir(root: Path) -> Path:
    """Каталог хуков с учётом core.hooksPath (относительного — от корня worktree — и абсолютного)."""
    out = subprocess.run(["git", "-C", str(root), "rev-parse", "--git-path", "hooks"],
                         capture_output=True, text=True, check=True).stdout.strip()
    p = Path(out)
    return p if p.is_absolute() else (root / p)


_LEGACY_IF_RE = re.compile(r"^if\s+command\s+-v\s+grafit\b")
_LEGACY_NOTE_RE = re.compile(r"^#.*\bgrafit\b", re.I)


def strip_blocks(text: str) -> tuple[str, int]:
    """Убрать все grafit-блоки: размеченные (`#…grafit-hook-start` … `#…grafit-hook-end`, любые
    варианты маркеров) и старый неразмеченный (`if command -v grafit …` … `fi` верхнего уровня
    вместе с комментарием `# grafit…` над ним). Незакрытый блок — ValueError: не режем вслепую."""
    out, n, inside, legacy = [], 0, False, False
    for ln in text.splitlines(keepends=True):
        if legacy:
            if re.match(r"^fi\s*$", ln):
                legacy = False
            continue
        if not inside and _START_RE.match(ln):
            inside, n = True, n + 1
            continue
        if inside:
            if _END_RE.match(ln):
                inside = False
            continue
        if _LEGACY_IF_RE.match(ln):
            legacy, n = True, n + 1
            while out and _LEGACY_NOTE_RE.match(out[-1]) and "graphify-hook-end" not in out[-1]:
                out.pop()
            continue
        out.append(ln)
    if inside or legacy:
        raise ValueError("grafit-блок без конца (grafit-hook-end / fi) — поправь хук вручную")
    body = "".join(out)
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body, n


def install_into(text: str, block: str) -> tuple[str, int, list[str]]:
    """Текст хука с ОДНИМ актуальным grafit-блоком сразу после graphify-блока (или в конце).
    → (новый текст, сколько старых блоков заменено, строки с grafit load/refresh вне маркеров)."""
    if not text.strip():
        text = "#!/bin/sh\n"
    body, replaced = strip_blocks(text)
    lines = body.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    loose = [f"L{i}: {ln.strip()}" for i, ln in enumerate(lines, 1)
             if _LOOSE_RE.search(ln) and not ln.lstrip().startswith("#")]
    idx = next((i for i, ln in enumerate(lines) if _GRAPHIFY_END_RE.match(ln)), None)
    if idx is None:
        new = "".join(lines).rstrip("\n") + "\n\n" + block
    else:
        head, tail = "".join(lines[:idx + 1]), "".join(lines[idx + 1:]).lstrip("\n")
        new = head + "\n" + block + ("\n" + tail if tail else "")
    return new, replaced, loose


def hook_tip(root: Path, hook: Path) -> str | None:
    """Совет про локальность хука — только если он в РАБОЧЕМ ДЕРЕВЕ (кастомный core.hooksPath
    вроде .githooks) и git его видит: хуки в .git/ git не отслеживает никогда, а уже
    игнорируемый (.git/info/exclude, .gitignore) хук и так локален."""
    if not hook.exists():
        return None
    def git(*a):
        return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)
    try:
        h, r = hook.resolve(), root.resolve()
        gdirs = [Path(git("rev-parse", flag).stdout.strip()).resolve()
                 for flag in ("--absolute-git-dir", "--git-common-dir")]
        gdirs = [d if d.is_absolute() else (r / d) for d in gdirs]
        if not h.is_relative_to(r) or any(h.is_relative_to(d) for d in gdirs):
            return None
    except Exception:
        return None
    if git("ls-files", "--error-unmatch", str(h)).returncode == 0:
        return "  ⚠ хук отслеживается git — не коммить grafit-блок (он личный)"
    if git("check-ignore", "-q", str(h)).returncode == 0:
        return None
    rel = os.path.relpath(h, r)
    return f"  хук внутри репо: держи локальным — `echo {rel} >> .git/info/exclude`"


def hook_backup_path(root: Path) -> Path:
    """Куда класть бэкап хука: всегда внутрь .git (общий git-dir), а не рядом с хуком —
    хук может жить в рабочем дереве (core.hooksPath=.githooks), и бэкап там пачкал бы git status."""
    out = subprocess.run(["git", "-C", str(root), "rev-parse", "--git-common-dir"],
                         capture_output=True, text=True, check=True).stdout.strip()
    gd = Path(out)
    return (gd if gd.is_absolute() else root / gd) / "grafit" / "post-commit.bak"


def hook_install(root: Path, uninstall: bool = False) -> list[str]:
    root = common.project_root(root)
    hd = hooks_dir(root)
    hook = hd / "post-commit"
    old = hook.read_text(encoding="utf-8") if hook.exists() else ""
    if uninstall:
        new, n = strip_blocks(old)
        loose = []
        msg = [f"{hook}: удалено grafit-блоков: {n}"]
    else:
        gbin = shutil.which("grafit") or str(Path(sys.argv[0]).resolve())
        new, n, loose = install_into(old, hook_block(gbin))
        msg = [f"{hook}: grafit-блок {'обновлён (заменено старых: ' + str(n) + ')' if n else 'установлен'}"]
        if "graphify-hook-end" not in old:
            msg.append("  ⚠ graphify-блока нет — graph.json хук не пересоберёт: `graphify hook install`")
    if new != old:
        hd.mkdir(parents=True, exist_ok=True)
        bak = hook_backup_path(root)
        if old and not bak.exists():
            bak.parent.mkdir(parents=True, exist_ok=True)
            bak.write_text(old, encoding="utf-8")
        hook.write_text(new, encoding="utf-8")
        hook.chmod(hook.stat().st_mode | 0o111)
    else:
        msg.append("  без изменений")
    for ln in loose:
        msg.append(f"  ⚠ вне маркеров осталось: {ln} — убери вручную, иначе заливка дважды")
    tip = hook_tip(root, hook)
    if tip:
        msg.append(tip)
    return msg
