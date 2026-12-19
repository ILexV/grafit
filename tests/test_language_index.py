import argparse
import json

import pytest

from grafit import common, decls, doc_checks, dupes, enrich, sources


def _write(root, files):
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_text(body)


def _graph(root, files):
    _write(root, files)
    nodes, links = [], []
    enrich.augment(root, nodes, links, files=files)
    labels = {n['id']: n['label'] for n in nodes}
    return nodes, {(labels[e['source']], e['relation'], labels[e['target']]) for e in links}


def test_shell_parameters_invocations_and_heredoc(tmp_path):
    source = '''#!/bin/bash
cat <<'END'
fake() { return 1; }
END
function load-config
{
  local config="$1"
  printf '%s' "$config"
}
apply() { load-config "$@"; }
# load-config
apply "$@"
'''
    assert decls.declarations('app.sh', source) == [('load-config', 5), ('apply', 10)]
    assert decls.changed_declarations('app.sh', source, {7, 11}) == [('load-config', 5)]
    nodes, edges = _graph(tmp_path, {'app.sh': source})
    assert ('apply', 'calls_inferred', 'load-config') in edges
    assert ('load-config', 'parameter', 'load-config.config') in edges
    assert ('load-config', 'parameter', 'load-config.$1') in edges
    assert ('app.sh', 'calls_inferred', 'apply') in edges
    assert ('apply', 'parameter', 'apply.$@') in edges
    assert next(n for n in nodes if n['label'] == 'load-config')['source_location'] == 'L5-L9'
    assert decls.declarations('provision-realm.sh', 'set -eu\napply "$@"') == [('provision-realm', 1)]


@pytest.mark.parametrize(('sf', 'text', 'names'), [
    ('a.psm1', '<#\nFunction ignored {}\n#>\nFunction global:Get-Hosts { }\nfilter Write-Host {}', ['Get-Hosts', 'Write-Host']),
    ('a.awk', '# function fake()\nfunction count(x) {return x}\nEND {print count(NR)}', ['count', 'END']),
    ('a.jq', 'def first_one: .[0]; def rest($x): .[$x:];\nrest(2)', ['first_one', 'rest']),
    ('Dockerfile.prod', 'FROM golang AS build\nRUN go build\nFROM alpine AS runtime\nCOPY --from=build /app /', ['build', 'runtime']),
    ('units/app.service', '[Unit]\nDescription=Run\n[Service]\nExecStart=/app', ['Unit', 'Service']),
    ('app.toml', '[server.http]\nbind = "*"\n[logging]', ['server.http', 'logging']),
    ('app.conf', 'upstream api {\n server host;\n}\nserver {\n location /api { proxy_pass http://api; }\n}', ['upstream api', 'server', 'location /api']),
])
def test_structured_declarations(sf, text, names):
    assert [n for n, line in decls.declarations(sf, text)] == names


def test_yaml_keys_not_scalar_contents(tmp_path):
    text = '''services:
  api:
    command: |
      fake:
    environment:
      PASSWORD: avoidme
  worker:
    image: example
'''
    nodes, _ = _graph(tmp_path, {'compose.yaml': text})
    by_name = {n['label']: n for n in nodes}
    assert by_name['services.api']['source_location'] == 'L2-L6'
    assert by_name['services.worker']['source_location'] == 'L7-L8'
    passages = ' '.join(common.node_text(n, {}, root=tmp_path) for n in nodes)
    assert 'avoidme' not in passages and 'fake' not in passages
    assert 'environment' in passages
    assert 'services.worker' not in [n for n, line in decls.changed_declarations('compose.yaml', text, {5})]


def test_sql_objects_worktree_and_graph_do_not_leak_literals(tmp_path):
    sql = '''/* CREATE VIEW fake AS SELECT * FROM o; */
CREATE OR ALTER PROCEDURE [dbo].[Refresh] AS
BEGIN
    SELECT id FROM users WHERE name = 'avoidme';
END;
GO
CREATE UNIQUE INDEX ix_user ON users (id);
CREATE MATERIALIZED VIEW report AS SELECT * FROM users;
'''
    assert decls.declarations('a.sql', sql) == [('dbo.Refresh', 2), ('ix_user', 7), ('report', 8)]
    nodes, _ = _graph(tmp_path, {'a.sql': sql, 'r.sql': 'SELECT cost FROM sales WHERE region = \'avoidme\';'})
    by_name = {n['label']: n for n in nodes}
    for name in ['dbo.Refresh', 'ix_user', 'report', 'SQL SELECT sales']:
        assert by_name[name]['no_snippet']
    anchor = dupes.worktree_text(tmp_path, 'a.sql', 'dbo.Refresh')
    assert anchor['text'] == common.node_texts(by_name['dbo.Refresh'], {}, root=tmp_path)[1]
    assert len([n for n in nodes if n['label'] == 'SQL SELECT sales']) == 1
    passages = ' '.join(common.node_text(n, {}, root=tmp_path) for n in nodes)
    assert 'users' in passages and 'avoidme' not in passages
    assert 'fake' not in passages


