from __future__ import annotations

import json
import os
from agitrack.backends.opencode_settings import INTERNAL_CALL_ENV, internal_call_env
from agitrack.env import getenv_compat
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from agitrack import paths
from agitrack.backends.base import TokenUsage
from agitrack.fileio import safe_is_dir

# Bind the transcript dataclasses (and the git-free edit reconstruction that depends only on
# them) BEFORE importing ``agitrack.sessions`` below: that package pulls in
# ``agitrack.commits.actions``, which imports ``SessionTurn`` back from this module, so these
# names must already exist here or that cycle fails when opencode is the first module imported.
from agitrack.transcripts import capabilities, direct
from agitrack.transcripts.shell_edits import edits_from_shell
from agitrack.transcripts.types import ExportedSession, FileEdit, SessionRef, SessionTurn, turns_after
from agitrack.transcripts.edits import (
    content_from_read_output,
    edits_from_apply_patch,
    seed_file_state,
    tracked_edit,
)
from agitrack.proc import UTF8_TEXT, console_isolation_kwargs, resolve_subprocess_command
from agitrack.sessions.share_cap import select_kept_indices

# Every `opencode` subprocess aGiTrack runs synchronously (often on the main reactor/menu
# thread — session list/export/import) is capped: the CLI talks to a TTY and can hang
# (interactive fallback, a server-side stall), and an unbounded wait would FREEZE the whole
# TUI. On timeout the call returns empty/non-zero, which every caller already treats as "no
# data", rather than deadlocking. Generous enough for a real call, short enough to recover.
_OPENCODE_CALL_TIMEOUT = 30.0

__all__ = [
    "ExportedSession",
    "SessionRef",
    "SessionTurn",
    "turns_after",
    "latest_session_id",
    "list_sessions",
    "repo_activity",
    "list_worktree_sessions",
    "sessions_under",
    "session_belongs_to_repo",
    "export_session",
    "export_session_raw",
    "session_transcript_size",
    "has_imported_session",
    "import_shared_session",
    "retarget_session_dir",
    "parse_exported_session",
    "looks_like_event_blob",
]

# Keys an assistant message's `info` may carry the reasoning effort / model
# variant under across OpenCode versions. Best-effort — searched recursively and
# only used when present; absence falls back to the reasoning-token signal.
_REASONING_EFFORT_KEYS = {"reasoningEffort", "reasoning_effort", "effort", "variant"}


def _opencode_session_list(cwd: Path, max_count: int) -> list[dict]:
    """`opencode session list --format json`, BOUNDED by a timeout. The CLI talks to a TTY and
    can hang; without the cap this (run on the menu/main thread) freezes the whole TUI. Returns
    the parsed session dicts, or [] on timeout/spawn-failure/non-zero/bad-JSON — every caller
    already treats an empty list as 'no sessions'."""
    _debug(cwd, f"opencode session list starting (max_count={max_count})")
    try:
        process = subprocess.run(
            resolve_subprocess_command(
                ["opencode", "session", "list", "--format", "json", "--max-count", str(max_count)]
            ),
            cwd=cwd,
            env=internal_call_env(),  # not a person opening a session: no auto-start plugin
            **UTF8_TEXT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=_OPENCODE_CALL_TIMEOUT,
            # Don't let the opencode CLI touch the host console (it sets TTY modes and would
            # leave the host out of raw mode → input echoes as escape codes; see proc.py).
            **console_isolation_kwargs(),
        )
    except (subprocess.TimeoutExpired, OSError) as error:
        _debug(cwd, f"opencode session list timed out/failed: {error!r}")
        return []
    _debug(cwd, f"opencode session list finished returncode={process.returncode} stdout_bytes={len(process.stdout)}")
    if process.returncode != 0:
        return []
    try:
        sessions = json.loads(process.stdout)
    except json.JSONDecodeError:
        return []
    return sessions if isinstance(sessions, list) else []


def _fetch_sessions(repo: Path, max_count: int) -> list[dict]:
    sessions = _opencode_session_list(repo, max_count)
    if not sessions:
        return []
    resolved = repo.resolve()
    matching = [session for session in sessions if _same_repo(session.get("directory"), resolved) and session.get("id")]
    if matching:
        return matching
    # No session recorded for this directory. Fall back to the unfiltered list
    # ONLY when the output carries no `directory` fields at all (an OpenCode
    # version that doesn't report it) — otherwise an empty result here would
    # adopt and resume the globally newest session from an unrelated project.
    if any("directory" in session for session in sessions):
        return []
    return [session for session in sessions if session.get("id")]


