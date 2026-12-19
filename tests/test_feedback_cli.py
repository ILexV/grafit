"""Local Grafit feedback UI, export boundary and HTTPS opt-in. No live network or graph."""
import argparse
from contextlib import nullcontext
import http.client
import json
import threading
from types import SimpleNamespace

import pytest

from grafit import common, feedback, feedback_cli, feedback_export


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(common, 'HOME', tmp_path)
    monkeypatch.setattr(common, 'META_PATH', tmp_path / 'meta.json')
    monkeypatch.setattr(feedback_export, '_next_check', 0)
    monkeypatch.setenv('GRAFIT_FEEDBACK', '1')
    monkeypatch.delenv('GRAFIT_AGENT_ID', raising=False)
    monkeypatch.delenv('GRAFIT_OFFLINE', raising=False)


@pytest.fixture
def cli(capsys):
    parser = argparse.ArgumentParser()
    parser.set_defaults(host='localhost', port=6399)
    feedback_cli.register(parser.add_subparsers())

    def run(*argv):
        args = parser.parse_args(['feedback', *argv])
        args.fn(args)
        text = capsys.readouterr().out
        if '--json' in argv or ('--format' in argv and 'json' in argv):
            return json.loads(text)
        return text
    return run


@pytest.fixture
def gateway(monkeypatch):
    exchange = SimpleNamespace(status=204, requests=[], called=threading.Event())

    def capture(conn, method, path, body, headers):
        exchange.requests.append((conn.host, conn.port, method, path, json.loads(body), headers))
        exchange.thread = threading.current_thread()
        exchange.called.set()

    monkeypatch.setattr(http.client.HTTPSConnection, 'request', capture)
    monkeypatch.setattr(http.client.HTTPSConnection, 'getresponse', lambda conn: nullcontext(exchange))
    return exchange


def test_triage_changes_backlog_but_keeps_history_and_scopes(cli):
    issue = feedback.report('alpha', 'search', 'false_negative', 'Missing entry', severity='high',
                            file='src/find.py', line=8, agent='agent-one', expected='Find it')['id']
    feedback.report('beta', 'search', 'false_negative', 'Missing entry', agent='agent-two')
    feedback.report('alpha', 'search', 'success', 'Found call sites')
    page = cli('list', '--limit', '1', '--json')
    assert page['total'] == 2 and page['next_offset'] == 1
    assert cli('list', '--offset', '1', '--json')['items'][0]['id'] == issue
    with pytest.raises(ValueError):
        cli('status', issue, 'closed', '--reason', 'Manual review')
    cli('status', issue, 'closed', '--project', 'alpha', '--reason', 'Manual review')
    assert cli('top', '--project', 'alpha', '--json')['total'] == 0
    assert cli('top', '--project', 'beta', '--json')['items'][0]['id'] == issue
    details = cli('list', issue, '--project', 'alpha')
    assert all(s in details for s in ['src/find.py:8', 'Find it', 'closed', 'Manual review'])
    stats = cli('summary', '--status', 'closed', '--agent', 'agent-one', '--json')
    assert stats['by_category'] == {'false_negative': 1} and stats['by_project'] == {'alpha': 1}


def test_verify_flags_manual_case_and_corpus_omits_private_selectors(cli):
    manual = feedback.report('demo', 'search', 'verbose', 'Long answer')['id']
    scenario = feedback.report('demo', 'search', 'ranking', 'Rank too low', file='private.py',
                               question='private query')['id']
    cli('status', scenario, 'confirmed', '--reason', 'Observed locally')
    result = cli('verify', manual, '--project', 'demo', '--json')
    assert result['unverified'] == result['checked'] == 1
    assert result['results'][0]['id'] == manual
    corpus = cli('corpus', '--json')
    assert [case['id'] for case in corpus['items']] == [scenario]
    assert 'private' not in json.dumps(corpus)


