import asyncio
import json

import pytest
from redis.exceptions import ResponseError

from grafit import common, dupes, mcp_server as m, search, telemetry
from tests.test_incremental import isolated_db, project
from tests.test_insights import _commit, _git, repo


@pytest.fixture
def local(repo, monkeypatch):
    monkeypatch.setattr(common, 'load_registry', lambda: {'billing': str(repo)})
    monkeypatch.setattr(common, 'load_meta', lambda: {})
    monkeypatch.setattr(m, 'USAGE_LOG', repo.parent / (repo.name + '.jsonl'))
    monkeypatch.delenv('GRAFIT_USAGE_LOG', raising=False)
    monkeypatch.setattr(m, '_graph', lambda p: (_ for _ in ()).throw(m.MissingGraph(p)))
    return repo


def test_automation_does_not_import_task_history(tmp_path, monkeypatch):
    monkeypatch.setenv('GRAFIT_AUTOMATION', '1')
    assert not common.node_ignored(tmp_path, '.claude/agents/review.md', [])
    for path in ('.opencode/tasks/one/handoff.md', '.scratch/item/note.md'):
        assert common.node_ignored(tmp_path, path, [])


def test_review_subdir_registered_alias_no_graph(local, monkeypatch):
    _commit(local, **{'src/a.py': 'def fee(): return 1\n'})
    (local / 'src/a.py').write_text('def fee(): return 2\n')
    monkeypatch.chdir(local / 'src')
    monkeypatch.setenv('GIT_DIR', '/nonexistent-git-dir')
    report = m.grafit_review_diff()
    assert report['project'] == 'billing' and report['partial'] and report['graph_error'] == 'graph_missing'
    assert report['files'][0]['symbols'][0]['label'] == 'fee'
    assert 'error' in m.grafit_review_diff(base='unknown-ref')
    _git(local / 'src', 'init', '-q')
    assert common.project_root() == local / 'src'


def test_first_review_and_unsupported_extension(local, monkeypatch):
    monkeypatch.chdir(local)
    (local / 'fee.py').write_text('def fee(): return 2\n')
    _git(local, 'add', 'fee.py')
    report = m.grafit_review_diff(mode='staged')
    assert report['files'][0]['symbols'][0]['change'] == 'added'
    reply = asyncio.run(m.mcp.call_tool('grafit_similar', {'file': 'private-file.unknown', 'output': 'json'}))
    content = reply[0] if isinstance(reply, tuple) else reply
    result = json.loads(content[0].text)
    assert result['partial'] and result['code'] == 'unsupported_language'
    log = m.USAGE_LOG.read_text()
    assert 'private-file' not in log
    assert json.loads(log.splitlines()[-1])['error_code'] == 'unsupported_language'


@pytest.mark.parametrize('query,field', [(dupes._NEIGHBORS_Q, 'k'), (search._VEC_Q, 'cand')])
def test_undefined_attribute_falls_back_to_nearest_real_vector(project, query, field):
    graph, _, load = project
    load([{'id': name, 'label': name} for name in ('old', 'newlabel')], [])

    class Legacy:
        ro_query = graph.ro_query

        def query(self, *args, **kwargs):
            raise ResponseError('Attempted to access undefined attribute')

    with telemetry.capture() as timing:
        rows = common.vector_rows(Legacy(), query, {'q': [0., 1., 0., 0.], field: 1})
    assert len(rows) == 1 and rows[0][0] == 'newlabel'
    assert timing.fields()['degraded']
