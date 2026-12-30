import json
import pytest
import subprocess

from agitrack.transcripts.opencode import (
    repo_activity,
    latest_session_id,
    parse_exported_session,
    session_belongs_to_repo,
    turns_after,
)

# Forks a real pseudo-terminal (OpenCode's export runs under a pty). Pinned to a single
# xdist worker — see the `xdist_group` marker note in pyproject.toml: concurrent workers
# forking ptys exhaust the OS pty pool, producing failures that never reproduce alone.
pytestmark = pytest.mark.xdist_group("pty")


def test_parse_exported_session_turns_model_and_tokens():
    session = parse_exported_session(
        {
            "info": {
                "id": "ses-1",
                "model": {"providerID": "openai", "id": "gpt-5.5"},
                "time": {"updated": 123},
            },
            "messages": [
                {
                    "info": {"role": "user", "id": "u1"},
                    "parts": [{"type": "text", "text": "fix it"}],
                },
                {
                    "info": {
                        "role": "assistant",
                        "id": "a1",
                        "parentID": "u1",
                        "providerID": "openai",
                        "modelID": "gpt-5.5",
                        "tokens": {"total": 99, "input": 90, "output": 9},
                    },
                    "parts": [
                        {
                            "type": "text",
                            "text": "fixed",
                            "metadata": {"openai": {"phase": "final_answer"}},
                        }
                    ],
                },
            ],
        }
    )

    assert session.session_id == "ses-1"
    assert session.model == "openai/gpt-5.5"
    assert session.updated == 123
    assert len(session.turns) == 1
    assert session.turns[0].user_prompt == "fix it"
    assert session.turns[0].final_response == "fixed"
    assert session.turns[0].model == "openai/gpt-5.5"
    assert session.turns[0].tokens.total == 9


def test_parse_exported_session_groups_multiple_assistants_until_next_user():
    session = parse_exported_session(
        {
            "info": {"id": "ses-1", "model": {"providerID": "ollama", "id": "qwen"}},
            "messages": [
                {"info": {"role": "user", "id": "u1"}, "parts": [{"type": "text", "text": "add timer"}]},
                {
                    "info": {
                        "role": "assistant",
                        "id": "a-tools",
                        "parentID": "u1",
                        "finish": "tool-calls",
                        "tokens": {"total": 5},
                    },
                    "parts": [{"type": "tool", "tool": "edit"}],
                },
                {
                    "info": {
                        "role": "assistant",
                        "id": "a-final",
                        "parentID": "u1",
                        "finish": "stop",
                        "tokens": {"total": 7, "input": 5, "output": 2},
                    },
                    "parts": [{"type": "text", "text": "Added countdown timer."}],
                },
            ],
        }
    )

    assert len(session.turns) == 1
    assert session.turns[0].assistant_message_id == "a-final"
    assert session.turns[0].final_response == "Added countdown timer."
    assert session.turns[0].tokens.total == 2
    assert session.turns[0].tokens.input == 5
    # The single text-bearing assistant message is the turn's only agent message.
    assert session.turns[0].agent_messages == ["Added countdown timer."]


def test_parse_exported_session_collects_all_agent_messages_in_order():
    # Two assistant messages each emit a user-facing reply (around a tool call);
    # both are kept on agent_messages, with final_response the last.
    session = parse_exported_session(
        {
            "info": {"id": "ses-1", "model": {"providerID": "ollama", "id": "qwen"}},
            "messages": [
                {"info": {"role": "user", "id": "u1"}, "parts": [{"type": "text", "text": "do it"}]},
                {
                    "info": {"role": "assistant", "id": "a1", "parentID": "u1", "finish": "stop"},
                    "parts": [{"type": "text", "text": "On it."}],
                },
                {
                    "info": {"role": "assistant", "id": "a-tool", "parentID": "u1", "finish": "tool-calls"},
                    "parts": [{"type": "tool", "tool": "edit"}],
                },
                {
                    "info": {"role": "assistant", "id": "a2", "parentID": "u1", "finish": "stop"},
                    "parts": [{"type": "text", "text": "Done."}],
                },
            ],
        }
    )

    assert session.turns[0].agent_messages == ["On it.", "Done."]
    assert session.turns[0].final_response == "Done."


