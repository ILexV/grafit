"""MCP stdio over the actual SDK. Never run a command from a project config."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys


# Exercise the candidate package even when launched from a checkout or staging area.
# -I prevents a repository's grafit.py/sitecustomize.py shadowing the candidate.
def candidate(module: str) -> list[str]:
    package = str(Path(__file__).resolve().parents[1])
    return [sys.executable, '-I', '-B', '-c',
            f'import sys;sys.path.insert(0,{package!r});from grafit.{module} import main;main()']


async def call(session, name, args):
    reply = await session.call_tool(name, args)
    if reply.isError:
        return None
    data = getattr(reply, 'structuredContent', None)
    if isinstance(data, dict) and list(data) == ['result']:
        data = data['result']
    if data is None and reply.content:
        data = getattr(reply.content[0], 'text', None)
    if isinstance(data, str) and data.lstrip().startswith(('{', '[')):
        try:
            return json.loads(data)
        except ValueError:
            return None
    return data


def probe(root, command, env, run, timeout=15):
    """Bound initialization, pagination and calls together; never relay stderr or tool output."""
    try:
        import anyio
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError:
        return {'status': 'unsupported', 'error': 'mcp_sdk_missing'}

    async def connect():
        params = StdioServerParameters(command=command[0], args=command[1:], cwd=str(root), env=env)
        with open(os.devnull, 'w') as sink, anyio.fail_after(timeout):
            async with stdio_client(params, errlog=sink) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    init = await session.initialize()
                    if init.serverInfo.name != 'grafit' or not init.capabilities.tools:
                        return {'status': 'unsupported', 'error': 'wrong_server'}
                    tools = set()
                    cursor = None
                    for _ in range(32):
                        page = await session.list_tools(cursor=cursor)
                        tools.update(t.name for t in page.tools)
                        cursor = page.nextCursor
                        if not cursor:
                            return await run(session, tools)
                    return {'status': 'unsupported', 'error': 'pagination_limit'}

    try:
        return anyio.run(connect)
    except TimeoutError:
        return {'status': 'unverified', 'error': 'mcp_timeout'}
    except Exception as exc:  # SDK wraps subprocess/transport errors in nested task groups.
        return {'status': 'unverified', 'error': 'mcp_failed', 'type': type(exc).__name__}
