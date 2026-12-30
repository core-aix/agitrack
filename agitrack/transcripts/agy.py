"""Read Google Antigravity CLI (``agy``) session transcripts into aGiTrack turns.

Antigravity stores each conversation under ``~/.gemini/antigravity-cli`` (overrideable via
``AGY_HOME`` for tests):

* **JSONL transcript** at ``brain/<conversation_id>/.system_generated/logs/transcript.jsonl``
  is the source of truth for conversation content. It is append-only per conversation (resumes
  append to the same file and keep the same conversation id), carrying ``USER_INPUT``,
  ``PLANNER_RESPONSE``, ``SYSTEM_MESSAGE``, and tool-result ``GENERIC`` steps with timestamps,
  model ids, per-step token counts, and tool calls.
* **SQLite summary index** at ``conversation_summaries.db`` (``conversation_summaries`` and
  ``conversation_parents`` tables) maps conversation id -> workspace URIs, title, status,
  parent/child subagent relationships, and last-activity timestamps. Opened read-only so
  aGiTrack never locks or mutates Antigravity's live store, with filesystem fallbacks wherever
  possible.

All record shapes below were verified directly against live ``agy`` transcripts.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from agitrack import paths
from agitrack.backends.base import TokenUsage
from agitrack.fileio import atomic_write_text, read_json_object
from agitrack.proc import UTF8_TEXT, console_isolation_kwargs, resolve_subprocess_command, which_executable
from agitrack.transcripts import capabilities as caps
from agitrack.transcripts import direct
from agitrack.transcripts.edits import content_from_read_output, merge_edits_by_path, seed_file_state, tracked_edit
from agitrack.transcripts.shell_edits import edits_from_shell
from agitrack.transcripts.types import (
    SUBAGENT_LIVE_HORIZON_SECONDS,
    ExportedSession,
    FileEdit,
    SessionRef,
    SessionTurn,
)

# Antigravity wraps human prompts in XML-like tags inside USER_INPUT rows:
# ``<USER_REQUEST>\n...\n</USER_REQUEST>\n<ADDITIONAL_METADATA>...``.
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_WRAPPER_TAGS_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>",
    re.DOTALL,
)
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_SKILL_PATH_RE = re.compile(r"[/\\]skills[/\\]([^/\\]+)[/\\]SKILL\.md$", re.IGNORECASE)
_EFFORT_SUFFIXES = ("-xhigh", "-high", "-medium", "-low", "-max")

# Built-in tool names Antigravity emits for file operations, shell, skills, MCP, and subagents.
_WRITE_TOOLS = frozenset({"write_file", "write_to_file"})
_EDIT_TOOLS = frozenset({"edit_file", "replace_file_content"})
_MULTI_EDIT_TOOLS = frozenset({"multi_replace_file_content"})
_READ_TOOLS = frozenset({"read_file", "view_file"})
_SHELL_TOOLS = frozenset({"run_command"})
_SUBAGENT_SPAWN_TOOLS = frozenset({"invoke_subagent"})
_MCP_CALL_TOOLS = frozenset({"call_mcp_tool"})

# Synthetic prompt label shared with Claude Code for a turn woken by a finished background task
# (see transcripts/claude.py::BACKGROUND_PROMPT_LABELS and commit_engine._is_background_event).
_BACKGROUND_TURN_LABEL = "(background task completed)"
_BACKGROUND_TASK_MSG_RE = re.compile(
    r"\[Message\].*?(?:Task id\b|finished|canceled|cancelled)", re.DOTALL | re.IGNORECASE
)
# Cap on the programmatic-session marker list we keep in aGiTrack's own config dir.
_MAX_PROGRAMMATIC_IDS = 500


# --- locating the store ------------------------------------------------------


def _agy_home() -> Path:
    """Antigravity CLI's data root. ``AGY_HOME`` overrides it for tests."""
    override = os.environ.get("AGY_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".gemini" / "antigravity-cli"


def _brain_root() -> Path:
    return _agy_home() / "brain"


def _summaries_db() -> Path:
    return _agy_home() / "conversation_summaries.db"


def _settings_path() -> Path:
    return _agy_home() / "settings.json"


def _programmatic_store_path() -> Path:
    """Where aGiTrack remembers conversation ids created by its OWN bare (summarizer) runs.

    Stored under aGiTrack's config dir (or inside ``AGY_HOME`` when overridden in tests) so
    aGiTrack never writes into the user's live ``~/.gemini/antigravity-cli`` tree."""
    if os.environ.get("AGY_HOME"):
        return _agy_home() / ".agitrack-programmatic.json"
    return Path.home() / ".agitrack" / "agy-programmatic.json"


def mark_programmatic(session_id: str) -> None:
    """Mark a conversation id as created by aGiTrack's own bare (summarizer/lesson) call."""
    if not session_id:
        return
    path = _programmatic_store_path()
    data = read_json_object(path)
    ids = [str(x) for x in data.get("ids") or [] if isinstance(x, str) and x]
    if session_id in ids:
        return
    ids.append(session_id)
    del ids[:-_MAX_PROGRAMMATIC_IDS]
    try:
        atomic_write_text(path, json.dumps({"ids": ids}, indent=2) + "\n")
    except OSError:
        pass


def _programmatic_ids() -> set[str]:
    data = read_json_object(_programmatic_store_path())
    raw = data.get("ids")
    if not isinstance(raw, list):
        return set()
    return {str(x) for x in raw if isinstance(x, str) and x}


def watch_roots() -> list[Path]:
    """Directories whose contents change when a new Antigravity conversation appears."""
    return [_agy_home(), _brain_root()]


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _query(sql: str, params: tuple = ()) -> list[dict]:
    """Run a read-only query against ``conversation_summaries.db``, returning [] on failure.

    Tries ``mode=ro`` first (sees live WAL rows without taking write locks) and falls back to
    ``immutable=1`` if the directory is read-only or locked."""
    db = _summaries_db()
    if not _safe_is_file(db):
        return []
    for mode in ("mode=ro", "immutable=1"):
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(f"file:{db}?{mode}", uri=True, timeout=0.5)
            connection.row_factory = sqlite3.Row
            rows = connection.execute(sql, params).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error:
            continue
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
    return []


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _transcript_path_for_id(session_id: str) -> Path:
    return _brain_root() / session_id / ".system_generated" / "logs" / "transcript.jsonl"


def _full_transcript_path_for_id(session_id: str) -> Path:
    return _brain_root() / session_id / ".system_generated" / "logs" / "transcript_full.jsonl"


def session_transcript_path(session_id: str) -> Path | None:
    """The conversation's live transcript file to ``stat`` as a turn-end liveness signal."""
    if not session_id:
        return None
    primary = _transcript_path_for_id(session_id)
    if _safe_is_file(primary):
        return primary
    full = _full_transcript_path_for_id(session_id)
    if _safe_is_file(full):
        return full
    return None


def session_transcript_size(repo: Path, session_id: str) -> int | None:
    path = session_transcript_path(session_id)
    if path is None:
        return None
    try:
        return path.stat().st_size
    except OSError:
        return None


def _id_from_path(path: Path) -> str | None:
    """Recover a conversation id from ``.../brain/<id>/.system_generated/logs/transcript*.jsonl``
    or from a shared cache filename ``<owner>--<id>.jsonl``."""
    parts = path.parts
    for index, part in enumerate(parts):
        if part == "brain" and index + 1 < len(parts):
            candidate = parts[index + 1]
            if candidate and not candidate.startswith("."):
                return candidate
    stem = path.stem
    if "--" in stem:
        return stem.rsplit("--", 1)[-1] or None
    match = _UUID_RE.search(stem)
    return match.group(0) if match else None


# --- URI and timestamp helpers -----------------------------------------------


def _uri_to_path(uri: str) -> str:
    """Turn a ``file:///path/to/repo`` URI (or plain path) into a local path string."""
    text = str(uri or "").strip()
    if not text:
        return ""
    if text.startswith("file://"):
        parsed = urllib.parse.urlparse(text)
        decoded = urllib.parse.unquote(parsed.path)
        # Windows file URIs: standard `file:///C:/Users/...` -> `/C:/Users/...`, or
        # two-slash `file://C:/Users/...` where urlparse places `C:` in netloc.
        if len(parsed.netloc) == 2 and parsed.netloc[1] == ":":
            return f"{parsed.netloc}{decoded}"
        if len(decoded) >= 3 and decoded[0] == "/" and decoded[2] == ":":
            decoded = decoded[1:]
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            decoded = f"//{parsed.netloc}{decoded}"
        return decoded
    return text


def _parse_workspace_uris(raw: object) -> list[str]:
    """Decode the ``workspace_uris`` JSON column into normalized path strings."""
    items: list[object] = []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
            if isinstance(decoded, list):
                items = decoded
            elif isinstance(decoded, str):
                items = [decoded]
        except (json.JSONDecodeError, ValueError):
            items = [raw]
    out: list[str] = []
    for item in items:
        if isinstance(item, str):
            converted = _uri_to_path(item)
            if converted:
                out.append(converted)
    return out


def _parse_timestamp(value: object) -> float | None:
    """Parse an ISO-8601 / SQLite datetime string or numeric epoch into epoch seconds."""
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        stamp = dt.timestamp()
        return stamp if stamp > 0 else None
    except ValueError:
        return None


def _row_time(row: dict) -> int | None:
    stamp = _parse_timestamp(row.get("created_at") or row.get("timestamp"))
    return int(stamp) if stamp is not None else None


def _same_repo(directory: object, repo: Path) -> bool:
    if not isinstance(directory, str) or not directory.strip():
        return False
    try:
        return os.path.normcase(os.path.realpath(directory)) == os.path.normcase(os.path.realpath(str(repo)))
    except OSError:
        return False


def _within_directory(directory: Path, candidate: str) -> bool:
    if not candidate:
        return False
    try:
        cand_real = os.path.realpath(candidate)
        dir_real = os.path.realpath(str(directory))
        return paths.under(cand_real, dir_real) and not paths.in_nested_repo(dir_real, cand_real)
    except OSError:
        return False


# --- reading and decoding transcript rows ------------------------------------


def _read_rows(path: Path) -> list[dict]:
    """Parse a JSONL transcript, tolerating a half-written trailing line."""
    rows: list[dict] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _decode_arg(value: object) -> object:
    """Decode one tool-call argument value.

    Antigravity's ``transcript.jsonl`` serialises each tool-call argument value as a JSON string
    (e.g. ``{"Path": "\"/tmp/foo.txt\"", "Overwrite": "true"}``). Decoding strings with
    ``json.loads`` recovers the real string/bool/list/dict, while falling back to the raw value
    handles plain un-quoted values in synthetic or older transcripts."""
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped:
        return value
    if stripped[0] in ('"', "{", "[", "t", "f", "n") or stripped[0].isdigit() or stripped[0] == "-":
        try:
            return json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            return value
    return value


def _decoded_args(raw_args: object) -> dict[str, object]:
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            raw_args = parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, ValueError):
            raw_args = {}
    if not isinstance(raw_args, dict):
        return {}
    return {str(key): _decode_arg(val) for key, val in raw_args.items()}