def test_parse_exported_session_excludes_compaction_summary():
    session = parse_exported_session(
        {
            "info": {"id": "ses-1"},
            "messages": [
                {"info": {"role": "user", "id": "u1"}, "parts": [{"type": "text", "text": "do the work"}]},
                {
                    "info": {
                        "role": "assistant",
                        "id": "a1",
                        "parentID": "u1",
                        "finish": "stop",
                        "tokens": {"total": 4, "output": 4},
                    },
                    "parts": [{"type": "text", "text": "real response"}],
                },
                {
                    # The compaction summary must not overwrite the turn's response.
                    "info": {
                        "role": "assistant",
                        "id": "sum",
                        "parentID": "u1",
                        "mode": "compaction",
                        "agent": "compaction",
                        "summary": True,
                        "finish": "stop",
                        "tokens": {"total": 0},
                    },
                    "parts": [{"type": "text", "text": "This is a summary of the conversation so far..."}],
                },
            ],
        }
    )

    assert len(session.turns) == 1
    assert session.turns[0].final_response == "real response"
    assert session.turns[0].assistant_message_id == "a1"
    assert session.turns[0].tokens.total == 4
    # The compaction is excluded from the response/tokens but recorded as an event.
    assert session.turns[0].compaction_count == 1


def test_parse_exported_session_compaction_count_resets_per_turn():
    session = parse_exported_session(
        {
            "info": {"id": "ses-1"},
            "messages": [
                {"info": {"role": "user", "id": "u1"}, "parts": [{"type": "text", "text": "first"}]},
                {
                    "info": {"role": "assistant", "id": "c1", "parentID": "u1", "mode": "compaction", "summary": True},
                    "parts": [{"type": "text", "text": "summary"}],
                },
                {
                    "info": {
                        "role": "assistant",
                        "id": "a1",
                        "parentID": "u1",
                        "finish": "stop",
                        "tokens": {"output": 2},
                    },
                    "parts": [{"type": "text", "text": "answer one"}],
                },
                {"info": {"role": "user", "id": "u2"}, "parts": [{"type": "text", "text": "second"}]},
                {
                    "info": {
                        "role": "assistant",
                        "id": "a2",
                        "parentID": "u2",
                        "finish": "stop",
                        "tokens": {"output": 3},
                    },
                    "parts": [{"type": "text", "text": "answer two"}],
                },
            ],
        }
    )

    assert [t.compaction_count for t in session.turns] == [1, 0]


def test_parse_exported_session_counts_reasoning_part_tokens():
    session = parse_exported_session(
        {
            "info": {"id": "ses-1"},
            "messages": [
                {"info": {"role": "user", "id": "u1"}, "parts": [{"type": "text", "text": "think"}]},
                {
                    "info": {"role": "assistant", "id": "a1", "finish": "stop"},
                    "parts": [
                        {
                            "type": "reasoning",
                            "tokens": {"input": 10, "output": 0, "reasoning": 6, "cache": {"read": 4}},
                        },
                        {"type": "text", "text": "done", "tokens": {"input": 12, "output": 2, "reasoning": 0}},
                    ],
                },
            ],
        }
    )

    assert session.turns[0].tokens.context == 12
    assert session.turns[0].tokens.input == 22
    assert session.turns[0].tokens.total == 8
    assert session.turns[0].tokens.reasoning == 6
    assert session.turns[0].tokens.cache_read == 4
    # Reasoning tokens were spent, so the effort signal reads "on".
    assert session.turns[0].reasoning_effort == "on"


def test_parse_exported_session_prefers_named_reasoning_effort():
    session = parse_exported_session(
        {
            "info": {"id": "ses-1"},
            "messages": [
                {"info": {"role": "user", "id": "u1"}, "parts": [{"type": "text", "text": "hi"}]},
                {
                    "info": {"role": "assistant", "id": "a1", "finish": "stop", "variant": "high"},
                    "parts": [
                        {"type": "text", "text": "done", "tokens": {"input": 1, "output": 1, "reasoning": 3}},
                    ],
                },
            ],
        }
    )

    # An explicit effort/variant in the export wins over the bare "on" fallback.
    assert session.turns[0].reasoning_effort == "high"


def test_parse_exported_session_omits_reasoning_effort_when_absent():
    session = parse_exported_session(
        {
            "info": {"id": "ses-1"},
            "messages": [
                {"info": {"role": "user", "id": "u1"}, "parts": [{"type": "text", "text": "hi"}]},
                {
                    "info": {"role": "assistant", "id": "a1", "finish": "stop"},
                    "parts": [{"type": "text", "text": "done", "tokens": {"input": 1, "output": 1, "reasoning": 0}}],
                },
            ],
        }
    )

    assert session.turns[0].reasoning_effort is None


def test_parse_exported_session_extracts_final_text_from_event_blob():
    event_blob = "\n".join(
        [
            '{"type":"step_start","timestamp":1,"sessionID":"ses-1","part":{"type":"step-start"}}',
            '{"type":"text","timestamp":2,"sessionID":"ses-1","part":{"type":"text","text":"Hi.","metadata":{"openai":{"phase":"final_answer"}}}}',
            '{"type":"step_finish","timestamp":3,"sessionID":"ses-1","part":{"type":"step-finish","tokens":{"total":9529,"input":9523,"output":6,"reasoning":0}}}',
        ]
    )
    session = parse_exported_session(
        {
            "info": {"id": "ses-1"},
            "messages": [
                {"info": {"role": "user", "id": "u1"}, "parts": [{"type": "text", "text": "hi"}]},
                {
                    "info": {"role": "assistant", "id": "a1", "finish": "stop"},
                    "parts": [{"type": "text", "text": event_blob}],
                },
            ],
        }
    )

    assert session.turns[0].final_response == "Hi."


