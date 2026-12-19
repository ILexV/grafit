"""Live MCP versions. Only doctor inspects other processes; tool calls stat one file."""
from __future__ import annotations

from contextlib import contextmanager, suppress
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import stat

from . import __file__ as _package_file, __version__, common

try:
    import psutil
except ImportError:  # doctor also diagnoses missing dependencies.
    psutil = None

_INIT = Path(_package_file)
_RELEASE = r'[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}'
_PYTHON = re.compile(r'python(?:[0-9]+(?:\.[0-9]+)?)?(?:\.exe)?')
_RESTART = 'Перезапустите MCP-сервер Grafit в клиенте.'


@lru_cache(maxsize=1)
def _read_version(path, inode, mtime_ns, ctime_ns):
    # Read the same package that was imported, including editable installs. Never
    # import the replacement code into a running server or rely on old dist-info.
    with path.open(encoding='utf-8') as source:
        match = re.search(rf'''(?m)^__version__[ \t]*=[ \t]*(['"])({_RELEASE})\1[ \t]*$''', source.read(4096))
    return match[2] if match else None


def _disk():
    try:
        info = _INIT.lstat()
        if stat.S_ISREG(info.st_mode):
            return _read_version(_INIT, info.st_ino, info.st_mtime_ns, info.st_ctime_ns), info.st_mtime
    except (OSError, UnicodeError):
        pass  # The package may temporarily disappear during replacement.
    return None, None


def _older(loaded, disk):
    return loaded != disk and tuple(map(int, loaded.split('.'))) < tuple(map(int, disk.split('.')))


def warning() -> str | None:
    disk, _ = _disk()
    if disk and _older(__version__, disk):
        return f'Grafit MCP {__version__} устарел: на диске {disk}. {_RESTART}'
    return None


@contextmanager
def registered():
    """Advertise only the loaded release and process identity, never argv or cwd."""
    marker = None
    directory = common.HOME / 'mcp-runtime'
    if psutil is not None:
        with suppress(OSError, psutil.Error):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not directory.is_symlink():
                proc = psutil.Process()
                path = directory / f'{proc.pid}.json'
                common.atomic_json(path, {'created': proc.create_time(), 'version': __version__})
                marker = path
    try:
        yield
    finally:
        if marker:
            with suppress(OSError):
                marker.unlink(missing_ok=True)


def _registered_version(proc, path):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1024:
            return None
        record = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if isinstance(record, dict) and record.get('created') == proc.create_time():
        version = record.get('version')
        if isinstance(version, str) and re.fullmatch(_RELEASE, version):
            return version
    return None


def _legacy_command(args):
    """Match actual entry points, not shell commands or a mention in a prompt."""
    if not args:
        return False
    pos = 0
    if _PYTHON.fullmatch(Path(args[0]).name):
        pos = 1
        while pos < len(args) and args[pos] in ('-B', '-I', '-u', '-s'):
            pos += 1
        if pos < len(args) and args[pos] == '-m':
            return args[pos + 1:] in (['grafit.mcp_server'], ['grafit.cli', 'mcp'])
    if pos == len(args):
        return False
    name = Path(args[pos]).name.removesuffix('.exe')
    return (name == 'grafit' and args[pos + 1:] == ['mcp'] or
            name == 'grafit-mcp' and pos + 1 == len(args))


def check() -> tuple[str, str]:
    disk, modified = _disk()
    if not disk or psutil is None:
        return 'warning', 'Не удалось сопоставить версии MCP и Grafit на диске'
    directory = common.HOME / 'mcp-runtime'
    stale, unknown = [], []
    try:
        markers = {} if directory.is_symlink() else {p.stem: p for p in directory.glob('*.json')}
        user = psutil.Process().username()
        for proc in psutil.process_iter():
            try:
                marker = markers.get(str(proc.pid))
                if not marker:
                    name = proc.name().removesuffix('.exe')
                    if name not in ('grafit', 'grafit-mcp') and not _PYTHON.fullmatch(name):
                        continue
                if proc.username() != user or proc.status() == psutil.STATUS_ZOMBIE:
                    continue
                version = _registered_version(proc, marker) if marker else None
                if version:
                    if _older(version, disk):
                        stale.append(f'{version} (PID {proc.pid})')
                # Start time alone does not prove which version was imported.
                elif proc.create_time() + 1 < modified and _legacy_command(proc.cmdline()):
                    unknown.append(str(proc.pid))
            except (psutil.Error, OSError):
                continue  # Inaccessible processes and processes that exited mid-scan.
    except (psutil.Error, OSError):
        return 'warning', 'Не удалось проверить процессы MCP'
    issues = []
    if stale:
        issues.append('устарел MCP ' + ', '.join(stale))
    if unknown:
        issues.append('запущены до изменения пакета, версия неизвестна (PID ' + ', '.join(unknown) + ')')
    if issues:
        return 'warning', f'Grafit на диске {disk}: {"; ".join(issues)}. {_RESTART}'
    return 'ok', f'Grafit на диске {disk}, устаревших процессов MCP не обнаружено'