def _to_seconds(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    # OpenCode reports millisecond timestamps; normalise to seconds.
    return number / 1000.0 if number > 1e12 else number


def _programmatic_registry() -> Path:
    """Where the ids of PROGRAMMATIC OpenCode sessions are recorded.

    Claude marks these itself (``promptSource: sdk``) and Codex does too (``source == "exec"``),
    so both are filtered out of the resume/switch lists. OpenCode's `session list` exposes no
    such field, so a scripted `opencode run` was adopted as the user's conversation — aGiTrack
    resumed it, attributed commits to it, and the person's real chat was displaced by a script's.

    aGiTrack cannot see into someone else's script, but it can always account for its OWN: every
    bare run it makes (the summarizer above all) is recorded here and never offered as a
    conversation. Honoured per config dir, so an isolated run keeps its own list."""
    config_dir = getenv_compat("CONFIG_DIR")
    base = Path(config_dir).expanduser() if config_dir else Path.home() / ".agitrack"
    return base / "opencode-programmatic.json"


def mark_programmatic(session_id: str) -> None:
    """Record ``session_id`` as machine-driven, not a conversation. Best-effort."""
    if not session_id:
        return
    try:
        known = programmatic_session_ids()
        if session_id in known:
            return
        from agitrack.fileio import atomic_write_text

        # Bounded: this is a filter list, not an archive, and it is read on every session listing.
        kept = [*sorted(known), session_id][-500:]
        atomic_write_text(_programmatic_registry(), json.dumps(sorted(kept)))
    except OSError:
        pass


def programmatic_session_ids() -> set[str]:
    try:
        data = json.loads(_programmatic_registry().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    return {str(item) for item in data} if isinstance(data, list) else set()


def list_sessions(repo: Path) -> list[SessionRef]:
    refs = []
    machine_driven = programmatic_session_ids()
    for session in _fetch_sessions(repo, 50):
        updated = session.get("updated") or session.get("created") or 0
        title = session.get("title")
        refs.append(
            SessionRef(
                id=str(session["id"]),
                updated=_to_seconds(updated),
                label=title if isinstance(title, str) else None,
                programmatic=str(session["id"]) in machine_driven,
            )
        )
    return refs


def latest_session_id(repo: Path) -> str | None:
    # Only real conversations. Resuming a machine-driven one silently replaces the user's chat.
    # Asked by a background tracker on every poll, so it is answered from the database when it
    # can be: `opencode session list` is a ~0.5 s subprocess, every three seconds, for as long as
    # the tracker runs, even with nothing happening (measured live on OpenCode 1.19.5).
    answer = _latest_from_database(repo)
    if answer is not _NO_DATABASE:
        return answer  # type: ignore[return-value]
    refs = [ref for ref in list_sessions(repo) if not ref.programmatic]
    if not refs:
        return None
    return max(refs, key=lambda ref: ref.updated).id


def list_worktree_sessions(worktrees_root: Path) -> list[tuple[str, SessionRef]]:
    """Every OpenCode conversation recorded under any aGiTrack worktree of this repo,
    newest first, paired with the worktree key needed to recreate it. OpenCode
    records each session's ``directory``, so conversations whose worktree has
    since been removed are still listed (and stay resumable)."""
    root = worktrees_root.resolve()
    cwd = next((p for p in [root, *root.parents] if safe_is_dir(p)), Path.home())
    sessions = _opencode_session_list(cwd, 200)
    out: list[tuple[str, SessionRef]] = []
    for session in sessions:
        sid = session.get("id")
        directory = session.get("directory")
        if not sid or not isinstance(directory, str):
            continue
        try:
            dpath = Path(directory).resolve()
        except OSError:
            continue
        if dpath.parent != root:  # only sessions that ran in a worktree of this repo
            continue
        updated = session.get("updated") or session.get("created") or 0
        title = session.get("title")
        ref = SessionRef(id=str(sid), updated=_to_seconds(updated), label=title if isinstance(title, str) else None)
        out.append((dpath.name, ref))
    out.sort(key=lambda item: item[1].updated, reverse=True)
    return out


def sessions_under(directory: Path) -> list[tuple[SessionRef, str]]:
    """Every OpenCode session whose recorded ``directory`` is ``directory`` or a path
    beneath it, paired with that directory — the sessions ``--backtrace`` reconstructs.
    Uses ``opencode session list`` (the sanctioned export path) and filters by directory,
    so it needs no git and catches sessions run in subdirectories or worktrees."""
    directory = directory.resolve()
    # The dashboard asks this every minute for each repository it shows; from the database it
    # costs milliseconds, through the CLI ~0.5 s whether or not OpenCode is used at all.
    from_database = _sessions_under_from_database(directory)
    if from_database is not _NO_DATABASE:
        return from_database  # type: ignore[return-value]
    cwd = next((p for p in [directory, *directory.parents] if safe_is_dir(p)), Path.home())
    out: list[tuple[SessionRef, str]] = []
    for session in _opencode_session_list(cwd, 500):
        sid = session.get("id")
        sdir = session.get("directory")
        if not sid or not isinstance(sdir, str):
            continue
        try:
            dpath = Path(sdir).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if dpath != directory and directory not in dpath.parents:
            continue
        if paths.in_nested_repo(directory, dpath):
            continue  # a nested repository's session is that repository's to track
        updated = session.get("updated") or session.get("created") or 0
        title = session.get("title")
        ref = SessionRef(id=str(sid), updated=_to_seconds(updated), label=title if isinstance(title, str) else None)
        out.append((ref, str(dpath)))
    out.sort(key=lambda item: item[0].updated, reverse=True)
    return out


def _sessions_under_from_database(directory: Path) -> object:
    """:func:`sessions_under` from OpenCode's own store (top-level, unarchived conversations,
    newest first, each dated by when it was last WRITTEN to, see :func:`_content_activity`), or
    ``_NO_DATABASE`` when the store cannot answer and the CLI must."""
    database = _opencode_data_root() / _OPENCODE_DB_NAME
    if not database.exists():
        return _NO_DATABASE
    out: list[tuple[SessionRef, str]] = []
    try:
        import sqlite3

        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=0.2)
        try:
            rows = connection.execute(
                "SELECT id, directory, title, time_updated FROM session "
                "WHERE parent_id IS NULL AND time_archived IS NULL ORDER BY time_updated DESC LIMIT 500"
            ).fetchall()
            for sid, sdir, title, stamp in rows:
                if not sid or not isinstance(sdir, str):
                    continue
                try:
                    dpath = Path(sdir).resolve()
                except (OSError, RuntimeError, ValueError):
                    continue
                if dpath != directory and directory not in dpath.parents:
                    continue
                if paths.in_nested_repo(directory, dpath):
                    continue  # a nested repository's session is that repository's to track
                activity = _content_activity(connection, str(sid))
                ref = SessionRef(
                    id=str(sid),
                    updated=_to_seconds(activity if activity is not None else stamp),
                    label=title if isinstance(title, str) and title else None,
                )
                out.append((ref, str(dpath)))
        finally:
            connection.close()
    except Exception:
        return _NO_DATABASE
    out.sort(key=lambda item: item[0].updated, reverse=True)
    return out


def session_belongs_to_repo(repo: Path, session_id: str) -> bool:
    sessions = _opencode_session_list(repo, 50)
    resolved = repo.resolve()
    return any(
        session.get("id") == session_id and _same_repo(session.get("directory"), resolved) for session in sessions
    )


def _same_repo(directory: object, repo: Path) -> bool:
    if not isinstance(directory, str) or not directory:
        return False
    try:
        return Path(directory).resolve() == repo
    except OSError:
        return directory == str(repo)


_NO_DATABASE = object()


def _latest_from_database(repo: Path) -> object:
    """:func:`latest_session_id` from OpenCode's own store: the top-level, unarchived,
    human-driven conversation recorded for ``repo`` that was most recently WRITTEN to (see
    :func:`_content_activity`). ``_NO_DATABASE`` when the store cannot answer, so the caller
    falls back to the CLI; None when it answers that there is no such conversation."""
    database = _opencode_data_root() / _OPENCODE_DB_NAME
    if not database.exists():
        return _NO_DATABASE
    try:
        import sqlite3

        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=0.2)
        try:
            rows = connection.execute(
                "SELECT id, directory FROM session WHERE parent_id IS NULL AND time_archived IS NULL "
                f"ORDER BY time_updated DESC LIMIT {_ACTIVITY_ROW_LIMIT}"
            ).fetchall()
            machine_driven = programmatic_session_ids()
            resolved = repo.resolve()
            best: tuple[int, str] | None = None
            for session_id, directory in rows:
                if not session_id or str(session_id) in machine_driven or not _same_repo(directory, resolved):
                    continue
                activity = _content_activity(connection, str(session_id))
                if activity is not None and (best is None or activity > best[0]):
                    best = (activity, str(session_id))
        finally:
            connection.close()
    except Exception:
        return _NO_DATABASE  # wrong schema, locked, corrupt, no sqlite3: ask the CLI instead
    return best[1] if best else None


def _content_signature(session_id: str) -> tuple | None:
    """What a conversation holds, cheaply: for it and each sub-agent session it spawned, how
    many messages and parts it has and when they were last written. Equal signatures mean an
    export would read the same thing again. None when the store cannot say."""
    database = _opencode_data_root() / _OPENCODE_DB_NAME
    if not session_id or not database.exists():
        return None
    try:
        import sqlite3

        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=0.2)
        try:
            ids = [session_id] + sorted(
                str(row[0]) for row in connection.execute("SELECT id FROM session WHERE parent_id = ?", (session_id,))
            )
            signature: list = []
            for sid in ids:
                for table in ("message", "part"):
                    row = connection.execute(
                        f"SELECT COUNT(*), MAX(time_updated) FROM {table} WHERE session_id = ?", (sid,)
                    ).fetchone()
                    signature.append((sid, table, *(row or (None, None))))
        finally:
            connection.close()
    except Exception:
        return None
    return tuple(signature)


# (repo, session id, collect_edits) -> (content signature, the export it produced). A background
# tracker exports its own conversation on every poll; each export is a CLI call, and the
# conversation is usually unchanged. Bounded: a tracker follows one conversation at a time.
_EXPORTS: dict[tuple[str, str, bool], tuple[tuple, ExportedSession]] = {}
_EXPORTS_LIMIT = 8


def export_session(repo: Path, session_id: str, *, collect_edits: bool = False) -> ExportedSession | None:
    key = (str(repo), session_id, collect_edits)
    signature = _content_signature(session_id)
    known = _EXPORTS.get(key)
    if signature is not None and known is not None and known[0] == signature:
        return known[1]
    exported = _export_session_uncached(repo, session_id, collect_edits=collect_edits)
    if exported is not None and signature is not None:
        _EXPORTS.pop(key, None)
        while len(_EXPORTS) >= _EXPORTS_LIMIT:
            _EXPORTS.pop(next(iter(_EXPORTS)))
        _EXPORTS[key] = (signature, exported)
    return exported


def _export_session_uncached(repo: Path, session_id: str, *, collect_edits: bool = False) -> ExportedSession | None:
    data = _export_data(repo, session_id)
    if data is None:
        return None
    # Sub-agents OpenCode spawns via the `task` tool run in their OWN child sessions,
    # which are absent from this export and hidden from `session list`. Export each (by
    # the child id the parent's task part records) and fold its tokens into the turn that
    # launched it, so sub-agent consumption is fully accounted (issue: subagent tokens).
    #
    # `task` BLOCKS: the child's result comes back to the calling turn, so the turn cannot
    # end while a sub-agent is still working and there is never anything to defer a commit
    # for. That is why `live_subagent_ids` holds only a sub-agent still answering a message the
    # USER sent it, while Claude and Codex (whose sub-agents outlive the launching turn) have to
    # track every one. Verified live against
    # opencode 1.18.16: the sub-agent's file was already on disk when the turn's reply landed.
    subagent_work = _collect_subagent_work(repo, session_id, data, collect_edits=collect_edits)
    exported = parse_exported_session(
        data,
        subagent_tokens={child: work.usage for child, work in subagent_work.items()},
        subagent_edits={child: work.edits for child, work in subagent_work.items()},
        collect_edits=collect_edits,
        mcp_servers=configured_mcp_servers(repo),
    )
    direct.credit(exported.turns, [part for work in subagent_work.values() for part in work.later])
    exchanges = [turn for work in subagent_work.values() for turn in work.exchanges]
    exported.direct_turns = sorted(exchanges, key=lambda turn: turn.started_at or 0)
    exported.live_subagent_ids = sorted({child for work in subagent_work.values() for child in work.answering})
    return exported