def test_turns_after_last_message_id():
    session = parse_exported_session(
        {
            "info": {"id": "ses-1"},
            "messages": [
                {"info": {"role": "user", "id": "u1"}, "parts": [{"type": "text", "text": "one"}]},
                {
                    "info": {"role": "assistant", "id": "a1", "parentID": "u1"},
                    "parts": [{"type": "text", "text": "done"}],
                },
                {"info": {"role": "user", "id": "u2"}, "parts": [{"type": "text", "text": "two"}]},
                {
                    "info": {"role": "assistant", "id": "a2", "parentID": "u2"},
                    "parts": [{"type": "text", "text": "done"}],
                },
            ],
        }
    )

    assert [turn.assistant_message_id for turn in turns_after(session, "a1")] == ["a2"]


def test_latest_session_id_prefers_most_recent_matching_repo(monkeypatch, tmp_path):
    old = tmp_path / "old"
    old.mkdir()

    sessions = [
        {"id": "other", "directory": str(old), "updated": 300},
        {"id": "older", "directory": str(tmp_path), "updated": 100},
        {"id": "newer", "directory": str(tmp_path), "updated": 200},
    ]

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout=json.dumps(sessions), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert latest_session_id(tmp_path) == "newer"


def test_session_belongs_to_repo(monkeypatch, tmp_path):
    sessions = [{"id": "ses-1", "directory": str(tmp_path), "updated": 1}]

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout=json.dumps(sessions), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert session_belongs_to_repo(tmp_path, "ses-1") is True
    assert session_belongs_to_repo(tmp_path, "other") is False


def test_list_worktree_sessions_filters_to_worktrees_newest_first(monkeypatch, tmp_path):
    from agitrack.transcripts.opencode import list_worktree_sessions

    worktrees_root = tmp_path / ".agitrack" / "worktrees"
    (worktrees_root / "session-1").mkdir(parents=True)
    (worktrees_root / "session-2").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    sessions = [
        {"id": "a", "directory": str(worktrees_root / "session-1"), "updated": 1000, "title": "first"},
        {"id": "b", "directory": str(worktrees_root / "session-2"), "updated": 3000, "title": "second"},
        {"id": "c", "directory": str(elsewhere), "updated": 9000, "title": "another repo"},
        {"id": "d", "directory": str(worktrees_root / "a" / "deep"), "updated": 5000},  # not an immediate child
    ]

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout=json.dumps(sessions), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = list_worktree_sessions(worktrees_root)
    # Only the immediate worktree children of this repo, paired with the worktree
    # name, newest first.
    assert [(key, ref.id) for key, ref in result] == [("session-2", "b"), ("session-1", "a")]
    assert result[0][1].label == "second"


# --- issue #19: never fall back to other repos' sessions ------------------------


def test_no_matching_directory_returns_no_sessions(monkeypatch, tmp_path):
    # All sessions belong to OTHER directories: returning them would make aGiTrack
    # adopt and resume an unrelated project's conversation at startup.
    other = tmp_path / "other-project"
    other.mkdir()
    sessions = [
        {"id": "foreign-1", "directory": str(other), "updated": 300},
        {"id": "foreign-2", "directory": str(other), "updated": 200},
    ]

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout=json.dumps(sessions), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    from agitrack.transcripts.opencode import list_sessions

    assert list_sessions(tmp_path) == []
    assert latest_session_id(tmp_path) is None


def test_directoryless_output_still_falls_back(monkeypatch, tmp_path):
    # Older OpenCode versions don't report `directory` at all; only then is the
    # unfiltered list acceptable (there is nothing to filter on).
    sessions = [
        {"id": "ses-old-format", "updated": 100},
        {"id": "ses-newer", "updated": 200},
    ]

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout=json.dumps(sessions), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert latest_session_id(tmp_path) == "ses-newer"


def test_mixed_output_with_any_directory_field_does_not_fall_back(monkeypatch, tmp_path):
    # If even one session carries `directory`, the format clearly supports it —
    # an empty match means this repo truly has no sessions.
    other = tmp_path / "other-project"
    other.mkdir()
    sessions = [
        {"id": "foreign", "directory": str(other), "updated": 300},
        {"id": "directoryless", "updated": 400},
    ]

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout=json.dumps(sessions), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert latest_session_id(tmp_path) is None


