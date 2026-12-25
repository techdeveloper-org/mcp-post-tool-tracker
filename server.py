"""
Post-Tool Tracker MCP Server - Tool usage tracking after every tool call.

Consolidates post-tool-tracker.py (1,724 LOC) into a FastMCP server.
Tracks tool usage, progress, flags, and triggers post-execution workflows.

Responsibilities:
1. Log tool usage to tool-tracker.jsonl (rich activity data)
2. Update session progress (total_progress, tool_counts, modified_files)
3. Clear enforcement flags (task-breakdown, skill-selection) on appropriate tools
4. Track context window usage estimation
5. Enforce task update frequency (warn if >5 calls without TaskUpdate)
6. Complexity-aware phase warning (advisory): complexity >= 6 with no TaskCreate.
   The value is final_decision.complexity of the engine's flow-trace.json, on a
   1-10 scale (not the engine's 1-25 combined score)

Backend: Direct file I/O (session-progress.json, tool-tracker.jsonl, flag files)
Transport: stdio

Tools (6):
  track_tool_usage, increment_progress, clear_enforcement_flag,
  get_progress_status, get_tool_stats, check_commit_readiness
"""

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Annotated

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from utils.path_resolver import get_claude_home, get_config_dir

# mcp 2.0 renamed FastMCP to MCPServer and moved it to mcp.server.mcpserver.
# Both names are probed so this server runs under either major version; the
# API used below (tool decorator, run(transport=...)) is identical in both.
try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # mcp < 2.0
    from mcp.server.fastmcp import FastMCP as MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field
from base.response import to_json
from base.decorators import mcp_tool_handler
from base.persistence import (
    AtomicJsonStore,
    ConcurrentModificationError,
    SessionIdResolver,
)

mcp = MCPServer(
    "post-tool-tracker",
    instructions="Post-tool tracking: progress, flags, metrics after every tool call"
)

# Paths
MEMORY_PATH = get_config_dir()
LOGS_PATH = MEMORY_PATH / "logs"
PROGRESS_FILE = LOGS_PATH / "session-progress.json"
CURRENT_SESSION_FILE = MEMORY_PATH / ".current-session.json"

# Persistence singletons
_progress_store = AtomicJsonStore(PROGRESS_FILE)
_session_resolver = SessionIdResolver(MEMORY_PATH)

# Read-only annotation reused by every tool that only reads tracking state.
_READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

# Progress delta per tool type (complexity-weighted in track_tool_usage)
PROGRESS_DELTA = {
    "Write": 8, "Edit": 5, "NotebookEdit": 5,
    "Bash": 3, "Read": 1, "Grep": 1, "Glob": 1,
    "Agent": 4, "TaskCreate": 2, "TaskUpdate": 1,
    "Skill": 2, "WebSearch": 1, "WebFetch": 1,
}


def _get_session_id() -> str:
    """Get current session ID via SessionIdResolver singleton."""
    return _session_resolver.get()


def _engine_trace_file(session_id: str) -> Path:
    """Return the path of the flow-trace.json the engine wrote.

    Mirrors ai-native-sdlc-engine: the session ID comes from the engine's pointer
    (memory/.current-session.json under CLAUDE_HOME or ~/.claude) when there is
    one, else from ``session_id``. The trace is under SDLC_HOME, then
    CLAUDE_HOME, then ~/.sdlc when it exists or ~/.claude does not, else
    ~/.claude.

    Args:
        session_id: This server's own session ID, used as the fallback.

    Returns:
        The trace path; it may not exist.
    """
    claude = Path.home() / ".claude"
    pointer = Path(os.environ.get("CLAUDE_HOME") or claude) / "memory" / ".current-session.json"
    session_id = SessionIdResolver._read_session_id(pointer, "current_session_id") or session_id
    home = os.environ.get("SDLC_HOME") or os.environ.get("CLAUDE_HOME")
    if not home:
        sdlc = Path.home() / ".sdlc"
        home = sdlc if sdlc.exists() or not claude.exists() else claude
    return Path(home) / "memory" / "logs" / "sessions" / Path(session_id).name / "flow-trace.json"


