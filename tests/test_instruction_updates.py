"""No project, package manager, workflow or service outside tmp_path is changed."""
import argparse
import json
from pathlib import Path
import subprocess

import pytest

from grafit import _lifecycle, _upgrade, common, installer, maintenance, offline


@pytest.fixture
def project(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    monkeypatch.setattr(common, 'HOME', state)
    for key, name in [('META_PATH', 'meta.json'), ('REGISTRY_PATH', 'projects.json'), ('CONFIG_PATH', 'config.json')]:
        monkeypatch.setattr(common, key, state / name)
    monkeypatch.delenv('GRAFIT_REGRESSION_CORPUS', raising=False)
    monkeypatch.delenv('GRAFIT_REGRESSION_BASELINE', raising=False)
    monkeypatch.delenv('GRAFIT_REGRESSION_PROJECT', raising=False)
    monkeypatch.delenv('GRAFIT_ADAPTER', raising=False)
    root = tmp_path / 'project'
    root.mkdir()
    return root


def run(*words):
    parser = argparse.ArgumentParser()
    parser.set_defaults(host='localhost', port=6399)
    commands = parser.add_subparsers(dest='cmd')
    installer.register(commands)
    maintenance.register(commands)
    args = parser.parse_args(list(map(str, words)))
    args.fn(args)


def occupy(root):
    marker = root / '.opencode/tasks/.active.json'
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('{"task": "jobs", "note": "do-not-echo"}')
    return marker


def test_preview_and_apply_do_not_change_busy_project_or_publish_original_text(project):
    marker = occupy(project)
    rules = project / 'CLAUDE.md'
    rules.write_text('do-not-echo\n')
    plan = installer.configure(project, 'claude', include=True)
    assert plan['blocked'] and not plan['deferred'] and not common.HOME.exists()
    assert plan['active_tasks'] == ['jobs'] and 'do-not-echo' not in json.dumps(plan)
    assert set(plan['integrity_files']) == {'CLAUDE.md', '.grafit/CLAUDE.md', '.mcp.json'}
    run('setup', project, '--client', 'claude', '--include', '--apply')
    assert not (project / '.mcp.json').exists() and not (project / '.grafit').exists()
    assert rules.read_text() == 'do-not-echo\n' and 'do-not-echo' in marker.read_text()
    assert 'do-not-echo' not in json.dumps(installer.pending_updates(project))
    marker.unlink()
    run('instructions', project, '--pending')
    run('instructions', project, '--watch')  # no permission to process manual items
    assert not (project / '.mcp.json').exists()
    run('instructions', project, '--pending', '--apply')
    assert json.loads((project / '.mcp.json').read_bytes())['mcpServers']['grafit']['args'] == ['mcp']
    assert '@.grafit/CLAUDE.md' in rules.read_text() and not installer.pending_updates(project)
    assert 'grafit_check_changes' in (project / '.grafit/CLAUDE.md').read_text()


def test_watch_waits_for_all_tasks_and_applies_only_opted_in_projects(project, monkeypatch):
    other = project.parent / 'other'
    other.mkdir()
    primary = occupy(project)
    secondary = occupy(other)
    installer.configure(other, 'omp', apply=True)
    installer.configure(project, 'codex', apply=True, auto_apply=True)
    secondary.unlink()
    ticks = []

    def finish(interval):
        assert not (project / 'AGENTS.md').exists() and not (other / 'AGENTS.md').exists()
        ticks.append(interval)
        assert len(ticks) < 3
        primary.write_text('[{"task":"second"}]' if len(ticks) == 1 else '[]')

    monkeypatch.setattr(installer.time, 'sleep', finish)
    run('instructions', '--watch', '--all', '--interval', '1')
    assert len(ticks) == 2 and 'grafit_check_changes' in (project / 'AGENTS.md').read_text()
    assert not (other / 'AGENTS.md').exists()
    assert [x['root'] for x in installer.pending_updates()] == [str(other)]


def test_unconfigure_never_removes_instructions_while_busy_or_after_manual_edit(project):
    installer.configure(project, 'claude', apply=True, include=True)
    marker = occupy(project)
    rules = project / '.grafit/CLAUDE.md'
    result = installer.unconfigure(project, 'claude', apply=True)
    assert result['deferred'] and result['configured'] and rules.exists()
    marker.unlink()
    rules.write_text(rules.read_text().replace('grafit_search', 'private edit'))
    result, = installer.apply_pending(project, apply=True)
    assert result['conflicts'] and 'private edit' not in str(result)
    assert 'private edit' in rules.read_text() and 'grafit' in (project / '.mcp.json').read_text()
    assert installer.instruction_status(project)['status'] == 'modified'


@pytest.mark.parametrize('state', ['{', '{"other":true}', '{"task":"../bad"}', ''])
def test_unknown_state_fails_closed_even_from_project_subdirectory(project, state):
    (project / '.git').mkdir()
    child = project / 'src'
    child.mkdir()
    occupy(project).write_text(state)
    result = installer.configure(child, 'omp', apply=True)
    assert result['deferred'] and not (child / 'AGENTS.md').exists() and not (child / '.omp').exists()


def test_checklist_and_symlink_cannot_be_misread_as_idle(project):
    tasks = project / '.opencode/tasks'
    task = tasks / 'demo'
    task.mkdir(parents=True)
    checklist = task / 'checklist.json'
    checklist.write_text('{"status":"blocked"}')
    assert installer.configure(project, 'omp')['active_tasks'] == ['demo']
    checklist.write_text('{"status":"completed"}')
    assert not installer.configure(project, 'omp')['blocked']
    (tasks / '.active.json').symlink_to(checklist)
    assert installer.configure(project, 'omp', apply=True)['deferred']


def test_upgrade_queues_busy_root_and_updates_idle_include_without_changing_integrity_anchor(project, monkeypatch):
    other = project.parent / 'other'
    other.mkdir()
    for root in (project, other):
        installer.configure(root, 'omp', apply=True, include=True)
    marker = occupy(project)
    anchor = (other / 'AGENTS.md').stat().st_ino
    monkeypatch.setattr(installer, '__version__', '8.7.6')
    monkeypatch.setattr(_lifecycle, 'containers', lambda: {})
    monkeypatch.setattr(_lifecycle, '_compatible', lambda *a: None)
    monkeypatch.setattr(offline, 'enabled', lambda: False)
    run('update', '--containers-only', '--apply', '--auto-apply')
    assert installer.instruction_status(other)['status'] == 'current'
    assert (other / 'AGENTS.md').stat().st_ino == anchor
    assert installer.instruction_status(project)['status'] == 'incompatible'
    assert installer.pending_updates(project)[0]['auto_apply']
    marker.unlink()
    run('instructions', project, '--watch')
    assert installer.instruction_status(project)['status'] == 'current'
    assert '8.7.6' in (project / '.grafit/AGENTS.md').read_text()


def test_move_inline_and_back_preserves_unowned_content_and_shared_client(project):
    header = b'private header\r\n'
    rules = project / 'AGENTS.md'
    rules.write_bytes(header)
    installer.configure(project, 'omp', apply=True)
    installer.configure(project, 'opencode', apply=True)
    plan = installer.update_instructions(project, include=True, apply=True)
    included = project / '.grafit/AGENTS.md'
    assert plan['applied'] and b'.grafit/AGENTS.md' in rules.read_bytes()
    assert 'grafit_check_changes' in included.read_text()
    installer.unconfigure(project, 'omp', apply=True)
    assert included.exists()
    installer.update_instructions(project, include=False, apply=True)
    assert not included.exists() and 'grafit_check_changes' in rules.read_text()
    installer.unconfigure(project, 'opencode', apply=True)
    assert rules.read_bytes() == header


def test_compare_mcp_version_and_emit_parseable_trailers_without_git(project, capsys):
    installer.configure(project, 'claude', apply=True, include=True)
    with pytest.raises(SystemExit) as exc:
        run('instructions', project, '--check', '--mcp-version', '99.3.1', '--json')
    assert exc.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report['status'] == 'incompatible' and report['versions']['.grafit/CLAUDE.md'] == installer.__version__
    run('instructions', '--trailer')
    assert capsys.readouterr().out.splitlines() == [f'Tool: Grafit {installer.__version__}',
                                                  'Automation: agent-instructions']


@pytest.mark.parametrize('use_history', [False, True])
def test_failed_candidate_cannot_replace_live_installation(project, monkeypatch, use_history):
    corpus = project / 'corpus.json'
    corpus.write_text('{}')
    variable = 'GRAFIT_REGRESSION_PROJECT' if use_history else 'GRAFIT_REGRESSION_CORPUS'
    monkeypatch.setenv(variable, 'demo' if use_history else str(corpus))
    activated = []
    command = ['uv', 'tool', 'upgrade', 'grafit-mcp']

    def execute(cmd, **kwargs):
        if 'regression' in cmd:
            raise subprocess.CalledProcessError(1, cmd)
        if cmd[:3] == command[:3]:
            activated.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, stdout='5.4.3\n')

    monkeypatch.setattr(_upgrade.subprocess, 'run', execute)
    with pytest.raises(subprocess.CalledProcessError):
        _upgrade.install(command, 'grafit-mcp')
    assert not activated
    monkeypatch.delenv(variable)
    _upgrade.install(command, 'grafit-mcp')
    assert activated == ['grafit-mcp==5.4.3']


def test_failed_smoke_aborts_upgrade_before_package_switch(project, monkeypatch):
    def execute(cmd, **kwargs):
        if '--smoke' in cmd:
            assert Path(cmd[0]).is_relative_to(kwargs['cwd'])
            raise subprocess.CalledProcessError(1, cmd)
        if 'upgrade' in cmd:
            pytest.fail('live upgrade must not run')
        return subprocess.CompletedProcess(cmd, 0, stdout='5.4.3\n')

    monkeypatch.setattr(_upgrade.subprocess, 'run', execute)
    with pytest.raises(subprocess.CalledProcessError):
        _upgrade.install(['uv', 'tool', 'upgrade', 'grafit-mcp'], 'grafit-mcp')