def _unwrap_user_prompt(content: object) -> str:
    """Extract the human prompt out of an Antigravity ``USER_INPUT`` row's ``content``."""
    if not isinstance(content, str) or not content.strip():
        return ""
    match = _USER_REQUEST_RE.search(content)
    if match:
        return match.group(1).strip()
    cleaned = _WRAPPER_TAGS_RE.sub("", content).strip()
    return cleaned


def _split_model_and_effort(model: str | None) -> tuple[str | None, str | None]:
    """Split Antigravity's combined ``<model>-<effort>`` id into ``(base_model, effort)``.

    Antigravity's transcript stamps the reasoning effort into the model string itself
    (e.g. ``gemini-4-neon-high``, ``claude-opus-5-5-low``). Separating the suffix keeps
    ``model`` consistent with Claude Code, Codex, and OpenCode (grouping all effort levels
    under one model on the dashboard and letting the summarizer pass ``--effort low``)
    while recording the effort in ``reasoning_effort``."""
    if not model or not model.strip():
        return None, None
    cleaned = model.strip()
    lowered = cleaned.lower()
    for suffix in _EFFORT_SUFFIXES:
        if lowered.endswith(suffix) and len(cleaned) > len(suffix):
            return cleaned[: -len(suffix)], suffix[1:]
    return cleaned, None


def _infer_reasoning_effort(model: str | None, *, has_thinking: bool = False) -> str | None:
    """Infer reasoning effort from Antigravity's model id suffix (e.g. ``gemini-4-neon-high``)
    or from the presence of thinking content / thinking tokens."""
    _, effort = _split_model_and_effort(model)
    if effort:
        return effort
    return "on" if has_thinking else None


def _step_tokens(row: dict, *, subagent: bool = False) -> TokenUsage:
    """Convert one ``PLANNER_RESPONSE`` row's token fields into aGiTrack's :class:`TokenUsage`.

    Verified against live Antigravity transcripts and ``--output-format json``:
    * ``input_tokens`` is already FRESH (uncached) input — ``cache_read_tokens`` is separate,
      so total prompt context is ``input_tokens + cache_read_tokens``.
    * ``output_tokens`` includes ``thinking_tokens`` when reported; subtract thinking out so
      ``output`` and ``reasoning`` do not overlap.
    """
    inp = _int(row.get("input_tokens"))
    cache_read = _int(row.get("cache_read_tokens"))
    cache_write = _int(row.get("cache_write_tokens"))
    output_total = _int(row.get("output_tokens"))
    reasoning = _int(row.get("thinking_tokens") or row.get("reasoning_tokens"))
    output = max(0, output_total - reasoning)
    if subagent:
        return TokenUsage(
            subagent_input=inp,
            subagent_output=output,
            subagent_reasoning=reasoning,
            subagent_cache_read=cache_read,
            subagent_cache_write=cache_write,
        )
    context = inp + cache_read
    return TokenUsage(
        context=context or None,
        total=output_total,
        input=inp,
        output=output,
        reasoning=reasoning,
        cache_read=cache_read,
        cache_write=cache_write,
    )