def _export_data(repo: Path, session_id: str) -> dict | None:
    """Run ``opencode export <session_id>`` and return the parsed JSON object (the
    ``{info, messages}`` structure), or None on any failure."""
    _debug(repo, f"opencode export starting session_id={session_id}")
    output, returncode = _run_export_pty(repo, session_id)
    _debug(
        repo,
        f"opencode export finished session_id={session_id} returncode={returncode} output_bytes={len(output.encode(errors='replace'))}",
    )
    if returncode != 0:
        return None
    json_text = _extract_json_object(output)
    if not json_text:
        return None
    try:
        data = json.loads(json_text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


@dataclass
class _ChildWork:
    """What one sub-agent session holds: its delegated consumption and edits (nested sub-agents
    included), and the exchanges the user held with it directly (nested ones' too)."""

    usage: TokenUsage = field(default_factory=TokenUsage)
    edits: list[FileEdit] = field(default_factory=list)
    exchanges: list[SessionTurn] = field(default_factory=list)
    answering: list[str] = field(default_factory=list)
    later: list[direct.Handover] = field(default_factory=list)


def _collect_subagent_work(
    repo: Path, session_id: str, data: dict, *, collect_edits: bool = False
) -> dict[str, _ChildWork]:
    """Token usage AND file edits of every sub-agent the session spawned, keyed by the DIRECT
    child session id the parent's ``task`` part references, so `parse_exported_session` can
    attribute each to the turn that launched it. A child's total rolls up its own consumption
    plus any nested sub-agents'. Empty (and no extra exports) when the session used no
    sub-agents — the common case has zero overhead.

    Edits ride along with the tokens rather than in a second pass because each child costs an
    `opencode export` subprocess; walking twice would double that. They were missing entirely
    before: a child session is hidden from `session list`, so nothing else reads it, and every
    file a delegated agent wrote was absent from `--backtrace` — a turn that fanned its work
    out looked like a turn that changed nothing."""
    out: dict[str, _ChildWork] = {}
    visited: set[str] = {session_id}
    for child_id, tasks in _delegated_tasks(data).items():
        if child_id not in visited:
            out[child_id] = _subagent_work_for_session(repo, child_id, visited, tasks, collect_edits=collect_edits)
    return out


def _delegated_tasks(data: dict) -> dict[str, list[dict]]:
    """``child session id -> the inputs of the `task` calls that ran it``, oldest first. A call
    can run an existing child again (``task_id``), so one child may have several."""
    out: dict[str, list[dict]] = {}
    for message in _as_list(data.get("messages")):
        for part in _as_list(message.get("parts")):
            for child_id in _task_child_session_ids([part]):
                out.setdefault(child_id, []).append(_as_dict(_as_dict(part.get("state")).get("input")))
    return out


def _subagent_work_for_session(
    repo: Path, child_id: str, visited: set[str], tasks: list[dict], *, collect_edits: bool = False
) -> _ChildWork:
    # A sub-agent child session's own assistant token usage and file edits, PLUS all of its
    # nested sub-agents'. `visited` guards against cycles / re-exporting. The child gets its
    # OWN `file_state`: its work runs inside the parent's turn, so there is no true ordering to
    # share a baseline with, and an isolated one can only miss an overlap rather than corrupt
    # the parent's reconstruction.
    work = _ChildWork()
    if not child_id or child_id in visited:
        return work
    visited.add(child_id)
    data = _export_data(repo, child_id)
    if data is None:
        return work
    info = _as_dict(data.get("info"))
    directory = str(info.get("directory") or "")
    nested = {
        grand_id: _subagent_work_for_session(repo, grand_id, visited, grand_tasks, collect_edits=collect_edits)
        for grand_id, grand_tasks in _delegated_tasks(data).items()
        if grand_id not in visited
    }
    for inner in nested.values():
        direct.fold_in(inner.usage, inner.edits, inner.later)
        work.exchanges.extend(inner.exchanges)
        work.answering.extend(inner.answering)
    from_user, handed = _message_senders(data, tasks)
    if from_user or len(handed) > 1:
        # It was sent more than the task it was launched with. Read it as a conversation, so each
        # exchange with the user is a turn with its own reply, tokens and edits.
        parsed = parse_exported_session(
            data,
            subagent_tokens={grand_id: inner.usage for grand_id, inner in nested.items()},
            subagent_edits={grand_id: inner.edits for grand_id, inner in nested.items()},
            collect_edits=collect_edits,
            mcp_servers=configured_mcp_servers(repo),
        )
        task = tasks[0] if tasks else {}
        total = TokenUsage()
        for message in _as_list(data.get("messages")):
            message_info = _as_dict(message.get("info"))
            if message_info.get("role") == "assistant":
                total.add(_subagent_message_tokens(message_info, message.get("parts")))
        for inner in nested.values():
            total.add(inner.usage)
        parts = direct.split(
            parsed.turns,
            total,
            from_user=from_user,
            handed=handed,
            agent_id=child_id,
            agent_name=direct.clean_name(task.get("description"), task.get("subagent_type"), info.get("title")),
            last_write=_to_seconds(_as_dict(info.get("time")).get("updated")),
        )
        work.usage, work.edits, work.later = parts.tokens, parts.edits, parts.later
        work.exchanges.extend(parts.exchanges)
        if parts.answering:
            work.answering.append(child_id)
        return work
    file_state: dict[str, str] = {}
    for message in _as_list(data.get("messages")):
        message_info = _as_dict(message.get("info"))
        if message_info.get("role") == "assistant":
            work.usage.add(_subagent_message_tokens(message_info, message.get("parts")))
            if collect_edits:
                work.edits.extend(_edits_from_parts(message.get("parts"), file_state, cwd=directory))
        for grand_id in _task_child_session_ids(message.get("parts")):
            if grand_id in nested:
                inner = nested.pop(grand_id)
                work.usage.add(inner.usage)
                work.edits.extend(inner.edits)
    return work


def subagent_session_usage(repo: Path, child_id: str, visited: set[str]) -> TokenUsage:
    """Everything a sub-agent's session spent, its nested sub-agents included. Tokens only: a live
    run's totals is all its caller needs, and asking for edits would parse every child's tool
    calls for a number nobody reads."""
    work = _subagent_work_for_session(repo, child_id, visited, [])
    direct.fold_in(work.usage, work.edits, work.later)
    for turn in work.exchanges:
        work.usage.add(turn.tokens)
    return work.usage


def _message_senders(data: dict, tasks: list[dict]) -> tuple[set[str], set[str]]:
    """Ids of the messages in a sub-agent's session that the USER sent it (``opencode run -s
    <child session>``; the TUI does not let a person type into one), and of those the main agent
    did.

    OpenCode records them exactly like the main agent's, so they are what is left once those are
    taken out: the first message is always the delegated task, and each later one the main agent
    sent is the prompt of one of its ``task`` calls. Text OpenCode wrote itself is marked
    ``synthetic``."""
    delegated = [" ".join(str(task.get("prompt") or "").split()) for task in tasks]
    found: set[str] = set()
    handed: set[str] = set()
    first = True
    for message in _as_list(data.get("messages")):
        info = _as_dict(message.get("info"))
        if info.get("role") != "user":
            continue
        parts = [part for part in _as_list(message.get("parts")) if isinstance(part, dict)]
        text = " ".join(_parts_text([part for part in parts if not part.get("synthetic")]).split())
        message_id = str(info.get("id") or "")
        if text in delegated:
            delegated.remove(text)
            handed.add(message_id)
        elif first:
            handed.add(message_id)
        elif text:
            found.add(message_id)
        first = False
    return found - {""}, handed - {""}


def _task_child_session_ids(parts: object) -> set[str]:
    # Child session ids referenced by `task` sub-agent tool parts. A sub-agent part
    # records both the child `sessionId` and its `parentSessionId` in `state.metadata`;
    # require both so an ordinary tool that merely carries a sessionId is ignored.
    out: set[str] = set()
    if not isinstance(parts, list):
        return out
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "tool":
            continue
        meta = _as_dict(_as_dict(part.get("state")).get("metadata"))
        child = meta.get("sessionId")
        if isinstance(child, str) and child and meta.get("parentSessionId"):
            out.add(child)
    return out


def _subagent_message_tokens(info: dict, parts: object) -> TokenUsage:
    # A sub-agent assistant message's tokens, remapped into the sub-agent buckets. Its
    # context size isn't the main turn's, so `context` is left untouched (None).
    main = _tokens(info, parts)
    return TokenUsage(
        total=main.total,
        subagent_input=main.input,
        subagent_output=main.output,
        subagent_reasoning=main.reasoning,
        subagent_cache_read=main.cache_read,
        subagent_cache_write=main.cache_write,
    )


def export_session_raw(repo: Path, session_id: str) -> str | None:
    """The full session serialised as JSON text — the portable artifact shared
    with collaborators (issue #55). Produced by ``opencode export --sanitize``
    (OpenCode redacts transcript/file data at the source; aGiTrack masks secrets and
    home paths on top). The id is preserved, so a later ``opencode import`` of
    this text round-trips to the same session. None when it can't be exported."""
    if not session_id:
        return None
    _debug(repo, f"opencode export(raw) starting session_id={session_id}")
    output, returncode = _run_export_pty(repo, session_id, sanitize=True)
    _debug(repo, f"opencode export(raw) finished session_id={session_id} returncode={returncode}")
    if returncode != 0:
        return None
    json_text = _extract_json_object(output)
    if not json_text:
        return None
    try:
        json.loads(json_text)  # only share text OpenCode can import back
    except json.JSONDecodeError:
        return None
    return json_text


def retarget_session_dir(repo: Path, session_id: str, cwd: str) -> bool:
    """Point an OpenCode session's recorded ``directory`` at ``cwd`` so resuming it opens in
    THIS worktree, not the (possibly stale or deleted) directory it last ran in.

    OpenCode resumes by id from its global store and restores that recorded directory,
    ignoring the launch path — so without this a resumed session keeps the wrong working
    directory. A no-op when the session already belongs to ``cwd``. Otherwise re-exports the
    session (UNSANITIZED — this is a local move, not a share, so content must be preserved)
    and re-imports it with ``cwd`` as the import cwd, which is how OpenCode retargets a
    session's directory. Best-effort: returns True only when it was actually moved."""
    if not session_id:
        return False
    cwd_path = Path(cwd)
    if session_belongs_to_repo(cwd_path, session_id):
        return False  # already recorded against this directory — nothing to do
    output, returncode = _run_export_pty(repo, session_id, sanitize=False)
    if returncode != 0:
        return False
    transcript = _extract_json_object(output)
    if not transcript:
        return False
    return import_shared_session(cwd_path, session_id, transcript, overwrite=True)


def _is_resume_boundary(message: object) -> bool:
    """A message the trimmed tail can validly BEGIN at: a user turn (a real prompt) or a
    compaction message (whose assistant summary recaps prior context). Anchoring here keeps the
    kept conversation starting at a clean turn boundary rather than mid-exchange."""
    if not isinstance(message, dict):
        return False
    info = message.get("info")
    if not isinstance(info, dict):
        return False
    return info.get("role") == "user" or info.get("summary") is True or info.get("mode") == "compaction"


def cap_shared_transcript(transcript: str, max_bytes: int) -> str:
    """Bound an OpenCode exported session (a ``{info, messages}`` JSON object) to ``max_bytes``
    for sharing. Keeps the session ``info`` plus the most-recent messages as a contiguous tail
    (anchored at a user/compaction boundary), dropping older messages; re-serializes compactly
    so ``opencode import`` still round-trips it. Returns ``transcript`` unchanged when it already
    fits or can't be parsed."""
    if len(transcript.encode("utf-8")) <= max_bytes:
        return transcript
    try:
        data = json.loads(transcript)
    except json.JSONDecodeError:
        return transcript
    messages = data.get("messages")
    if not isinstance(data, dict) or not isinstance(messages, list) or len(messages) <= 1:
        return transcript

    def _compact(obj: object) -> str:
        return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)

    sizes = [len(_compact(message).encode("utf-8")) for message in messages]
    boundary = [_is_resume_boundary(message) for message in messages]
    # Budget the messages array only: subtract the envelope ({info, "messages":[]} brackets).
    envelope = len(_compact({**data, "messages": []}).encode("utf-8"))
    kept = select_kept_indices(sizes, boundary, max_bytes - envelope, sep_bytes=1)
    if kept is None:
        return transcript
    data["messages"] = [messages[i] for i in kept]
    return _compact(data)