def test_run_export_pty_failed_exec_exits_child(tmp_path):
    # Issue #20: a failed chdir/exec in the forked export child must terminate
    # it (127), not let it keep executing the test suite as a duplicate process.
    from agitrack.transcripts.opencode import _run_export_pty

    output, exit_code = _run_export_pty(tmp_path / "missing-dir", "ses-x")

    assert exit_code == 127


def _task_part(parent_id, child_id):
    # The shape OpenCode records for a `task` sub-agent tool call: its state.metadata
    # carries the child session id and the parent session id.
    return {
        "type": "tool",
        "tool": "task",
        "state": {"metadata": {"parentSessionId": parent_id, "sessionId": child_id, "truncated": False}},
    }


def test_task_child_session_ids_requires_parent_and_child():
    from agitrack.transcripts.opencode import _task_child_session_ids

    assert _task_child_session_ids([_task_part("P", "C")]) == {"C"}
    # An ordinary tool that merely carries a sessionId (no parentSessionId) is ignored.
    assert _task_child_session_ids([{"type": "tool", "state": {"metadata": {"sessionId": "C"}}}]) == set()
    assert _task_child_session_ids([{"type": "text", "text": "hi"}]) == set()


def test_parse_exported_session_attributes_subagent_tokens_to_launching_turn():
    from agitrack.backends.base import TokenUsage

    data = {
        "info": {"id": "P", "model": {"providerID": "openai", "id": "gpt-5.5"}},
        "messages": [
            {"info": {"role": "user", "id": "u1"}, "parts": [{"type": "text", "text": "plain"}]},
            {
                "info": {"role": "assistant", "id": "a1", "tokens": {"total": 9, "input": 90, "output": 9}},
                "parts": [{"type": "text", "text": "ok", "metadata": {"openai": {"phase": "final_answer"}}}],
            },
            {"info": {"role": "user", "id": "u2"}, "parts": [{"type": "text", "text": "delegate"}]},
            {
                "info": {"role": "assistant", "id": "a2", "tokens": {"total": 12, "input": 100, "output": 12}},
                "parts": [
                    _task_part("P", "C"),
                    {"type": "text", "text": "done", "metadata": {"openai": {"phase": "final_answer"}}},
                ],
            },
        ],
    }
    sub = TokenUsage(total=180, subagent_input=6131, subagent_output=180, subagent_cache_read=9728)
    session = parse_exported_session(data, subagent_tokens={"C": sub})

    first, second = session.turns
    assert first.tokens.subagent_output == 0  # the plain turn launched no sub-agent
    assert second.tokens.subagent_output == 180  # attributed to the turn that ran the task
    assert second.tokens.subagent_input == 6131
    assert second.tokens.subagent_cache_read == 9728
    assert second.tokens.total == 12 + 180  # sub-agent generated tokens roll into the total


def test_collect_subagent_tokens_recurses_into_nested_subagents(monkeypatch, tmp_path):
    # A sub-agent that itself spawns a sub-agent: the grandchild's tokens roll up into
    # the direct child's bucket (and ultimately the launching turn), and a cycle is safe.
    from agitrack.transcripts import opencode as O

    child = {
        "info": {"id": "C"},
        "messages": [
            {
                "info": {"role": "assistant", "tokens": {"total": 50, "input": 5, "output": 50}},
                "parts": [_task_part("C", "G")],
            },
        ],
    }
    grand = {
        "info": {"id": "G"},
        "messages": [
            {
                "info": {"role": "assistant", "tokens": {"total": 7, "input": 2, "output": 7}},
                "parts": [_task_part("G", "C")],
            },  # cycle back to C
        ],
    }
    exports = {"C": child, "G": grand}
    monkeypatch.setattr(O, "_export_data", lambda repo, sid: exports.get(sid))

    parent_data = {"info": {"id": "P"}, "messages": [{"info": {"role": "assistant"}, "parts": [_task_part("P", "C")]}]}
    work = O._collect_subagent_work(tmp_path, "P", parent_data)

    assert set(work) == {"C"}
    # child output 50 + grandchild output 7, accounted once despite the C->G->C cycle.
    assert work["C"].usage.subagent_output == 57
    assert work["C"].usage.subagent_input == 7  # 5 + 2