def test_markdown_links_resolve_only_real_sections(tmp_path):
    files = {'docs/readme.md': '# Guide\n[Setup](other.md#initial-setup)\n```md\n# fake\n```\n## Details\n',
             'docs/other.md': 'Initial Setup\n=============\nUse `make`.\n'}
    nodes, edges = _graph(tmp_path, files)
    assert ('Guide', 'references', 'Initial Setup') in edges
    assert ('readme.md', 'contains', 'Details') in edges
    assert all(n['file_type'] == 'document' and n['label'] != 'fake' for n in nodes)
    assert 'Use `make`' in common.node_text(next(n for n in nodes if n['label'] == 'Initial Setup'), {}, root=tmp_path)
    assert dupes.auto_kind('docs/other.md') == 'docs'
    anchor = dupes.worktree_text(tmp_path, 'docs/readme.md', 'Guide')
    assert '[Setup]' in anchor['text'] and '## Details' not in anchor['text']
    assert decls.changed_declarations('docs/readme.md', files['docs/readme.md'], {3}) == [('Guide', 1)]


def test_automation_opt_in_scratch_isolation_and_docs_delta(tmp_path, monkeypatch):
    monkeypatch.delenv('GRAFIT_AUTOMATION', raising=False)
    files = {'AGENTS.md': '# Policy', '.claude/scripts/check.sh': 'gate() { false; }',
             'guide.md': '# Deploy', '.scratch/alpha/notes.md': '# Notes\nCheck restart',
             '.scratch/beta/notes.md': '# Foreign\nCheck restart', 'Dockerfile': 'FROM alpine',
             '.graphifyignore': '!.scratch/\n'}
    _write(tmp_path, files)
    patterns = common.load_ignore_patterns(tmp_path)
    before = sources.capture('x', tmp_path, patterns, meta={})
    assert set(before.files) == {'guide.md', 'Dockerfile'}
    (tmp_path / 'guide.md').write_text('# Updated')
    baseline = {'files': before.files, 'dirty': []}
    diff = sources.delta(tmp_path, patterns, baseline, None)
    assert diff['docs_changed'] == ['guide.md'] and diff['code_changed'] == []
    monkeypatch.setenv('GRAFIT_AUTOMATION', '1')
    snapshot = sources.capture('x', tmp_path, patterns, meta={})
    assert set(snapshot.files) == {'AGENTS.md', '.claude/scripts/check.sh', 'guide.md', 'Dockerfile'}
    nodes, _ = _graph(tmp_path, files)
    assert {n['label'] for n in nodes if common.kind_matches(n['source_file'], n['file_type'], 'automation')} >= {'gate', 'Policy'}
    assert all('.scratch' not in n['source_file'] for n in nodes)
    (tmp_path / '.scratch/alpha/escape.md').symlink_to(tmp_path / '.scratch/beta/notes.md')
    found = doc_checks.task_index(tmp_path, 'alpha', query='restart')
    assert [item['symbol'] for item in found['items']] == ['Notes']
    with pytest.raises(ValueError):
        doc_checks.task_index(tmp_path, '../beta')


def test_doc_check_cli_reports_evidence_not_whole_comments(tmp_path, capsys):
    _write(tmp_path, {
        'a.cs': '/// <param name="stale">old</param>\n/// <returns>value</returns>\npublic void Set(int fresh) {}',
        'b.ts': '/** @param {number} removed */\nexport function calc(n: number) { return n }',
        'c.py': 'def active():\n    """Returns False."""\n    return True\n',
        'ok.py': 'def clean(n):\n    """:param n: input"""\n    return n\n',
        'api.cs': '/// <summary>Возвращает HTTP 200.</summary>\npublic IResult Ok() => Results.StatusCode(204);',
        'ok.ts': '/** @param {string} user.name */\nfunction save(user: Input) {}',
        '.scratch/x/h.py': 'def hidden():\n    """Returns False."""\n    return True\n',
    })
    parser = argparse.ArgumentParser()
    doc_checks.register(parser.add_subparsers())
    args = parser.parse_args(['doc-check', '--root', str(tmp_path), '--json'])
    args.fn(args)
    records = json.loads(capsys.readouterr().out)['items']
    assert {(r['symbol'], r['reason'], r['detail']) for r in records} == {
        ('Set', 'unknown_parameter', 'stale'), ('Set', 'void_return', 'void'),
        ('Ok', 'return_mismatch', '200 → 204'),
        ('calc', 'unknown_parameter', 'removed'), ('active', 'return_mismatch', 'False → True')}