def session_transcript_size(repo: Path, session_id: str) -> int | None:
    # OpenCode keeps sessions in a SQLite store with no per-session file to stat,
    # and exporting purely to measure size would make the manage-shared menu slow
    # (one spawn per entry). Skip the cheap "is the shared copy current?" hint for
    # OpenCode — auto-update is content-hash gated and a manual update always pushes.
    return None


def has_imported_session(repo: Path, session_id: str) -> bool:
    """Whether ``repo`` already holds this session locally. OpenCode preserves the
    id across import and retargets the session's directory to the import cwd, so a
    session recorded against this repo means resuming would keep the local copy
    unless explicitly overwritten."""
    return bool(session_id) and session_belongs_to_repo(repo, session_id)


def import_shared_session(
    repo: Path, session_id: str, transcript: str, *, overwrite: bool = False, as_id: str | None = None
) -> bool:
    """Install a shared session via ``opencode import`` so it can be resumed in
    ``repo`` (issue #55). OpenCode preserves the session id and retargets the
    session's directory to the import cwd, so running this with ``repo`` as cwd
    makes the session belong to — and resume in — this repo.

    By default an existing local copy is kept (no clobber). With ``overwrite`` —
    the "pull the latest shared version" path for syncing your own session between
    machines — the import re-runs and replaces the local copy. With ``as_id`` the
    conversation is re-id'd before import (every occurrence of its id token swapped
    for the new one), so it imports as a SEPARATE local session alongside an
    existing copy ("keep both"). Returns True when the session is in place."""
    if not session_id or not transcript:
        return False
    repo = Path(repo)
    if as_id:
        # The session id is a unique "ses_"-prefixed token; swapping every
        # occurrence re-ids the whole session (info.id and message refs) so
        # OpenCode imports it as a brand-new session.
        transcript = transcript.replace(session_id, as_id)
        session_id = as_id
    elif not overwrite and has_imported_session(repo, session_id):
        return True  # already have this conversation locally — don't clobber it
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            handle.write(transcript)
            tmp_path = handle.name
    except OSError:
        return False
    try:
        _debug(repo, f"opencode import starting session_id={session_id}")
        output, returncode = _run_opencode_pty(repo, ["opencode", "import", tmp_path])
        _debug(repo, f"opencode import finished session_id={session_id} returncode={returncode}")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    # `opencode import` of a *missing* file exits 0 but prints "File not found",
    # so a clean exit alone isn't proof; require the success line too.
    return returncode == 0 and "Imported session" in output


def _debug(repo: Path, message: str) -> None:
    if (getenv_compat("DEBUG_PROXY") or "").strip().lower() not in {"1", "true", "yes"}:
        return
    try:
        path = repo / ".agitrack" / "proxy-debug.log"
        if not safe_is_dir(path.parent):
            # Never CREATE the directory: this is called with whatever cwd the caller had, and
            # `list_worktree_sessions` passes the worktrees ROOT — which made debug runs grow a
            # phantom `.agitrack/worktrees/.agitrack/`, a directory that reads as a session
            # worktree to anything listing them. A real repo always has `.agitrack` already.
            return
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}\n")
    except OSError:
        pass


def _run_export_pty(repo: Path, session_id: str, *, sanitize: bool = False) -> tuple[str, int]:
    args = ["opencode", "export", session_id]
    if sanitize:
        # OpenCode's own redaction of transcript/file data at the source. aGiTrack
        # masks secrets/home paths on top before sharing (issue #55).
        args.append("--sanitize")
    return _run_opencode_pty(repo, args)


def _run_opencode_pty(repo: Path, args: list[str]) -> tuple[str, int]:
    """Run ``opencode`` in ``repo`` and return its combined output and exit code.

    The CLI writes framed/colour output to a terminal, so POSIX runs it under a real
    pty. Native Windows has no ``pty``/``fork``, so it runs the (non-interactive)
    one-shot subcommand through a normal pipe with the same timeout guard."""
    if os.name == "nt":
        return _run_opencode_subprocess(repo, args)
    return _run_opencode_posix_pty(repo, args)