def test_opencode_bare_run_is_watchdog_capped(monkeypatch):
    # A bare (summarizer) run arms a watchdog that kills a hung process so it can't block this
    # session's next summary; an interactive run is uncapped. A killed process yields a
    # non-zero exit the summarizer treats as unusable (falling back to the prompt message).
    import io
    from pathlib import Path

    from agitrack.backends import opencode as O
    from agitrack.backends.opencode import OpenCodeBackend

    timers: list = []

    class FakeTimer:
        def __init__(self, interval, func):
            self.interval = interval
            self.func = func
            timers.append(self)

        def start(self):
            pass

        def cancel(self):
            pass

    class FakeProc:
        def __init__(self):
            self.stdout = io.StringIO("")
            self.stdin = io.StringIO()

        def wait(self):
            return -9  # as if killed by the watchdog

        def kill(self):
            pass

    monkeypatch.setattr(O.threading, "Timer", FakeTimer)
    monkeypatch.setattr(O.subprocess, "Popen", lambda *a, **k: FakeProc())
    backend = OpenCodeBackend(repo=Path("."))

    result = backend.run("summarize", model=None, session_id="s", bare=True)
    assert len(timers) == 1 and timers[0].interval > 0
    assert result.exit_code != 0  # killed → unusable, prompt-based message is kept

    timers.clear()
    backend.run("real work", model=None, session_id="s", bare=False)
    assert timers == []  # interactive turns are not capped


def test_read_events_captures_child_session_ids_from_task_events():
    # The headless run() path captures sub-agent child session ids from the live event
    # stream (a `task` tool event carries the child sessionId in its part metadata), so it
    # can export each child and fold its tokens into the run's totals.
    import io

    from agitrack.backends.opencode import OpenCodeBackend

    backend = OpenCodeBackend(repo=__import__("pathlib").Path("."))
    task_event = json.dumps(
        {
            "type": "tool",
            "part": {
                "type": "tool",
                "tool": "task",
                "state": {"metadata": {"parentSessionId": "P", "sessionId": "ses_child"}},
            },
        }
    )
    other = json.dumps({"type": "text", "part": {"type": "text", "text": "hi"}})
    child_ids: set[str] = set()
    backend._read_events(io.StringIO(task_event + "\n" + other + "\n"), child_ids=child_ids)
    assert child_ids == {"ses_child"}


def test_retarget_session_dir_noop_when_already_in_dir(monkeypatch, tmp_path):
    from agitrack.transcripts import opencode as O

    monkeypatch.setattr(O, "session_belongs_to_repo", lambda repo, sid: True)
    exported = []
    monkeypatch.setattr(O, "_run_export_pty", lambda *a, **k: exported.append(True) or ("", 0))

    assert O.retarget_session_dir(tmp_path, "ses_1", str(tmp_path)) is False
    assert exported == []  # already aligned → no export/import work


def test_retarget_session_dir_reimports_unsanitized_when_dir_differs(monkeypatch, tmp_path):
    from agitrack.transcripts import opencode as O

    monkeypatch.setattr(O, "session_belongs_to_repo", lambda repo, sid: False)
    captured = {}

    def fake_export(repo, sid, *, sanitize):
        captured["sanitize"] = sanitize
        return ('{"id": "ses_1"}', 0)

    def fake_import(repo, sid, transcript, *, overwrite=False, as_id=None):
        captured.update(repo=str(repo), sid=sid, overwrite=overwrite)
        return True

    monkeypatch.setattr(O, "_run_export_pty", fake_export)
    monkeypatch.setattr(O, "_extract_json_object", lambda out: out)
    monkeypatch.setattr(O, "import_shared_session", fake_import)

    worktree = str(tmp_path / "wt")
    assert O.retarget_session_dir(tmp_path, "ses_1", worktree) is True
    assert captured["sanitize"] is False  # local move: keep full content, don't redact
    assert captured["overwrite"] is True
    assert captured["repo"] == worktree  # re-imported with the worktree as the cwd
    assert captured["sid"] == "ses_1"


def test_opencode_bare_run_folds_system_prompt_into_prompt(monkeypatch):
    # OpenCode ignores --system-prompt, so the summarizer's INSTRUCTION (passed as system_prompt)
    # must be folded into the prompt positional — otherwise OpenCode never learns to summarize.
    import io
    import types
    from pathlib import Path

    from agitrack.backends import opencode as O
    from agitrack.backends.opencode import OpenCodeBackend

    captured = {}

    class FakeProc:
        def __init__(self, cmd):
            captured["cmd"] = cmd
            self.stdout = io.StringIO("")
            self.stdin = io.StringIO()

        def wait(self):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(O.subprocess, "Popen", lambda cmd, **k: FakeProc(cmd))
    monkeypatch.setattr(
        O.threading,
        "Timer",
        lambda *a, **k: types.SimpleNamespace(start=lambda: None, cancel=lambda: None, daemon=False),
    )
    # Force POSIX stdin-vs-argv routing so the assertion is cross-platform.
    monkeypatch.setattr(O, "_IS_WINDOWS", False)
    # Also force resolve_subprocess_command to pass through, so a locally-installed opencode.cmd
    # isn't wrapped into a cmd.exe /c STRING (which would make captured["cmd"] a str, not a list).
    monkeypatch.setattr("agitrack.proc._IS_WINDOWS", False)
    backend = OpenCodeBackend(repo=Path("/tmp"))

    backend.run("TRACE", model=None, session_id=None, bare=True, system_prompt="SUMMARIZE THIS")
    assert captured["cmd"][-1] == "SUMMARIZE THIS\n\nTRACE"  # instruction reached OpenCode

    backend.run("HELLO", model=None, session_id=None, bare=False, system_prompt="X")
    assert captured["cmd"][-1] == "HELLO"  # non-bare run: prompt untouched


