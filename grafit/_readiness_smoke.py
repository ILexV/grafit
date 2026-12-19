"""Pre-switch gate: temporary native FalkorDB, actual indexing and MCP stdio calls."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time

from . import common, native, offline
from ._mcp_probe import call, candidate, probe

_PROJECT = 'probe_app'
_OTHER = 'probe_api'
_SOURCE = 'def calculate_invoice_total(amount):\n    return amount * 2\n\n\ndef checkout(amount):\n    return amount\n'
_QUERY = 'calculate_invoice_total'

# An explicit fixture per operation is intentional: a new tool without a successful
# scenario (or a removed tool) must fail the release gate rather than silently pass.
_CASES = {
    'list_projects': {'output': 'json'}, 'status': {'output': 'json'}, 'health': {},
    'search': {'question': _QUERY, 'output': 'json', 'rerank': 'off'},
    'find_existing': {'description': _QUERY, 'output': 'json', 'rerank': 'off'},
    'explain': {'symbol': _QUERY, 'output': 'json'}, 'tests': {'symbol': _QUERY, 'output': 'json'},
    'impact': {'symbol': _QUERY, 'output': 'json'}, 'trace': {'source': 'checkout', 'output': 'json'},
    'find_path': {'source': 'test_total', 'target': _QUERY, 'output': 'json'},
    'similar': {'symbol': _QUERY, 'file': 'invoice.py', 'output': 'json'},
    'dupes': {'output': 'json'}, 'risk': {'symbol': _QUERY},
    'dead_code': {}, 'architecture': {}, 'history': {'file': 'invoice.py'}, 'contracts': {},
    'patterns': {'question': _QUERY}, 'context': {'question': _QUERY, 'session': 'smoke'},
    'resume': {'session': 'smoke'}, 'preflight': {'action': 'modify', 'symbol': _QUERY},
    'architecture_check': {}, 'change_plan': {'question': _QUERY}, 'breaking_changes': {},
    'test_selection': {'symbols': [_QUERY]}, 'related_changes': {'files': ['invoice.py']},
    'conventions': {'question': _QUERY}, 'data_flow': {'source': _QUERY},
    'explain_feature': {'question': _QUERY}, 'usage': {},
    'orchestrate': {'projects': [_PROJECT], 'tasks': [
        {'task': 'billing', 'agent': 'qa', 'project': _PROJECT, 'files': ['invoice.py']}]},
    'assess': {}, 'confirm': {'useful': True}, 'review_diff': {},
    'feedback': {'question': 'invoice', 'node_id': _QUERY, 'useful': True},
    'batch': {'calls': [{'tool': 'status', 'arguments': {'output': 'json'}}]},
    'check_changes': {'project': _PROJECT, 'base': 'HEAD'},
    'interfaces': {'projects': [_PROJECT, _OTHER]}, 'handoff': {'project': _PROJECT},
    'report': {'tool': 'search', 'category': 'success', 'description': 'Found invoice total'},
    'task_feedback': {'task': 'invoice', 'outcome': 'completed', 'usefulness': 5},
    'feedback_summary': {}, 'feedback_issues': {}, 'feedback_backlog': {}, 'feedback_verify': {},
}
TOOLS = tuple('grafit_' + key for key in _CASES)


def _valid(key, result):
    if not isinstance(result, dict) or not result or result.get('error') or result.get('ok') is False:
        return False
    if key == 'list_projects':
        return set(result.get('projects', {})) == {_PROJECT, _OTHER}
    if key in ('explain', 'impact'):
        return bool(result.get('node'))
    if key == 'find_path':
        return bool(result.get('path'))
    if key == 'tests':
        return bool(result.get('tests'))
    if key in ('search', 'find_existing', 'resume', 'similar'):
        return bool(result.get('items'))
    if key == 'batch':
        return any(row.get('result') and not row.get('error') for row in result.get('results', []))
    if key == 'confirm':
        return result.get('kind') == 'reuse'
    if key == 'check_changes':
        return result.get('graph_checked') == 1 and not result.get('errors')
    return True


def _exercise(root, report):
    async def run(session, advertised):
        results = report['tools']
        for name in advertised.difference(TOOLS):
            results[name] = 'unsupported'
        ticket = None
        for key, args in _CASES.items():
            name = 'grafit_' + key
            if name not in advertised:
                results[name] = 'missing'
                continue
            if key == 'assess':
                # Subsequent lookups refresh the original observation's timestamp.
                # Add the call after the last lookup and before checking the real diff.
                (root / 'invoice.py').write_text(_SOURCE.replace('return amount\n',
                                                                 'return calculate_invoice_total(amount)\n'))
            if key == 'check_changes':
                (root / 'new.py').write_text('def calculate_discount(total):\n    return total * 0.9\n')
            if key == 'confirm':
                if not ticket:
                    results[name] = 'no_assessment_ticket'
                    continue
                args = {**args, 'confirmation_id': ticket}
            result = await call(session, name, args)
            results[name] = 'passed' if _valid(key, result) else 'failed'
            if key == 'assess' and isinstance(result, dict):
                suggestions = result.get('reuse', {}).get('suggestions', [])
                if suggestions:
                    ticket = suggestions[0].get('confirmation_id')
        return {'status': 'verified'}
    return run


def _fixture(base, name, env):
    root = base / name
    root.mkdir()
    (root / 'invoice.py').write_text(_SOURCE)
    (root / 'tests').mkdir()
    (root / 'tests/test_invoice.py').write_text('from invoice import calculate_invoice_total\n\n'
                                               'def test_total():\n    assert calculate_invoice_total(3) == 6\n')
    for args in (['init', '-q', '--template='], ['add', 'invoice.py', 'tests/test_invoice.py'],
                 ['-c', 'user.name=Grafit QA', '-c', 'user.email=qa@example.invalid', 'commit', '-qm', 'base']):
        subprocess.run(['git', *args], cwd=root, env=env, capture_output=True, check=True, timeout=10)
    nodes = [dict(id=symbol, label=symbol + '()', source_file=file, source_location=f'L{line}', file_type='code')
             for symbol, file, line in ((_QUERY, 'invoice.py', 1), ('checkout', 'invoice.py', 5),
                                        ('test_total', 'tests/test_invoice.py', 3))]
    links = [dict(source='test_total', target=_QUERY, relation='calls')]
    common.atomic_json(root / 'graphify-out/graph.json', dict(nodes=nodes, links=links))
    return root


@contextmanager
def _database(base, binaries, env):
    from redis import Redis, RedisError
    server, module = binaries
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    cmd = [server, '--bind', '127.0.0.1', '--port', str(port), '--dir', str(base), '--save', '',
           '--appendonly', 'no', '--loadmodule', module]
    proc = subprocess.Popen(cmd, cwd=base, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        with Redis(host='127.0.0.1', port=port, socket_timeout=.3, socket_connect_timeout=.3) as client:
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    # Never load into a server that won a race for this port.
                    if client.info('server')['process_id'] != proc.pid:
                        raise RuntimeError('port_conflict')
                    client.execute_command('GRAPH.LIST')
                    break
                except RedisError:
                    time.sleep(.05)
            else:
                raise RuntimeError('database_unavailable')
        yield port
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def _model(base):
    src = Path(os.getenv('GRAFIT_SMOKE_CACHE') or offline.cache()).resolve()
    model = os.getenv('GRAFIT_SMOKE_MODEL')
    manifest = Path(offline.cache()).parent / 'prepared.json'
    if not model and manifest.is_file():
        model = json.loads(manifest.read_bytes()).get('model')
    if base.is_relative_to(src) or not src.is_dir() or not any(src.iterdir()):
        raise FileNotFoundError('model_cache')
    # No writable link back to the operator's cache, including Hugging Face snapshots.
    for path in src.rglob('*'):
        if path.is_symlink() and (path.readlink().is_absolute() or not path.resolve().is_relative_to(src)):
            raise ValueError('unsafe_cache_link')
    target = base / 'state/native/models'
    shutil.copytree(src, target, symlinks=True)
    # ONNX Runtime проверяет реальный каталог внешних весов. В HF-кэше
    # модель и веса указывают на разные blobs; связываем только приватные копии.
    for path in target.rglob('*'):
        if path.is_symlink() and path.is_file():
            source = path.resolve(strict=True)
            path.unlink()
            os.link(source, path)
    return model or common.PREFERRED[0]


def smoke() -> dict:
    """Fail closed. No shared Redis, embed URL, Git config, MCP cache or usage log."""
    report = {'ok': False, 'tools': dict.fromkeys(TOOLS, 'unverified')}
    stage = 'native_dependencies_missing'
    try:
        binaries = native._binaries()
        with tempfile.TemporaryDirectory(prefix='grafit-gate-') as tmp:
            base = Path(tmp).resolve()
            stage = 'model_cache_unavailable'
            model = _model(base)
            env = dict(PATH=os.defpath, HOME=tmp, TMPDIR=tmp, GIT_CONFIG_NOSYSTEM='1',
                       GRAFIT_HOME=str(base / 'state'), GRAFIT_OFFLINE='1', GRAFIT_MCP_REFRESH='0',
                       GRAFIT_TOOLS='developer', GRAFIT_THREADS='2', GRAFIT_HOST='127.0.0.1',
                       HF_HUB_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1', TRANSFORMERS_OFFLINE='1')
            stage = 'fixture_failed'
            root = _fixture(base, _PROJECT, env)
            other = _fixture(base, _OTHER, env)
            stage = 'database_unavailable'
            with _database(base, binaries, env) as port:
                env['GRAFIT_PORT'] = str(port)
                stage = 'index_failed'
                cmd = [*candidate('cli'), '--host', '127.0.0.1', '--port', str(port), 'load',
                       '--threads', '2', '--model', model]
                for project in (root, other):
                    subprocess.run(cmd, env=env, cwd=project, capture_output=True, check=True, timeout=120)
                stage = 'mcp_failed'
                result = probe(root, candidate('mcp_server'), env, _exercise(root, report), timeout=180)
                if result.get('status') != 'verified':
                    return dict(report, error=result.get('error', stage))
                if not all(status == 'passed' for status in report['tools'].values()):
                    return dict(report, error='tool_failed')
                return dict(report, ok=True)
    except (OSError, ValueError, ImportError, RuntimeError, subprocess.SubprocessError) as exc:
        return dict(report, error=stage, type=type(exc).__name__)