def _run_opencode_subprocess(repo: Path, args: list[str]) -> tuple[str, int]:
    """Windows fallback for :func:`_run_opencode_pty`: a plain pipe with the same
    timeout semantics (returns ``124`` on timeout, ``127`` when ``opencode`` is missing —
    the same "unusable" codes callers already treat as no data)."""
    try:
        result = subprocess.run(
            resolve_subprocess_command(args),  # resolve opencode(.cmd) on Windows (#118)
            cwd=repo,
            env=internal_call_env(),  # not a person opening a session: no auto-start plugin
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=_OPENCODE_CALL_TIMEOUT,
            # Keep the opencode CLI off the host console (raw-mode preservation; see proc.py).
            **console_isolation_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.output or b""
        text = out.decode(errors="replace") if isinstance(out, (bytes, bytearray)) else str(out)
        return text, 124
    except OSError:
        return "", 127
    return result.stdout.decode(errors="replace"), result.returncode


def _run_opencode_posix_pty(repo: Path, args: list[str]) -> tuple[str, int]:
    import pty

    pid, fd = pty.fork()
    if pid == 0:
        # Never let the child survive a failed exec — it would keep running
        # aGiTrack's own Python code from the fork point as a duplicate process.
        try:
            os.chdir(repo)
            os.environ[INTERNAL_CALL_ENV] = "1"  # not a person opening a session (the plugin)
            os.execvp(args[0], args)
        except BaseException:
            os._exit(127)

    # Watchdog: a hung `opencode` (interactive TTY fallback, server stall) would otherwise
    # block the os.read loop forever and FREEZE aGiTrack. SIGKILL it on timeout so the read
    # hits EOF and we return what we have with a non-zero exit (callers treat that as no data).
    timed_out = threading.Event()

    def _kill_on_timeout() -> None:
        timed_out.set()
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    watchdog = threading.Timer(_OPENCODE_CALL_TIMEOUT, _kill_on_timeout)
    watchdog.daemon = True
    watchdog.start()
    chunks: list[bytes] = []
    try:
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        watchdog.cancel()
    os.close(fd)
    _done, status = os.waitpid(pid, 0)
    exit_code = os.waitstatus_to_exitcode(status)
    if timed_out.is_set():
        exit_code = exit_code or 124  # killed → ensure a non-zero "unusable" code
    return b"".join(chunks).decode(errors="replace"), exit_code


def parse_exported_session(
    data: dict,
    *,
    subagent_tokens: "dict[str | None, TokenUsage] | None" = None,
    subagent_edits: "dict[str | None, list[FileEdit]] | None" = None,
    collect_edits: bool = False,
    mcp_servers: "frozenset[str] | set[str] | tuple[str, ...]" = (),
) -> ExportedSession:
    # `subagent_tokens` maps a sub-agent child session id -> its token usage (in the
    # sub-agent buckets); each is added to the turn whose `task` part launched that child
    # (see `_collect_subagent_tokens`). The None key, and any child unmatched to a turn,
    # is attributed to the latest turn so sub-agent tokens are never dropped.
    info = _as_dict(data.get("info"))
    session_id = str(info.get("id") or "")
    updated = (info.get("time") or {}).get("updated") if isinstance(info.get("time"), dict) else None
    model = _model_name(info)
    messages = _as_list(data.get("messages"))
    current_user: dict | None = None
    assistant_group: list[dict] = []
    turns: list[SessionTurn] = []
    child_ids_per_turn: list[set[str]] = []
    # Context compactions OpenCode performed within the current turn (see below).
    compactions = 0
    # Skills loaded into the session's context, still in effect for the turns that follow — the
    # same roster Claude keeps (see `transcripts.claude.parse_rows`), so a skill loaded once shows
    # up on every commit it shaped rather than only the turn that ran the `skill` tool. Cleared on
    # compaction, which discards the instructions it was tracking.
    active_skills: list[str] = []
    # The roster as the turn being accumulated OPENED, plus whatever that turn loads. Snapshotted
    # rather than read at flush time because a turn is only built once the NEXT prompt arrives, by
    # which point a compaction inside it may already have cleared the roster — that turn still ran
    # with those skills in effect, and it is the turns AFTER the compaction that lose them.
    turn_skills: list[str] = []
    opened_with = 0
    # Per-session running content of each edited file, so each edit's diff is the incremental
    # change vs the previous turn, not the whole file every time (only used when collect_edits).
    file_state: dict[str, str] = {}
    # The directory the session ran in. OpenCode's edit/write tools record absolute paths but its
    # `bash` tool's commands are relative to this, and both must key `file_state` the same way.
    session_directory = str(info.get("directory") or "")
    # The harness version, from the export header — OpenCode records one per session.
    session_version = str(info.get("version") or "")

    def flush() -> None:
        nonlocal compactions
        if current_user is None or not assistant_group:
            return
        turn = _build_turn(
            current_user,
            assistant_group,
            model,
            collect_edits=collect_edits,
            file_state=file_state,
            mcp_servers=mcp_servers,
            active_skills=turn_skills,
            directory=session_directory,
            backend_version=session_version,
        )
        # Skills this turn LOADED (the tail past the opening snapshot) carry forward even if the
        # turn also compacted; ones it merely inherited are already in the roster, or were cleared.
        for name in turn_skills[opened_with:]:
            if name not in active_skills:
                active_skills.append(name)
        if turn:
            turn.compaction_count = compactions
            turns.append(turn)
            child_ids: set[str] = set()
            for assistant in assistant_group:
                child_ids |= _task_child_session_ids(assistant.get("parts"))
            child_ids_per_turn.append(child_ids)

    for message in messages:
        msg_info = _as_dict(message.get("info"))
        role = msg_info.get("role")
        if role == "user":
            flush()
            current_user = message
            assistant_group = []
            compactions = 0
            turn_skills = list(active_skills)
            opened_with = len(turn_skills)
        elif role == "assistant" and current_user is not None:
            # OpenCode injects its conversation summary as an assistant message
            # marked `summary: true` (mode/agent "compaction"). It is bookkeeping,
            # not a real response, so keep it out of the turn's final response and
            # the interaction trace — but tally it, since a compaction resets the
            # turn's context and so bears on its token counts. (User messages carry
            # an unrelated `summary` struct of file diffs, which is why this guard
            # is assistant-only.)
            if msg_info.get("summary") is True or msg_info.get("mode") == "compaction":
                compactions += 1
                # The summary replaces the conversation, so a loaded skill's verbatim instructions
                # are gone. Turns after this one no longer claim it (the one in flight keeps it —
                # see `turn_skills`), matching Claude's rule for the same event.
                active_skills.clear()
                continue
            assistant_group.append(message)
    flush()
    _attribute_subagent_tokens(turns, child_ids_per_turn, subagent_tokens)
    _attribute_subagent_edits(turns, child_ids_per_turn, subagent_edits)
    return ExportedSession(session_id=session_id, model=model, updated=updated, turns=turns)


def _attribute_subagent_edits(
    turns: list[SessionTurn],
    child_ids_per_turn: list[set[str]],
    subagent_edits: "dict[str | None, list[FileEdit]] | None",
) -> None:
    """Add each sub-agent's file edits to the turn whose ``task`` call launched it, by the same
    rule its tokens follow — the work belongs to the delegating prompt, and a turn reporting a
    sub-agent's tokens beside none of its files would be describing half of what happened."""
    if not subagent_edits or not turns:
        return
    for child_id, edits in subagent_edits.items():
        if not edits:
            continue
        index = next((i for i, ids in enumerate(child_ids_per_turn) if child_id in ids), len(turns) - 1)
        turns[index].edits.extend(edits)


def _attribute_subagent_tokens(
    turns: list[SessionTurn],
    child_ids_per_turn: list[set[str]],
    subagent_tokens: "dict[str | None, TokenUsage] | None",
) -> None:
    # Add each sub-agent's token usage to the turn that launched it (matched by child
    # session id). A child matching no turn — or the None key — is attributed to the
    # latest turn, so its tokens are never dropped.
    if not subagent_tokens or not turns:
        return
    for child_id, usage in subagent_tokens.items():
        index: int | None = None
        if child_id is not None:
            index = next((i for i, ids in enumerate(child_ids_per_turn) if child_id in ids), None)
        if index is None:
            index = len(turns) - 1
        turns[index].tokens.add(usage)


def _build_turn(
    user_message: dict,
    assistants: list[dict],
    session_model: str | None,
    *,
    collect_edits: bool = False,
    file_state: dict[str, str] | None = None,
    mcp_servers: "frozenset[str] | set[str] | tuple[str, ...]" = (),
    active_skills: list[str] | None = None,
    directory: str = "",
    backend_version: str = "",
) -> SessionTurn | None:
    # `active_skills` is the session's live skill roster (see `parse_exported_session`): the turn
    # starts with everything already loaded, and anything it loads itself is added back for the
    # turns that follow. A skill is standing instructions in the context, not a one-turn action.
    user_info = _as_dict(user_message.get("info"))
    user_id = str(user_info.get("id") or "")
    if not user_id:
        return None

    final_response = ""
    final_assistant: dict | None = None
    agent_messages: list[str] = []
    edits: list[FileEdit] = []
    tokens = TokenUsage()
    model = session_model
    effort: str | None = None
    tool_names: list[str] = []
    subagents: list[str] = []
    roster = active_skills if active_skills is not None else []
    skills: list[str] = list(roster)
    last_assistant = assistants[-1] if assistants else None
    for assistant in assistants:
        assistant_info = _as_dict(assistant.get("info"))
        message_tokens = _tokens(assistant_info, assistant.get("parts"))
        tokens.add(message_tokens)
        # Same reason as in `_tokens`: across a turn's assistant messages the context grows, and
        # `add` would let the last (smallest) one win.
        tokens.context = max(tokens.context or 0, message_tokens.context or 0) or None
        model = _model_name(assistant_info) or model
        effort = effort or _find_value(assistant_info, _REASONING_EFFORT_KEYS)
        if collect_edits:
            edits.extend(
                _edits_from_parts(assistant.get("parts"), file_state if file_state is not None else {}, cwd=directory)
            )
        _collect_capabilities(assistant.get("parts"), tool_names, subagents, skills)
        response = _final_response(assistant.get("parts"), finish=assistant_info.get("finish"))
        if response:
            final_response = response
            final_assistant = assistant
            # Each assistant message's user-facing reply, in order, so the opt-in
            # full trace can include every message rather than only the last.
            agent_messages.append(response)

    final_info = (final_assistant or last_assistant or {}).get("info", {})
    assistant_id = str(final_info.get("id") or "")
    # Whether the agent has FINISHED this turn. OpenCode records a terminal reason on the
    # assistant message once it stops (verified against a real export: ``finish: "stop"``); a
    # message still streaming has none, and a user prompt the agent has not answered yet has no
    # assistant message at all. Both mean mid-turn.
    #
    # This was never set, so every OpenCode turn defaulted to ``complete=True`` — which made the
    # whole mid-turn machinery inert on this backend. `CommitEngine.finish_parse_if_ready` finds
    # the running turn via ``not turns[-1].complete``, so on OpenCode it never found one: an
    # agent commit made mid-turn got no in-flight attribution at all, and the background tracker
    # would commit a "turn" that was still being written. Claude computes the same thing as
    # ``complete=not in_flight`` (transcripts/claude.py).
    #
    # Read off the LAST assistant message, and not every reason is terminal: OpenCode closes each
    # STEP of a turn with ``finish: "tool-calls"`` and then starts the next step as a new message.
    # Counting that as finished made a poll between two steps record the turn and set the
    # watermark on a message the turn then moved past, so its reply and remaining tokens were
    # never recorded (found live: an agent that committed its own work and then replied).
    last_finish = _as_dict((last_assistant or {}).get("info")).get("finish")
    complete = bool(last_finish) and str(last_finish).lower().replace("_", "-") not in _STEP_FINISHES
    used = capabilities.collect(tool_names=tool_names, skills=skills, subagents=subagents, mcp_servers=mcp_servers)
    for name in used.skills:
        if name not in roster:
            roster.append(name)
    return SessionTurn(
        user_message_id=user_id,
        assistant_message_id=assistant_id,
        user_prompt=_parts_text(user_message.get("parts")),
        final_response=final_response,
        tokens=tokens,
        model=model,
        complete=complete,
        # A named effort/variant when the export records one, otherwise "on" when
        # the turn spent reasoning tokens — the only reasoning signal OpenCode
        # reliably exposes (the configured level is not in the export).
        reasoning_effort=effort or ("on" if tokens.reasoning > 0 else None),
        backend_version=backend_version or None,
        started_at=_message_time(user_info),
        ended_at=_message_time(_as_dict(final_info)) or _message_time(user_info),
        agent_messages=agent_messages,
        edits=edits,
        mcp_servers=used.mcp_servers,
        mcp_tools=used.mcp_tools,
        # `skills` was collected here but never handed to the turn, so on this backend the field
        # was empty in EVERY commit regardless of how the skill was invoked. (`plugins` is derived
        # from the skill names, which is why plugin provenance worked while skills did not.)
        skills=used.skills,
        subagents=used.subagents,
        plugins=used.plugins,
    )


# OpenCode's sub-agent tool. Its input names the agent being run, when one was chosen.
_SUBAGENT_TOOL = "task"
# OpenCode loads a skill through a `skill` tool call whose input names it (1.18+).
_SKILL_TOOL = "skill"


def _collect_capabilities(parts: object, tool_names: list[str], subagents: list[str], skills: list[str]) -> None:
    """Record the tool names an assistant message called, plus the sub-agent each `task` call ran
    and the skill each `skill` call loaded. MCP tools are separated from built-ins later, against
    the repo's configured servers (OpenCode's `<server>_<tool>` naming is not self-describing —
    see :mod:`agitrack.transcripts.capabilities`)."""
    if not isinstance(parts, list):
        return
    for part in parts:
        if not (isinstance(part, dict) and part.get("type") == "tool"):
            continue
        tool = str(part.get("tool") or "").strip()
        if not tool:
            continue
        tool_names.append(tool)
        lowered = tool.lower()
        if lowered not in (_SUBAGENT_TOOL, _SKILL_TOOL):
            continue
        state = _as_dict(part.get("state"))
        payload = _as_dict(state.get("input"))
        if lowered == _SKILL_TOOL:
            # `{"tool": "skill", "state": {"input": {"name": "repo-lore"}}}`. The completed
            # call also carries `state.metadata.name`; the input is present from the moment
            # the call is recorded, so it works for a turn still in flight too.
            skill = payload.get("name") or _as_dict(state.get("metadata")).get("name")
            if isinstance(skill, str) and skill.strip():
                skills.append(skill.strip())
            continue
        agent = payload.get("subagent_type") or payload.get("agent") or "default"
        if isinstance(agent, str) and agent.strip():
            subagents.append(agent.strip())


def _edits_from_parts(parts: object, file_state: dict[str, str], *, cwd: str = "") -> list[FileEdit]:
    """The file edits in an assistant message's ``tool`` parts (OpenCode's edit / write /
    patch / bash tools), reconstructed from each call's input — used by the backtrace exporter.
    ``file_state`` (per session, mutated) tracks each file's current content so each edit's diff
    is the incremental change.

    ``bash`` is read through :func:`agitrack.transcripts.shell_edits.edits_from_shell`: a heredoc
    or `sed -i` run there changes the repository exactly as the `write` tool does, and counting
    only the editing tools reported a fraction of the session's real lines. ``cwd`` is the
    session's directory, which resolves those commands' relative paths onto the same keys the
    editing tools' absolute ones use."""
    if not isinstance(parts, list):
        return []
    out: list[FileEdit] = []
    for part in parts:
        if not (isinstance(part, dict) and part.get("type") == "tool"):
            continue
        tool = str(part.get("tool") or "").lower()
        state = part.get("state")
        raw_input = state.get("input") if isinstance(state, dict) else None
        inp = raw_input if isinstance(raw_input, dict) else {}
        path = inp.get("filePath") or inp.get("file_path") or inp.get("path") or ""
        if not isinstance(path, str):
            continue
        if tool == "bash":
            out.extend(edits_from_shell(file_state, str(inp.get("command") or inp.get("cmd") or ""), cwd=cwd))
            continue
        if tool == "read":
            # The read's output is the file's pre-existing content: seed it so a later whole-file
            # write diffs against it rather than counting the whole file as newly added. A ranged
            # read only returns a slice, so it can't serve as the baseline.
            if not (inp.get("offset") or inp.get("limit")):
                output = state.get("output") if isinstance(state, dict) else None
                if isinstance(output, str):
                    seed_file_state(file_state, path, content_from_read_output(output))
            continue
        if tool in ("apply_patch", "applypatch"):
            # The whole patch arrives as one string under `patchText`, naming its own files —
            # which is why the `path` lookup above finds nothing for it. Matching only
            # write/edit/patch made every OpenAI-family session under OpenCode report +0/-0
            # lines, and `--backtrace commit` then exited 128 claiming there were no agent-made
            # edits to attribute.
            patch = inp.get("patchText") or inp.get("patch_text") or inp.get("patch") or ""
            out.extend(edits_from_apply_patch(file_state, str(patch)))
            continue
        if not path:
            continue
        if tool == "write":
            edit = tracked_edit(file_state, path, write=str(inp.get("content") or ""))
        elif tool in ("edit", "patch"):
            edit = tracked_edit(
                file_state, path, subedits=[(str(inp.get("oldString") or ""), str(inp.get("newString") or ""))]
            )
        else:
            continue
        if edit is not None:
            out.append(edit)
    return out


def _message_time(info: dict) -> int | None:
    """Epoch seconds a message was created, from OpenCode's `time` block."""
    time_block = info.get("time")
    if not isinstance(time_block, dict):
        return None
    stamp = time_block.get("created") or time_block.get("updated")
    seconds = _to_seconds(stamp) if stamp is not None else 0.0
    return int(seconds) or None


def _extract_json_object(output: str) -> str | None:
    start = output.find("{")
    end = output.rfind("}")
    if start == -1 or end == -1 or end < start:
        return None
    return output[start : end + 1]


def _parts_text(parts: object) -> str:
    if not isinstance(parts, list):
        return ""
    texts = []
    for part in parts:
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            text = part["text"]
            if _looks_like_event_blob(text):
                continue
            texts.append(text)
    return "".join(texts).strip()


# Finish reasons that end a STEP of a turn, after which OpenCode runs the tools and continues.
_STEP_FINISHES = frozenset({"tool-calls"})


def _final_response(parts: object, *, finish: object = None) -> str:
    if not isinstance(parts, list):
        return ""
    texts = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
            continue
        metadata = part.get("metadata")
        phase = _find_value(metadata, {"phase"}) if isinstance(metadata, dict) else None
        if phase == "final_answer" or (finish == "stop" and part.get("type") == "text"):
            text = part["text"]
            texts.append(_final_text_from_event_blob(text) if _looks_like_event_blob(text) else text)
    return "".join(texts).strip()


def looks_like_event_blob(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    event_lines = 0
    for line in lines[:5]:
        if line.startswith("{") and '"type"' in line and ('"sessionID"' in line or '"part"' in line):
            event_lines += 1
    return event_lines >= min(len(lines), 2)


_looks_like_event_blob = looks_like_event_blob


def _final_text_from_event_blob(text: str) -> str:
    final_parts: list[str] = []
    fallback_parts: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        part = _as_dict(event.get("part"))
        part_text = part.get("text") if isinstance(part.get("text"), str) else event.get("text")
        if not isinstance(part_text, str) or not part_text.strip():
            continue
        metadata = part.get("metadata")
        phase = _find_value(metadata, {"phase"}) if isinstance(metadata, dict) else None
        if phase == "final_answer" or str(event.get("type", "")).lower() in {"final", "complete", "done"}:
            final_parts.append(part_text)
        elif str(event.get("type", "")).lower() == "text" or str(part.get("type", "")).lower() == "text":
            fallback_parts.append(part_text)
    return "".join(final_parts or fallback_parts).strip()


def _tokens(info: dict, parts: object) -> TokenUsage:
    """This message's token usage: summed across its steps, with ``context`` the LARGEST step
    rather than the last.

    OpenCode records usage per STEP, and each step's ``input`` is the context that step ran with.
    ``TokenUsage.add`` overwrites ``context`` with whatever came last (correct where a single
    growing figure is reported), so the final — often tiny — step's count replaced the real
    total: 349 / 357 / 187 reported against an actual ~6.5 K. Context grows within a turn, so its
    peak is the honest answer and matches what the other backends report."""
    usage = TokenUsage()
    peak = 0
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, dict):
                step = _token_usage(part.get("tokens"))
                peak = max(peak, step.context or 0)
                usage.add(step)
    if not usage.total:
        return _token_usage(info.get("tokens"))
    usage.context = peak or usage.context
    return usage


def _token_usage(tokens: object) -> TokenUsage:
    if not isinstance(tokens, dict):
        return TokenUsage()
    cache = _as_dict(tokens.get("cache"))
    input_tokens = _int(tokens.get("input"))
    output_tokens = _int(tokens.get("output"))
    reasoning_tokens = _int(tokens.get("reasoning"))
    return TokenUsage(
        context=input_tokens or None,
        total=output_tokens + reasoning_tokens,
        input=input_tokens,
        output=output_tokens,
        reasoning=reasoning_tokens,
        cache_read=_int(cache.get("read")),
        cache_write=_int(cache.get("write")),
    )


def _model_name(info: dict) -> str | None:
    model = info.get("model")
    if isinstance(model, dict):
        provider = model.get("providerID")
        model_id = model.get("modelID") or model.get("id")
        if provider and model_id:
            return f"{provider}/{model_id}"
        return str(model_id) if model_id else None
    provider = info.get("providerID")
    model_id = info.get("modelID")
    if provider and model_id:
        return f"{provider}/{model_id}"
    return str(model_id) if model_id else None


def _find_value(value: object, keys: set[str]) -> str | None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in keys and isinstance(item, str) and item.strip():
                return item.strip()
            found = _find_value(item, keys)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_value(item, keys)
            if found:
                return found
    return None


def _as_dict(value: object) -> dict:
    """Narrow an arbitrary JSON value to a dict (empty if it isn't one). Using a
    single call keeps mypy's isinstance-narrowing intact, unlike the inline
    `x.get(k) if isinstance(x.get(k), dict) else {}` idiom."""
    return value if isinstance(value, dict) else {}


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else []


def _int(value: object) -> int:
    return value if isinstance(value, int) else 0


# OpenCode config files that may declare MCP servers, nearest-first. The project file wins for
# a repo, but a server configured globally is just as real, so both are read and unioned.
_MCP_CONFIG_NAMES = ("opencode.json", "opencode.jsonc")


def configured_mcp_servers(repo: Path) -> frozenset[str]:
    """Names of the MCP servers configured for *repo* (project + global config).

    Needed because OpenCode names an MCP tool ``<server>_<tool>``, which is indistinguishable by
    shape from a built-in like ``apply_patch`` — the configured names are what makes the split
    exact. Read straight from the JSON config (no CLI spawn: this runs on every parse). Failures
    are swallowed and yield an empty set, which only means MCP usage goes unrecorded — never a
    wrong server name in a commit.
    """
    servers: set[str] = set()
    candidates = [repo / name for name in _MCP_CONFIG_NAMES]
    candidates += [Path.home() / ".config" / "opencode" / name for name in _MCP_CONFIG_NAMES]
    for path in candidates:
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        section = data.get("mcp") if isinstance(data, dict) else None
        if isinstance(section, dict):
            servers.update(str(name).strip() for name in section if str(name).strip())
    return frozenset(servers)


# --- turn-end liveness signal ------------------------------------------------
#
# `_backend_idle_for` (proxy/runner.py) decides "has this turn finished?" from TWO signals:
# the backend PTY going quiet, and the session transcript going quiet. It needs both, and the
# transcript is the authoritative one, because each alone is wrong in an opposite direction:
#
#   * PTY alone, when the TUI emits an idle heartbeat: never quiet ⇒ the turn end is NEVER
#     detected and the session commits NOTHING until the user's next prompt. (Measured for
#     Claude on Linux at a steady 8 bytes/second.)
#   * PTY alone, when a sub-agent runs quietly: quiet ⇒ aGiTrack decides the turn ended and
#     commits MID-TURN, and under --no-worktree also offers to commit the user's own changes.
#
# Claude gets both from its per-session .jsonl. OpenCode had NEITHER — it exposes no
# transcript file, so `getattr(backend, "session_last_activity", None)` returned None and the
# runner silently fell back to PTY-only, leaving both failure modes live on this backend with
# no second opinion available. That is what these two functions fix.
#
# OpenCode keeps sessions in a SQLite database (`opencode.db`), so the signal is a bounded
# read-only query for the newest message timestamp IN THIS SESSION. Session-scoped is
# essential: the database file's own mtime advances whenever ANY session writes, so statting
# it would make a busy neighbouring session read as "this turn is still running" forever —
# reintroducing the never-commits failure through the back door.

_OPENCODE_DB_NAME = "opencode.db"


def _opencode_data_root() -> Path:
    """OpenCode's data directory. Honours XDG_DATA_HOME; otherwise the documented default.

    Both spellings are read, aGiTrack's own override first: ``getenv_compat`` looks ONLY at
    ``AGITRACK_XDG_DATA_HOME`` (that is what it is for — pointing a test or an isolated run at a
    fake store), so consulting it alone meant the standard variable — set by default on a good
    many Linux desktops — was ignored and the store was looked for in ``~/.local/share`` where it
    is not. Everything that reads this then silently reported "OpenCode has nothing here":
    turn-end liveness fell back to the PTY, and the cross-backend activity probe could never see
    an OpenCode session. ``agitrack.proxy.sandbox`` reads the real variable for the same paths."""
    xdg = getenv_compat("XDG_DATA_HOME") or os.environ.get("XDG_DATA_HOME")
    root = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return root / "opencode"


def session_last_activity(session_id: str) -> float | None:
    """Epoch seconds of the newest message in ``session_id``, or None when unavailable.

    Best-effort by design: an OpenCode version with a different store, a locked database, or a
    session that has no messages yet all yield None, and the caller then falls back to exactly
    the behaviour it had before this existed. Opened read-only (``mode=ro``) with a short
    timeout so aGiTrack can never block, lock, or write the user's OpenCode database — this is
    polled from the reactor, so it must be cheap and it must never be able to stall the UI.
    """
    if not session_id:
        return None
    database = _opencode_data_root() / _OPENCODE_DB_NAME
    if not database.exists():
        return None
    try:
        import sqlite3

        # uri=True + mode=ro guarantees we cannot create or modify the user's database, even
        # if the path is wrong. A 0.2s timeout keeps a busy writer from stalling the reactor.
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=0.2)
        try:
            row = connection.execute(
                "SELECT MAX(time_updated) FROM message WHERE session_id = ?", (session_id,)
            ).fetchone()
        finally:
            connection.close()
    except Exception:
        return None  # wrong schema, locked, corrupt, no sqlite3 — all mean "no signal"
    if not row or row[0] is None:
        return None
    return _to_seconds(row[0])


