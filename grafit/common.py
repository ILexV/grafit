"""Общие хелперы grafit: имя графа на проект, реестр, кэш эмбеддингов, фильтры узлов.

Разделение данных: один инстанс FalkorDB, один **именованный граф на проект**.
Имя графа = basename git-репозитория, очищенное до [a-z0-9_]. Реестр ловит коллизии.

Состояние (config/registry/cache) — в $GRAFIT_HOME (по умолчанию ~/.grafit), чтобы
пакет работал установленным и состояние было общим на все проекты машины.
"""
from __future__ import annotations
import hashlib, json, os, re, subprocess, sys
from pathlib import Path
from contextlib import contextmanager
from contextvars import ContextVar

HOME = Path(os.environ.get("GRAFIT_HOME", Path.home() / ".grafit"))
CONFIG_PATH = HOME / "config.json"        # модель эмбеддингов (общая для всех проектов)
REGISTRY_PATH = HOME / "projects.json"     # graph_name -> project abspath
META_PATH = HOME / "meta.json"             # graph_name -> метаданные сборки (commit/время/счётчики)

# Приоритет локальных мультиязычных моделей.
PREFERRED = [
    "intfloat/multilingual-e5-large",
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
    "intfloat/multilingual-e5-small",
    "BAAI/bge-small-en-v1.5",
]


def log(*args) -> None:
    """Диагностика/прогресс — в stderr: stdout MCP-сервера занят протоколом (JSON-RPC),
    любой print туда ломает клиенту поток сообщений."""
    print(*args, file=sys.stderr, flush=True)


def project_root(start: Path | None = None) -> Path:
    start = Path(start or Path.cwd()).resolve()
    # Не наследуем GIT_DIR другого проекта из хука. .git бывает и файлом у worktree.
    # Выбираем ближайшую границу: вложенный репозиторий не принадлежит графу родителя.
    registered = set(load_registry().values())
    for directory in (start, *start.parents):
        if str(directory) in registered or (directory / ".git").exists():
            return directory
    return start


def sanitize(name: str) -> str:
    s = re.sub(r"[^a-z0-9_]", "_", name.lower()).strip("_")
    return re.sub(r"_+", "_", s) or "graph"


def graph_name(explicit: str | None = None, root: Path | None = None) -> str:
    if explicit:
        return sanitize(explicit)
    root = root or project_root()
    default = sanitize(root.name)
    names = [name for name, path in load_registry().items() if path == str(root)]
    if len(names) > 1 and default not in names:
        raise ValueError("Для каталога есть несколько графов; укажи project явно")
    return names[0] if len(names) == 1 else default


def load_registry() -> dict:
    return json.loads(REGISTRY_PATH.read_text()) if REGISTRY_PATH.exists() else {}


def save_registry(reg: dict) -> None:
    atomic_json(REGISTRY_PATH, reg)


def register(name: str, root: Path) -> None:
    """Записать graph->path; упасть при коллизии имён разных проектов."""
    reg = load_registry()
    prev = reg.get(name)
    ap = str(root)
    if prev and prev != ap:
        sys.exit(
            f"КОЛЛИЗИЯ ИМЁН: граф '{name}' уже занят проектом {prev}.\n"
            f"Текущий проект: {ap}\nЗапусти с явным именем: --graph <уникальное_имя>"
        )
    reg[name] = ap
    save_registry(reg)


def load_config() -> dict | None:
    return json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else None


def save_config(cfg: dict) -> None:
    atomic_json(CONFIG_PATH, cfg)


def update_config(**kw) -> dict:
    """Слить ключи в config.json, не затирая остальные (напр. embed_url ↔ model/dim)."""
    with metadata_lock():
        cfg = load_config() or {}
        cfg.update({k: v for k, v in kw.items() if v is not None})
        save_config(cfg)
        return cfg


def check_vectors(name: str, cfg: dict, meta: dict) -> None:
    """A model switch is published one graph at a time; never mix vector spaces."""
    for key in ("model", "dim", "fastembed"):
        if cfg.get(key) and meta.get(key) and cfg[key] != meta[key]:
            raise ValueError(f"Граф {name}: несовместимый {key}. Обнови индекс: grafit load --graph {name} --force")


def now_iso() -> str:
    """Локальное время в ISO-8601 (для built_at в meta.json)."""
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


# --- метаданные сборки графа (свежесть) ---
# meta.json: graph_name -> {commit, short, committed_at, branch, dirty_at_build,
# built_at, root, nodes, edges, model}. Отдельно от реестра (тот строковый — его
# читают list-инструменты), чтобы ничего не ломать.

@contextmanager
def metadata_lock():
    """Общий RMW-замок реестра и метаданных: слотов заливки может быть несколько."""
    import fcntl
    META_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(META_PATH.parent / "metadata.lock", "a+") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def atomic_json(path: Path, data: dict, *, compact: bool = False) -> None:
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8",
                                     delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(data, out, indent=None if compact else 2, ensure_ascii=False)
            out.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def load_meta() -> dict:
    return json.loads(META_PATH.read_text()) if META_PATH.exists() else {}


def save_meta(name: str, **kw) -> dict:
    """Слить метаданные сборки для графа name (None-значения пропускаются)."""
    with metadata_lock():
        meta = load_meta()
        entry = meta.setdefault(name, {})
        entry.update({k: v for k, v in kw.items() if v is not None})
        atomic_json(META_PATH, meta)
        return entry


# --- сериализация заливок (post-commit-хуки разных проектов не должны бить параллельно) ---
_LOAD_LOCK_FD = None


def max_loads() -> int:
    """Сколько заливок разных проектов идёт одновременно на машине (env GRAFIT_MAX_LOADS, по
    умолч. 1): общий эмбед-сервис и RAM не тянут N параллельных load."""
    try:
        return max(1, int(os.environ.get("GRAFIT_MAX_LOADS", "1")))
    except ValueError:
        return 1


def acquire_load_lock(wait: bool = True, timeout: float | None = None) -> bool:
    """Глобальный межпроцессный семафор на `grafit load`: не больше max_loads() заливок
    на машину (слоты — flock на load.lock, load.lock.1, …).

    Хуки разных проектов и быстрые коммиты подряд иначе запускают N конкурентных
    заливок, которые молотят общий эмбед-сервис (см. инцидент 2026-06-17). fd держится
    до конца процесса — ОС снимает замок при exit (в т.ч. при kill).

    Ожидание ОГРАНИЧЕНО timeout (env GRAFIT_LOAD_LOCK_TIMEOUT, по умолч. 2 ч): зависший load
    не должен блокировать заливки навсегда. По истечении — продолжаем без сериализации
    (корректность держит сборка во временный граф + атомарный swap).
    No-op на платформе без fcntl (Windows) — там вернёт True."""
    global _LOAD_LOCK_FD
    try:
        import fcntl, time
    except Exception:
        return True
    if timeout is None:
        timeout = float(os.environ.get("GRAFIT_LOAD_LOCK_TIMEOUT", "7200"))
    HOME.mkdir(parents=True, exist_ok=True)
    slots = [HOME / ("load.lock" if i == 0 else f"load.lock.{i}") for i in range(max_loads())]
    waited, said = 0.0, False
    while True:
        for path in slots:
            fd = open(path, "w")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _LOAD_LOCK_FD = fd
                return True
            except OSError:
                fd.close()
        if not wait:
            return False
        if waited >= timeout:
            log(f"[grafit] все {len(slots)} слот(а) заливки заняты >{int(timeout)}s — продолжаю без сериализации")
            return False
        if not said:
            log(f"[grafit] жду свободный слот заливки (одновременно ≤{len(slots)}, GRAFIT_MAX_LOADS)")
            said = True
        time.sleep(0.5); waited += 0.5


