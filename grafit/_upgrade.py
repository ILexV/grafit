"""Check the candidate in a disposable environment before invoking a live package manager."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from . import __version__, common


def _regression() -> list[str]:
    corpus = os.getenv('GRAFIT_REGRESSION_CORPUS')
    baseline = os.getenv('GRAFIT_REGRESSION_BASELINE')
    project = os.getenv('GRAFIT_REGRESSION_PROJECT')
    if project and corpus:
        raise ValueError('Выберите GRAFIT_REGRESSION_PROJECT или GRAFIT_REGRESSION_CORPUS')
    if project and not re.fullmatch(r'[\w][\w.-]*', project):
        raise ValueError('Недопустимое имя проекта GRAFIT_REGRESSION_PROJECT')
    if baseline and not (corpus or project):
        raise ValueError('Для сравнения с эталоном задайте GRAFIT_REGRESSION_CORPUS или GRAFIT_REGRESSION_PROJECT')
    args = ['--project', project] if project else []
    for option, value in (('--corpus', corpus), ('--baseline', baseline)):
        if value:
            path = Path(value).expanduser().absolute()
            if path.resolve() != path or common.is_sensitive(str(path)) or not path.is_file():
                raise ValueError(f'Для {option} нужен обычный файл без ссылок')
            args.extend([option, str(path)])
    return args


def gate(python: Path, directory: Path):
    """No imports from the calling checkout, no activation of candidate services."""
    env = {**os.environ, 'PATH': str(python.parent) + os.pathsep + os.getenv('PATH', os.defpath),
           'GRAFIT_QUERY_CACHE': '0'}
    base = [str(python), '-I', '-m', 'grafit.cli']
    regression = _regression()
    print('Проверка MCP на изолированных данных: readiness --smoke', flush=True)
    subprocess.run([*base, 'readiness', '--smoke', '--json'], cwd=directory, env=env, check=True)
    if regression:
        print('Проверка качества на пользовательском корпусе', flush=True)
        subprocess.run([*base, 'regression', *regression], cwd=directory, env=env, check=True)
    else:
        print('Пользовательский корпус не задан (GRAFIT_REGRESSION_CORPUS или GRAFIT_REGRESSION_PROJECT).', flush=True)


def install(command: list[str], package: str) -> str:
    with tempfile.TemporaryDirectory(prefix='grafit-upgrade-') as tmp:
        directory = Path(tmp)
        prefix = directory / 'candidate'
        python = prefix / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        if command[0] == 'uv':
            create = ['uv', 'venv', '--python', sys.executable, str(prefix)]
            prepare = ['uv', 'pip', 'install', '--python', str(python)]
        else:
            create = [sys.executable, '-I', '-m', 'venv', str(prefix)]
            prepare = [str(python), '-I', '-m', 'pip', 'install']
        subprocess.run(create, cwd=directory, check=True)
        subprocess.run([*prepare, f'{package}[native]>={__version__}'], cwd=directory, check=True)
        probe = ('from grafit import __version__, common; from grafit._lifecycle import _compatible; '
                 '_compatible(common.load_config() or {}, common.load_meta()); print(__version__)')
        result = subprocess.run([str(python), '-I', '-c', probe], cwd=directory,
                                stdout=subprocess.PIPE, text=True, check=True)
        version = result.stdout.strip().rpartition('\n')[2]
        if not re.fullmatch(r'\d+\.\d+\.\d+', version):
            raise ValueError('Невозможно зафиксировать версию проверяемого пакета')
        gate(python, directory)
        # Never resolve "latest" again: it could point to a different, untested release.
        pin = f'{package}=={version}'
        if command[0] == 'pipx':
            constraints = directory / 'constraints.txt'
            constraints.write_text(pin + '\n', encoding='utf-8')
            pinned = [*command, f'--pip-args=--constraint={constraints}']
        else:
            pinned = [*command[:-1], pin]
        subprocess.run(pinned, cwd=directory, check=True)
        return version