# How many session rows the repo-activity probe considers, newest first. See the equivalent cap
# in the Claude parser: the probe runs for every installed backend on every tracker cycle, and
# anything a person is driving right now is at the top of this ordering.
_ACTIVITY_ROW_LIMIT = 200


def _content_activity(connection, session_id: str) -> int | None:
    """When something was last WRITTEN to a conversation (a message or a part of one, in it or in
    a sub-agent session it spawned), in OpenCode's milliseconds, or None if it holds nothing.

    ``session.time_updated`` is not this. It moves without anyone saying anything: on
    2026-11-03 every OpenCode conversation on one machine had it rewritten within half a minute,
    their newest messages being seven to nine months old, and every background tracker then took
    all of them for live conversations and exported each one by subprocess every ten seconds.
    So the session stamp only narrows the search (anything really written to has it moved too)
    and the messages decide. Both reads use OpenCode's own indexes on ``session_id``, and the
    answer is remembered until the session's own stamp moves again, since a tracker asks every
    few seconds about the same rows."""
    row = connection.execute("SELECT time_updated FROM session WHERE id = ?", (session_id,)).fetchone()
    stamp = row[0] if row else None
    known = _CONTENT_ACTIVITY.get(session_id)
    if known is not None and stamp is not None and known[0] == stamp:
        return known[1]
    ids = [session_id] + [
        str(row[0]) for row in connection.execute("SELECT id FROM session WHERE parent_id = ?", (session_id,))
    ]
    newest: int | None = None
    for sid in ids:
        for table in ("message", "part"):
            row = connection.execute(f"SELECT MAX(time_updated) FROM {table} WHERE session_id = ?", (sid,)).fetchone()
            if row and row[0] is not None and (newest is None or row[0] > newest):
                newest = int(row[0])
    if stamp is not None:
        if len(_CONTENT_ACTIVITY) > 4096:
            _CONTENT_ACTIVITY.clear()
        _CONTENT_ACTIVITY[session_id] = (stamp, newest)
    return newest


