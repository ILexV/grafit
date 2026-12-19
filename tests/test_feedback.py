"""Agent observations are distinct from human votes and from independently reproduced failures."""
from concurrent.futures import ThreadPoolExecutor
import json
import time

import pytest

from grafit import common, feedback, mcp_server as mcp


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(common, 'HOME', tmp_path)
    monkeypatch.setattr(common, 'META_PATH', tmp_path / 'meta.json')
    monkeypatch.setattr(common, 'REGISTRY_PATH', tmp_path / 'projects.json')
    monkeypatch.setattr(mcp, 'USAGE_LOG', tmp_path / 'usage.jsonl')
    monkeypatch.setattr(mcp, '_LAST_CALLS', mcp.OrderedDict())
    monkeypatch.setenv('GRAFIT_FEEDBACK', '1')
    monkeypatch.setenv('GRAFIT_USAGE_LOG', '1')
    monkeypatch.setenv('GRAFIT_AGENT_ID', 'agent-with-a-private-name')


def test_concurrent_reports_are_idempotent_per_task_and_keep_independent_agents():
    def submit(i):
        return feedback.report('app', 'search', 'ranking', 'incorrect sort by relevance', task='payment',
                               agent=f'worker{i % 4}', verified=True, file='invoice.py', line=17)
    with ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(submit, range(12)))
    assert len({row['id'] for row in rows}) == 1
    assert sum(row['duplicate'] for row in rows) == 8
    issue, = feedback.issues()['items']
    assert issue['count'] == len(issue['agents']) == 4
    assert issue['status'] == 'new' and not feedback.summary()['confirmed']
    assert not (common.HOME / 'feedback.jsonl').exists()


def test_technical_targets_and_project_history_survive_multilingual_grouping():
    first = feedback.report('shop', 'search', 'ranking', 'масштаб схемы архитектуры окна', agent='dev', symbol='Diagram')
    second = feedback.report('docs', 'grafit_search', 'ranking', 'window architecture diagram zoom', agent='qa', symbol='Diagram')
    assert first['id'] == second['id']
    other = feedback.report('docs', 'search', 'ranking', 'window architecture diagram zoom', agent='qa', symbol='Viewer')
    assert other['id'] != second['id']
    feedback.record_check(first['id'], 'shop', 'confirmed', 'high rank')
    feedback.record_check(first['id'], 'docs', 'fixed', 'sensitive example')
    feedback.record_check(first['id'], 'docs', 'unverified', 'index rebuilding')
    assert feedback.issues('docs', issue_id=first['id'])['items'][0]['status'] == 'fixed'
    issue, = feedback.issues(['shop'])['items']
    assert issue['count'] == 1 and issue['projects'] == ['shop'] and issue['agents'] == ['dev']
    assert 'sensitive example' not in json.dumps(issue)
    assert feedback.issues([])['total'] == feedback.summary([])['reports'] == 0
    assert feedback.issues(backlog=True, limit=1)['items'][0]['id'] == first['id']
    assert feedback.issues('docs', backlog=True)['total'] == 1
    with pytest.raises(ValueError):
        feedback.record_check(first['id'], '', 'closed', 'ambiguous')


def test_local_only_selectors_and_task_updates_do_not_leak(tmp_path):
    feedback.report('shop', 'search', 'ranking', 'private remark', question='private query', expected='private expectation',
                    file='payments/private.py', node_id='private-entity', task='private-task')
    feedback.task_feedback('shop', 'private-task', 'blocked', 1, problems=['private problem'])
    feedback.task_feedback('shop', 'private-task', 'completed', 4, suggestions=['private suggestion'])
    assert feedback.summary()['average_usefulness'] == 4 and feedback.tasks()['total'] == 1
    assert feedback.tasks()['items'][0]['suggestions'] == ['private suggestion']
    assert feedback.cases()[0]['question'] == 'private query'
    assert 'private query' not in json.dumps(feedback.issues())
    assert all(b'private' not in path.read_bytes() for path in tmp_path.rglob('*') if path.is_file())


@pytest.mark.parametrize('fields', [dict(file='../file'), dict(file='dir/.env.local'), dict(file='/tmp/file'),
                                    dict(file='C:\\test'), dict(question='password=test'), dict(line=-1),
                                    dict(expected='first\nsecond'), dict(rank=0), dict(rank=101), dict(severity='urgent')])
def test_invalid_report_rejected_before_persistence(fields):
    with pytest.raises(ValueError):
        feedback.report('app', 'search', 'ranking', 'invalid selector', **fields)
    assert not (common.HOME / 'agent-feedback').exists()


def test_time_and_capacity_bounds_and_revocation(monkeypatch):
    monkeypatch.setattr(feedback, '_CAP', 2)
    for i in range(3):
        feedback.report('app', 'search', 'suggestion', f'idea {i}', symbol=str(i))
    assert [i['description'] for i in feedback.issues()['items']] == ['idea 2', 'idea 1']
    feedback.task_feedback('app', 'task', 'completed', 5)
    monkeypatch.setenv('GRAFIT_FEEDBACK', '0')
    with pytest.raises(ValueError):
        feedback.task_feedback('app', 'task', 'completed', 1)
    feedback.implicit('app', 'search', 'slow')
    assert feedback.summary()['implicit'] == {} and feedback.summary()['tasks'] == 1
    future = time.time() + 91 * 86400
    monkeypatch.setattr(time, 'time', lambda: future)
    assert not feedback.issues()['items'] and not feedback.tasks()['items']
    monkeypatch.setenv('GRAFIT_FEEDBACK', '1')
    feedback.implicit('app', 'search', 'slow')
    assert feedback.summary()['implicit'] == {'slow': 1}


def test_profiles_batch_and_automatic_correlation(monkeypatch):
    for spec in ('core', 'all', 'orchestrator', 'implementer', 'tester', 'reviewer', 'planner'):
        assert all(mcp.tool_enabled('grafit_' + name, spec) for name in ('report', 'task_feedback'))
        assert not any(mcp.tool_enabled(name, spec) for name in mcp.FEEDBACK_ADMIN)
    assert all(mcp.tool_enabled(name, 'developer') for name in mcp.FEEDBACK_ADMIN)
    response = mcp.grafit_batch([{'tool': 'report', 'arguments': dict(tool='search', project='shop',
                                                                    category='success', description='useful')}])
    assert 'error' in response['results'][0] and not feedback.summary()['reports']
    mcp._TOOLS['grafit_status'](project='shop', output='json')
    event = json.loads(mcp.USAGE_LOG.read_text().splitlines()[-1])
    mcp.grafit_report('status', 'suggestion', 'show timestamps', project='shop')
    case, = feedback.cases()
    assert case['call_id'] == event['call_id'] and case['agent'] == event['agent_hash']
    monkeypatch.setenv('GRAFIT_AGENT_ID', 'someone-else')
    mcp.grafit_report('status', 'suggestion', 'show model', project='shop')
    assert not feedback.cases()[0]['call_id']
    assert 'show timestamps' not in mcp.USAGE_LOG.read_text()