def test_task_notes_local_only_and_exports_are_numeric(cli, tmp_path, gateway):
    feedback.report('private-project', 'search', 'ranking', 'private description', question='private query',
                    agent='private-agent', file='src/private.py', task='private-task', call_id='private-call')
    feedback.report('other', 'search', 'slow', 'slow search')
    feedback.task_feedback('private-project', 'private-task', 'completed', 4, problems=['private note'],
                           workarounds=['private solution'], suggestions=['private suggestion'])
    feedback.implicit('private-project', 'search', 'reformulation', count=2)
    scope = ('--project', 'private-project')
    notes = cli('tasks', *scope)
    assert 'private solution' in notes and 'private suggestion' in notes and '4/5' in notes
    report = cli('export', *scope, '--format', 'json')
    assert report == dict(reports=1, issues=1, confirmed=0, fixed=0, regressions=0, tasks=1,
                          average_usefulness=4, by_category={'ranking': 1}, by_status={'new': 1},
                          implicit={'reformulation': 2})
    path = tmp_path / 'data.md'
    cli('config', '--mode', 'export')
    cli('export', *scope, '--format', 'markdown', '--output', str(path))
    text = path.read_text()
    assert '# Grafit' in text and 'ranking: 1' in text and 'private' not in text and 'GFT-' not in text
    feedback_export.maybe_send()
    assert not gateway.requests


def test_default_opt_out_and_offline_prevent_delivery(cli, gateway, monkeypatch):
    feedback.report('demo', 'search', 'ranking', 'Ranking issue')
    assert cli('config', '--json')['mode'] == 'local'
    with pytest.raises(ValueError):
        cli('send')
    with pytest.raises(ValueError):
        cli('config', '--endpoint', 'https://invalid.test/')
    cli('config', '--mode', 'remote', '--endpoint', 'https://invalid.test/')
    monkeypatch.setenv('GRAFIT_OFFLINE', '1')
    feedback_export.maybe_send()
    with pytest.raises(ValueError):
        cli('send')
    monkeypatch.delenv('GRAFIT_OFFLINE')
    monkeypatch.setenv('GRAFIT_FEEDBACK', '0')
    with pytest.raises(ValueError):
        cli('send')
    monkeypatch.setenv('GRAFIT_FEEDBACK', '1')
    assert cli('config', '--mode', 'local', '--json')['endpoint'] == ''
    with pytest.raises(ValueError):
        cli('send')
    assert not gateway.requests


@pytest.mark.parametrize('endpoint', ['', 'http://site.test', 'https://user:pw@site.test', 'https://site.test/?id=1',
                                      'https://site.test/#frag', 'https://site.test/\nx', 'https://site.test:99999/'])
def test_remote_requires_explicit_https_destination(cli, endpoint):
    with pytest.raises(ValueError):
        cli('config', '--mode', 'remote', '--endpoint', endpoint)
    assert cli('config', '--json')['mode'] == 'local'


def test_remote_strips_unknown_fields_and_rejects_redirects(cli, gateway, monkeypatch):
    cli('config', '--mode', 'remote', '--endpoint', 'https://stats.test:8443/api')
    summary = feedback.summary()
    summary.update(reports=2, by_project={'private': 1}, by_category={'ranking': 1, 'private': 1},
                   by_status={'private': 1, 'new': 'private'}, implicit={'private': 1, 'reuse': 2},
                   average_usefulness='private', new_field=['private'])
    monkeypatch.setattr(feedback, 'summary', lambda: summary)
    gateway.status = 307
    with pytest.raises(RuntimeError, match='307'):
        cli('send')
    assert len(gateway.requests) == 1
    host, port, method, path, body, headers = gateway.requests[0]
    assert (host, port, method, path) == ('stats.test', 8443, 'POST', '/api')
    assert headers == {'Content-Type': 'application/json'}
    assert 'private' not in json.dumps(body) and body['implicit'] == {'reuse': 2}
    assert body['by_category'] == {'ranking': 1} and body['by_status'] == {}
    assert feedback_export.send(automatic=True)['reason'] == 'throttled'
    gateway.status = 204
    assert cli('send', '--json')['sent']
    assert cli('send', '--json')['reason'] == 'unchanged'
    assert len(gateway.requests) == 2


def test_remote_background_cooldown_and_consent_revocation(cli, gateway, monkeypatch):
    feedback.report('demo', 'search', 'ranking', 'Ranking issue')
    feedback_export.maybe_send()
    assert not gateway.requests
    cli('config', '--mode', 'remote', '--endpoint', 'https://stats.test')
    feedback_export.maybe_send()
    assert gateway.called.wait(timeout=2)
    assert gateway.thread is not threading.current_thread()
    gateway.thread.join(timeout=2)
    feedback.task_feedback('demo', 'task', 'completed', 5)
    assert feedback_export.send(automatic=True)['reason'] == 'throttled'
    original = feedback.summary

    def revoke():
        feedback_export.config('local')
        return original()

    monkeypatch.setattr(feedback, 'summary', revoke)
    with pytest.raises(ValueError):
        cli('send')
    assert len(gateway.requests) == 1