# session id -> (its session.time_updated, _content_activity's answer at that stamp).
_CONTENT_ACTIVITY: dict[str, tuple[int, int | None]] = {}


def repo_activity(repo: Path) -> float | None:
    """Epoch seconds of the newest HUMAN-driven activity recorded for ``repo`` on this backend,
    or None when OpenCode holds no conversation for it (or its store cannot be read).

    See :func:`agitrack.transcripts.claude.repo_activity` for what the background tracker does
    with this. THIS ONE READS THE DATABASE DIRECTLY rather than going through
    ``opencode session list``, and that is the whole reason the probe is a separate question
    from the listing: the CLI call takes ~0.4 s (measured), and the tracker asks this of every
    installed backend every few seconds — including, for most people, a backend they are not
    running at all. The same read-only, never-blocking rules as
    :func:`session_last_activity` apply, and an OpenCode whose store this cannot read simply
    never wins the cross-backend comparison; it is still tracked normally once it is the
    backend being followed."""
    database = _opencode_data_root() / _OPENCODE_DB_NAME
    if not database.exists():
        return None
    try:
        import sqlite3

        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=0.2)
        try:
            rows = connection.execute(
                "SELECT id, directory FROM session WHERE parent_id IS NULL "
                f"ORDER BY time_updated DESC LIMIT {_ACTIVITY_ROW_LIMIT}"
            ).fetchall()
            machine_driven = programmatic_session_ids()
            resolved = repo.resolve()
            newest: int | None = None
            for session_id, directory in rows:
                if str(session_id) in machine_driven:
                    continue  # a scripted `opencode run` (aGiTrack's own summarizer included), not a conversation
                if not _same_repo(directory, resolved):
                    continue
                # Not the first match: the session stamp that orders these rows can move with
                # nothing said (see _content_activity), so the newest WRITE among them decides.
                activity = _content_activity(connection, str(session_id))
                if activity is not None and (newest is None or activity > newest):
                    newest = activity
        finally:
            connection.close()
    except Exception:
        return None  # wrong schema, locked, corrupt, no sqlite3 — all mean "no signal"
    return _to_seconds(newest) if newest is not None else None