def _default_progress() -> dict:
    """Default progress state factory."""
    return {
        "session_id": _get_session_id(),
        "total_progress": 0,
        "tool_counts": {},
        "last_tool": "",
        "last_tool_at": "",
        "tasks_created": 0,
        "tasks_completed": 0,
        "errors_seen": 0,
        "modified_files_since_commit": [],
        "content_chars": 0,
        "context_estimate_pct": 0,
        "tools_since_last_update": 0,
    }


def _load_progress() -> dict:
    """Load session progress state via AtomicJsonStore.

    Read-only snapshot for status/reporting tools. Never call this and then
    write the result back with ``_progress_store.save()`` -- any tool that
    derives a new value from the current state must use
    ``_progress_store.modify()`` instead, or a concurrent update is
    silently lost.
    """
    return _progress_store.load(default=_default_progress())


def _log_tool_entry(entry: dict):
    """Append tool entry to tool-tracker.jsonl."""
    session_id = _get_session_id()
    if not session_id:
        return
    session_dir = LOGS_PATH / "sessions" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    tracker_file = session_dir / "tool-tracker.jsonl"
    with open(tracker_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, default=str) + "\n")


def _estimate_context_pct(tool_counts: dict, content_chars: int = 0) -> int:
    """Estimate context window usage percentage."""
    base = 15  # CLAUDE.md + system prompt
    tool_total = sum(tool_counts.values())
    tool_pct = min(40, tool_total * 0.5)
    content_pct = min(35, content_chars / 5000)
    return min(95, int(base + tool_pct + content_pct))


# =============================================================================
# TOOL 1: TRACK TOOL USAGE (Main entry point)
# =============================================================================