# --- no-deadlock guarantees: every synchronous opencode call must be bounded ------------------


@pytest.mark.timing
def test_run_opencode_pty_kills_a_hung_command_and_returns(monkeypatch):
    # The export/import pty path must never block forever: a command that produces no output
    # and never exits (opencode hanging on a TTY) is SIGKILLed by the watchdog, so the call
    # returns with a non-zero code instead of freezing the whole TUI.
    import time
    from pathlib import Path

    from agitrack.transcripts import opencode as O

    monkeypatch.setattr(O, "_OPENCODE_CALL_TIMEOUT", 1.0)  # short cap for the test
    start = time.monotonic()
    out, code = O._run_opencode_pty(Path("/tmp"), ["sleep", "30"])
    elapsed = time.monotonic() - start
    assert elapsed < 15, f"hung command was not killed (took {elapsed:.1f}s)"
    assert code != 0  # killed -> non-zero ("unusable") so callers treat it as no data


def test_opencode_session_list_is_bounded_and_safe_on_timeout(monkeypatch):
    import subprocess
    import types
    from pathlib import Path

    from agitrack.transcripts import opencode as O

    captured = {}

    def fake_run(args, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        return types.SimpleNamespace(returncode=0, stdout="[]", stderr="")

    monkeypatch.setattr(O.subprocess, "run", fake_run)
    O._opencode_session_list(Path("/tmp"), 50)
    assert captured["timeout"] and captured["timeout"] > 0  # a timeout is always passed

    # A timed-out call returns [] (no data) rather than raising / hanging.
    def timeout_run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs.get("timeout") or 0)

    monkeypatch.setattr(O.subprocess, "run", timeout_run)
    assert O._opencode_session_list(Path("/tmp"), 50) == []


# --- cross-backend activity probe -------------------------------------------


def _fake_store(tmp_path, monkeypatch, rows, *, messages=None, children=()):
    """An OpenCode data directory holding just enough database to answer the probe. ``rows``
    are ``(id, directory, session.time_updated)``; ``messages`` maps a session id to the
    ``time_updated`` of the one message written to it (default: its session stamp);
    ``children`` are ``(child id, parent id, message time)`` sub-agent sessions."""
    import sqlite3

    from agitrack.transcripts import opencode as opencode_session

    opencode_session._CONTENT_ACTIVITY.clear()
    monkeypatch.setenv("AGITRACK_XDG_DATA_HOME", str(tmp_path / "share"))
    database = tmp_path / "share" / "opencode" / "opencode.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database)
    messages = dict(messages or {})
    try:
        connection.execute(
            "CREATE TABLE session (id TEXT, directory TEXT, time_updated INTEGER, parent_id TEXT, title TEXT, "
            "time_archived INTEGER)"
        )
        connection.execute("CREATE TABLE message (id TEXT, session_id TEXT, time_updated INTEGER)")
        connection.execute("CREATE TABLE part (id TEXT, session_id TEXT, time_updated INTEGER)")
        for sid, directory, stamp in rows:
            connection.execute("INSERT INTO session VALUES (?, ?, ?, NULL, ?, NULL)", (sid, directory, stamp, sid))
            written = messages.get(sid, stamp)
            if written is not None:
                connection.execute("INSERT INTO message VALUES (?, ?, ?)", ("msg-" + sid, sid, written))
        for child, parent, written in children:
            connection.execute("INSERT INTO session VALUES (?, '', ?, ?, ?, NULL)", (child, written, parent, child))
            connection.execute("INSERT INTO part VALUES (?, ?, ?)", ("prt-" + child, child, written))
        connection.commit()
    finally:
        connection.close()
    return database


def test_repo_activity_answers_from_the_database_without_spawning_the_cli(tmp_path, monkeypatch):
    """The cross-backend probe: the background tracker asks every installed backend this, every
    cycle, to find out which agent the person is actually driving (see
    ``BackgroundRunner._follow_the_driven_backend``). It reads the database directly because the
    obvious alternative — ``opencode session list`` — costs a ~0.4 s subprocess, and most of the
    time it is being asked about a backend nobody is running."""
    from agitrack.transcripts import opencode as opencode_session

    repo = tmp_path / "repo"
    repo.mkdir()
    _fake_store(
        tmp_path,
        monkeypatch,
        [
            ("ses_old", str(repo), 1_700_000_000_000),
            ("ses_new", str(repo), 1_700_000_900_000),
            ("ses_elsewhere", str(tmp_path / "other"), 1_800_000_000_000),
        ],
    )
    monkeypatch.setattr(
        opencode_session,
        "_opencode_session_list",
        lambda *a, **k: pytest.fail("the probe must not shell out to the OpenCode CLI"),
    )

    assert repo_activity(repo) == 1_700_000_900.0  # newest conversation IN THIS REPO, in seconds
    # A repo OpenCode has never been opened in says so, rather than reporting a time of 0 that
    # would read as "used, long ago" and take part in the comparison.
    assert repo_activity(tmp_path / "never-used") is None