def _strip_read_header(content: str) -> str:
    """Strip Antigravity's ``read_file`` metadata prefix (Created At / Showing lines ...) so
    ``content_from_read_output`` can parse the numbered file lines."""
    lines = content.splitlines()
    start = 0
    for idx, line in enumerate(lines):
        if line.startswith("Showing lines "):
            start = idx + 1
            break
    # Antigravity formats numbered lines as ``1: text`` -> normalise to ``1\ttext`` for
    # edits.content_from_read_output.
    body = lines[start:]
    normalized: list[str] = []
    for line in body:
        m = re.match(r"^(\d+): (.*)$", line)
        if m:
            normalized.append(f"{m.group(1)}\t{m.group(2)}")
        else:
            normalized.append(line)
    return "\n".join(normalized)


def _edits_from_tool_call(
    name: str, args: dict[str, object], file_state: dict[str, str], *, cwd: str = ""
) -> list[FileEdit]:
    """Reconstruct file edits from an Antigravity tool call."""
    lowered = name.lower()
    if lowered in _WRITE_TOOLS:
        path = str(args.get("Path") or args.get("TargetFile") or args.get("path") or "").strip()
        content = args.get("Content")
        if content is None:
            content = args.get("CodeContent")
        if content is None:
            content = args.get("content")
        if path and isinstance(content, str):
            edit = tracked_edit(file_state, path, write=content)
            return [edit] if edit is not None else []
        return []

    if lowered in _EDIT_TOOLS:
        path = str(args.get("Path") or args.get("TargetFile") or args.get("path") or "").strip()
        target = args.get("Target")
        if target is None:
            target = args.get("TargetContent")
        replacement = args.get("Replacement")
        if replacement is None:
            replacement = args.get("ReplacementContent")
        if path and isinstance(target, str) and isinstance(replacement, str):
            edit = tracked_edit(file_state, path, subedits=[(target, replacement)])
            return [edit] if edit is not None else []
        return []

    if lowered in _MULTI_EDIT_TOOLS:
        path = str(args.get("TargetFile") or args.get("Path") or args.get("path") or "").strip()
        chunks = args.get("ReplacementChunks")
        if path and isinstance(chunks, list):
            subedits: list[tuple[str, str]] = []
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                old = chunk.get("TargetContent")
                new = chunk.get("ReplacementContent")
                if isinstance(old, str) and isinstance(new, str):
                    subedits.append((old, new))
            if subedits:
                edit = tracked_edit(file_state, path, subedits=subedits)
                return [edit] if edit is not None else []
        return []

    if lowered in _SHELL_TOOLS:
        command = args.get("CommandLine") or args.get("command")
        workdir = str(args.get("Cwd") or args.get("cwd") or cwd or "")
        if isinstance(command, str) and command.strip():
            return edits_from_shell(file_state, command, cwd=workdir)
        return []

    return []


def _classify_tool_call(name: str, args: dict[str, object], turn: dict, active_skills: list[str]) -> None:
    """Record capability provenance (MCP tools, skills, subagents) from one tool call."""
    lowered = name.lower()
    if lowered in _MCP_CALL_TOOLS:
        server = str(args.get("ServerName") or args.get("server") or "").strip()
        tool = str(args.get("ToolName") or args.get("tool") or "").strip()
        if server and tool:
            # Synthesize Claude's self-describing ``mcp__<server>__<tool>`` spelling so
            # ``capabilities.collect`` splits it without needing config lookup.
            turn["tool_names"].append(f"mcp__{server}__{tool}")
            return
    turn["tool_names"].append(name)

    if lowered in _SUBAGENT_SPAWN_TOOLS:
        role = str(args.get("Role") or args.get("TypeName") or args.get("name") or "").strip()
        turn["subagents"].append(role or name)
    elif lowered in _READ_TOOLS:
        path = str(args.get("Path") or args.get("AbsolutePath") or args.get("path") or "").strip()
        match = _SKILL_PATH_RE.search(path)
        if match:
            skill_name = match.group(1).strip()
            if skill_name and skill_name not in active_skills:
                active_skills.append(skill_name)


def _extract_subagent_ids_from_result(content: str) -> list[str]:
    """Find child conversation ids mentioned in an ``invoke_subagent`` tool result."""
    if not content:
        return []
    lowered = content.lower()
    if "conversation" not in lowered and "subagent" not in lowered:
        return []
    return list(dict.fromkeys(_UUID_RE.findall(content)))


# The sources a prompt a PERSON sent is recorded with.
_HUMAN_SOURCES = ("USER_EXPLICIT", "USER", "USER_QUEUED")


def _new_turn(step_index: int, prompt: str, stamp: int | None, *, backend_version: str | None) -> dict:
    return {
        "user_step_index": step_index,
        "assistant_step_index": None,
        "user_prompt": prompt,
        "agent_messages": [],
        "tool_names": [],
        "skills": [],
        "subagents": [],
        "child_ids": [],
        "tokens": TokenUsage(),
        "model": None,
        "reasoning_effort": None,
        "backend_version": backend_version,
        "started_at": stamp,
        "ended_at": stamp,
        "complete": False,
        "interrupted": False,
        "compaction_count": 0,
        "queued_followups": [],
        "queued_followup_times": [],
        "edits": [],
        "error": "",
        "pending_tool_calls": False,
        "last_status": "",
    }


