"""Tests for Google Antigravity transcript parsing, discovery, subagents, and sharing."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from agitrack.transcripts import agy


def _init_summaries_db(home: Path) -> sqlite3.Connection:
    db = home / "conversation_summaries.db"
    con = sqlite3.connect(db)
    con.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id text PRIMARY KEY,
            title text NOT NULL DEFAULT "",
            preview text NOT NULL DEFAULT "",
            step_count integer NOT NULL DEFAULT 0,
            last_modified_time datetime NOT NULL,
            workspace_uris text NOT NULL,
            status text NOT NULL DEFAULT "",
            source text NOT NULL DEFAULT "",
            project_id text NOT NULL DEFAULT "",
            agent_name text NOT NULL DEFAULT "",
            parent_conversation_id text NOT NULL DEFAULT "",
            nesting_depth integer NOT NULL DEFAULT 0,
            not_fully_idle numeric NOT NULL DEFAULT 0,
            killed numeric NOT NULL DEFAULT 0,
            last_user_input_time datetime NOT NULL
        )
        """
    )
    con.execute("CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL)")
    con.commit()
    return con


def _write_transcript(home: Path, cid: str, rows: list[dict]) -> Path:
    path = home / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _add_summary(
    con: sqlite3.Connection,
    cid: str,
    workspace: Path,
    *,
    title: str = "Test chat",
    status: str = "CASCADE_RUN_STATUS_IDLE",
    modified: str = "2026-11-28 21:44:32+00:00",
    parent: str = "",
    depth: int = 0,
    not_fully_idle: int = 0,
) -> None:
    uri = workspace.resolve().as_uri()
    con.execute(
        """
        INSERT INTO conversation_summaries (
            conversation_id, title, preview, step_count, last_modified_time,
            workspace_uris, status, parent_conversation_id, nesting_depth,
            not_fully_idle, killed, last_user_input_time
        ) VALUES (?, ?, ?, 2, ?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (cid, title, title, modified, json.dumps([uri]), status, parent, depth, not_fully_idle, modified),
    )
    if parent:
        con.execute("INSERT INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)", (cid, parent))
    con.commit()


def test_parse_rows_unwraps_user_request_and_sums_step_tokens():
    rows = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-11-28T21:52:00Z",
            "content": (
                "<USER_REQUEST>\nCreate hello.txt and edit it\n</USER_REQUEST>\n"
                "<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-28T21:52:00Z.\n</ADDITIONAL_METADATA>\n"
                "<USER_SETTINGS_CHANGE>\nModel Selection changed\n</USER_SETTINGS_CHANGE>"
            ),
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-11-28T21:52:00Z",
            "model": "gemini-4-neon-low",
            "input_tokens": 10008,
            "cache_read_tokens": 0,
            "output_tokens": 127,
            "tool_calls": [
                {
                    "name": "write_file",
                    "args": {
                        "Content": '"line1\\nline2\\n"',
                        "Overwrite": "true",
                        "Path": '"/repo/hello.txt"',
                    },
                }
            ],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-11-28T21:52:04Z",
            "content": "Created file.",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-11-28T21:52:05Z",
            "model": "gemini-4-neon-low",
            "input_tokens": 2257,
            "cache_read_tokens": 7951,
            "output_tokens": 76,
            "tool_calls": [
                {
                    "name": "edit_file",
                    "args": {
                        "Path": '"/repo/hello.txt"',
                        "Target": '"line2"',
                        "Replacement": '"line2_edited"',
                    },
                }
            ],
        },
        {
            "step_index": 4,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-11-28T21:52:08Z",
            "content": "Made 1 replacement.",
        },
        {
            "step_index": 5,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-11-28T21:52:09Z",
            "model": "gemini-4-neon-low",
            "input_tokens": 2224,
            "cache_read_tokens": 8159,
            "output_tokens": 9,
            "content": "DONE",
        },
    ]

    turns = agy.parse_rows(rows, collect_edits=True, cwd="/repo")
    assert len(turns) == 1
    turn = turns[0]
    assert turn.user_prompt == "Create hello.txt and edit it"
    assert turn.final_response == "DONE"
    assert turn.model == "gemini-4-neon"
    assert turn.reasoning_effort == "low"
    assert turn.complete is True
    assert turn.user_message_id == "step-0"
    assert turn.assistant_message_id == "step-5"
    # Fresh input_tokens are summed separately from cache_read_tokens; context = last step total
    assert turn.tokens.input == 10008 + 2257 + 2224
    assert turn.tokens.cache_read == 7951 + 8159
    assert turn.tokens.context == 2224 + 8159
    assert turn.tokens.output == 127 + 76 + 9
    assert turn.tokens.total == 127 + 76 + 9
    # Edits reconstructed from JSON-encoded tool_call args
    assert len(turn.edits) == 1
    assert turn.edits[0].path == "/repo/hello.txt"
    assert "+line2_edited" in turn.edits[0].patch


def test_parse_rows_marks_mid_flight_tool_turn_incomplete():
    rows = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-11-28T21:52:00Z",
            "content": "<USER_REQUEST>\nFix bug\n</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-11-28T21:52:01Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 500,
            "output_tokens": 50,
            "content": "Inspecting now...",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"pytest"'}}],
        },
    ]
    turns = agy.parse_rows(rows)
    assert len(turns) == 1
    assert turns[0].complete is False


def test_parse_rows_captures_capabilities_mcp_skills_subagents_and_errors():
    rows = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-11-28T21:52:00Z",
            "content": "<USER_REQUEST>\nRun checks\n</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-11-28T21:52:01Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 100,
            "output_tokens": 30,
            "thinking_tokens": 10,
            "tool_calls": [
                {"name": "call_mcp_tool", "args": {"ServerName": '"github"', "ToolName": '"create_pr"'}},
                {"name": "read_file", "args": {"Path": '"/home/u/.gemini/antigravity-cli/skills/my-skill/SKILL.md"'}},
                {"name": "invoke_subagent", "args": {"Role": '"Code Reviewer"', "TypeName": '"research"'}},
            ],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-11-28T21:52:10Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 120,
            "output_tokens": 20,
            "content": "All checked.",
        },
        {
            "step_index": 3,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-11-28T21:53:00Z",
            "content": "<USER_REQUEST>\nNext task\n</USER_REQUEST>",
        },
        {
            "step_index": 4,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "ERROR",
            "error": "Quota exceeded",
            "created_at": "2026-11-28T21:53:01Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 50,
            "output_tokens": 0,
        },
    ]

    turns = agy.parse_rows(rows)
    assert len(turns) == 2
    t1, t2 = turns
    assert t1.mcp_servers == ["github"]
    assert t1.mcp_tools == ["github/create_pr"]
    assert t1.skills == ["my-skill"]
    assert t1.subagents == ["Code Reviewer"]
    assert t1.tokens.reasoning == 10
    assert t1.tokens.output == 40  # (30 - 10) + 20
    # Skill carries forward to subsequent turns until compaction
    assert t2.skills == ["my-skill"]
    assert t2.error == "Quota exceeded"


def test_discovery_subagent_rollup_and_programmatic_filtering(tmp_path, monkeypatch):
    home = tmp_path / "agy-home"
    home.mkdir()
    monkeypatch.setenv("AGY_HOME", str(home))

    repo = tmp_path / "my-repo"
    repo.mkdir()
    other = tmp_path / "other-repo"
    other.mkdir()

    con = _init_summaries_db(home)
    main_id = "11111111-1111-1111-1111-111111111111"
    child_id = "22222222-2222-2222-2222-222222222222"
    bare_id = "33333333-3333-3333-3333-333333333333"
    other_id = "44444444-4444-4444-4444-444444444444"

    _add_summary(con, main_id, repo, title="Main session", modified="2026-11-28 21:00:00+00:00")
    _add_summary(
        con,
        child_id,
        repo,
        title="Subagent",
        modified="2026-11-28 21:00:05+00:00",
        parent=main_id,
        depth=1,
    )
    _add_summary(con, bare_id, repo, title="Summary call", modified="2026-11-28 21:05:00+00:00")
    _add_summary(con, other_id, other, title="Other repo", modified="2026-11-28 21:10:00+00:00")
    con.close()

    _write_transcript(
        home,
        main_id,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-11-28T21:00:00Z",
                "content": "<USER_REQUEST>\nDelegate work\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-28T21:00:01Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 500,
                "output_tokens": 20,
                "tool_calls": [{"name": "invoke_subagent", "args": {"Role": '"Helper"'}}],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-11-28T21:00:06Z",
                "content": f"Subagent conversationId: {child_id} completed.",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-28T21:00:07Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 600,
                "output_tokens": 15,
                "content": "Done with helper.",
            },
        ],
    )
    _write_transcript(
        home,
        child_id,
        [
            {
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-28T21:00:03Z",
                "model": "gemini-3.8-flash-low",
                "input_tokens": 200,
                "cache_read_tokens": 50,
                "output_tokens": 30,
                "content": "Helper finished.",
            }
        ],
    )
    _write_transcript(home, bare_id, [])
    _write_transcript(home, other_id, [])

    agy.mark_programmatic(bare_id)

    # Child subagent is excluded from top-level listings; bare_id is marked programmatic and skipped by latest_session_id
    refs = agy.list_sessions(repo)
    assert [r.id for r in refs] == [bare_id, main_id]
    assert refs[0].programmatic is True
    assert refs[1].programmatic is False
    assert agy.latest_session_id(repo) == main_id
    assert agy.repo_activity(repo) is not None
    assert agy.session_belongs_to_repo(repo, main_id) is True
    assert agy.session_belongs_to_repo(other, main_id) is False

    exported = agy.export_session(repo, main_id)
    assert exported is not None
    assert len(exported.turns) == 1
    assert exported.turns[0].tokens.input == 1100
    assert exported.turns[0].tokens.subagent_input == 200
    assert exported.turns[0].tokens.subagent_cache_read == 50
    assert exported.turns[0].tokens.subagent_output == 30


def test_trust_args_carries_base_trust_onto_worktree(tmp_path, monkeypatch):
    home = tmp_path / "agy-home"
    home.mkdir()
    monkeypatch.setenv("AGY_HOME", str(home))

    base = tmp_path / "repo"
    wt = tmp_path / "repo" / ".agitrack" / "worktrees" / "s1"
    base.mkdir()
    wt.mkdir(parents=True)

    # Untrusted base -> never fabricates trust
    assert agy.trust_args(wt, base) == []

    (home / "settings.json").write_text(json.dumps({"trustedWorkspaces": [str(base.resolve())]}), encoding="utf-8")
    args = agy.trust_args(wt, base)
    assert len(args) == 2 and args[0] == "--settings"
    payload = json.loads(args[1])
    assert str(wt.resolve()) in payload["trustedWorkspaces"]
    assert str(base.resolve()) in payload["trustedWorkspaces"]

    # Same directory -> no extra args
    assert agy.trust_args(base, base) == []


def test_share_import_and_cap_roundtrip(tmp_path, monkeypatch):
    home = tmp_path / "agy-home"
    home.mkdir()
    monkeypatch.setenv("AGY_HOME", str(home))
    repo = tmp_path / "repo"
    repo.mkdir()

    raw = (
        json.dumps(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-11-28T21:00:00Z",
                "content": "<USER_REQUEST>\nHello\n</USER_REQUEST>",
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-28T21:00:01Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 100,
                "output_tokens": 10,
                "content": "Hi there!",
            }
        )
        + "\n"
    )

    sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    assert agy.has_imported_session(repo, sid) is False
    assert agy.import_shared_session(repo, sid, raw) is True
    assert agy.has_imported_session(repo, sid) is True
    assert agy.export_session_raw(repo, sid) == raw
    assert agy.session_transcript_size(repo, sid) == len(raw.encode("utf-8"))

    # Without overwrite, duplicate import refuses; with as_id ("keep both"), installs under new id
    assert agy.import_shared_session(repo, sid, raw, overwrite=False) is False
    new_id = agy.new_import_id()
    assert new_id != sid
    assert agy.import_shared_session(repo, sid, raw, as_id=new_id) is True
    assert agy.has_imported_session(repo, new_id) is True


def test_background_task_not_fully_idle_does_not_block_completed_turn(tmp_path, monkeypatch):
    """A background shell task (e.g. `gh run watch`) sets `not_fully_idle=1` while `status` is
    already `CASCADE_RUN_STATUS_IDLE`. Completed turns must still be marked complete so the
    background tracker records them without waiting for the shell task to exit."""
    home = tmp_path / "agy-home"
    home.mkdir()
    monkeypatch.setenv("AGY_HOME", str(home))
    repo = tmp_path / "repo"
    repo.mkdir()

    con = _init_summaries_db(home)
    cid = "55555555-5555-5555-5555-555555555555"
    _add_summary(con, cid, repo, status="CASCADE_RUN_STATUS_IDLE", not_fully_idle=1)
    con.close()
    _write_transcript(
        home,
        cid,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-11-28T22:00:00Z",
                "content": "<USER_REQUEST>\nPush and watch CI\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-28T22:00:05Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 200,
                "output_tokens": 20,
                "content": "Pushed; watching CI in the background.",
            },
        ],
    )

    exported = agy.export_session(repo, cid)
    assert exported is not None
    assert len(exported.turns) == 1
    assert exported.turns[0].complete is True


def test_background_task_wakeup_after_completed_turn_opens_background_turn():
    rows = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-11-28T22:00:00Z",
            "content": "<USER_REQUEST>\nWatch CI\n</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-11-28T22:00:05Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 200,
            "output_tokens": 20,
            "content": "Watching CI.",
        },
        {
            "step_index": 2,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2026-11-28T22:10:00Z",
            "content": '<SYSTEM_MESSAGE>\n[Message] sender=conv/task-1 content=Task id "conv/task-1" finished with result: ok\n</SYSTEM_MESSAGE>',
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-11-28T22:10:05Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 250,
            "output_tokens": 15,
            "content": "CI passed!",
        },
    ]
    turns = agy.parse_rows(rows)
    assert len(turns) == 2
    assert turns[0].user_prompt == "Watch CI"
    assert turns[0].assistant_message_id == "step-1"
    assert turns[0].final_response == "Watching CI."
    assert turns[1].user_prompt == "(background task completed)"
    assert turns[1].assistant_message_id == "step-3"
    assert turns[1].final_response == "CI passed!"
    assert turns[1].complete is True


def test_uri_to_path_handles_posix_and_windows_uris():
    assert agy._uri_to_path("file:///Users/dev/repo") == "/Users/dev/repo"
    assert agy._uri_to_path("file:///C:/Users/dev/repo") == "C:/Users/dev/repo"
    assert agy._uri_to_path("file://C:/Users/dev/repo") == "C:/Users/dev/repo"
    assert agy._uri_to_path("file:///C:/My%20Repo/app") == "C:/My Repo/app"