@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=False, openWorldHint=False))
@mcp_tool_handler
def track_tool_usage(
    tool_name: Annotated[str, Field(
        description="Tool that was just called, e.g. 'Write', 'Edit', 'Bash', "
                    "'Read'. Determines the progress weight applied.")],
    tool_input: Annotated[str, Field(
        description="JSON object string of the parameters the tool was called "
                    "with. Invalid JSON is treated as an empty parameter set.")] = "{}",
    is_error: Annotated[bool, Field(
        description="True when the tool call failed. Errored calls contribute "
                    "no progress and increment the session error count.")] = False,
    response_chars: Annotated[int, Field(
        ge=0,
        description="Approximate character count of the tool's response, used "
                    "to estimate context-window consumption.")] = 0,
) -> str:
    """Track a completed tool call with rich activity data.

    Updates session progress, logs to tool-tracker.jsonl, handles flag
    clearing, and enforces task update frequency.

    Args:
        tool_name: Tool that was called (Write, Edit, Bash, Read, etc.)
        tool_input: JSON string of tool parameters
        is_error: Whether the tool call resulted in an error
        response_chars: Approximate character count of tool response
    """
    try:
        params = json.loads(tool_input)
    except (json.JSONDecodeError, TypeError):
        params = {}

    try:
        session_id = _get_session_id()

        # Captured once and reused across every compare-and-swap retry of
        # the state mutation below, rather than regenerated per attempt.
        # This is the single logical timestamp for this tool-call event and
        # must match the "ts" already written to the (unretried) JSONL log
        # entry, so the two artifacts agree on when the call happened.
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        warnings = []

        # Load flow-trace for complexity. A missing trace is normal; an
        # unreadable one is reported as a warning rather than silently treated
        # as complexity 0, which would disable phase enforcement invisibly.
        # This reads a different file than the progress store and is not
        # subject to the compare-and-swap race below, so a single read here
        # -- reused across any retry of the state update -- is correct.
        complexity = 0
        trace_file = _engine_trace_file(session_id)
        if trace_file.parent.name not in ("", "sessions"):
            try:
                trace = json.loads(trace_file.read_text(encoding="utf-8"))
                if isinstance(trace, list) and trace:
                    trace = trace[-1]
                if isinstance(trace, dict):
                    complexity = trace.get("final_decision", {}).get("complexity", 0)
            except FileNotFoundError:
                pass
            except (json.JSONDecodeError, OSError, AttributeError, TypeError) as e:
                warnings.append(
                    f"flow-trace unreadable ({type(e).__name__}) - complexity "
                    "checks skipped for this call"
                )

        # Calculate complexity-weighted progress delta. Derived only from
        # this call's own inputs (tool_name, is_error, complexity), never
        # from the progress store, so it is safe to compute once and reuse
        # across every retry of the state mutation.
        base_delta = 0 if is_error else PROGRESS_DELTA.get(tool_name, 0)
        if complexity >= 15 and base_delta > 0:
            delta = max(1, base_delta // 4)
        elif complexity >= 8 and base_delta > 0:
            delta = max(1, base_delta // 2)
        else:
            delta = base_delta

        # Build log entry
        entry = {
            "ts": now,
            "tool": tool_name,
            "status": "error" if is_error else "success",
            "progress_delta": delta,
        }

        # Rich activity data per tool type
        if tool_name in ("Read", "Write", "Edit", "NotebookEdit"):
            fp = params.get("file_path", "") or params.get("notebook_path", "")
            if fp:
                parts = fp.replace("\\", "/").split("/")
                entry["file"] = "/".join(parts[-3:]) if len(parts) > 3 else fp

        if tool_name == "Bash":
            entry["command"] = params.get("command", "")[:200]
        elif tool_name == "Edit":
            old_s = params.get("old_string", "")
            new_s = params.get("new_string", "")
            if old_s or new_s:
                entry["edit_size"] = len(new_s) - len(old_s)
        elif tool_name == "Write":
            content = params.get("content", "")
            if content:
                entry["content_lines"] = content.count("\n") + 1
        elif tool_name == "Grep":
            entry["pattern"] = params.get("pattern", "")[:100]
        elif tool_name == "TaskCreate":
            entry["task_subject"] = params.get("subject", "")[:150]
        elif tool_name == "Skill":
            entry["skill_name"] = params.get("skill", "")

        # A single, unretried append to tool-tracker.jsonl. This must not
        # move inside the state mutator below: the mutator can run more
        # than once per call, and JsonlAppender-style appends are not
        # idempotent, so retrying it would duplicate log lines.
        entry_logged = _log_tool_entry(entry)
        if not entry_logged:
            warnings.append(
                "No active session - tool entry was not persisted to "
                "tool-tracker.jsonl"
            )

        modified_file_path = ""
        if tool_name in ("Write", "Edit", "NotebookEdit") and not is_error:
            fp = params.get("file_path", "")
            if fp:
                modified_file_path = "/".join(fp.replace("\\", "/").split("/")[-3:])

        status_completed = (
            tool_name == "TaskUpdate" and params.get("status", "") == "completed"
        )

        # Flag clearing is a filesystem side effect independent of the
        # progress store: it must run exactly once, driven only by this
        # call's own tool_name/is_error, and must not live inside the
        # mutator passed to modify() below.
        if tool_name == "TaskCreate" and not is_error:
            _clear_flag("task-breakdown-pending", session_id)
        if tool_name in ("Skill", "Task") and not is_error:
            _clear_flag("skill-selection-pending", session_id)

        def _apply(data: dict) -> None:
            """Fold this tool call's effects into the freshly loaded state.

            Runs once per compare-and-swap attempt inside ``modify()``, so
            every field derived from prior state -- total_progress,
            tool_counts, content_chars, the modified-files list,
            tasks_created, tools_since_last_update, tasks_completed -- is
            recomputed from the version that just won the race rather than
            a value captured from an earlier, possibly stale, attempt.
            """
            data["total_progress"] = min(100, data.get("total_progress", 0) + delta)
            tool_counts = data.get("tool_counts", {})
            tool_counts[tool_name] = tool_counts.get(tool_name, 0) + 1
            data["tool_counts"] = tool_counts
            data["last_tool"] = tool_name
            data["last_tool_at"] = now
            content_chars = data.get("content_chars", 0) + response_chars
            data["content_chars"] = content_chars
            data["context_estimate_pct"] = _estimate_context_pct(
                tool_counts, content_chars
            )

            if is_error:
                data["errors_seen"] = data.get("errors_seen", 0) + 1

            if modified_file_path:
                modified = data.get("modified_files_since_commit", [])
                if modified_file_path not in modified:
                    modified.append(modified_file_path)
                data["modified_files_since_commit"] = modified

            if tool_name == "TaskCreate" and not is_error:
                data["tasks_created"] = data.get("tasks_created", 0) + 1

            if tool_name in ("TaskUpdate", "TaskCreate"):
                data["tools_since_last_update"] = 0
            else:
                data["tools_since_last_update"] = (
                    data.get("tools_since_last_update", 0) + 1
                )

            if status_completed:
                data["tasks_completed"] = data.get("tasks_completed", 0) + 1

        state = _progress_store.modify(_apply, default=_default_progress())

        # Read the published values back from what modify() actually
        # persisted rather than from any local variable computed during a
        # (possibly losing) attempt, so a warning can never disagree with
        # what was stored.
        tools_since = state.get("tools_since_last_update", 0)
        if tools_since > 5 and tool_name in ("Write", "Edit", "Bash", "NotebookEdit"):
            if complexity >= 3:
                warnings.append(
                    f"{tools_since} tool calls since last TaskUpdate - "
                    "update every 2-3 calls (max 5)"
                )

        if complexity >= 6 and state.get("tasks_created", 0) == 0:
            if tool_name in ("Write", "Edit", "NotebookEdit"):
                warnings.append(
                    f"Complexity={complexity} (scale 1-10) but 0 tasks created - "
                    "phased execution is advised for complexity >= 6 (advisory)"
                )

        return to_json({
            "success": True,
            "tool": tool_name,
            "progress_delta": delta,
            "total_progress": state["total_progress"],
            "context_estimate_pct": state["context_estimate_pct"],
            "warnings": warnings,
            "entry_logged": entry_logged,
            "session_id": session_id
        })
    except (ConcurrentModificationError, TimeoutError):
        raise
    except Exception as e:
        return to_json({"success": False, "error": str(e)})


def _clear_flag(flag_name: str, session_id: str):
    """Clear an enforcement flag."""
    if not session_id:
        return
    # New location
    fp = LOGS_PATH / "sessions" / session_id / "flags" / f"{flag_name}.json"
    fp.unlink(missing_ok=True)
    # Legacy
    legacy = get_claude_home() / f".{flag_name}-{session_id}.json"
    legacy.unlink(missing_ok=True)


# =============================================================================
# TOOL 2: INCREMENT PROGRESS (Manual)
# =============================================================================

@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=False, openWorldHint=False))
@mcp_tool_handler
def increment_progress(
    delta: Annotated[int, Field(
        ge=1, le=20,
        description="Progress points to add, 1 through 20. Total progress is "
                    "capped at 100.")] = 5,
    reason: Annotated[str, Field(
        description="Why progress is being incremented, for the audit trail.")] = "",
) -> str:
    """Manually increment session progress.

    Args:
        delta: Progress increment (1-20)
        reason: Reason for increment
    """
    try:
        def _bump(data: dict) -> None:
            """Add delta to total_progress, recomputed from the fresh dict
            on every compare-and-swap retry so a concurrent tool call's
            increment is never overwritten.
            """
            data["total_progress"] = min(100, data.get("total_progress", 0) + delta)

        state = _progress_store.modify(_bump, default=_default_progress())
        return to_json({
            "success": True,
            "total_progress": state["total_progress"],
            "delta": delta,
            "reason": reason
        })
    except (ConcurrentModificationError, TimeoutError):
        raise
    except Exception as e:
        return to_json({"success": False, "error": str(e)})