def parse_rows(
    rows: list[dict],
    *,
    collect_edits: bool = False,
    mcp_servers=(),
    subagent_work: "dict[str, _ChildWork] | None" = None,
    cwd: str = "",
    backend_version: str | None = None,
    session_idle: bool | None = None,
) -> list[SessionTurn]:
    """Antigravity JSONL transcript rows -> :class:`SessionTurn` objects, one per user prompt."""
    turns: list[SessionTurn] = []
    file_state: dict[str, str] = {}
    active_skills: list[str] = []
    current: dict | None = None
    pending_read_paths: list[str] = []
    pending_subagent_results = 0
    pending_compactions = 0
    # The step of a message (a sub-agent's report, "gone idle") that reached the agent after it had
    # finished its reply, waiting to see whether the agent answers it.
    woken_by: tuple[int, int | None] | None = None

    def finalize(turn: dict, *, is_last: bool) -> SessionTurn:
        messages = [m for m in turn["agent_messages"] if m]
        tokens: TokenUsage = turn["tokens"]
        edits: list[FileEdit] = list(turn["edits"])
        for child_id in dict.fromkeys(turn["child_ids"]):
            work = (subagent_work or {}).get(child_id)
            if work is not None:
                tokens.add(work.tokens)
                edits.extend(work.edits)
        # Skills stay active for the rest of the conversation until context is compacted.
        skills = list(dict.fromkeys([*turn["skills"], *active_skills]))
        capability = caps.collect(
            tool_names=turn["tool_names"],
            skills=skills,
            subagents=turn["subagents"],
            mcp_servers=mcp_servers,
        )
        # Complete when the turn ended on a finished assistant reply with no pending tool calls.
        # For the trailing turn, also respect the live status from conversation_summaries.db when
        # available: if Antigravity reports CASCADE_RUN_STATUS_IDLE and the turn has a final reply
        # or error, it is finished; while running or waiting on tools, keep complete=False.
        has_final = bool(messages) and not turn["pending_tool_calls"] and turn["last_status"] in ("", "DONE")
        if is_last:
            if session_idle is False:
                complete = False
            elif turn["error"] and not turn["pending_tool_calls"]:
                complete = True
            else:
                complete = has_final
        else:
            complete = has_final or bool(turn["error"])

        user_id = f"step-{turn['user_step_index']}"
        assistant_step = turn["assistant_step_index"]
        assistant_id = f"step-{assistant_step}" if assistant_step is not None and messages else ""
        return SessionTurn(
            user_message_id=user_id,
            assistant_message_id=assistant_id,
            user_prompt=turn["user_prompt"],
            final_response=messages[-1] if messages else "",
            agent_messages=messages,
            tokens=tokens,
            model=turn["model"],
            complete=complete,
            interrupted=turn["interrupted"],
            started_at=turn["started_at"],
            ended_at=turn["ended_at"],
            backend_version=turn["backend_version"],
            reasoning_effort=turn["reasoning_effort"],
            compaction_count=turn["compaction_count"],
            queued_followups=turn["queued_followups"],
            queued_followup_times=turn["queued_followup_times"],
            mcp_servers=capability.mcp_servers,
            mcp_tools=capability.mcp_tools,
            skills=capability.skills,
            subagents=capability.subagents,
            plugins=capability.plugins,
            edits=merge_edits_by_path(edits),
            error=turn["error"],
        )

    for idx, row in enumerate(rows):
        row_type = str(row.get("type") or "").upper()
        source = str(row.get("source") or "").upper()
        status = str(row.get("status") or "").upper()
        step_index = _int(row.get("step_index")) if "step_index" in row else idx
        stamp = _row_time(row)

        if "COMPACT" in row_type or "CHECKPOINT" in row_type:
            active_skills.clear()
            if current is not None:
                current["compaction_count"] += 1
            else:
                pending_compactions += 1
            continue

        if row_type == "USER_INPUT":
            # Only genuine human prompts open turns; ignore system-generated injections.
            if source and source not in _HUMAN_SOURCES:
                continue
            prompt = _unwrap_user_prompt(row.get("content"))
            if not prompt:
                continue
            woken_by = None
            if current is not None:
                turns.append(finalize(current, is_last=False))
            current = _new_turn(step_index, prompt, stamp, backend_version=backend_version)
            if pending_compactions:
                current["compaction_count"] += pending_compactions
                pending_compactions = 0
            if active_skills:
                current["skills"].extend(active_skills)
            pending_read_paths.clear()
            pending_subagent_results = 0
            continue

        if current is None:
            continue

        if stamp is not None:
            current["ended_at"] = stamp

        if row_type == "SYSTEM_MESSAGE":
            # A background task finishing AFTER the agent already yielded its reply wakes the
            # agent up without a user prompt. Open a background-event turn (using the shared
            # `(background task completed)` label) so the previous turn's watermark stays stable
            # and the dashboard's "show answer" threads the follow-up cleanly. A notification
            # arriving mid-turn (while tool calls are still pending) stays part of the current turn.
            raw_sys = row.get("content")
            sys_content = raw_sys if isinstance(raw_sys, str) else ""
            if (
                current is not None
                and current["agent_messages"]
                and not current["pending_tool_calls"]
                and _BACKGROUND_TASK_MSG_RE.search(sys_content)
            ):
                turns.append(finalize(current, is_last=False))
                current = _new_turn(step_index, _BACKGROUND_TURN_LABEL, stamp, backend_version=backend_version)
                if active_skills:
                    current["skills"].extend(active_skills)
                pending_read_paths.clear()
                pending_subagent_results = 0
            elif current["agent_messages"] and not current["pending_tool_calls"] and "[Message]" in sys_content:
                woken_by = (step_index, stamp)
            continue

        if row_type == "PLANNER_RESPONSE":
            if woken_by is not None:
                # The agent is answering a sub-agent's report or notice, not the user: a turn of
                # its own, like any other background event. Left in the finished turn it moved
                # that turn's last message, which a commit may already have recorded, and what it
                # said and spent here was then recorded nowhere. Opened only now, because the
                # agent may never answer, and an open turn would hold commits back.
                turns.append(finalize(current, is_last=False))
                current = _new_turn(woken_by[0], _BACKGROUND_TURN_LABEL, woken_by[1], backend_version=backend_version)
                current["ended_at"] = stamp or current["ended_at"]
                woken_by = None
                if active_skills:
                    current["skills"].extend(active_skills)
                pending_read_paths.clear()
                pending_subagent_results = 0
            raw_model = row.get("model")
            raw_model_str = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
            base_model, parsed_effort = _split_model_and_effort(raw_model_str)
            if base_model:
                current["model"] = base_model
            has_thinking = bool(row.get("thinking")) or _int(row.get("thinking_tokens")) > 0
            effort = parsed_effort or ("on" if has_thinking else None)
            if effort:
                current["reasoning_effort"] = effort
            current["tokens"].add(_step_tokens(row))
            current["last_status"] = status

            content = row.get("content")
            if isinstance(content, str) and content.strip():
                current["agent_messages"].append(content.strip())
                current["assistant_step_index"] = step_index

            tool_calls = row.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                current["pending_tool_calls"] = True
                pending_read_paths.clear()
                pending_subagent_results = 0
                for call in tool_calls:
                    if not isinstance(call, dict):
                        continue
                    tname = str(call.get("name") or "").strip()
                    if not tname:
                        continue
                    targs = _decoded_args(call.get("args"))
                    _classify_tool_call(tname, targs, current, active_skills)
                    if collect_edits:
                        current["edits"].extend(_edits_from_tool_call(tname, targs, file_state, cwd=cwd))
                        if tname.lower() in _READ_TOOLS:
                            rpath = str(targs.get("Path") or targs.get("AbsolutePath") or "").strip()
                            if rpath and targs.get("StartLine") in (None, 1) and targs.get("EndLine") is None:
                                pending_read_paths.append(rpath)
                    if tname.lower() in _SUBAGENT_SPAWN_TOOLS:
                        pending_subagent_results += 1
            else:
                current["pending_tool_calls"] = False

            if status == "ERROR":
                err = row.get("error")
                if isinstance(err, str) and err.strip():
                    current["error"] = " ".join(err.split())
            elif status in ("CANCELLED", "CANCELED", "INTERRUPTED"):
                current["interrupted"] = True
            continue

        # Tool result / GENERIC rows follow a PLANNER_RESPONSE with tool_calls.
        if row_type == "GENERIC" or source == "MODEL":
            result_text = row.get("content") if isinstance(row.get("content"), str) else ""
            if collect_edits and pending_read_paths and result_text:
                rpath = pending_read_paths.pop(0)
                seed_file_state(file_state, rpath, content_from_read_output(_strip_read_header(result_text)))
            if pending_subagent_results > 0 and result_text:
                pending_subagent_results -= 1
                current["child_ids"].extend(_extract_subagent_ids_from_result(result_text))
            continue

    if current is not None:
        turns.append(finalize(current, is_last=True))
    return turns