def release_load_lock() -> None:
    """Снять глобальный замок (между проходами rerun-цикла — дать ход другим проектам)."""
    global _LOAD_LOCK_FD
    if _LOAD_LOCK_FD is None:
        return
    try:
        import fcntl
        fcntl.flock(_LOAD_LOCK_FD, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        _LOAD_LOCK_FD.close()
    except Exception:
        pass
    _LOAD_LOCK_FD = None


def file_sha(p) -> str:
    """sha1 содержимого файла (для coalesce: не перезаливать неизменённый graph.json)."""
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# Coalescing «ровно один отложенный проход на проект»: пока для проекта идёт активная
# заливка (per-project flock держит её процесс), любой новый триггер НЕ запускает второй
# параллельный load и НЕ убивает активный — он лишь ставит файл-пометку `.rerun`. Активный
# загрузчик в конце видит пометку и делает ОДИН догоняющий проход на свежем graph.json.
# Так пачка из N коммитов в проект (в т.ч. разнесённых во времени, пока заливка идёт)
# схлопывается в максимум один дополнительный проход, без гонок и без потери работы.
_PROJECT_LOCK_FD = None


def become_active_loader(name: str) -> bool:
    """Стать ЕДИНСТВЕННЫМ активным загрузчиком проекта name (non-blocking per-project flock).

    True  — мы активны (fd держится до конца процесса, ОС снимет замок при exit).
    False — заливка этого графа уже идёт в другом процессе; вызвавший должен пометить
            request_rerun(name) и выйти (НЕ убивая активную). No-op без fcntl → True."""
    global _PROJECT_LOCK_FD
    try:
        import fcntl  # noqa: F401
    except Exception:
        return True
    HOME.mkdir(parents=True, exist_ok=True)
    fd = open(HOME / f"load.{sanitize(name)}.lock", "a+")
    if not _try_flock(fd):
        fd.close()
        return False
    _PROJECT_LOCK_FD = fd
    return True


def release_project_lock() -> None:
    """Отпустить замок активного загрузчика проекта (иначе он держится до выхода процесса:
    `refresh --all-stale` держал бы замок уже залитого проекта, пока идёт следующий)."""
    global _PROJECT_LOCK_FD
    if _PROJECT_LOCK_FD is not None:
        try:
            _PROJECT_LOCK_FD.close()
        except Exception:
            pass
        _PROJECT_LOCK_FD = None


def _rerun_path(name: str) -> Path:
    return HOME / f"load.{sanitize(name)}.rerun"


def request_rerun(name: str) -> None:
    """Пометить: проекту нужен ещё один проход (изменения пришли, пока шла заливка)."""
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        _rerun_path(name).touch()
    except Exception:
        pass


def take_rerun(name: str) -> bool:
    """Снять пометку rerun и вернуть, была ли она (consume)."""
    p = _rerun_path(name)
    try:
        if p.exists():
            p.unlink()
            return True
    except Exception:
        pass
    return False


def rerun_pending(name: str) -> bool:
    return _rerun_path(name).exists()


def _try_flock(fd) -> bool:
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def git_info(root) -> dict | None:
    """Состояние git рабочего дерева: commit/short/время/ветка/грязно. None — не git-репо."""
    def g(*a):
        try:
            return subprocess.run(["git", "-C", str(root), *a],
                                  capture_output=True, text=True, check=True).stdout.strip()
        except Exception:
            return None
    commit = g("rev-parse", "HEAD")
    if not commit:
        return None
    return {
        "commit": commit,
        "short": g("rev-parse", "--short", "HEAD") or commit[:7],
        "committed_at": g("log", "-1", "--format=%cI"),
        "branch": g("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(g("status", "--porcelain")),
    }


# Расширения, которые graphify извлекает как КОД (graphify/detect.py CODE_EXTENSIONS):
# хук graphify пересобирает graph.json только при их изменении, поэтому и «граф отстал»
# считаем только по ним — коммит с одними .md не делает граф устаревшим.
CODE_EXTENSIONS = {
    ".py", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".ejs", ".ets",
    ".go", ".rs", ".java", ".groovy",
    ".gradle", ".cpp", ".cc", ".cxx", ".c", ".h", ".hpp", ".rb", ".swift", ".kt", ".kts", ".cs",
    ".scala", ".php", ".lua", ".luau", ".toc", ".zig", ".ps1", ".ex", ".exs", ".m", ".mm", ".jl",
    ".vue", ".svelte", ".astro", ".dart", ".v", ".sv", ".svh", ".sql", ".r", ".f", ".F", ".f90",
    ".F90", ".f95", ".F95", ".f03", ".F03", ".f08", ".F08", ".pas", ".pp", ".dpr", ".dpk", ".lpr",
    ".inc", ".dfm", ".lfm", ".lpk", ".sh", ".bash", ".json", ".tf", ".tfvars", ".hcl", ".dm",
    ".dme", ".dmi", ".dmm", ".dmf", ".sln", ".slnx", ".csproj", ".fsproj", ".vbproj", ".razor",
    ".cshtml", ".cls", ".trigger",
}


def parse_ignore_line(raw: str) -> str:
    """Строка .graphifyignore → шаблон, как у graphify (detect._parse_gitignore_line): срезает
    инлайн-комментарий ` # …` (решётка после пробела), `\\#` → `#`, хвостовые пробелы. Без
    этого `.scratch/   # черновики` не совпадал ни с чем, и каталог «игнорировался» только для
    graphify, но не для grafit."""
    line = raw.rstrip("\n\r").lstrip()
    if not line or line.startswith("#"):
        return ""
    line = re.sub(r"\s+#+[^\\].*$", "", line)
    line = line.replace("\\#", "#")
    return re.sub(r"(?<!\\) +$", "", line)


# Каталоги, которые grafit не заливает ни в одном проекте: черновики и состояние агентских
# конвейеров (.scratch/ — тикеты/спеки, .autopilot/ — state.js, bundle.json, sql). Узлы оттуда
# вытесняют продуктовый код. .scratch доступен лишь через task-index, не в общей базе.
# GRAFIT_DEFAULT_IGNORE — свой список через запятую
# (пустая строка — без умолчаний).
DEFAULT_IGNORE = (".scratch/", ".autopilot/")


def default_ignore() -> list[str]:
    env = os.environ.get("GRAFIT_DEFAULT_IGNORE")
    if env is None:
        return list(DEFAULT_IGNORE)
    return [p.strip() for p in env.split(",") if p.strip()]


def load_ignore_patterns(root, defaults: bool = True) -> list[str]:
    """Шаблоны игнора проекта: умолчания grafit + .graphifyignore корня (как graphify: нет
    файла — берём .gitignore). defaults=False — только то, что видит сам graphify."""
    root = Path(root)
    out = default_ignore() if defaults else []
    for fn in (".graphifyignore", ".gitignore"):
        p = source_path(root, fn)
        if p and p.is_file():
            for raw in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = parse_ignore_line(raw)
                if line:
                    out.append(line)
            break
    return out


def ignore_sha(patterns: list[str]) -> str:
    """Отпечаток набора шаблонов игнора: сменился — граф надо перезалить (узлы отфильтруются
    заново), даже если graph.json тот же."""
    flags = "\nautomation=1" if os.getenv("GRAFIT_AUTOMATION") == "1" else ""
    return hashlib.sha1(("\n".join(patterns) + flags).encode("utf-8")).hexdigest()[:16]


def _ignore_match(rel: str, pat: str) -> bool:
    import fnmatch
    dir_only = pat.endswith("/")
    pat = pat.rstrip("/")
    floating = pat.startswith("**/")
    if floating:
        pat = pat[3:]
    anchored = not floating and "/" in pat
    pat = pat.lstrip("/")
    segs = rel.split("/")
    # кандидаты: сам путь и все его каталоги-предки (каталог ignored ⇒ всё внутри ignored)
    ends = range(1, len(segs) + (0 if dir_only else 1))
    for e in ends:
        if anchored:
            tails = ["/".join(segs[:e])]
        elif "/" in pat:          # **/a/b — на любой глубине
            tails = ["/".join(segs[i:e]) for i in range(e)]
        else:                     # имя без слэша — любой сегмент
            tails = [segs[e - 1]]
        if any(fnmatch.fnmatchcase(t, pat) for t in tails):
            return True
    return False


def is_ignored(rel: str, patterns: list[str]) -> bool:
    """Путь (относительно корня) исключён .graphifyignore? gitignore-подобно: last-match-wins,
    `!` возвращает, `dir/` — каталог, шаблон со `/` привязан к корню, `**/x/` — на любой глубине."""
    rel = rel.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    hit = False
    for pat in patterns:
        neg = pat.startswith("!")
        if _ignore_match(rel, pat[1:] if neg else pat):
            hit = not neg
    return hit


def node_ignored(root, sf: str | None, patterns: list[str]) -> bool:
    """Узел из файла под игнором? source_file в graph.json относительный (или абсолютный внутри
    корня). Узлы без файла (концепты, внешние пакеты) не трогаем."""
    if not sf:
        return False
    from .extractors import automation
    rel = os.path.relpath(sf, root) if os.path.isabs(sf) else sf
    normalized = "/" + rel.replace("\\", "/").casefold()
    if ("/.scratch/" in normalized or "/.opencode/tasks/" in normalized
            or (automation(rel) and os.getenv("GRAFIT_AUTOMATION") != "1")):
        return True
    return not rel.startswith("..") and is_ignored(rel, patterns)


def is_graph_code(rel: str, patterns: list[str]) -> bool:
    """Попадает ли файл в КОДОВУЮ часть графа (расширение кода и не в .graphifyignore)."""
    from .extractors import language
    return (not rel.startswith("graphify-out/") and not is_sensitive(rel)
            and (Path(rel).suffix in CODE_EXTENSIONS or language(rel) not in (None, "Markdown"))
            and not node_ignored(".", rel, patterns))


def changed_since(root, commit: str) -> list[str] | None:
    """Коммиты, индекс, сохранённые правки и новые файлы. NUL сохраняет пробелы и кириллицу."""
    from .sources import git_paths
    try:
        changed = git_paths(root, "diff", "--name-only", "--relative", "--no-renames",
                            "-z", commit, "--")
        added = git_paths(root, "ls-files", "-z", "--others", "--exclude-standard")
    except (OSError, subprocess.SubprocessError):
        return None
    return sorted(p for p in set(changed).union(added)
                  if not p.startswith("graphify-out/") and not is_sensitive(p))


def graph_freshness(name: str, live_root=None) -> dict:
    """Насколько граф name отстал от текущего git-состояния рабочего дерева.

    Состояния: fresh | dirty | behind | diverged | unknown. live_root — дерево, с
    которым сравниваем (cwd-проект для MCP; meta.root как fallback для CLI).
    Плюс changed — все файлы, изменённые после сборки (для метки у узлов), и code_changed —
    только файлы кода графа: по ним решаем, устарел ли граф (доки/прочее его не меняют).
    """
    from . import sources
    meta = load_meta().get(name)
    if not meta:
        return {"state": "unknown", "reason": "no_meta", "graph": {}}
    root = Path(live_root) if live_root else Path(meta.get("root") or project_root())
    baseline = sources.manifest(name, meta)
    if meta.get("source_sha") and baseline is None:
        return {"state": "unknown", "reason": "missing_manifest", "graph": meta}
    live = git_info(root)
    gc = meta.get("commit")
    if not baseline and not gc:
        return {"state": "unknown", "reason": "no_meta", "graph": meta}
    if not root.is_dir() or (not baseline and not live):
        return {"state": "unknown", "reason": "not_git", "graph": meta, "live": None}
    changed = changed_since(root, gc) if live and gc else None
    pats = load_ignore_patterns(root)
    if baseline:
        extra = sources.delta(root, pats, baseline, changed)
        docs = [p for p in changed or [] if not is_graph_code(p, pats)]
        extra["changed"] = sorted(docs + extra["code_changed"])
    else:
        extra = {"changed": changed,
                 "code_changed": None if changed is None else [p for p in changed if is_graph_code(p, pats)]}
    if not live or not gc or live["commit"] == gc:
        dirty = bool(extra["code_changed"] or (live and live["dirty"]))
        return {"state": "dirty" if dirty else "fresh", "snapshot_only": not (live and gc),
                "behind": 0, "graph": meta, "live": live, **extra}
    anc = subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", gc, "HEAD"],
                         capture_output=True).returncode == 0
    if not anc:
        return {"state": "diverged", "graph": meta, "live": live, **extra}
    n = subprocess.run(["git", "-C", str(root), "rev-list", "--count", f"{gc}..HEAD"],
                       capture_output=True, text=True).stdout.strip()
    try:
        behind = int(n)
    except ValueError:
        behind = None
    return {"state": "behind", "behind": behind, "graph": meta, "live": live, **extra}


def is_stale(f: dict, min_commits: int = 1) -> bool:
    """Граф надо обновить: после сборки изменён КОД графа (или его не сравнить — история
    разошлась/коммит недоступен). Коммиты только с доками устареванием не считаются."""
    st = f.get("state")
    if f.get("reason") == "missing_manifest":
        return True
    if st in ("fresh", "unknown"):
        return False
    code = f.get("code_changed")
    if code is None:
        return st == "diverged" or (f.get("behind") or 0) >= min_commits
    if not code:
        return False
    return st in ("dirty", "diverged") or (f.get("behind") or 0) >= min_commits


def _files_brief(files: list[str], limit: int = 8) -> str:
    head = ", ".join(files[:limit])
    return head + (f" … и ещё {len(files) - limit}" if len(files) > limit else "")


# Порог «сильно отстал» — только тогда шапка звучит тревогой; небольшое отставание (пара
# коммитов, десяток файлов) для большей части кода не мешает: помечаем изменённые файлы.
ALARM_FILES = int(os.environ.get("GRAFIT_STALE_ALARM_FILES", "30"))
ALARM_COMMITS = int(os.environ.get("GRAFIT_STALE_ALARM_COMMITS", "50"))


def freshness_line(name: str, live_root=None, f: dict | None = None) -> str:
    """Шапка свежести для каждого ответа инструментов. Мягкая: называет файлы кода, изменённые
    после сборки (узлы из них помечены — их перепроверь), остальное актуально. Тревога и
    совет `grafit refresh` — только при большом отставании."""
    f = f or graph_freshness(name, live_root)
    st = f["state"]
    short = (f.get("graph") or {}).get("short") or "?"
    if f.get("snapshot_only"):
        short = (f["graph"].get("source_sha") or "?")[:8]
    if st == "fresh":
        return f"граф @ {short} · свежий"
    if st == "unknown":
        if f.get("reason") == "missing_manifest":
            return "снимок файлов графа недоступен — обнови: `grafit refresh`"
        if f.get("reason") == "not_git":
            return f"граф @ {short} (вне git — свежесть не отслеживается)"
        return "граф без метки свежести (залит старой версией — обнови: `grafit refresh`)"
    behind = f.get("behind")
    where = {"dirty": "изменения на диске" if f.get("change_sha") else "есть незакоммиченные правки",
             "behind": f"HEAD +{behind if behind is not None else '?'} коммит(ов)",
             "diverged": "другая ветка/история"}[st]
    code = f.get("code_changed")
    if code is None:
        return (f"граф @ {short} · {where} · список изменений недоступен — при сомнении сверяй "
                f"с файлом; обновить: `grafit refresh`")
    if not code:
        return f"граф @ {short} · {where}, код не менялся после сборки — выдача актуальна"
    big = len(code) > ALARM_FILES or (behind or 0) > ALARM_COMMITS
    if big:
        return (f"⚠ граф @ {short} сильно отстал · {where} · изменено файлов кода: {len(code)} "
                f"({_files_brief(code, 5)}). Узлы из них помечены «изменён после сборки»; "
                f"результаты из неизменённых файлов надёжны. Обновить: `grafit refresh`")
    return (f"граф @ {short} · {where} · изменены после сборки ({len(code)}): "
            f"{_files_brief(code)} — узлы из них помечены, их перепроверь; остальное актуально")


def freshness_report(name: str, live_root=None) -> str:
    """Многострочный отчёт свежести для `grafit status` / grafit_status."""
    f = graph_freshness(name, live_root)
    m = f.get("graph") or {}
    head = (f"граф '{name}'  ({m.get('model', '?')}, "
            f"{m.get('nodes', '?')} узлов / {m.get('edges', '?')} рёбер)")
    if not m:
        return head + "\n  нет метаданных сборки — обнови: grafit refresh"
    built = m.get("built_at", "?")
    short = m.get("short", "?")
    branch = m.get("branch", "?")
    base = f"на коммите {short} ({branch})" if m.get("commit") else "по файлам на диске"
    lines = [head, f"  построен:  {built}  {base}"]
    if m.get("source_sha"):
        lines.append(f"  снимок:    {m['source_sha'][:12]} · файлов кода: {m.get('source_count', '?')}")
    if f.get("reason") == "missing_manifest":
        return "\n".join(lines + ["  снимок файлов недоступен — обнови: grafit refresh"])
    if m.get("dirty_at_build"):
        lines.append("  при сборке были незакоммиченные правки")
    live = f.get("live") or {}
    st = f["state"]
    ls, lb = live.get("short", "?"), live.get("branch", "?")
    if f.get("snapshot_only"):
        lines.append("  сейчас:    сравнение по хешам файлов, без git")
    elif st == "fresh":
        lines.append(f"  сейчас:    HEAD = {short} · совпадает, дерево чистое")
    elif st == "dirty":
        lines.append(f"  сейчас:    HEAD = {short} · есть изменения на диске")
    elif st == "behind":
        warn = " · дерево грязное" if live.get("dirty") else ""
        lines.append(f"  сейчас:    HEAD = {ls} ({lb}) · +{f.get('behind')} коммита(ов){warn}")
    elif st == "diverged":
        lines.append(f"  сейчас:    HEAD = {ls} · не потомок коммита сборки (ребейз/смена ветки)")
    else:
        lines.append("  сейчас:    вне git — свежесть не отслеживается")
        return "\n".join(lines)
    code, changed = f.get("code_changed"), f.get("changed")
    if changed:
        lines.append(f"  изменено:  файлов {len(changed)}, из них кода графа {len(code or [])}"
                     + (f": {_files_brief(code)}" if code else ""))
    if st == "fresh":
        lines.append("  вывод:     граф свежий ✓")
    elif not is_stale(f):
        lines.append("  вывод:     код не менялся — граф актуален ✓")
    else:
        lines.append("  вывод:     граф отстал по коду — обнови: grafit refresh "
                     "(результаты из неизменённых файлов надёжны)")
    return "\n".join(lines)


def embed_url() -> str | None:
    """URL общего сервиса эмбеддингов: env GRAFIT_EMBED_URL приоритетнее config.json."""
    from . import offline
    url = os.environ.get("GRAFIT_EMBED_URL") or (load_config() or {}).get("embed_url")
    return offline.service_url(url.rstrip("/")) if url else None


class RemoteEmbedder:
    """Клиент grafit-embed: тот же интерфейс .embed(texts), что у fastembed.TextEmbedding.

    Векторы считает общий контейнер (модель в RAM один раз). urllib — без лишних
    клиентских зависимостей. Возвращает numpy-массивы (нужен .tolist() в search).
    """

    def __init__(self, url: str, model: str, timeout: float = 300.0, *, version=None):
        self.url = url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.version = version

    def embed(self, texts, batch_size: int = 64, parallel=None, *, priority="background", **_):
        """Индексация по умолчанию фоновая. Поиск передаёт priority='interactive'."""
        import json as _json
        import urllib.request

        import numpy as np
        from . import deadline, offline, telemetry
        from urllib.error import HTTPError, URLError
        texts = list(texts)
        for i in range(0, len(texts), batch_size):
            chunk = texts[i:i + batch_size]
            timeout = min(self.timeout, deadline.remaining() or self.timeout)
            payload = _json.dumps({"texts": chunk, "batch_size": batch_size, "priority": priority,
                                   "timeout_ms": max(1, int(timeout * 1000))}).encode("utf-8")
            req = urllib.request.Request(
                self.url + "/embed", data=payload,
                headers={"Content-Type": "application/json"})
            try:
                with telemetry.phase("embed"), offline.open_http(req, timeout=timeout) as r:
                    data = _json.loads(r.read())
                    if data.get("queue_ms"):
                        telemetry.add_ms("queue", data["queue_ms"])
            except HTTPError as exc:
                if exc.code in (408, 504):
                    raise TimeoutError("Истёк бюджет сервиса эмбеддингов") from exc
                raise
            except URLError as exc:
                if isinstance(exc.reason, TimeoutError):
                    raise TimeoutError("Таймаут подключения к сервису эмбеддингов") from exc
                raise
            if (data.get("model", self.model) != self.model or
                    (self.version and data.get("fastembed", self.version) != self.version)):
                raise RuntimeError("Сервис сменил модель или версию fastembed во время запроса")
            if len(data["embeddings"]) != len(chunk):
                raise RuntimeError("Неполный ответ сервиса эмбеддингов")
            for v in data["embeddings"]:
                yield np.asarray(v, dtype="float32")


def _probe_embed(url: str, timeout: float = 3.0) -> dict | None:
    """GET /health общего сервиса. None, если недоступен."""
    import json as _json
    from . import deadline, offline
    timeout = min(timeout, deadline.remaining() or timeout)
    try:
        with offline.open_http(url.rstrip("/") + "/health", timeout=timeout) as r:
            return _json.loads(r.read())
    except Exception:
        return None


def fastembed_version() -> str | None:
    try:
        import fastembed
        return getattr(fastembed, "__version__", None)
    except Exception:
        return None


def make_embedder(model_name: str, threads: int = 4):
    """Общий сервис эмбеддингов, если он сконфигурирован и совместим; иначе локальный fastembed.

    Безопасность векторов: remote используется ТОЛЬКО если совпадают и модель, и версия
    fastembed (вектора зависят от реализации — напр. CLS↔mean pooling между версиями).
    Эталон версии — config['fastembed'] (версия, на которой собран индекс). При
    недоступности/несовпадении честно предупреждаем и грузим модель локально.
    """
    url = embed_url()
    if url:
        health = _probe_embed(url)
        cfg = load_config() or {}
        want_fe = cfg.get("fastembed")
        if health is None:
            from . import deadline, telemetry
            telemetry.degrade("unavailable")
            if deadline.remaining() is not None:
                raise ConnectionError("grafit-embed недоступен, локальная загрузка вне бюджета")
            log(f"⚠ grafit-embed {url} недоступен — гружу модель локально "
                  f"(подними сервис: `grafit up`)")
        elif health.get("model") != model_name:
            log(f"⚠ grafit-embed отдаёт модель '{health.get('model')}', а нужна "
                  f"'{model_name}' — векторы бы не сошлись; гружу локально")
        elif want_fe and health.get("fastembed") and health["fastembed"] != want_fe:
            log(f"⚠ grafit-embed на fastembed {health['fastembed']}, индекс собран на "
                  f"{want_fe} — вектора не сойдутся; гружу локально (или перезалей `--no-cache`)")
        else:
            return RemoteEmbedder(url, model_name, version=health.get("fastembed") or want_fe)
    from fastembed import TextEmbedding
    from . import offline
    return TextEmbedding(model_name=model_name, threads=threads, **offline.model_kwargs())


def pick_model() -> str:
    from . import offline
    if prepared := offline.prepared_model():
        return prepared
    from fastembed import TextEmbedding
    supported = {m["model"] for m in TextEmbedding.list_supported_models()}
    for name in PREFERRED:
        if name in supported:
            return name
    for m in TextEmbedding.list_supported_models():
        if "multilingual" in m["model"].lower():
            return m["model"]
    return next(iter(supported))


def connect(host: str, port: int):
    from . import offline
    offline.require_local(host)
    from falkordb import FalkorDB
    from . import deadline
    timeout = deadline.remaining()
    if timeout is not None:
        return FalkorDB(host=host, port=port, socket_timeout=timeout, socket_connect_timeout=timeout)
    return FalkorDB(host=host, port=port)


def vector_rows(graph, query: str, params: dict) -> list:
    """ANN может потерять привязку атрибута после смены схемы. Не меняем индекс
    из читающего запроса: считаем те же расстояния по существующим векторам."""
    from redis import ResponseError
    from . import deadline, telemetry
    with telemetry.phase("db"):
        try:
            left = deadline.remaining()
            if left is not None and hasattr(graph, "ro_query"):
                return graph.ro_query(query, params=params, timeout=max(1, int(left * 1000))).result_set
            return graph.query(query, params=params).result_set
        except ResponseError as exc:
            if "timed out" in str(exc).lower():
                raise TimeoutError("Таймаут поиска в графе") from exc
            if "undefined attribute" not in str(exc).lower():
                raise
        telemetry.degrade("fallback")
        columns = query.partition(" RETURN ")[2]
        count = params["cand"] if "cand" in params else params["k"]
        exact = ("MATCH (node:Entity) WHERE node.embedding IS NOT NULL "
                 "WITH node, vec.cosineDistance(node.embedding, vecf32($q)) AS score "
                 f"ORDER BY score, node.id LIMIT {int(count)} RETURN {columns}")
        timeout = max(1, int(min(5, deadline.remaining() or 5) * 1000))
        rows = graph.ro_query(exact, params={"q": params["q"]}, timeout=timeout).result_set
        if not rows:
            raise RuntimeError("Нет векторов в графе. Проверь grafit doctor и перезагрузи граф.")
        return rows


# FalkorDB обрезает ответ до RESULTSET_SIZE строк (по умолчанию 10000) молча: запрос «все
# узлы графа» на bi (26 тыс.) отдавал 10000, и глобальный скан дублей видел треть проекта.
PAGE = 5000


def query_all(graph, cypher: str, order: str, params: dict | None = None) -> list:
    """Все строки запроса постранично (ORDER BY order SKIP/LIMIT) — без обрезки RESULTSET_SIZE.
    cypher заканчивается на RETURN …; order — выражение стабильного порядка (обычно id узла)."""
    out, skip = [], 0
    while True:
        part = graph.query(f"{cypher} ORDER BY {order} SKIP $__skip LIMIT $__lim",
                           params={**(params or {}), "__skip": skip, "__lim": PAGE}).result_set
        out.extend(part)
        if len(part) < PAGE:
            return out
        skip += PAGE


def list_graphs(host: str, port: int) -> list[str]:
    db = connect(host, port)
    try:
        return db.connection.execute_command("GRAPH.LIST")
    except Exception:
        return list(load_registry().keys())


def is_sensitive(sf: str) -> bool:
    parts = (sf or "").lower().replace("\\", "/").split("/")
    return (any(p in {"..", ".git", ".ssh", ".gnupg", ".aws", ".sonarqube", "secrets",
                      "id_rsa", "id_ed25519", "credentials", ".npmrc", ".netrc"}
                or p.startswith((".env", ".secrets", "secrets.", "credentials.")) for p in parts)
            or parts[-1].endswith((".key", ".pem", ".pfx", ".p12", ".env"))
            or "/server/data/" in f"/{'/'.join(parts)}/")


def source_path(root, sf: str) -> Path | None:
    """Путь внутри рабочего дерева, без ссылок, служебных хранилищ и секретов."""
    if not sf or "\0" in sf:
        return None
    base = Path(root or ".").absolute()
    path = base / sf
    try:
        rel = path.relative_to(base)
    except ValueError:
        return None
    if is_sensitive(rel.as_posix()):
        return None
    try:
        return path if path.resolve() == path else None
    except (OSError, RuntimeError, ValueError):
        return None


def read_snippet(root, source_file, loc, window=12, max_chars=500, cache=None) -> str:
    """Сниппет исходника вокруг source_location ('L18' или 'L18-L30'). Кэш по файлу."""
    if not source_file or not loc:
        return ""
    nums = re.findall(r"\d+", str(loc))
    if not nums:
        return ""
    start = int(nums[0])
    end = int(nums[1]) if len(nums) > 1 else None
    lines = _file_lines(root, source_file, cache)
    if not lines:
        return ""
    b = max(0, start - 1)
    e = min(len(lines), end if end else b + window)
    e = max(e, b + 1)
    return "\n".join(lines[b:e]).strip()[:max_chars]


def _file_lines(root, source_file, cache=None):
    """Строки файла с кэшем по пути (тот же ключ str(p), что у read_snippet — общий cache)."""
    key = str(Path(root or ".") / source_file)
    if cache is None:
        cache = {}
    if key not in cache:
        p = source_path(root, source_file)
        try:
            cache[key] = (p.read_text(encoding="utf-8", errors="ignore").splitlines()
                          if p and p.is_file() else None)
        except OSError:
            cache[key] = None
    return cache[key]


_DOC_LINE = re.compile(r"^\s*(///|//|/\*\*?|\*/|\*|#)")
_DOC_STRIP = re.compile(r"^\s*(///?|/\*\*?|\*/?|#)+|\*/\s*$")


def read_leading_comments(root, source_file, loc, cache=None, max_scan=15, max_chars=300) -> str:
    """Блок doc-комментария НЕПОСРЕДСТВЕННО над объявлением (source_location).

    read_snippet читает тело ВНИЗ от объявления, поэтому doc-комментарии над сигнатурой
    (C# ///, JS/TS /**, ведущие //) в эмбеддинг не попадают. Здесь собираем их, пропуская
    атрибуты/декораторы ([..] / @..) и пустые строки между комментарием и объявлением,
    чистим маркеры комментов и XML-теги (<summary> и т.п.) — остаётся осмысленный текст."""
    if not source_file or not loc:
        return ""
    nums = re.findall(r"\d+", str(loc))
    if not nums:
        return ""
    lines = _file_lines(root, source_file, cache)
    if not lines:
        return ""
    i = min(int(nums[0]) - 2, len(lines) - 1)  # строка НАД объявлением; stale loc может быть за EOF
    out, scanned = [], 0
    while i >= 0 and scanned < max_scan:
        s = lines[i].strip()
        scanned += 1
        if not s:                                            # пустая — продолжаем вверх
            i -= 1; continue
        if s.startswith(("[", "@")) or s in ("]", ")", "{"):  # атрибут/декоратор — пропускаем
            i -= 1; continue
        if _DOC_LINE.match(s) or s.endswith("*/"):           # строка-комментарий — собираем
            out.append(s); i -= 1; continue
        break                                                # реальный код — стоп
    if not out:
        return ""
    out.reverse()
    cleaned = []
    for s in out:
        s = _DOC_STRIP.sub("", s)
        s = re.sub(r"</?[a-zA-Z][^>]*>", " ", s)             # XML doc-теги <summary>/<param>…
        s = re.sub(r"\s+", " ", s).strip()
        s = re.sub(r"^[\-=*_~\s]+|[\-=*_~\s]+$", "", s)      # разделители «--- ... ---»
        if len(s) >= 3:
            cleaned.append(s)
    return " ".join(cleaned)[:max_chars]


# Парсер CYPHER-заголовка FalkorDB отвергает строковые параметры с сырыми
# управляющими байтами (NUL, прочие C0 кроме \t\n\r, DEL, C1) — запрос падает с
# «Failed to parse query parameter». Такие байты попадают из исходников (например
# регэксп `/[\x00-\x1f\x7f]/`, записанный буквальными control-символами). Семантики
# они не несут, поэтому вычищаем их из любой строки до отправки в граф/эмбеддер.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def strip_control(s):
    """Убрать управляющие символы (кроме \\t\\n\\r), ломающие парсер параметров FalkorDB."""
    if not isinstance(s, str):
        return s
    return _CONTROL_RE.sub("", s)


# --- кэш эмбеддингов (инкрементальная заливка) ---
# Ключ = sha1(модель + '\0' + текст узла). Один вектор на уникальный текст;
# перезаливка считает только новые/изменённые узлы.

def text_hash(model: str, text: str) -> str:
    return hashlib.sha1(f"{model}\x00{text}".encode("utf-8")).hexdigest()


# Бэкенд кэша — Redis-hash в том же FalkorDB (key `grafit:emb:<model>`, field=text_hash,
# value=сырые float32-байты). Преимущества против прежнего общего `<model>.npz`:
#   • запись по полю (HSET) атомарна — параллельные `grafit load` дописывают свои
#     вектора, не затирая чужие (раньше целиковый np.savez давал last-writer-wins + рваный файл);
#   • кросс-процессный (все агенты видят один кэш), переживает рестарт (volume FalkorDB /data).
# ВАЖНО: falkordb.FalkorDB.connection создаётся с decode_responses=True и испортил бы
# бинарь — поэтому держим ОТДЕЛЬНЫЙ redis-клиент с decode_responses=False к тому же порту.

def _emb_key(model: str) -> str:
    return f"grafit:emb:{sanitize(model)}"


def emb_redis(host: str, port: int):
    """Бинарный redis-клиент к тому же FalkorDB (None при недоступности — кэш просто off)."""
    from . import offline
    offline.require_local(host)
    try:
        import redis
        c = redis.Redis(host=host, port=port, decode_responses=False)
        c.ping()
        return c
    except Exception:
        return None


def emb_cache_get(conn, model: str, hashes: list) -> dict:
    """hash -> np.float32-вектор для присутствующих ключей. {} при недоступности."""
    if conn is None or not hashes:
        return {}
    import numpy as np
    uniq = list(dict.fromkeys(hashes))   # без дублей в HMGET
    try:
        vals = conn.hmget(_emb_key(model), uniq)
    except Exception:
        return {}
    out = {}
    for h, v in zip(uniq, vals):
        if v:
            out[h] = np.frombuffer(v, dtype="float32")
    return out


def emb_cache_put(conn, model: str, mapping: dict) -> None:
    """Дописать новые вектора (HSET по полю — атомарно, без wipe)."""
    if conn is None or not mapping:
        return
    import numpy as np
    payload = {h: np.asarray(v, dtype="float32").tobytes() for h, v in mapping.items()}
    try:
        conn.hset(_emb_key(model), mapping=payload)
    except Exception:
        pass


# Генерик/шумовые узлы из AST (типы, дженерик-параметры, xUnit-атрибуты, примитивы).
GENERIC_LABELS = {
    "task", "cancellationtoken", "fact", "theory", "inlinedata", "memberdata",
    "guid", "string", "int", "bool", "void", "object", "var", "double", "long",
    "float", "decimal", "byte", "char", "datetime", "datetimeoffset", "timespan",
    "func", "action", "predicate", "ienumerable", "list", "ilist", "dictionary",
    "idictionary", "icollection", "exception", "task<bool>", "task<guid>",
    "httpclient", "httpcontext", "httprequest", "httpresponse", "jsonserializeroptions",
    "imapper", "iconfiguration", "iserviceprovider", "irequest", "irequesthandler",
    "ivalidator", "abstractvalidator", "trequest", "tresponse", "tresult", "tkey",
    "tvalue", "tentity", "tcommand", "stringcomparison", "jsonelement", "jsondocument",
    "type", "nullable",
}


def is_generic(label: str | None) -> bool:
    """Шумовой/генерик-узел (тип, дженерик-параметр, примитив, xUnit-атрибут)?"""
    if not label:
        return True
    l = label.strip().lower().rstrip("()")
    if l in GENERIC_LABELS:
        return True
    raw = label.strip()
    if len(raw) <= 2 and raw.isalpha() and raw[0].isupper():  # дженерик-параметры T, K, TV
        return True
    return False


def is_test_path(sf: str | None) -> bool:
    """Узел из тестов? (Tests/, *.test.*, *.spec.*, *Tests.cs, e2e-tests)."""
    if not sf:
        return False
    s = sf.lower()
    if ".test." in s or ".spec." in s or s.endswith("tests.cs") or s.endswith("test.cs"):
        return True
    for p in s.split("/"):
        if p in ("tests", "test") or p.endswith("-tests") or p.endswith("-test") or p.endswith(".tests"):
            return True
    return False


# Структурные связи (извлечены из AST — высокое доверие) vs выводные (по смыслу/LLM).
DOTNET_RELATIONS = {"di_registers", "mediatr_send", "mediatr_handler", "ef_dbset",
                    "ef_entity", "ef_access", "ef_table", "ef_migration"}
STRUCTURAL_RELATIONS = DOTNET_RELATIONS | {
    "calls", "calls_ts", "calls_roslyn", "references", "method", "contains", "imports", "imports_from",
    "implements", "inherits", "defines", "re_exports",
}


def relation_kind(rel: str | None) -> str:
    """'structural' (AST, высокое доверие) или 'inferred' (выводная связь по смыслу)."""
    return "structural" if (rel or "").lower() in STRUCTURAL_RELATIONS else "inferred"


# Пути сгенерированного/несемантического кода для режима prod (#7).
_NONPROD_PARTS = ("migrations", "obj", "bin", "node_modules", "dist", "__generated__")


def is_service_path(sf: str | None) -> bool:
    """Служебный, не продуктовый код: каталог с точкой в пути — агентские конвейеры и хуки
    (.claude/, .opencode/, .autopilot/), черновики (.scratch/), CI (.github/). В kind=prod
    их узлы — фон: в поиске «есть ли уже такое» они перебивают продуктовый код по score."""
    return any(p.startswith(".") and p not in (".", "..") for p in (sf or "").split("/")[:-1])


# JS/TS выполняются на обеих сторонах. Учитываем границы пакетов монорепозитория.
_JS_EXT = {"ts", "js", "mjs", "cjs", "mts", "cts"}
_FRONT_EXT = _JS_EXT | {"tsx", "jsx", "vue", "svelte",
              "css", "scss", "sass", "less", "html"}
_BACK_EXT = {"cs", "py", "go", "java", "kt", "rb", "php", "rs", "scala",
             "ex", "exs", "c", "cc", "cpp", "h", "hpp", "swift"}
_FRONT_DIRS = {"frontend", "client", "web", "webapp", "ui"}
_BACK_DIRS = {"backend", "server", "api"}
_LAYERS: ContextVar[dict] = ContextVar("grafit_layers", default={})


def configure_layers(root, nodes) -> dict:
    """Подсказки пакетов: явный grafit.layer или зависимости только одной стороны."""
    layers = {}
    packages = {"package.json"}
    for sf in {n.get("source_file") or "" for n in nodes}:
        if sf.endswith("/package.json"):
            packages.add(sf)
        elif sf.endswith((".ts", ".js", ".mts", ".cts", ".mjs", ".cjs")):
            # graphify может не включить package.json в граф.
            packages.update((p / "package.json").as_posix() for p in Path(sf).parents)
    for sf in packages:
        p = source_path(root, sf)
        if not p or not p.is_file():
            continue
        try:
            pkg = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(pkg, dict):
            continue
        config = pkg.get("grafit")
        layer = config.get("layer") if isinstance(config, dict) else None
        deps = pkg.get("dependencies")
        deps = set(deps) if isinstance(deps, dict) else set()
        front = deps & {"react-dom", "vue", "@angular/core", "svelte", "preact"}
        back = deps & {"express", "fastify", "@nestjs/core", "koa", "hapi", "@hapi/hapi", "hono"}
        if layer not in ("frontend", "backend"):
            if bool(front) == bool(back):
                continue
            layer = "frontend" if front else "backend"
        layers[p.parent.relative_to(Path(root).absolute()).as_posix().lower()] = layer
    _LAYERS.set(layers)
    return layers


def use_layers(name: str) -> None:
    _LAYERS.set((load_meta().get(name) or {}).get("layers") or {})


def layer_of(sf: str | None) -> str | None:
    """frontend | backend | None — слой узла по пути исходника (для kind-фильтра)."""
    s = (sf or "").lower().replace("\\", "/").removeprefix("./")
    base = s.rsplit("/", 1)[-1]
    ext = base.rsplit(".", 1)[-1] if "." in base else ""
    if ext in _BACK_EXT:
        return "backend"
    if ext in _FRONT_EXT and ext not in _JS_EXT:
        return "frontend"
    parts = s.split("/")[:-1]
    layers = _LAYERS.get()
    if layers:
        for i in range(len(parts), 0, -1):
            layer = layers.get("/".join(parts[:i]))
            if layer:
                return layer
    for part in parts:
        if part in _FRONT_DIRS:
            return "frontend"
        if part in _BACK_DIRS:
            return "backend"
    return layers.get(".") or ("frontend" if ext in _JS_EXT else None)


AUTOMATION_HINT = ("Для обычного кода попробуй kind=code, для руководств — kind=docs, для всех узлов — kind=all. "
                   "Инструкции агентов и скрытый CI требуют GRAFIT_AUTOMATION=1 при индексации.")


def kind_matches(sf: str | None, ft: str | None, kind: str) -> bool:
    """Подходит ли узел под режим фильтра: all|code|tests|docs|prod|frontend|backend|automation."""
    if kind == "all":
        return True
    if kind in ("automation", "prod"):
        from .extractors import automation
        if automation(sf or ""):
            return kind == "automation"
        if kind == "automation":
            # Фильтр поиска шире опциональной индексации скрытых каталогов:
            # скрипты поставки остаются доступны также в prod и code.
            from .extractors import language
            path = (sf or "").lower().replace("\\", "/")
            name = path.rsplit("/", 1)[-1]
            return (language(path) in {"Bash", "PowerShell", "AWK", "jq", "Dockerfile", "systemd"}
                    or name in {"makefile", "jenkinsfile", "justfile"}
                    or (name.endswith((".yaml", ".yml")) and name.startswith(("compose.", "docker-compose.")))
                    # Корневой hooks/ — автоматизация, src/hooks/ — не признак скрипта.
                    or (ft == "code" and (path.removeprefix("./").startswith("hooks/")
                                          or any(p in {"scripts", "deploy", "ci", "automation"}
                                                 for p in path.split("/")[:-1]))))
    is_test = is_test_path(sf)
    if kind == "tests":
        return is_test
    if kind == "docs":
        return (ft or "") in ("document", "concept", "rationale")
    if kind == "code":
        return (ft or "") == "code" and not is_test
    if kind in ("frontend", "backend"):
        # слой = только код (не тесты/доки), по стороне исходника
        return (ft or "") == "code" and not is_test and layer_of(sf) == kind
    if kind == "prod":
        if (ft or "") != "code" or is_test:
            return False
        s = (sf or "").lower()
        if ".generated." in s or is_service_path(s):
            return False
        return not any(p in s.split("/") for p in _NONPROD_PARTS)
    return True


# --- UI-текст из frontend-исходников (надписи экранов для семантического поиска) ---
# JSX-текст между тегами, значения UI-атрибутов и многословные строковые литералы кладём
# в текст узла → «найди экран по надписи» работает (узлом графа сам текст не является).
# Тугие фильтры отсекают classNames, пути, идентификаторы. Только frontend-код.
_JSX_TEXT_RE = re.compile(r">\s*([^<>{}\n][^<>{}\n]*?)\s*<")
_UI_ATTR_RE = re.compile(
    r"""\b(?:placeholder|title|label|aria-label|alt|tooltip|heading|header|caption|"""
    r"""subtitle|description)\s*=\s*["']([^"'\n{}]{2,60})["']""", re.I)
_QUOTED_RE = re.compile(r"""["']([^"'\n]{3,60})["']""")
_CYR = re.compile(r"[А-Яа-яЁё]")


def _looks_code(s: str) -> bool:
    return bool(re.search(r"[=;(){}\[\]<>]|=>|&&|\|\||\$\{", s))


# tailwind/className-токен: начинается с буквы/цифры/!, дальше только css-символы (вкл. точку
# и слэш — `px-2.5`, `first:pt-0`, `!p-0`, `w-1/2`). Строка из ОДНИХ таких токенов = не UI-текст.
_CSS_TOKEN = re.compile(r"[!a-z0-9][a-z0-9:.\-/!]*")


def _is_ui_copy(s: str) -> bool:
    """Строковый литерал похож на человеческую UI-надпись (не className/путь/ключ/идентификатор)?"""
    s = s.strip()
    if not (3 <= len(s) <= 60) or not re.search(r"[^\W\d_]", s):
        return False
    if s[0] in "./@#$%&" or any(ch in s for ch in ("/", "\\", "_")):
        return False
    if _looks_code(s):
        return False
    toks = s.split()
    if toks and all(_CSS_TOKEN.fullmatch(t) for t in toks):           # className
        return False
    if " " not in s and (re.search(r"[.:]", s) or re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", s)):
        return False  # i18n-ключ (menu:changePassword, pagination.pageOf) / одиночный идентификатор
    return True


def _jsx_ok(s: str) -> bool:
    s = s.strip()
    if not (2 <= len(s) <= 60) or not re.search(r"[^\W\d_]", s):
        return False
    if _looks_code(s) or s.split(" ", 1)[0] in ("import", "export", "const", "return", "function"):
        return False
    if " " not in s and (re.search(r"[.:_/]", s)
                         or (not _CYR.search(s) and re.search(r"[a-z][A-Z]|[A-Z]{3,}", s))):
        return False  # ключ/путь или camelCase/UPPER идентификатор без пробела — вероятно код
    return True


def extract_ui_text(root, sf, loc, cache=None, max_chars=240) -> str:
    """Значимые надписи из тела frontend-узла (JSX-текст + UI-атрибуты + многословные литералы)."""
    if layer_of(sf) != "frontend" or is_test_path(sf) or not loc:
        return ""
    nums = re.findall(r"\d+", str(loc))
    if not nums:
        return ""
    p = (Path(root) / sf) if root else Path(sf)
    key = str(p)
    if cache is None:
        cache = {}
    if key not in cache:
        try:
            cache[key] = p.read_text(encoding="utf-8", errors="ignore").splitlines()
        except Exception:
            cache[key] = None
    lines = cache[key]
    if not lines:
        return ""
    start = int(nums[0])
    end = int(nums[1]) if len(nums) > 1 else start + 80
    body = "\n".join(lines[max(0, start - 1):min(len(lines), end)])
    out, seen, total = [], set(), 0

    def add(s):
        nonlocal total
        s = s.strip()
        k = s.lower()
        if s and k not in seen:
            seen.add(k); out.append(s); total += len(s)

    for m in _JSX_TEXT_RE.finditer(body):
        if total >= max_chars:
            break
        if _jsx_ok(m.group(1)):
            add(m.group(1))
    for m in _UI_ATTR_RE.finditer(body):
        if total >= max_chars:
            break
        add(m.group(1))
    for m in _QUOTED_RE.finditer(body):
        if total >= max_chars:
            break
        if _is_ui_copy(m.group(1)):
            add(m.group(1))
    return " | ".join(out)


def node_texts(n: dict, comm_labels: dict, root=None, cache=None, snippets=True) -> tuple[str, str]:
    """(текст для выдачи/full-text С меткой сообщества, текст для эмбеддинга/кэша БЕЗ неё).

    Порядок: label → сниппет → путь → сообщество → тип. label+сниппет первыми,
    чтобы при обрезке по лимиту токенов не терялось имя символа + сигнатура.
    Метку сообщества graphify регенерирует при каждой пересборке (недетерминированная
    кластеризация) — в ключе кэша эмбеддингов она инвалидировала бы его целиком.
    Сниппет/доки/UI-текст читаются ОДИН раз на узел."""
    parts = [n.get("label", "")]
    if snippets and n.get("summary"):
        parts.append(n["summary"])
    if snippets and not n.get("no_snippet"):
        sf, loc = n.get("source_file"), n.get("source_location")
        parts.append(read_snippet(root, sf, loc, cache=cache))
        parts.append(read_leading_comments(root, sf, loc, cache=cache))
        parts.append(extract_ui_text(root, sf, loc, cache=cache))
    sf = n.get("source_file") or ""
    if sf:
        parts.append(sf.replace("/", " ").replace(".", " "))
    tail = [n["file_type"]] if n.get("file_type") else []
    if n.get("embedded_language"):
        tail.append(n["embedded_language"])
    cl = comm_labels.get(str(n.get("community")))
    join = lambda ps: strip_control(" | ".join(p for p in ps if p))
    return join(parts + ([cl] if cl else []) + tail), join(parts + tail)


def synthetic_node(nid: str) -> bool:
    return nid.startswith(("sql:", "frontend:", "safe:")) or (nid.startswith("embedded:") and ":sql:" in nid.lower())


def node_text(n: dict, comm_labels: dict, root=None, cache=None, snippets=True,
              include_community=True) -> str:
    full, bare = node_texts(n, comm_labels, root=root, cache=cache, snippets=snippets)
    return full if include_community else bare