# =============================================================================
# TOOL 3: CLEAR ENFORCEMENT FLAG
# =============================================================================

@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True,
    idempotentHint=True, openWorldHint=False))
@mcp_tool_handler
def clear_enforcement_flag(
    flag_name: Annotated[str, Field(
        description="Flag to clear for the current session: "
                    "'task-breakdown-pending' or 'skill-selection-pending'.")],
) -> str:
    """Clear a specific enforcement flag for current session.

    Args:
        flag_name: 'task-breakdown-pending' or 'skill-selection-pending'
    """
    try:
        session_id = _get_session_id()
        _clear_flag(flag_name, session_id)
        return to_json({
            "success": True,
            "cleared": flag_name,
            "session_id": session_id
        })
    except Exception as e:
        return to_json({"success": False, "error": str(e)})


# =============================================================================
# TOOL 4: GET PROGRESS STATUS
# =============================================================================

@mcp.tool(annotations=_READ_ONLY)
@mcp_tool_handler
def get_progress_status() -> str:
    """Get current session progress snapshot."""
    try:
        state = _load_progress()
        return to_json({
            "success": True,
            "total_progress": state.get("total_progress", 0),
            "tasks_created": state.get("tasks_created", 0),
            "tasks_completed": state.get("tasks_completed", 0),
            "errors_seen": state.get("errors_seen", 0),
            "tool_counts": state.get("tool_counts", {}),
            "total_tool_calls": sum(state.get("tool_counts", {}).values()),
            "last_tool": state.get("last_tool", ""),
            "modified_files": state.get("modified_files_since_commit", []),
            "context_estimate_pct": state.get("context_estimate_pct", 0),
            "tools_since_last_update": state.get("tools_since_last_update", 0),
            "session_id": state.get("session_id", "")
        })
    except Exception as e:
        return to_json({"success": False, "error": str(e)})


