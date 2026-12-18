"""Индексация на временных исходниках, без FalkorDB/graphify и установки npm."""
from pathlib import Path

import pytest

from grafit import common, enrich


def _node(ident, sf, label=None, line=1):
    return {'id': ident, 'label': label or Path(sf).name, 'file_type': 'code',
            'source_file': sf, 'source_location': f'L{line}'}


@pytest.fixture
def compiler(tmp_path):
    if not enrich._runtime(tmp_path):
        pytest.skip('Нужны глобальный Node.js и TypeScript с JS Compiler API')


def test_alias_nested_hooks_jsx_and_duplicate_calls(tmp_path, compiler):
    (tmp_path / 'math.ts').write_text('export const zoomAt = (x: number) => x * 2;\n'
                                      'export function untouched() {}')
    (tmp_path / 'other.ts').write_text('export function zoomAt() {}')
    (tmp_path / 'bridge.js').write_text("export { zoomAt as scale } from './math.js';")
    (tmp_path / 'tsconfig.json').write_text('''{
      // local path mapping, no project plugins
      "compilerOptions":{"paths":{"@app/*":["./*"]}}
    }''')
    (tmp_path / 'ui.tsx').write_text('''import { scale as apply } from '@app/bridge';
import { untouched } from './math.js';
export function useZoomPan() {
  const onWheel = useCallback(() => setZoom(z => apply(apply(z))), []);
  return <button onClick={onWheel}/>;
}
export function Screen() { return useZoomPan(); }
''')
    nodes = [_node('zoom', 'math.ts', 'zoomAt()'), _node('unused', 'math.ts', 'untouched()', 2),
             _node('wrong', 'other.ts', 'zoomAt()'), _node('bridge', 'bridge.js'),
             _node('hook', 'ui.tsx', 'useZoomPan()', 3), _node('screen', 'ui.tsx', 'Screen()', 7)]
    links = [{'source': 'screen', 'target': 'hook', 'relation': 'calls', 'weight': 0.9}]
    enrich.augment(tmp_path, nodes, links)
    assert [e for e in links if e['relation'].startswith('calls')] == [
        {'source': 'screen', 'target': 'hook', 'relation': 'calls_ts', 'weight': 0.9},
        {'source': 'hook', 'target': 'zoom', 'relation': 'calls_ts'}]
    assert {'source': 'screen', 'target': 'hook', 'relation': 'uses_hook'} in links


def test_typed_injection_dispatch_and_handler_confidence(tmp_path, compiler):
    (tmp_path / 'api.ts').write_text('''export interface Store { save(): void }
export class Real implements Store { save() {} }
export class Other { save() {} }
export function handler() {}
export class First { close() {} }
export class Second { close() {} }
export function stop(one: First) { one.close() }
''')
    (tmp_path / 'app.ts').write_text('''import { Real, Store, handler as click } from './api.js';
class Controller {
  constructor(private db: Real) {}
  run() { this.db.save(); window.addEventListener('click', click); }
}
function persist(db: Store) { db.save(); }
function unknown(db: any) { db.save(); }
function flush(stores: Real[]) { stores.forEach(s => s.save()); }
const TOKEN = Symbol();
class Consumer {
  constructor(@Inject(TOKEN) private store: any) {}
  send() { this.store.save() }
}
const registration = { provide: TOKEN, useClass: Real };
''')
    nodes = [_node('save', 'api.ts', '.save()', 2), _node('wrong', 'api.ts', '.save()', 3),
             _node('handler', 'api.ts', 'handler()', 4), _node('run', 'app.ts', '.run()', 4),
             _node('close-second', 'api.ts', '.close()', 6), _node('stop', 'api.ts', 'stop()', 7),
             _node('persist', 'app.ts', 'persist()', 6), _node('unknown', 'app.ts', 'unknown()', 7),
             _node('flush', 'app.ts', 'flush()', 8), _node('send', 'app.ts', '.send()', 12)]
    links = []
    enrich.augment(tmp_path, nodes, links)
    assert {(e['source'], e['target'], e['relation']) for e in links} == {
        ('run', 'save', 'calls_ts'), ('persist', 'save', 'calls_inferred'),
        ('run', 'handler', 'calls_inferred'), ('flush', 'save', 'calls_ts'),
        ('send', 'save', 'calls_inferred')}


