"""Реальные компиляторы, отдельный GRAFIT_HOME и одноразовые исходники без сборки проекта."""
from __future__ import annotations

import shutil
import subprocess

import pytest

from grafit import common, enrich, roslyn


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(common, 'HOME', tmp_path / 'state')
    root = tmp_path / 'src'
    root.mkdir()
    return root


def test_ts_program_edits_resolution_graph_ids_and_worker_restart(repo, monkeypatch):
    if not enrich._runtime(repo):
        pytest.skip('Нужны доверенные Node.js и TypeScript JS API')
    # Запоминаем только запущенные для этой фикстуры процессы, чтобы воспроизвести
    # остановку между refresh и гарантированно не оставить воркер после теста.
    workers = []
    start = subprocess.Popen

    def launch(*args, **kwargs):
        proc = start(*args, **kwargs)
        if kwargs.get('pass_fds'):
            workers.append(proc)
        return proc

    monkeypatch.setattr(subprocess, 'Popen', launch)
    (repo / 'main.ts').write_text("import { run } from '@lib'; export function entry() { run(); }")
    (repo / 'a.ts').write_text('export function run() {}')
    (repo / 'b.ts').write_text('export function run() {}')
    (repo / 'export.ts').write_text("export { run } from './a';")
    config = repo / 'tsconfig.json'
    config.write_text('{"compilerOptions":{"paths":{"@lib":["./export"]}}}')

    def resolve(expected, suffix='', *, warm=False):
        files = []
        for path in sorted(repo.glob('*.ts')):
            name = 'entry()' if path.stem == 'main' else 'run()'
            files.append((path.name, path.read_text(), [(path.stem + suffix, name, 1)]))
        result = enrich._analyze(repo, files, [])
        assert result is not None
        assert result['calls'] == ([['main' + suffix, expected + suffix, 'calls_ts']] if expected else [])
        if warm:
            assert result['reused'] >= 2  # в т.ч. неизменённое дерево импортирующего файла

    try:
        resolve('a')
        (repo / 'export.ts').write_text("export { run } from './b';")
        resolve('b', warm=True)
        resolve('b', '-renumbered', warm=True)
        (repo / 'b.ts').unlink()
        resolve(None)
        config.write_text('{"compilerOptions":{"paths":{"@lib":["./a"]}}}')
        resolve('a')
        workers[-1].terminate()
        workers[-1].wait(timeout=5)
        (repo / 'a.ts').write_text('export function renamed() {}')
        resolve(None)
        (repo / 'a.ts').write_text('export function run() {}')
        resolve('a', warm=True)
        assert not list(repo.glob('*.tsbuildinfo'))
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.terminate()
                worker.wait(timeout=5)


def test_roslyn_reuses_unaffected_projects_and_relinks_cached_consumers(repo, monkeypatch):
    if not roslyn._runtime(repo):
        pytest.skip('Нужен доверенный .NET SDK 8 или новее')
    for project in ('A', 'Core', 'Web'):
        (repo / project).mkdir()
        (repo / project / (project + '.csproj')).write_text('<Project/>')
    (repo / 'A/First.cs').write_text('class First {}')
    (repo / 'Core/Api.cs').write_text('''namespace Lib;
public interface IStore { void Save(); }
public class Entry { public void Work(IStore store) => store.Save(); }
public class DbSet<T> {}
public class Item {}
public class Context { public DbSet<Item> Items { get; set; } }
''')
    (repo / 'Core/Utility.cs').write_text('namespace Lib; public static class Utility { public static void Run() {} }')
    (repo / 'Web/Web.csproj').write_text('<Project><ItemGroup><ProjectReference Include="../Core/Core.csproj"/>'
                                        '</ItemGroup></Project>')
    web = '''using Lib;
interface IServiceCollection { void AddScoped<T,U>(); }
class One : IStore { public void Save() {} }
class Two : IStore { public void Save() {} }
class Controller {
    void Start(IServiceCollection services) => services.AddScoped<IStore, One>();
    void Go(Context context) { Utility.Run(); var rows = context.Items; }
}'''
    (repo / 'Web/Controller.cs').write_text(web)
    batches = []
    analyze = roslyn._analyze

    def observe(runtime, files, projects, *args):
        batches.append({files[i] for p in projects if p['Analyze'] for i in p['Files']})
        return analyze(runtime, files, projects, *args)

    monkeypatch.setattr(roslyn, '_analyze', observe)

    def load():
        nodes = [{'id': p.name, 'label': p.name, 'source_file': p.relative_to(repo).as_posix()}
                 for p in repo.glob('*/*.cs')]
        links = []
        roslyn.augment(repo, nodes, links)
        by_id = {n['id']: n for n in nodes}
        return {(by_id[e['source']]['label'], e['relation'], by_id[e['target']]['label'],
                 by_id[e['target']]['source_file'], by_id[e['target']].get('source_location')) for e in links}

    direct = ('Go()', 'calls_roslyn', 'Run()', 'Core/Utility.cs', 'L1-L1')
    old = ('Work()', 'calls_inferred', 'Save()', 'Web/Controller.cs', 'L3-L3')
    new = (*old[:-1], 'L4-L4')
    access = ('Go()', 'ef_access', 'Items', 'Core/Api.cs', 'L6-L6')
    first = load()
    assert {direct, old, access} <= first
    repo = shutil.copytree(repo, repo.parent / 'worktree')
    assert load() == first
    assert len(batches) == 1
    (repo / 'A/First.cs').unlink()  # сместились номера файлов закэшированной библиотеки
    updated = web.replace('IStore, One', 'IStore, Two')
    (repo / 'Web/Controller.cs').write_text(updated)
    second = load()
    assert {direct, new, access} <= second and old not in second
    assert batches[-1] == {updated}
    (repo / 'Core/Utility.cs').unlink()
    third = load()
    assert direct not in third and {new, access} <= third
    assert batches[-1] == {updated, (repo / 'Core/Api.cs').read_text()}
    (repo / 'Web/Web.csproj').write_text('<Project/>')
    fourth = load()
    assert not {old, new, direct, access} & fourth
    assert any(row[1] == 'ef_dbset' for row in fourth)
    assert batches[-1] == {updated}
    for entry in (common.HOME / 'compiler-cache').glob('*.part'):
        entry.write_bytes(b'corrupt' * 8)
    assert load() == fourth
    assert batches[-1] == {updated, (repo / 'Core/Api.cs').read_text()}