# =============================================================================
# TOOL 5: GET TOOL STATS
# =============================================================================

@mcp.tool(annotations=_READ_ONLY)
@mcp_tool_handler
def get_tool_stats() -> str:
    """Get detailed tool usage statistics for current session."""
    try:
        session_id = _get_session_id()
        tracker_file = LOGS_PATH / "sessions" / session_id / "tool-tracker.jsonl"

        if not tracker_file.exists():
            return to_json({"success": True, "entries": 0, "message": "No tool tracker data"})

        entries = []
        for line in tracker_file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    entries.append(json.loads(line))
                except (json.JSONDecodeError, TypeError):
                    continue

        # Compute stats
        by_tool = {}
        errors = 0
        files_modified = set()
        for e in entries:
            tool = e.get("tool", "unknown")
            by_tool[tool] = by_tool.get(tool, 0) + 1
            if e.get("status") == "error":
                errors += 1
            if e.get("file") and e.get("tool") in ("Write", "Edit"):
                files_modified.add(e["file"])

        return to_json({
            "success": True,
            "session_id": session_id,
            "total_entries": len(entries),
            "by_tool": by_tool,
            "errors": errors,
            "files_modified": sorted(files_modified),
            "files_modified_count": len(files_modified),
            "first_entry": entries[0].get("ts", "") if entries else "",
            "last_entry": entries[-1].get("ts", "") if entries else "",
        })
    except Exception as e:
        return to_json({"success": False, "error": str(e)})


# =============================================================================
# TOOL 6: CHECK COMMIT READINESS
# =============================================================================

@mcp.tool(annotations=_READ_ONLY)
@mcp_tool_handler
def check_commit_readiness() -> str:
    """Check if auto-commit should be triggered based on modified files."""
    try:
        state = _load_progress()
        modified = state.get("modified_files_since_commit", [])
        progress = state.get("total_progress", 0)
        tasks_completed = state.get("tasks_completed", 0)

        should_commit = (
            len(modified) >= 3 or
            (progress >= 50 and len(modified) >= 1) or
            tasks_completed > 0
        )

        return to_json({
            "success": True,
            "should_commit": should_commit,
            "modified_files": modified,
            "modified_count": len(modified),
            "progress": progress,
            "tasks_completed": tasks_completed,
            "reason": (
                "3+ files modified" if len(modified) >= 3 else
                "Progress >= 50% with changes" if progress >= 50 and modified else
                "Task completed with changes" if tasks_completed > 0 else
                "Not enough changes yet"
            )
        })
    except Exception as e:
        return to_json({"success": False, "error": str(e)})


if __name__ == "__main__":
    mcp.run(transport="stdio")