def test_a_session_stamp_that_moved_with_nothing_written_is_not_activity(tmp_path, monkeypatch):
    """``session.time_updated`` can move with nothing said: on one machine every OpenCode
    conversation had it rewritten within half a minute, their newest messages months old, and
    every background tracker then exported all of them by subprocess every ten seconds for six
    hours. Activity is when a message or part was last WRITTEN, in the conversation or in a
    sub-agent session it spawned."""
    import time as _time

    from agitrack.transcripts import opencode as opencode_session

    repo = tmp_path / "repo"
    repo.mkdir()
    now_ms = int(_time.time() * 1000)
    months_ago = now_ms - 200 * 24 * 3600 * 1000
    _fake_store(
        tmp_path,
        monkeypatch,
        [
            ("ses_stale", str(repo), now_ms),  # stamp rewritten just now...
            ("ses_live", str(tmp_path / "other"), now_ms),
            ("ses_delegating", str(tmp_path / "third"), now_ms),
        ],
        messages={"ses_stale": months_ago, "ses_live": now_ms - 5_000, "ses_delegating": months_ago},
        children=[("ses_child", "ses_delegating", now_ms - 2_000)],  # ...its sub-agent is working
    )

    recent = {ref.id: ref.updated for ref, _directory in opencode_session.recent_sessions(_time.time() - 3600)}
    assert set(recent) == {"ses_live", "ses_delegating"}
    assert recent["ses_live"] == (now_ms - 5_000) / 1000
    assert recent["ses_delegating"] == (now_ms - 2_000) / 1000
    assert repo_activity(repo) == months_ago / 1000  # when it was last really used


def test_the_conversation_to_follow_is_read_from_the_database_not_the_cli(tmp_path, monkeypatch):
    """A background tracker asks this on every poll. Through the CLI it was a ~0.5 s subprocess
    every three seconds for as long as the tracker ran, with nothing happening (measured live
    on OpenCode 1.19.5). The newest WRITTEN conversation here wins; a scripted run, an archived
    conversation and one in another folder never do."""
    import sqlite3

    from agitrack.transcripts import opencode as opencode_session

    repo = tmp_path / "repo"
    repo.mkdir()
    database = _fake_store(
        tmp_path,
        monkeypatch,
        [
            ("ses_older", str(repo), 1_700_000_900_000),
            ("ses_newer", str(repo), 1_700_000_100_000),  # stamp older, but written to last
            ("ses_script", str(repo), 1_700_000_990_000),
            ("ses_archived", str(repo), 1_700_000_980_000),
            ("ses_elsewhere", str(tmp_path / "other"), 1_800_000_000_000),
        ],
        messages={"ses_older": 1_700_000_000_000, "ses_newer": 1_700_000_500_000},
    )
    connection = sqlite3.connect(database)
    connection.execute("UPDATE session SET time_archived = 1 WHERE id = 'ses_archived'")
    connection.commit()
    connection.close()
    opencode_session.mark_programmatic("ses_script")
    monkeypatch.setattr(
        opencode_session, "_opencode_session_list", lambda *a, **k: pytest.fail("must not shell out to the CLI")
    )

    assert opencode_session.latest_session_id(repo) == "ses_newer"
    assert opencode_session.latest_session_id(tmp_path / "never-used") is None


