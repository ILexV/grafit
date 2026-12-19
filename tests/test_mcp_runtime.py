"""Upgrade the package visible to one isolated, long-lived stdio server."""
import json
import os
from pathlib import Path
import sys

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import psutil
import pytest

from grafit import _mcp_runtime as runtime, common


def test_live_upgrade_keeps_tool_payloads_and_distinguishes_unknown_processes(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    package = tmp_path / 'grafit'
    package.mkdir()
    init = package / '__init__.py'
    monkeypatch.setattr(common, 'HOME', home)
    monkeypatch.setattr(runtime, '_INIT', init)

    def install(version):
        # Only the release file changes; load the real server and tools from this checkout.
        replacement = package / 'replacement'
        replacement.write_text(f'__version__ = "{version}"\n__path__.append({str(Path(common.__file__).parent)!r})\n')
        replacement.replace(init)

    async def exercise():
        params = StdioServerParameters(command=sys.executable, args=['-B', '-m', 'grafit.mcp_server'],
                                       cwd=str(tmp_path), env={'HOME': str(home), 'GRAFIT_HOME': str(home),
                                       'GRAFIT_MCP_REFRESH': '0', 'GRAFIT_USAGE_LOG': '0', 'GRAFIT_TOOLS': 'status,batch'})
        with anyio.fail_after(12):
            async with stdio_client(params) as streams, ClientSession(*streams) as session:
                await session.initialize()
                marker, = (home / 'mcp-runtime').glob('*.json')
                proc = psutil.Process(int(marker.stem))
                monkeypatch.setattr(psutil, 'process_iter', lambda: iter([proc]))
                args = {'project': 'demo', 'output': 'json'}
                before = await session.call_tool('grafit_status', args)
                assert not before.isError and len(before.content) == 1
                assert runtime.check()[0] == 'ok'

                install('0.3.10')
                after = await session.call_tool('grafit_status', args)
                assert not after.isError and after.content[:1] == before.content
                assert getattr(after, 'structuredContent', None) == getattr(before, 'structuredContent', None)
                warning = after.content[1].text
                assert '0.3.9' in warning and '0.3.10' in warning and 'Перезапустите' in warning
                status, message = runtime.check()
                assert status == 'warning' and '0.3.9' in message and '0.3.10' in message and str(proc.pid) in message
                assert 'неизвестна' not in message and str(tmp_path) not in message

                reply = await session.call_tool('grafit_batch', {'calls': [{'tool': 'status', 'arguments': args}]})
                data, note = reply.content
                assert note.text == warning
                assert json.loads(data.text)['results'][0]['result'] == json.loads(before.content[0].text)
                text = await session.call_tool('grafit_status', {'project': 'demo'})
                assert 'demo' in text.content[0].text and text.content[1].text == warning
                failed = await session.call_tool('grafit_batch', {'calls': []})
                assert failed.isError and warning in failed.content[0].text

                # A record left over from a reused PID is not evidence of the loaded version.
                common.atomic_json(marker, {'created': proc.create_time() - 10, 'version': '0.0.2'})
                os.utime(init, (proc.create_time() + 5,) * 2)
                status, message = runtime.check()
                assert status == 'warning' and 'версия неизвестна' in message and str(proc.pid) in message
                assert '0.0.2' not in message and 'устарел' not in message
                install('0.3.8')
                downgraded = await session.call_tool('grafit_status', args)
                assert downgraded.content == before.content
        assert not marker.exists()

    install('0.3.9')
    anyio.run(exercise)


@pytest.mark.parametrize('argv,detected', [
    (['/bin/grafit', 'mcp'], True),
    (['/bin/python3.12', '/tools/grafit-mcp'], True),
    (['python', '-I', '-m', 'grafit.cli', 'mcp'], True),
    (['python', '-c', 'private', 'grafit', 'mcp'], False),
    (['python', 'other.py', 'grafit-mcp'], False),
    (['grafit', 'doctor'], False),
])
def test_doctor_only_flags_old_entry_points(tmp_path, monkeypatch, argv, detected):
    proc = psutil.Process()
    monkeypatch.setattr(proc, 'name', lambda: 'python')
    monkeypatch.setattr(proc, 'cmdline', lambda: argv)
    monkeypatch.setattr(psutil, 'process_iter', lambda: iter([proc]))
    monkeypatch.setattr(common, 'HOME', tmp_path)
    init = tmp_path / '__init__.py'
    init.write_text('__version__ = "1.1.1"')
    monkeypatch.setattr(runtime, '_INIT', init)
    os.utime(init, (proc.create_time() - 10,) * 2)
    assert runtime.check()[0] == 'ok'
    os.utime(init, (proc.create_time() + 10,) * 2)
    status, message = runtime.check()
    assert (status == 'warning') == detected
    assert ('версия неизвестна' in message) == detected
    assert 'private' not in message and 'other.py' not in message


def test_incomplete_upgrade_never_executes_the_new_package(tmp_path, monkeypatch):
    init = tmp_path / '__init__.py'
    monkeypatch.setattr(runtime, '_INIT', init)
    monkeypatch.setattr(runtime, '__version__', '3.2.1')
    assert runtime.warning() is None
    init.write_text('__version__ = "unfinished')
    assert runtime.warning() is None
    init.write_text("__version__ = '3.2.2'\nraise AssertionError('not safe to import')\n")
    assert '3.2.2' in runtime.warning()