# --- sub-agents --------------------------------------------------------------


def _child_ids_from_db(session_id: str) -> list[str]:
    if not session_id:
        return []
    found: list[str] = []
    for row in _query(
        "SELECT conversation_id FROM conversation_summaries WHERE parent_conversation_id = ?",
        (session_id,),
    ):
        cid = str(row.get("conversation_id") or "").strip()
        if cid and cid not in found:
            found.append(cid)
    for row in _query(
        "SELECT conversation_id FROM conversation_parents WHERE parent_id = ?",
        (session_id,),
    ):
        cid = str(row.get("conversation_id") or "").strip()
        if cid and cid not in found:
            found.append(cid)
    return found


def _child_ids_in_rows(rows: list[dict]) -> list[str]:
    found: list[str] = []
    pending = 0
    for row in rows:
        row_type = str(row.get("type") or "").upper()
        if row_type == "PLANNER_RESPONSE":
            pending = 0
            for call in row.get("tool_calls") or []:
                if isinstance(call, dict) and str(call.get("name") or "").lower() in _SUBAGENT_SPAWN_TOOLS:
                    pending += 1
        elif pending > 0 and isinstance(row.get("content"), str):
            pending -= 1
            for cid in _extract_subagent_ids_from_result(row["content"]):
                if cid not in found:
                    found.append(cid)
    return found


@dataclass
class _ChildWork:
    """What one sub-agent conversation holds: its delegated consumption and edits (nested
    sub-agents included), and the exchanges the user held with it directly (nested ones' too)."""

    tokens: TokenUsage
    edits: list[FileEdit]
    exchanges: list[SessionTurn] = field(default_factory=list)
    answering: list[str] = field(default_factory=list)
    later: list[direct.Handover] = field(default_factory=list)


def _subagent_work(
    session_id: str,
    rows: list[dict],
    *,
    collect_edits: bool = False,
    cwd: str = "",
    visited: set[str] | None = None,
) -> dict[str, _ChildWork]:
    """Recursively collect subagent tokens and file edits keyed by direct child conversation id."""
    seen = visited if visited is not None else set()
    seen.add(session_id)
    children = list(dict.fromkeys([*_child_ids_from_db(session_id), *_child_ids_in_rows(rows)]))
    names = _child_names_in_rows(rows)
    out: dict[str, _ChildWork] = {}
    for child_id in children:
        if child_id in seen:
            continue
        path = session_transcript_path(child_id)
        if path is None:
            continue
        child_rows = _read_rows(path)
        if not child_rows:
            continue
        nested = _subagent_work(child_id, child_rows, collect_edits=collect_edits, cwd=cwd, visited=seen)
        tokens = TokenUsage()
        for row in child_rows:
            if str(row.get("type") or "").upper() == "PLANNER_RESPONSE":
                tokens.add(_step_tokens(row, subagent=True))
        for inner in nested.values():
            direct.fold_in(inner.tokens, inner.edits, inner.later)
            tokens.add(inner.tokens)
        work = _ChildWork(tokens=tokens, edits=[])
        for inner in nested.values():
            work.exchanges.extend(inner.exchanges)
            work.answering.extend(inner.answering)
        out[child_id] = work
        thread, opened_by_user, handed = _direct_rows(child_rows, child_id)
        if opened_by_user or len(handed) > 1:
            # It was sent more than the task it was launched with. Read it as a conversation, so
            # each exchange with the user (`@name message`) is a turn with its own reply.
            summary = _summary_row(child_id)
            running = summary is not None and str(summary.get("status") or "").upper() == "CASCADE_RUN_STATUS_RUNNING"
            parsed = parse_rows(
                thread,
                collect_edits=collect_edits,
                subagent_work=nested,
                cwd=cwd,
                backend_version=_installed_cli_version(),
                session_idle=False if running else None,
            )
            parts = direct.split(
                parsed,
                tokens,
                from_user=opened_by_user,
                handed=handed,
                agent_id=child_id,
                agent_name=names.get(child_id, ""),
                last_write=_mtime(path),
            )
            for turn in parts.exchanges:
                # Step numbers restart in every conversation, so they are qualified here.
                turn.user_message_id = f"{child_id}:{turn.user_message_id}"
                if turn.assistant_message_id:
                    turn.assistant_message_id = f"{child_id}:{turn.assistant_message_id}"
            work.tokens, work.edits, work.later = parts.tokens, parts.edits, parts.later
            work.exchanges.extend(parts.exchanges)
            if parts.answering:
                work.answering.append(child_id)
        elif collect_edits:
            file_state: dict[str, str] = {}
            for row in child_rows:
                if str(row.get("type") or "").upper() != "PLANNER_RESPONSE":
                    continue
                for call in row.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    tname = str(call.get("name") or "").strip()
                    if tname:
                        work.edits.extend(
                            _edits_from_tool_call(tname, _decoded_args(call.get("args")), file_state, cwd=cwd)
                        )
            for inner in nested.values():
                work.edits.extend(inner.edits)
        work.edits = merge_edits_by_path(work.edits)
    return out


_MESSAGE_SENDER_RE = re.compile(r"\[Message\][^\n]*?\bsender=(\S+)")


def _from_another_agent(content: str, own_id: str) -> bool:
    """Whether a sub-agent's ``SYSTEM_MESSAGE`` was sent by another agent, rather than being a
    notice about its own background work (whose sender is the system, or a task of its own)."""
    match = _MESSAGE_SENDER_RE.search(content)
    return match is not None and match.group(1) != "system" and match.group(1).partition("/")[0] != own_id


def _direct_rows(rows: list[dict], own_id: str) -> tuple[list[dict], set[str], set[str]]:
    """A sub-agent's rows as an ordinary conversation for :func:`parse_rows`; the ids of the
    messages that can open a turn of the user's in it: their own, and the news of a background
    task the sub-agent had started for them; and those of the messages other agents sent it. A
    person's message is a ``USER_INPUT``; the
    delegated task, the main agent's later messages and other agents' are ``SYSTEM_MESSAGE``
    rows, which here open turns of their own so the split falls where the work changed hands.
    One that arrives while the sub-agent is still answering the user stays in that answer."""
    out: list[dict] = []
    opened: set[str] = set()
    handed: set[str] = set()
    for_user: dict[int, bool] = {}  # step -> whether the sub-agent was then answering the user
    with_user = busy = False
    for idx, row in enumerate(rows):
        kind = str(row.get("type") or "").upper()
        source = str(row.get("source") or "").upper()
        step = _int(row.get("step_index")) if "step_index" in row else idx
        if kind == "USER_INPUT" and source in _HUMAN_SOURCES and _unwrap_user_prompt(row.get("content")):
            opened.add(f"step-{step}")
            with_user = busy = True
        elif kind == "PLANNER_RESPONSE":
            busy = bool(row.get("tool_calls"))
        elif kind == "SYSTEM_MESSAGE" and not (with_user and busy):
            content = row.get("content") if isinstance(row.get("content"), str) else ""
            task = _MESSAGE_SENDER_RE.search(content or "")
            launched = task.group(1).rpartition("/task-")[2] if task is not None else ""
            theirs = for_user.get(int(launched), with_user) if launched.isdigit() else with_user
            if theirs:
                opened.add(f"step-{step}")
            # News of a background task belongs to whoever the task was started for: one started
            # for the delegated work and finishing after an exchange goes back to that work.
            sent = _from_another_agent(content or "", own_id)
            if sent:
                handed.add(f"step-{step}")
            if not out or sent or (with_user and not theirs):
                row = {**row, "type": "USER_INPUT", "source": "USER", "content": "(delegated)"}
                opened.discard(f"step-{step}")
                with_user, busy = False, True
            else:
                with_user = theirs
        for_user[step] = with_user
        out.append(row if "step_index" in row else {**row, "step_index": idx})
    return out, opened, handed


