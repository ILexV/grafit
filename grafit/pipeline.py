"""Управление загрузчиками одного GRAFIT_HOME. Прогресс не содержит путей и кода."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import time

from . import common

_DEFAULTS = {"jobs": 2, "cpu": 0, "ram_mb": 0}
_TERMINAL = {"completed", "skipped", "failed", "interrupted"}


def limits(**changes) -> dict:
    """Настройки следующего прохода. Пауза, напротив, применяется к уже идущим."""
    path = common.HOME / "index-limits.json"
    if changes:
        with common.metadata_lock():
            values = limits()
            for key, n in changes.items():
                if key not in _DEFAULTS or type(n) is not int or n < 0:
                    raise ValueError("лимиты должны быть неотрицательными целыми числами")
                if key == "jobs" and not 1 <= n <= 32:
                    raise ValueError("--jobs: от 1 до 32")
                values[key] = n
            common.atomic_json(path, values)
            return values
    return {**_DEFAULTS, **json.loads(path.read_bytes())} if path.exists() else _DEFAULTS.copy()


def is_paused() -> bool:
    return (common.HOME / "index.paused").exists()


def set_paused(paused: bool) -> None:
    path = common.HOME / "index.paused"
    if paused:
        common.atomic_json(path, {"paused": True})
    else:
        path.unlink(missing_ok=True)


def _running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def progress() -> list[dict]:
    rows = []
    for path in sorted((common.HOME / "index-progress").glob("*.json")):
        try:
            if path.is_symlink():
                continue
            row = json.loads(path.read_bytes())
            if not isinstance(row, dict):
                continue
            pid = row.pop("pid")
            if row["state"] not in _TERMINAL and not _running(pid):
                row.update(state="interrupted", speed=0, eta=None)
            rows.append(row)
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            continue  # отчёт другого проекта не должен пропасть из-за повреждённого файла
    return rows


class Job:
    """Скорость и ETA относятся к текущему этапу, без пауз и уже готовых записей."""

    def __init__(self, name: str, policy: dict):
        self.name = name
        self.cpu = policy["cpu"]
        self.path = common.HOME / "index-progress" / (common.sanitize(name) + ".json")
        self.stage = "preparing"
        self.done = self.total = self.initial = 0
        self.started = self.last = self.logged = time.monotonic()
        self.resumed = self.reused_files = self.migrated = 0

    def _emit(self, state: str) -> None:
        now = self.last = time.monotonic()
        elapsed = now - self.started
        rate = (self.done - self.initial) / elapsed if elapsed > 0 else 0
        if state in ("paused", "failed", "interrupted"):
            rate = 0
        complete = state in ("completed", "skipped")
        eta = 0 if complete else round((self.total - self.done) / rate, 1) if rate else None
        percent = 100 if complete else round(100 * self.done / self.total, 1) if self.total else 0
        common.atomic_json(self.path, dict(project=self.name, pid=os.getpid(), state=state,
            stage=self.stage, done=self.done, total=self.total, percent=percent,
            speed=round(rate, 3), eta=eta, updated=time.time(), resumed=self.resumed,
            reused_files=self.reused_files, migrated=self.migrated), compact=True)
        if self.total and now - self.logged >= 10 and state == self.stage:
            self.logged = now
            left = f"{eta:g} с" if eta is not None else "—"
            common.log(f"[{self.name}] {state}: {percent:g}% ({self.done}/{self.total}), "
                       f"{rate:.1f}/с, осталось {left}")

    def begin(self, stage: str, total: int = 0, done: int = 0) -> None:
        self.stage, self.total = stage, total
        self.done = self.initial = done
        self.started = time.monotonic()
        self.advance(done, force=True)

    def advance(self, done: int, *, force=False) -> None:
        self.done = done
        if is_paused():
            start = time.monotonic()
            self._emit("paused")
            while is_paused():
                time.sleep(0.25)
            self.started += time.monotonic() - start
            force = True
        if force or done == self.total or time.monotonic() - self.last >= 0.25:
            self._emit(self.stage)


@contextmanager
def _resources(policy: dict):
    """Загрузчик — отдельный процесс. Дочерние graphify/компиляторы наследуют лимиты."""
    cpu, ram = policy["cpu"], policy["ram_mb"]
    affinity = previous = None
    env = {}
    try:
        if cpu:
            if hasattr(os, "sched_getaffinity"):
                affinity = os.sched_getaffinity(0)
                os.sched_setaffinity(0, sorted(affinity)[:cpu])
            for key in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "RAYON_NUM_THREADS"):
                env[key] = os.environ.get(key)
                os.environ[key] = str(cpu)
        if ram:
            import resource
            soft, hard = resource.getrlimit(resource.RLIMIT_AS)
            cap = ram << 20
            if soft == resource.RLIM_INFINITY or cap < soft:
                statm = Path("/proc/self/statm")
                if statm.exists() and int(statm.read_text().split()[0]) * os.sysconf("SC_PAGE_SIZE") >= cap:
                    raise RuntimeError("--ram-mb меньше уже занятой виртуальной памяти загрузчика")
                resource.setrlimit(resource.RLIMIT_AS, (cap, hard))
                previous = soft, hard
        yield
    finally:
        if previous is not None:
            resource.setrlimit(resource.RLIMIT_AS, previous)
        if affinity is not None:
            os.sched_setaffinity(0, affinity)
        for key, value in env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextmanager
def job(name: str):
    policy = limits()
    current = Job(name, policy)
    current.begin("preparing")
    try:
        with _resources(policy):
            yield current
    except BaseException as exc:
        current._emit("interrupted" if isinstance(exc, KeyboardInterrupt) else "failed")
        raise
    else:
        current._emit("skipped" if current.stage == "skipped" else "completed")


def _command(args):
    changes = {key: getattr(args, key) for key in _DEFAULTS if getattr(args, key) is not None}
    if changes and args.action != "limits":
        raise SystemExit("параметры лимитов указываются после grafit indexing limits")
    try:
        policy = limits(**changes)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.action in ("pause", "resume"):
        set_paused(args.action == "pause")
    status = dict(paused=is_paused(), limits=policy, indexing=progress())
    if args.json:
        print(json.dumps(status, ensure_ascii=False))
        return
    print("Пауза" if status["paused"] else "Индексация разрешена", "·",
          f"проекты: {policy['jobs']}, CPU: {policy['cpu'] or 'авто'}, "
          f"память процесса, МиБ: {policy['ram_mb'] or 'авто'}")
    for row in status["indexing"]:
        eta = f"{row['eta']:g} с" if row["eta"] is not None else "—"
        print(f"{row['project']}: {row['state']} ({row['stage']}) {row['percent']}% "
              f"{row['done']}/{row['total']}, {row['speed']:g}/с, осталось {eta}"
              + (f", перенесено векторов: {row['migrated']}" if row.get("migrated") else ""))


def register(sub):
    p = sub.add_parser("indexing", help="прогресс, пауза и лимиты индексации")
    p.add_argument("action", choices=("status", "pause", "resume", "limits"), nargs="?", default="status")
    p.add_argument("--jobs", type=int, help="параллельная подготовка проектов в refresh --all-stale (1–32)")
    p.add_argument("--cpu", type=int, help="потоки и, на Linux, доступные ядра CPU (0 — без ограничения)")
    p.add_argument("--ram-mb", type=int,
                   help="лимит адресного пространства каждого процесса, МиБ (RLIMIT_AS, 0 — без ограничения)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=_command)