def test_an_unchanged_conversation_is_not_exported_again(tmp_path, monkeypatch):
    """Each export is a CLI call, and a tracker exports its own conversation on every poll.
    While nothing in it (or in a sub-agent session it spawned) has been written, the last export
    is reused; a new message, or a sub-agent writing, makes the next poll export again."""
    import sqlite3

    from agitrack.transcripts import opencode as opencode_session
    from agitrack.transcripts.types import ExportedSession

    repo = tmp_path / "repo"
    repo.mkdir()
    database = _fake_store(tmp_path, monkeypatch, [("ses_a", str(repo), 1_700_000_000_000)])
    calls: list[str] = []

    def export(_repo, session_id, *, collect_edits=False):
        calls.append(session_id)
        return ExportedSession(session_id, "m", None, [])

    monkeypatch.setattr(opencode_session, "_export_session_uncached", export)
    first = opencode_session.export_session(repo, "ses_a")
    assert opencode_session.export_session(repo, "ses_a") is first
    assert calls == ["ses_a"]

    connection = sqlite3.connect(database)
    connection.execute("INSERT INTO message VALUES ('msg-2', 'ses_a', 1700000001000)")
    connection.commit()
    opencode_session.export_session(repo, "ses_a")
    assert calls == ["ses_a", "ses_a"]

    connection.execute("INSERT INTO session VALUES ('ses_child', '', 1, 'ses_a', 'child', NULL)")
    connection.execute("INSERT INTO part VALUES ('prt-1', 'ses_child', 1700000002000)")
    connection.commit()
    connection.close()
    opencode_session.export_session(repo, "ses_a")
    assert calls == ["ses_a", "ses_a", "ses_a"]


def test_sessions_under_a_folder_are_read_from_the_database_not_the_cli(tmp_path, monkeypatch):
    """The dashboard asks this every minute for each repository it shows. The CLI cost ~0.5 s
    each time whether or not OpenCode was in use, and only listed the OpenCode project of the
    folder it ran in, so conversations in subfolders of a plain folder went missing."""
    from agitrack.transcripts import opencode as opencode_session

    top = tmp_path / "top"
    (top / "a").mkdir(parents=True)
    (top / "b" / "deep").mkdir(parents=True)
    _fake_store(
        tmp_path,
        monkeypatch,
        [
            ("ses_a", str(top / "a"), 1_700_000_100_000),
            ("ses_deep", str(top / "b" / "deep"), 1_700_000_200_000),
            ("ses_outside", str(tmp_path / "elsewhere"), 1_700_000_300_000),
        ],
    )
    monkeypatch.setattr(
        opencode_session, "_opencode_session_list", lambda *a, **k: pytest.fail("must not shell out to the CLI")
    )

    found = opencode_session.sessions_under(top)
    assert [ref.id for ref, _directory in found] == ["ses_deep", "ses_a"]  # newest written first
    assert found[0][1] == str((top / "b" / "deep").resolve())


def test_repo_activity_ignores_sessions_no_human_drove(tmp_path, monkeypatch):
    # aGiTrack's own summarizer runs are `opencode run` calls it records as programmatic. Counting
    # one as activity would let aGiTrack's own machinery decide which backend it should follow.
    from agitrack.transcripts import opencode as opencode_session

    repo = tmp_path / "repo"
    repo.mkdir()
    _fake_store(tmp_path, monkeypatch, [("ses_script", str(repo), 1_700_000_900_000)])
    opencode_session.mark_programmatic("ses_script")

    assert repo_activity(repo) is None


def test_repo_activity_is_silent_rather_than_wrong_when_the_store_is_unreadable(tmp_path, monkeypatch):
    # A missing or differently-shaped database means "no signal", never an exception and never a
    # timestamp: the tracker keeps following the backend it is on instead of chasing a store it
    # cannot read.
    import sqlite3

    monkeypatch.setenv("AGITRACK_XDG_DATA_HOME", str(tmp_path / "share"))
    assert repo_activity(tmp_path / "repo") is None  # no database at all

    database = tmp_path / "share" / "opencode" / "opencode.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE something_else (id TEXT)")  # a schema this version doesn't know
    connection.commit()
    connection.close()

    assert repo_activity(tmp_path / "repo") is None


def test_a_turn_between_two_steps_is_not_finished():
    """OpenCode closes each step with ``finish: "tool-calls"`` and starts the next one as a new
    message. A poll landing between two steps must not read the turn as finished: it was
    recorded there and its watermark set on a message the turn moved past, so the reply and the
    rest of its tokens were never recorded (found live)."""
    user = {"info": {"role": "user", "id": "u1"}, "parts": [{"type": "text", "text": "do it"}]}
    step = {
        "info": {"role": "assistant", "id": "a1", "parentID": "u1", "finish": "tool-calls"},
        "parts": [{"type": "text", "text": "Creating it."}, {"type": "tool", "tool": "apply_patch"}],
    }
    between = parse_exported_session({"info": {"id": "s"}, "messages": [user, step]})
    assert between.turns[0].complete is False

    streaming = {"info": {"role": "assistant", "id": "a2", "parentID": "u1"}, "parts": []}
    assert parse_exported_session({"info": {"id": "s"}, "messages": [user, step, streaming]}).turns[0].complete is False

    final = {
        "info": {"role": "assistant", "id": "a2", "parentID": "u1", "finish": "stop"},
        "parts": [{"type": "text", "text": "Done."}],
    }
    done = parse_exported_session({"info": {"id": "s"}, "messages": [user, step, final]})
    assert done.turns[0].complete is True
    assert done.turns[0].final_response == "Done."