def _child_names_in_rows(rows: list[dict]) -> dict[str, str]:
    """``child conversation id -> the name the agent gave it``, from the calls that launched it."""
    names: dict[str, str] = {}
    pending: list[str] = []
    for row in rows:
        if str(row.get("type") or "").upper() == "PLANNER_RESPONSE":
            pending = []
            for call in row.get("tool_calls") or []:
                if isinstance(call, dict) and str(call.get("name") or "").lower() in _SUBAGENT_SPAWN_TOOLS:
                    args = _decoded_args(call.get("args"))
                    pending.append(direct.clean_name(args.get("Role"), args.get("TypeName"), args.get("name")))
        elif pending and isinstance(row.get("content"), str):
            name = pending.pop(0)
            for child_id in _extract_subagent_ids_from_result(row["content"]):
                names.setdefault(child_id, name)
    return names


def live_subagent_ids(session_id: str, rows: list[dict], *, extra_children: list[str] | None = None) -> list[str]:
    """Ids of child subagent conversations still actively running."""
    if not session_id:
        return []
    children = list(dict.fromkeys([*_child_ids_from_db(session_id), *(extra_children or [])]))
    if not children:
        return []
    now = time.time()
    live: list[str] = []
    for child_id in children:
        summary = _summary_row(child_id)
        if summary is None:
            continue
        status = str(summary.get("status") or "").upper()
        running = status == "CASCADE_RUN_STATUS_RUNNING" or bool(summary.get("not_fully_idle"))
        if not running or bool(summary.get("killed")):
            continue
        stamp = _parse_timestamp(summary.get("last_modified_time"))
        path = session_transcript_path(child_id)
        mtime = _mtime(path) if path is not None else 0.0
        fresh = max(stamp or 0.0, mtime)
        if fresh and (now - fresh) <= SUBAGENT_LIVE_HORIZON_SECONDS:
            live.append(child_id)
    return live


# --- session discovery and metadata ------------------------------------------


def _summary_row(session_id: str) -> dict | None:
    if not session_id:
        return None
    rows = _query(
        "SELECT conversation_id, title, preview, last_modified_time, workspace_uris, status, "
        "parent_conversation_id, nesting_depth, not_fully_idle, killed, last_user_input_time "
        "FROM conversation_summaries WHERE conversation_id = ?",
        (session_id,),
    )
    return rows[0] if rows else None


def _all_summary_rows() -> list[dict]:
    return _query(
        "SELECT conversation_id, title, preview, last_modified_time, workspace_uris, status, "
        "parent_conversation_id, nesting_depth, not_fully_idle, killed, last_user_input_time "
        "FROM conversation_summaries ORDER BY last_modified_time DESC"
    )


def _is_subagent_row(row: dict) -> bool:
    if str(row.get("parent_conversation_id") or "").strip():
        return True
    depth = row.get("nesting_depth")
    return isinstance(depth, int) and depth > 0


def _summary_updated(row: dict, transcript: Path | None = None) -> float:
    for key in ("last_modified_time", "last_user_input_time"):
        stamp = _parse_timestamp(row.get(key))
        if stamp is not None:
            return stamp
    return _mtime(transcript) if transcript is not None else 0.0


def _label_from_transcript(path: Path) -> str | None:
    for row in _read_rows(path)[:20]:
        if str(row.get("type") or "").upper() == "USER_INPUT":
            prompt = _unwrap_user_prompt(row.get("content"))
            if prompt:
                first_line = prompt.splitlines()[0].strip()
                return first_line[:80] if first_line else None
    return None


def _make_ref(row: dict, programmatic: set[str]) -> SessionRef:
    cid = str(row.get("conversation_id") or "").strip()
    transcript = session_transcript_path(cid)
    title = str(row.get("title") or "").strip() or None
    if title is None and transcript is not None:
        title = _label_from_transcript(transcript)
    return SessionRef(
        id=cid,
        updated=_summary_updated(row, transcript),
        label=title,
        programmatic=cid in programmatic,
    )


def list_sessions(repo: Path) -> list[SessionRef]:
    """Every top-level Antigravity conversation recorded for ``repo``, newest first."""
    programmatic = _programmatic_ids()
    refs: list[SessionRef] = []
    seen: set[str] = set()
    for row in _all_summary_rows():
        if _is_subagent_row(row):
            continue
        cid = str(row.get("conversation_id") or "").strip()
        if not cid or cid in seen:
            continue
        workspaces = _parse_workspace_uris(row.get("workspace_uris"))
        if any(_same_repo(ws, repo) for ws in workspaces):
            seen.add(cid)
            refs.append(_make_ref(row, programmatic))
    refs.sort(key=lambda r: r.updated, reverse=True)
    return refs


def latest_session_id(repo: Path) -> str | None:
    for ref in list_sessions(repo):
        if not ref.programmatic:
            return ref.id
    return None


def repo_activity(repo: Path) -> float | None:
    """Epoch seconds of the newest human-driven Antigravity activity for ``repo``, or None."""
    programmatic = _programmatic_ids()
    newest: float | None = None
    for row in _all_summary_rows():
        if _is_subagent_row(row):
            continue
        cid = str(row.get("conversation_id") or "").strip()
        if not cid or cid in programmatic:
            continue
        workspaces = _parse_workspace_uris(row.get("workspace_uris"))
        if not any(_same_repo(ws, repo) for ws in workspaces):
            continue
        stamp = _summary_updated(row, session_transcript_path(cid))
        if stamp and (newest is None or stamp > newest):
            newest = stamp
    return newest


def sessions_under(directory: Path) -> list[tuple[SessionRef, str]]:
    """Every top-level conversation recorded in ``directory`` or beneath it, paired with its
    transcript file path."""
    programmatic = _programmatic_ids()
    results: list[tuple[SessionRef, str]] = []
    seen: set[str] = set()
    for row in _all_summary_rows():
        if _is_subagent_row(row):
            continue
        cid = str(row.get("conversation_id") or "").strip()
        if not cid or cid in seen or cid in programmatic:
            continue
        workspaces = _parse_workspace_uris(row.get("workspace_uris"))
        if not any(_within_directory(directory, ws) for ws in workspaces):
            continue
        transcript = session_transcript_path(cid)
        if transcript is None:
            continue
        seen.add(cid)
        results.append((_make_ref(row, programmatic), str(transcript)))
    results.sort(key=lambda item: item[0].updated, reverse=True)
    return results