def session_activity_mtime(session_id: str) -> float | None:
    """The same signal as :func:`session_last_activity`, named for the runner's transcript
    slot. Kept as a separate entry point because the runner asks the two questions for
    different reasons — "which conversation is newest?" (ranking) versus "is this turn still
    running?" (the idle check) — and a future OpenCode version may answer them from different
    places even though today one query serves both."""
    return session_last_activity(session_id)


def session_model(session_id: str) -> str | None:
    """``"<provider>/<model>"`` for a session, from OpenCode's own store, or None.

    OpenCode's ``run --format json`` event stream does NOT name the model anywhere — verified
    against the real CLI: neither ``step_start``, ``text`` nor ``step_finish`` carries it. So a
    headless run (the summarizer, the learning page) came back with ``model=None`` and the
    commit metadata recorded no model at all for this backend, while Claude recorded a real one.

    The store does know, so ask it. Same read-only, best-effort, never-raise contract as
    :func:`session_last_activity` — a None here just restores the previous behaviour.
    """
    if not session_id:
        return None
    database = _opencode_data_root() / _OPENCODE_DB_NAME
    if not database.exists():
        return None
    try:
        import sqlite3

        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=0.2)
        try:
            row = connection.execute("SELECT model FROM session WHERE id = ?", (session_id,)).fetchone()
        finally:
            connection.close()
    except Exception:
        return None
    if not row or not row[0]:
        return None
    # Stored as JSON: {"id": "gpt-5.5", "providerID": "openai", "variant": "minimal"}. Fall back
    # to the raw string if a future version stores a plain name instead.
    try:
        data = json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return str(row[0]).strip() or None
    if not isinstance(data, dict):
        return str(row[0]).strip() or None
    model_id = data.get("id") or data.get("modelID")
    provider = data.get("providerID") or data.get("provider")
    if not model_id:
        return None
    return f"{provider}/{model_id}" if provider else str(model_id)


def recent_sessions(since: float) -> list[tuple[SessionRef, str]]:
    """Every top-level OpenCode conversation, in ANY directory, updated since ``since``: ``(ref,
    recorded directory)``. Read from OpenCode's database, read-only and never blocking (the same
    rules as :func:`session_last_activity`), because ``opencode session list`` only lists the
    project of the folder it runs in: run from a nested repository it does not see a conversation
    started in the parent, which is exactly the one routing has to find (agitrack.routing)."""
    database = _opencode_data_root() / _OPENCODE_DB_NAME
    if not database.exists():
        return []
    try:
        import sqlite3

        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=0.2)
        try:
            floor = int(since * 1000)
            rows = connection.execute(
                "SELECT id, directory, title FROM session "
                "WHERE parent_id IS NULL AND time_updated > ? ORDER BY time_updated DESC LIMIT ?",
                (floor, _ACTIVITY_ROW_LIMIT),
            ).fetchall()
            out: list[tuple[SessionRef, str]] = []
            for sid, directory, title in rows:
                if not sid or not isinstance(directory, str):
                    continue
                # The session stamp only says it MAY have moved; nothing new written means
                # nothing to read (see _content_activity).
                activity = _content_activity(connection, str(sid))
                if activity is None or activity <= floor:
                    continue
                out.append((SessionRef(id=str(sid), updated=_to_seconds(activity), label=title or None), directory))
        finally:
            connection.close()
    except Exception:
        return []  # wrong schema, locked, corrupt, no sqlite3: no signal
    return out
