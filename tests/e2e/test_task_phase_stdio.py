"""E2E tests over stdio: the engine's flow-trace is read and no data/ tree is made.

The real server runs from a copy of this repository, offline, with a throwaway
home folder.
"""

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

_ROOT = Path(__file__).resolve().parents[2]
_PASSED_ON = ("PATH", "SYSTEMROOT", "TEMP", "TMP")


def _write_trace(home: Path, complexity: int) -> None:
    """Write a session pointer and a flow-trace where the engine writes them.

    Args:
        home: Throwaway home folder.
        complexity: Value of final_decision.complexity.
    """
    memory = home / ".claude" / "memory"
    session = memory / "logs" / "sessions" / "SESSION-1"
    session.mkdir(parents=True)
    (memory / ".current-session.json").write_text(json.dumps({"current_session_id": "SESSION-1"}), encoding="utf-8")
    trace = {"final_decision": {"complexity": complexity}}
    (session / "flow-trace.json").write_text(json.dumps(trace), encoding="utf-8")


async def _track(server: Path, home: Path) -> dict:
    """Start the server and report one Write call to it.

    Args:
        server: server.py of the copied repository.
        home: Throwaway home folder.

    Returns:
        dict: The tool's JSON reply.
    """
    env = {name: os.environ[name] for name in _PASSED_ON if name in os.environ}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PYTHONPATH=os.pathsep.join(filter(None, sys.path)),
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    params = StdioServerParameters(command=sys.executable, args=[str(server)], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            reply = await session.call_tool("track_tool_usage", {"tool_name": "Write"})
    return json.loads(reply.content[0].text)


@pytest.fixture
def server(tmp_path: Path) -> Path:
    """Copy the repository two levels deep, so a stray data/ folder is visible.

    Args:
        tmp_path: Temporary directory.

    Returns:
        Path: The copied server.py.
    """
    copy = tmp_path / "workspace" / "repo"
    shutil.copytree(_ROOT, copy, ignore=shutil.ignore_patterns(".git", "tests", "__pycache__"))
    return copy / "server.py"


@pytest.mark.parametrize("complexity, warned", [(7, True), (3, False)])
def test_engine_trace_complexity_drives_the_warning(
    tmp_path: Path, server: Path, complexity: int, warned: bool
) -> None:
    """Complexity 7 from the engine's trace warns about missing tasks and 3 does not."""
    home = tmp_path / "home"
    _write_trace(home, complexity)

    reply = asyncio.run(_track(server, home))

    assert any("0 tasks created" in warning for warning in reply["warnings"]) is warned


def test_no_data_tree_outside_the_home_folder(tmp_path: Path, server: Path) -> None:
    """Without ~/.claude/memory the fallback is under home, not beside the repository."""
    home = tmp_path / "home"
    home.mkdir()

    asyncio.run(_track(server, home))

    assert not (tmp_path / "workspace" / "data").exists()
    assert not (tmp_path / "data").exists()
    assert (home / ".claude-insight" / "data").is_dir()