def test_does_not_load_project_or_environment_plugins(tmp_path, compiler, monkeypatch):
    marker = tmp_path / 'executed'
    trap = f"require('fs').writeFileSync({str(marker)!r}, 'bad');"
    local = tmp_path / 'node_modules/typescript/lib/typescript.js'
    local.parent.mkdir(parents=True)
    local.write_text(trap)
    (tmp_path / 'tsconfig.json').write_text('{"compilerOptions":{"plugins":[{"name":"./trap.js"}]}}')
    (tmp_path / 'trap.js').write_text(trap + '\nexport function get() {}\nexport function send() { get() }')
    monkeypatch.setenv('NODE_OPTIONS', f'--require={local}')
    monkeypatch.setenv('NODE_PATH', str(tmp_path / 'node_modules'))
    links = []
    enrich.augment(tmp_path, [_node('get', 'trap.js', 'get()', 2), _node('send', 'trap.js', 'send()', 3)], links)
    assert not marker.exists()
    assert links == [{'source': 'send', 'target': 'get', 'relation': 'calls_ts'}]
    monkeypatch.setenv('GRAFIT_TYPESCRIPT', str(local))
    assert enrich._runtime(tmp_path) is None


@pytest.mark.parametrize('use_compiler', [True, False])
def test_embedded_languages_are_searchable_and_idempotent(tmp_path, use_compiler, monkeypatch):
    if not use_compiler:
        monkeypatch.setenv('GRAFIT_TYPESCRIPT', '')
    sf = 'office-wait.ts'
    (tmp_path / sf).write_text('''// `def fake(): pass`
const probe = helper + String.raw`
import json

def asks_for_input(text):
    return text.endswith('?')

async def check(): pass`;
const query = sql`SELECT name
  FROM customers WHERE id = ${id}`;
const html = `<main><button>Отправить</button></main>`;
const run = `#!/bin/bash
publish() { echo done; }`;
const secret = `password="private"
def hidden(): pass`;
''')
    nodes = [_node('office', sf)]
    links = []
    enrich.augment(tmp_path, nodes, links)
    enrich.augment(tmp_path, nodes, links)
    embedded = {n['label']: n for n in nodes if n.get('embedded_language')}
    assert len({n['id'] for n in nodes}) == len(nodes)
    assert len({(e['source'], e['target'], e['relation']) for e in links}) == len(links)
    assert {e['target'] for e in links if e['source'] == 'office' and e['relation'] == 'contains'} == {
        n['id'] for n in embedded.values()}
    assert any(e['relation'] == 'reads_table' and e['target'] == 'sql:table:customers' for e in links)
    assert {name: (n['embedded_language'], n['source_location']) for name, n in embedded.items()} == {
        'asks_for_input()': ('Python', 'L5-L6'), 'check()': ('Python', 'L8-L8'),
        'SQL SELECT customers': ('SQL', 'L9-L10'), 'HTML <main>': ('HTML', 'L11-L11'),
        'publish()': ('Bash', 'L13-L13')}
    text = common.node_text(embedded['asks_for_input()'], {}, root=tmp_path)
    assert 'asks_for_input' in text and "text.endswith('?')" in text


def test_js_interpolations_preserve_lines_without_indexing_expressions_as_text(tmp_path, compiler):
    (tmp_path / 'script.ts').write_text('''function script() {
  return String.raw`# script ${
    buildHeader()
  }
def find_user(name): return name`;
}''')
    nodes = [_node('script', 'script.ts', 'script()')]
    links = []
    enrich.augment(tmp_path, nodes, links)
    assert nodes[-1]['label'] == 'find_user()'
    assert nodes[-1]['source_location'] == 'L5-L5'
    assert links == [{'source': 'script', 'target': nodes[-1]['id'], 'relation': 'contains'}]


def test_rejects_ignored_sensitive_traversal_and_symlink_inputs(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    (root / '.graphifyignore').write_text('ignored/\n')
    unsafe = ['ignored/skip.py', 'secrets/hidden.py', '../outside.py', 'server/data/records.py']
    for sf in unsafe:
        p = root / sf
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('sql = "SELECT * FROM hidden"')
    (root / 'link.py').symlink_to(tmp_path / 'outside.py')
    (root / 'alias').symlink_to(root / 'ignored', target_is_directory=True)
    (root / 'valid.py').write_text('sql = """\nINSERT INTO users VALUES (?)"""')
    nodes = [_node(sf, sf) for sf in [*unsafe, 'link.py', 'alias/skip.py', str(root / 'valid.py')]]
    links = []
    enrich.augment(root, nodes, links)
    assert [(n['label'], n['source_file'], n['source_location']) for n in nodes if n.get('embedded_language')] == [
        ('SQL INSERT users', 'valid.py', 'L2-L2')]