def list_worktree_sessions(worktrees_root: Path) -> list[tuple[str, SessionRef]]:
    """Every conversation recorded under an aGiTrack worktree beneath ``worktrees_root``."""
    programmatic = _programmatic_ids()
    results: list[tuple[str, SessionRef]] = []
    root_real = os.path.realpath(str(worktrees_root))
    for row in _all_summary_rows():
        if _is_subagent_row(row):
            continue
        cid = str(row.get("conversation_id") or "").strip()
        if not cid or cid in programmatic:
            continue
        for ws in _parse_workspace_uris(row.get("workspace_uris")):
            if not _within_directory(worktrees_root, ws):
                continue
            ws_real = os.path.realpath(ws)
            if ws_real == root_real:
                continue
            rel = os.path.relpath(ws_real, root_real)
            wt_name = rel.split(os.sep, 1)[0]
            if wt_name and wt_name != "..":
                results.append((wt_name, _make_ref(row, programmatic)))
                break
    results.sort(key=lambda item: item[1].updated, reverse=True)
    return results


def recent_sessions(since: float) -> list[tuple[SessionRef, str, Path]]:
    """Top-level conversations active since ``since`` across all workspaces, for cross-repo
    routing."""
    programmatic = _programmatic_ids()
    results: list[tuple[SessionRef, str, Path]] = []
    rows = _all_summary_rows()
    # The user can talk to a sub-agent without its conversation's own file moving, so a
    # sub-agent's activity is its conversation's.
    parents = {str(row.get("conversation_id") or ""): str(row.get("parent_conversation_id") or "") for row in rows}
    spoken: dict[str, float] = {}
    for row in rows:
        root = str(row.get("conversation_id") or "")
        updated = _summary_updated(row)
        if updated < since:
            continue
        for _depth in range(10):  # bounded: a corrupt parent link must not loop
            if not parents.get(root):
                break
            root = parents[root]
        spoken[root] = max(updated, spoken.get(root, 0.0))
    for row in rows:
        if _is_subagent_row(row):
            continue
        cid = str(row.get("conversation_id") or "").strip()
        if not cid or cid in programmatic:
            continue
        transcript = session_transcript_path(cid)
        if transcript is None:
            continue
        updated = max(_summary_updated(row, transcript), _mtime(transcript), spoken.get(cid, 0.0))
        if updated < since:
            continue
        workspaces = _parse_workspace_uris(row.get("workspace_uris"))
        cwd = workspaces[0] if workspaces else ""
        if not cwd:
            continue
        ref = _make_ref(row, programmatic)
        ref.updated = max(ref.updated, updated)
        results.append((ref, cwd, transcript))
    return results


def session_belongs_to_repo(repo: Path, session_id: str) -> bool:
    row = _summary_row(session_id)
    if row is None:
        return False
    return any(_same_repo(ws, repo) for ws in _parse_workspace_uris(row.get("workspace_uris")))


def session_cwd(session_id: str, *, since: float | None = None) -> str | None:
    row = _summary_row(session_id)
    if row is None:
        return None
    if since is not None:
        updated = _summary_updated(row, session_transcript_path(session_id))
        if updated and updated < since:
            return None
    workspaces = _parse_workspace_uris(row.get("workspace_uris"))
    return workspaces[0] if workspaces else None


def recorded_cwd(path: Path) -> str | None:
    """The working directory recorded for the conversation at ``path``, or None."""
    cid = _id_from_path(path)
    if cid:
        cwd = session_cwd(cid)
        if cwd:
            return cwd
    # Shared/materialized transcript on another machine: check if a header row carries workspace.
    for row in _read_rows(path)[:5]:
        ws = row.get("workspace") or row.get("cwd")
        if isinstance(ws, str) and ws.strip():
            return _uri_to_path(ws)
    return None


def session_last_activity(session_id: str) -> float | None:
    if not session_id:
        return None
    row = _summary_row(session_id)
    path = session_transcript_path(session_id)
    if row is not None:
        stamp = _summary_updated(row, path)
        if stamp:
            return stamp
    if path is not None:
        rows = _read_rows(path)
        for item in reversed(rows):
            t = _row_time(item)
            if t is not None:
                return float(t)
        mtime = _mtime(path)
        return mtime if mtime else None
    return None


def session_activity_mtime(session_id: str) -> float | None:
    if not session_id:
        return None
    path = session_transcript_path(session_id)
    mtime = _mtime(path) if path is not None else 0.0
    row = _summary_row(session_id)
    db_stamp = _parse_timestamp(row.get("last_modified_time")) if row is not None else None
    best = max(mtime, db_stamp or 0.0)
    return best if best > 0 else None


def session_model(session_id: str) -> str | None:
    """The most recent base model recorded in ``session_id``'s transcript, or None."""
    path = session_transcript_path(session_id)
    if path is None:
        return None
    for row in reversed(_read_rows(path)):
        model = row.get("model")
        if isinstance(model, str) and model.strip():
            base, _ = _split_model_and_effort(model)
            return base
    return None


@lru_cache(maxsize=1)
def _installed_cli_version() -> str | None:
    """Installed ``agy --version`` dotted version string, cached once per process.

    Antigravity's ``transcript.jsonl`` does not stamp a CLI version per row, so local exports
    resolve the installed binary's version once (best-effort; None when absent)."""
    executable = which_executable("agy")
    if not executable:
        return None
    try:
        result = subprocess.run(
            resolve_subprocess_command([executable, "--version"]),
            **UTF8_TEXT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=5,
            **console_isolation_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    match = re.search(r"\d+\.\d+\.\d+\S*", result.stdout or "")
    return match.group(0) if match else None


def configured_model() -> str | None:
    """The default model configured in ``~/.gemini/antigravity-cli/settings.json``, if any."""
    data = read_json_object(_settings_path())
    for key in ("model", "defaultModel"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


# --- exporting ---------------------------------------------------------------


def export_session(repo: Path, session_id: str, *, collect_edits: bool = False) -> ExportedSession | None:
    path = session_transcript_path(session_id)
    if path is None:
        return None
    return export_session_at(path, collect_edits=collect_edits, repo=repo, session_id=session_id)


def export_session_at(
    path: Path,
    *,
    collect_edits: bool = False,
    repo: Path | None = None,
    session_id: str | None = None,
) -> ExportedSession | None:
    rows = _read_rows(path)
    if not rows:
        return None
    resolved_id = session_id or _id_from_path(path) or ""
    cwd = (session_cwd(resolved_id) if resolved_id else None) or (str(repo) if repo is not None else "")
    summary = _summary_row(resolved_id) if resolved_id else None
    session_idle: bool | None = None
    if summary is not None:
        status = str(summary.get("status") or "").upper()
        # Check ONLY `status`, NOT `not_fully_idle`: Antigravity sets `not_fully_idle = 1`
        # whenever a background shell command (e.g. `gh run watch`, a dev server) is still
        # open even after the turn itself has finished (`CASCADE_RUN_STATUS_IDLE`). Treating
        # `not_fully_idle` as "turn in progress" stalled recording every completed turn for the
        # entire lifetime of any background command.
        if status == "CASCADE_RUN_STATUS_IDLE":
            session_idle = True
        elif status == "CASCADE_RUN_STATUS_RUNNING":
            session_idle = False
    extra_children = _child_ids_in_rows(rows)
    sub_work = _subagent_work(resolved_id, rows, collect_edits=collect_edits, cwd=cwd) if resolved_id else {}
    exchanges = [turn for work in sub_work.values() for turn in work.exchanges]
    turns = parse_rows(
        rows,
        collect_edits=collect_edits,
        mcp_servers=configured_mcp_servers(repo) if repo is not None else (),
        subagent_work=sub_work,
        cwd=cwd,
        backend_version=_installed_cli_version(),
        session_idle=session_idle,
    )
    direct.credit(turns, [part for work in sub_work.values() for part in work.later])
    model = next((t.model for t in reversed(turns) if t.model), None)
    updated = int(max(_mtime(path), (_summary_updated(summary, path) if summary else 0.0))) or None
    live = live_subagent_ids(resolved_id, rows, extra_children=extra_children)
    return ExportedSession(
        session_id=resolved_id,
        model=model,
        updated=updated,
        turns=turns,
        live_subagent_ids=list(
            dict.fromkeys([*live, *(child for work in sub_work.values() for child in work.answering)])
        ),
        direct_turns=sorted(exchanges, key=lambda turn: turn.started_at or 0),
    )


def parse_exported_session(data: object, *, collect_edits: bool = False) -> ExportedSession:
    """Parse a shared Antigravity transcript (JSONL text or list of rows)."""
    rows: list[dict] = []
    if isinstance(data, str):
        for line in data.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(row, dict):
                rows.append(row)
    elif isinstance(data, list):
        rows = [row for row in data if isinstance(row, dict)]
    elif isinstance(data, dict):
        rows = [data]
    turns = parse_rows(rows, collect_edits=collect_edits)
    model = next((t.model for t in reversed(turns) if t.model), None)
    return ExportedSession(session_id="", model=model, updated=None, turns=turns)


# --- sharing and import ------------------------------------------------------


def export_session_raw(repo: Path, session_id: str) -> str | None:
    path = session_transcript_path(session_id)
    if path is None:
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _is_turn_boundary(line: str) -> bool:
    try:
        row = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return False
    if not isinstance(row, dict):
        return False
    return str(row.get("type") or "").upper() == "USER_INPUT"


def cap_shared_transcript(transcript: str, max_bytes: int) -> str:
    """Bound a shared JSONL transcript to ``max_bytes``, keeping the most recent whole turns."""
    if len(transcript.encode("utf-8")) <= max_bytes:
        return transcript
    lines = transcript.splitlines(keepends=True)
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        encoded = len(line.encode("utf-8"))
        if size + encoded > max_bytes:
            break
        kept.append(line)
        size += encoded
    kept.reverse()
    for index, line in enumerate(kept):
        if _is_turn_boundary(line):
            kept = kept[index:]
            break
    else:
        kept = []
    return "".join(kept)


def has_imported_session(repo: Path, session_id: str) -> bool:
    return session_transcript_path(session_id) is not None


def import_shared_session(
    repo: Path, session_id: str, transcript: str, *, overwrite: bool = False, as_id: str | None = None
) -> bool:
    """Install a shared Antigravity transcript under ``brain/<target_id>/.system_generated/logs/``."""
    target_id = as_id or session_id
    if not target_id or not transcript.strip():
        return False
    dest = _transcript_path_for_id(target_id)
    if _safe_is_file(dest) and not overwrite and as_id is None:
        return False
    rows: list[dict] = []
    for line in transcript.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(row, dict):
            rows.append(row)
    if not rows:
        return False
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write("".join(json.dumps(row) + "\n" for row in rows))
    except OSError:
        return False
    return True


def new_import_id() -> str:
    return str(uuid.uuid4())


def prepare_resume(worktree: Path, session_id: str) -> bool:
    """Antigravity resolves conversations by id from its global store regardless of cwd."""
    return bool(session_id)


def retarget_session_cwd(repo: Path, session_id: str, cwd: str, *, git_branch: str | None = None) -> bool:
    """Antigravity opens resumed conversations in the launch cwd without needing transcript
    retargeting, and aGiTrack never mutates its live SQLite database."""
    return False


def forget_session_in(repo: Path, session_id: str) -> bool:
    """Antigravity keeps one global store keyed by conversation id (no per-dir copies)."""
    return False


# --- workspace trust and MCP configuration -----------------------------------


def trusted_workspaces() -> list[str]:
    """Workspace paths the user has already trusted in ``~/.gemini/antigravity-cli/settings.json``."""
    data = read_json_object(_settings_path())
    raw = data.get("trustedWorkspaces")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if isinstance(item, str) and item.strip()]


def trust_args(repo: Path, base_repo: Path | None) -> list[str]:
    """Carry the base repo's existing Antigravity workspace trust onto its aGiTrack worktree.

    Returns ``["--settings", <json>]`` only when ``base_repo`` is already trusted and ``repo``
    is a distinct path not yet in ``trustedWorkspaces``; returns ``[]`` otherwise so aGiTrack
    never fabricates trust for a directory the user has not trusted."""
    if base_repo is None:
        return []
    repo_real = os.path.realpath(str(repo))
    base_real = os.path.realpath(str(base_repo))
    if repo_real == base_real:
        return []
    existing = trusted_workspaces()
    existing_real = {os.path.realpath(p) for p in existing}
    if base_real not in existing_real or repo_real in existing_real:
        return []
    return ["--settings", json.dumps({"trustedWorkspaces": [*existing, repo_real]})]


def configured_mcp_servers(repo: Path) -> frozenset[str]:
    """MCP server names configured for ``repo`` (``.agents/mcp_config.json`` and global)."""
    names: set[str] = set()
    candidates = [
        Path(repo) / ".agents" / "mcp_config.json",
        Path(repo) / ".agent" / "mcp_config.json",
        Path.home() / ".gemini" / "config" / "mcp_config.json",
        _agy_home() / "mcp_config.json",
    ]
    for path in candidates:
        data = read_json_object(path)
        servers = data.get("mcpServers")
        if isinstance(servers, dict):
            for key in servers:
                if isinstance(key, str) and key.strip():
                    names.add(key.strip())
    return frozenset(names)


def looks_like_event_blob(text: str) -> bool:
    """Whether ``text`` is a raw ``agy --output-format stream-json`` / transcript JSON dump."""
    stripped = (text or "").strip()
    if not stripped.startswith("{"):
        return False
    try:
        data = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    return (
        "step_update" in data
        or ("event" in data and data.get("event") in {"init", "step_update", "result"})
        or ("step_index" in data and "type" in data and "source" in data)
    )
