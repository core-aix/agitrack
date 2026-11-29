"""Tests for ``agitrack --backtrace``: reconstructing past agent conversations (and the
file changes they made) from local Claude/Codex/OpenCode transcripts, with no git history.

The collector merges every backend, so most tests drive it through monkeypatched discovery
(no real filesystem/CLI); two end-to-end tests plant a real Claude transcript and a real Codex
rollout in a plain, non-git temp directory to prove the git-independence the feature promises.
"""

from __future__ import annotations

import pytest

import json
import os
import re
from pathlib import Path

from agitrack.backends.base import TokenUsage
from agitrack.metrics import backtrace as bt
from agitrack.metrics.web import aggregates_payload, format_html, log_page
from agitrack.transcripts import claude, codex, opencode
from agitrack.transcripts.edits import make_edit
from agitrack.transcripts.types import ExportedSession, SessionRef, SessionTurn

# Binds real TCP ports. Pinned to a single xdist worker (see the `xdist_group` marker note in
# pyproject.toml): ports are a GLOBAL resource, so concurrent workers race for them — the
# consecutive-allocation tests assert that base+1 and base+2 are still free, which another
# worker can falsify between choosing the base and binding it. Unlike a slow test this cannot
# be fixed by waiting longer; the contention has to be removed.
pytestmark = pytest.mark.xdist_group("net")


@pytest.fixture(autouse=True)
def codex_home(tmp_path, monkeypatch):
    """Redirect Codex's store for EVERY test in this file, as tests/test_codex_session.py does.

    Discovery walks all three backends, and the Codex pass reads ``$CODEX_HOME`` (defaulting to
    ``~/.codex``) — so any test that built a backtrace without stubbing Codex was reconstructing
    from whatever conversations the developer's or the CI runner's own machine happened to hold.
    That is both non-hermetic and unbounded work: the pass scans the whole Codex history.
    """
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


# --------------------------------------------------------------------------- edits math


def test_make_edit_modified_counts_and_patch():
    edit = make_edit("pkg/mod.py", "a\nb\nc\n", "a\nB\nc\nd\n")
    assert edit is not None
    assert edit.path == "pkg/mod.py"
    # one line changed (b->B) is one insertion + one deletion; one appended line is +1.
    assert edit.insertions == 2 and edit.deletions == 1
    assert edit.patch.startswith("diff --git a/pkg/mod.py b/pkg/mod.py")
    assert "@@" in edit.patch


def test_make_edit_new_file_is_all_insertions():
    edit = make_edit("new.txt", "", "one\ntwo\n", status="added")
    assert edit is not None
    assert edit.insertions == 2 and edit.deletions == 0
    assert "new file mode" in edit.patch and "--- /dev/null" in edit.patch


def test_make_edit_noop_returns_none():
    assert make_edit("x.py", "same\n", "same\n") is None
    assert make_edit("", "a", "b") is None


# --------------------------------------------------------------------------- per-backend extraction


def test_claude_parse_rows_collects_edits():
    rows = [
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-07-08T10:00:00Z",
            "message": {"role": "user", "content": "edit it"},
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "timestamp": "2026-07-08T10:00:05Z",
            "message": {
                "id": "m1",
                "role": "assistant",
                "model": "claude-opus-4-8",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Write",
                        "input": {"file_path": "/repo/a.py", "content": "x\ny\n"},
                    },
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "Edit",
                        "input": {"file_path": "/repo/b.py", "old_string": "old\n", "new_string": "new\nmore\n"},
                    },
                    {"type": "text", "text": "done"},
                ],
            },
        },
    ]
    exported = claude.parse_rows("sess", rows, collect_edits=True)
    assert len(exported.turns) == 1
    edits = exported.turns[0].edits
    assert {e.path for e in edits} == {"/repo/a.py", "/repo/b.py"}
    assert sum(e.insertions for e in edits) == 4  # 2 (write) + 2 (edit adds new+more)

    # Without collect_edits the edits are NOT gathered (the hot path is unaffected).
    assert claude.parse_rows("sess", rows).turns[0].edits == []


def _claude_write_rows(path, contents):
    rows = []
    for i, content in enumerate(contents, 1):
        rows.append(
            {
                "type": "user",
                "uuid": f"u{i}",
                "timestamp": f"2026-07-0{i}T09:00:00Z",
                "message": {"role": "user", "content": f"turn {i}"},
            }
        )
        rows.append(
            {
                "type": "assistant",
                "uuid": f"a{i}",
                "timestamp": f"2026-07-0{i}T09:00:05Z",
                "message": {
                    "id": f"m{i}",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "model": "claude-opus-4-8",
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "Write",
                            "input": {"file_path": path, "content": content},
                        },
                        {"type": "text", "text": "ok"},
                    ],
                },
            }
        )
    return rows


def test_claude_repeated_writes_are_incremental_not_accumulated():
    # An agent that rewrites the WHOLE file each turn must show only the incremental change per
    # turn, not the entire file every time (the accumulating-diff bug).
    rows = _claude_write_rows("/r/f.py", ["line1\n", "line1\nline2\n", "line1\nline2\nline3\n"])
    turns = claude.parse_rows("s", rows, collect_edits=True).turns
    per_turn = [(e.insertions, e.deletions) for t in turns for e in t.edits]
    assert per_turn == [(1, 0), (1, 0), (1, 0)]  # +line1, then +line2, then +line3 — not cumulative


def test_content_from_read_output_reconstructs_both_backends_formats():
    from agitrack.transcripts.edits import content_from_read_output

    assert content_from_read_output("1\tdef f():\n2\t    return 1") == "def f():\n    return 1\n"
    # OpenCode: zero-padded number, a pipe, one padding space. Indentation must survive intact.
    assert content_from_read_output("<file>\n00001| def f():\n00002|     return 1\n</file>") == (
        "def f():\n    return 1\n"
    )


def test_content_from_read_output_refuses_partial_or_untrusted_output():
    from agitrack.transcripts.edits import content_from_read_output

    assert content_from_read_output("") is None
    assert content_from_read_output("no line numbers here") is None
    # A ranged read starts at line 5, not 1 — it is not the whole file.
    assert content_from_read_output("5\tmid\n6\tdle") is None
    # A gap means lines were elided.
    assert content_from_read_output("1\ta\n3\tc") is None
    # A truncation notice is not a numbered line, so the whole output is rejected.
    assert content_from_read_output("1\ta\n2\tb\n<system-reminder>Truncated</system-reminder>") is None


def test_claude_write_after_full_read_diffs_against_the_read_content():
    # The file already existed and the agent read it before rewriting it. Without using the Read's
    # result as the baseline, the whole file counts as newly added — which inflated AI lines badly
    # (a pre-existing file re-counted in full, once per session).
    existing = "def add(a, b):\n    return a + b\n"
    rows = [
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-07-01T09:00:00Z",
            "message": {"role": "user", "content": "make it subtract"},
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "timestamp": "2026-07-01T09:00:01Z",
            "message": {
                "id": "m1",
                "role": "assistant",
                "model": "claude-opus-4-8",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/r/f.py"}}],
            },
        },
        {  # the Read's result: the file's pre-existing content, line-numbered
            "type": "user",
            "uuid": "u2",
            "timestamp": "2026-07-01T09:00:02Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "1\tdef add(a, b):\n2\t    return a + b"}
                ],
            },
        },
        {
            "type": "assistant",
            "uuid": "a2",
            "timestamp": "2026-07-01T09:00:03Z",
            "message": {
                "id": "m2",
                "role": "assistant",
                "model": "claude-opus-4-8",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "Write",
                        "input": {"file_path": "/r/f.py", "content": "def add(a, b):\n    return a - b\n"},
                    },
                    {"type": "text", "text": "done"},
                ],
            },
        },
    ]
    edits = [e for turn in claude.parse_rows("s", rows, collect_edits=True).turns for e in turn.edits]
    assert len(edits) == 1
    # Only the one changed line — not the whole 2-line file — and it is a modification, not an add.
    assert (edits[0].insertions, edits[0].deletions) == (1, 1)
    assert "new file mode" not in edits[0].patch
    assert len(existing.splitlines()) == 2  # sanity: the file really did pre-exist with 2 lines


def test_claude_ranged_read_does_not_seed_a_bogus_baseline():
    # A Read with offset/limit returns only a slice; using it as the baseline would produce a
    # nonsense diff. The Write must then fall back to counting the file as new.
    rows = [
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-07-01T09:00:00Z",
            "message": {"role": "user", "content": "go"},
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "timestamp": "2026-07-01T09:00:01Z",
            "message": {
                "id": "m1",
                "role": "assistant",
                "model": "claude-opus-4-8",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Read",
                        "input": {"file_path": "/r/f.py", "offset": 5, "limit": 2},
                    }
                ],
            },
        },
        {
            "type": "user",
            "uuid": "u2",
            "timestamp": "2026-07-01T09:00:02Z",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "5\tmid\n6\tdle"}],
            },
        },
        {
            "type": "assistant",
            "uuid": "a2",
            "timestamp": "2026-07-01T09:00:03Z",
            "message": {
                "id": "m2",
                "role": "assistant",
                "model": "claude-opus-4-8",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "Write",
                        "input": {"file_path": "/r/f.py", "content": "x\n"},
                    },
                    {"type": "text", "text": "ok"},
                ],
            },
        },
    ]
    edits = [e for turn in claude.parse_rows("s", rows, collect_edits=True).turns for e in turn.edits]
    assert len(edits) == 1 and edits[0].insertions == 1 and edits[0].deletions == 0


def test_claude_edit_diffs_against_previously_written_content():
    # A Write then an Edit: the Edit's diff is the localized change within the written file, not
    # the whole file and not a bare snippet.
    rows = [
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-07-01T09:00:00Z",
            "message": {"role": "user", "content": "create"},
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "timestamp": "2026-07-01T09:00:05Z",
            "message": {
                "id": "m1",
                "role": "assistant",
                "stop_reason": "end_turn",
                "model": "claude-opus-4-8",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Write",
                        "input": {"file_path": "/r/f.py", "content": "def add():\n    pass\n"},
                    }
                ],
            },
        },
        {
            "type": "user",
            "uuid": "u2",
            "timestamp": "2026-07-02T09:00:00Z",
            "message": {"role": "user", "content": "fix"},
        },
        {
            "type": "assistant",
            "uuid": "a2",
            "timestamp": "2026-07-02T09:00:05Z",
            "message": {
                "id": "m2",
                "role": "assistant",
                "stop_reason": "end_turn",
                "model": "claude-opus-4-8",
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "Edit",
                        "input": {"file_path": "/r/f.py", "old_string": "    pass\n", "new_string": "    return 1\n"},
                    }
                ],
            },
        },
    ]
    turns = claude.parse_rows("s", rows, collect_edits=True).turns
    edit = turns[1].edits[0]
    assert (edit.insertions, edit.deletions) == (1, 1)  # only the one changed line
    changed = [ln for ln in edit.patch.splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]
    assert "+    return 1" in changed and "-    pass" in changed
    assert not any("def add" in ln for ln in changed)  # the unchanged line is not part of the diff


def test_opencode_parse_exported_session_collects_edits():
    data = {
        "info": {"id": "ses_1", "time": {"updated": 1_700_000_000_000}},
        "messages": [
            {
                "info": {"id": "u1", "role": "user", "time": {"created": 1_700_000_000_000}},
                "parts": [{"type": "text", "text": "go"}],
            },
            {
                "info": {
                    "id": "a1",
                    "role": "assistant",
                    "time": {"created": 1_700_000_001_000},
                    "finish": "stop",
                    "model": {"providerID": "anthropic", "modelID": "claude"},
                },
                "parts": [
                    {
                        "type": "tool",
                        "tool": "write",
                        "state": {"input": {"filePath": "/repo/x.py", "content": "1\n2\n3\n"}},
                    },
                    {
                        "type": "tool",
                        "tool": "edit",
                        "state": {"input": {"filePath": "/repo/y.py", "oldString": "a\n", "newString": "b\n"}},
                    },
                    {"type": "text", "text": "done", "metadata": {"phase": "final_answer"}},
                ],
            },
        ],
    }
    exported = opencode.parse_exported_session(data, collect_edits=True)
    assert len(exported.turns) == 1
    edits = exported.turns[0].edits
    assert {e.path for e in edits} == {"/repo/x.py", "/repo/y.py"}
    assert sum(e.insertions for e in edits) == 4 and sum(e.deletions for e in edits) == 1
    assert opencode.parse_exported_session(data).turns[0].edits == []


# --------------------------------------------------------------------------- collector helpers


def test_subject_truncates_at_word_ends_with_ellipsis():
    # The reconstructed log's subject must never cut a word in half without a marker:
    # cut at the last word end inside the cap and append an ellipsis (a hard cut only
    # when one enormous word fills more than half the line). Short prompts pass whole.
    long = "please rework the dashboard filter bar so that narrow windows compress the selects instead of wrapping the reset button"
    subject = bt._subject(_turn(long))
    assert subject.endswith("…")
    assert len(subject) <= bt._SUBJECT_MAX
    body = subject[:-1].rstrip()
    assert long.startswith(body) and long[len(body)] == " "  # the cut landed on a word end

    assert bt._subject(_turn("short prompt stays whole")) == "short prompt stays whole"
    unbroken = "x" * 200
    hard = bt._subject(_turn(unbroken))
    assert hard.endswith("…") and len(hard) == bt._SUBJECT_MAX  # spaceless: hard cut, still marked


def test_a_reconstructed_subject_is_masked_like_every_other_prompt_the_page_shows():
    """Reported: the backtrace dashboard showed an absolute path, because the user's prompt had
    one in it. A REAL commit's subject reaches the page through `collect._parse_commit`, which
    masks the whole body at the single funnel every commit enters by — but a reconstructed turn
    never passes through it. Its text comes straight out of a backend transcript that no commit
    ever sanitized, so the subject published the machine's layout (and would have published a
    secret in a prompt's first line the same way)."""
    subject = bt._subject(_turn("look at /Users/me/Code/client-work/auth.py, key sk-ant-api03-AAAAAAAAAAAAAAAAAAAA"))

    assert "/Users/me" not in subject and "sk-ant-api03" not in subject
    assert "[PATH]" in subject and "[REDACTED]" in subject


def test_the_masking_happens_before_the_subject_is_truncated():
    # The other order would let a cut land inside a path or a token and leave the tail of it on
    # the page, in a form no later pass recognises.
    long_path = "/Users/me/Code/client-work/" + "deep/" * 40 + "file.py"
    subject = bt._subject(_turn(f"open {long_path} please"))

    assert "/Users/me" not in subject and "deep/" not in subject
    assert subject.startswith("open [PATH]")


def _turn(
    prompt: str,
    *,
    edits=(),
    tokens=None,
    agent="done",
    assistant_id="a1",
    started=1000,
    ended=1005,
    model="claude-opus-4-8",
) -> SessionTurn:
    return SessionTurn(
        user_message_id="u",
        assistant_message_id=assistant_id,
        user_prompt=prompt,
        final_response=agent,
        tokens=tokens or TokenUsage(input=100, output=50),
        model=model,
        started_at=started,
        ended_at=ended,
        agent_messages=[agent] if agent else [],
        edits=list(edits),
    )


def _patch_discovery(
    monkeypatch, *, claude_sessions=None, opencode_sessions=None, codex_sessions=None, agy_sessions=None
):
    """Make build_backtrace read from in-memory synthetic sessions instead of the real
    filesystem/OpenCode CLI. ``*_sessions`` map session id -> ExportedSession.

    EVERY backend is stubbed, including the ones a caller passes nothing for: an unstubbed
    backend does not go quiet, it goes to the machine's own transcript store, so a test that
    named only its own sessions was silently reconstructing the developer's real history too.
    """
    claude_sessions = claude_sessions or {}
    opencode_sessions = opencode_sessions or {}
    codex_sessions = codex_sessions or {}
    agy_sessions = agy_sessions or {}

    monkeypatch.setattr(
        claude,
        "sessions_under",
        lambda d: [
            (SessionRef(id=sid, updated=float(i)), Path(f"/fake/{sid}.jsonl")) for i, sid in enumerate(claude_sessions)
        ],
    )
    monkeypatch.setattr(claude, "_first_cwd", lambda p: "/repo")
    monkeypatch.setattr(
        claude, "export_session_at", lambda path, collect_edits=False: claude_sessions.get(Path(path).stem)
    )
    # Codex yields its rollout path as a str (not a Path) and records the session's working
    # directory inside the rollout itself, so discovery asks `recorded_cwd` for the base dir
    # rather than looking at the file's own location under ~/.codex/sessions/.
    monkeypatch.setattr(
        codex,
        "sessions_under",
        lambda d: [
            (SessionRef(id=sid, updated=float(i)), f"/fake/codex/{sid}.jsonl") for i, sid in enumerate(codex_sessions)
        ],
    )
    monkeypatch.setattr(codex, "recorded_cwd", lambda p: "/repo")
    monkeypatch.setattr(codex, "export_session_at", lambda path, **kwargs: codex_sessions.get(Path(path).stem))
    monkeypatch.setattr(
        opencode,
        "sessions_under",
        lambda d: [(SessionRef(id=sid, updated=float(i)), "/repo") for i, sid in enumerate(opencode_sessions)],
    )
    monkeypatch.setattr(opencode, "export_session", lambda repo, sid, collect_edits=False: opencode_sessions.get(sid))
    monkeypatch.setattr(
        bt.agy,
        "sessions_under",
        lambda d: [
            (SessionRef(id=sid, updated=float(i)), f"/fake/agy/{sid}.jsonl") for i, sid in enumerate(agy_sessions)
        ],
    )
    monkeypatch.setattr(bt.agy, "recorded_cwd", lambda p: "/repo")
    monkeypatch.setattr(bt.agy, "export_session_at", lambda path, **kwargs: agy_sessions.get(Path(path).stem))


def test_discover_dedupes_session_recorded_under_repo_and_worktree(monkeypatch, tmp_path):
    # One conversation is recorded under BOTH the aGiTrack worktree it ran in and the base repo it
    # was resumed from (Claude keys transcripts by cwd) — same session id, two files. Discovery must
    # keep only the largest (most complete) copy, or every turn is counted twice with duplicate shas.
    big = tmp_path / "worktree.jsonl"
    big.write_text("x" * 5000)
    small = tmp_path / "base.jsonl"
    small.write_text("x" * 100)
    monkeypatch.setattr(
        claude,
        "sessions_under",
        lambda d: [
            (SessionRef(id="dup", updated=2.0), big),
            (SessionRef(id="dup", updated=1.0), small),
        ],
    )
    monkeypatch.setattr(claude, "_first_cwd", lambda p: "/repo")
    monkeypatch.setattr(bt.opencode, "sessions_under", lambda d: [])
    monkeypatch.setattr(bt.codex, "sessions_under", lambda d: [])
    monkeypatch.setattr(bt.agy, "sessions_under", lambda d: [])

    sources = bt._discover(tmp_path)
    assert len(sources) == 1
    # It kept the larger file's source (the complete worktree copy), not the truncated base copy.
    assert sources[0].export.args[0] == big


def test_build_backtrace_merges_every_backend(monkeypatch, tmp_path):
    # The expected set comes from the REGISTRY, not a hand-written list: a backtrace that quietly
    # stops merging a backend still passes a test that only names the backends it knows about,
    # and a fourth backend must fail here rather than be forgotten.
    from agitrack.backends.proxy_agents import available_backends

    edit = make_edit("/repo/a.py", "", "x\ny\n", status="added")
    agy_es = ExportedSession(
        session_id="a1",
        model="gemini-4-neon-high",
        updated=2000,
        turns=[_turn("do an agy thing", model="gemini-4-neon-high")],
    )
    claude_es = ExportedSession(
        session_id="c1", model="claude-opus-4-8", updated=2000, turns=[_turn("do a claude thing", edits=[edit])]
    )
    codex_es = ExportedSession(
        session_id="x1", model="gpt-5.4-codex", updated=2000, turns=[_turn("do a codex thing", model="gpt-5.4-codex")]
    )
    oc_es = ExportedSession(
        session_id="o1", model="gpt-5.5", updated=2000, turns=[_turn("do an opencode thing", model="gpt-5.5")]
    )
    _patch_discovery(
        monkeypatch,
        agy_sessions={"a1": agy_es},
        claude_sessions={"c1": claude_es},
        codex_sessions={"x1": codex_es},
        opencode_sessions={"o1": oc_es},
    )

    view = bt.build_backtrace(tmp_path)
    assert not view.is_empty
    assert view.session_count == 4 and view.edited_sessions == 1
    assert view.backends == available_backends()
    assert view.dashboard.total_commits == 4
    assert set(view.dashboard.by_backend) == set(available_backends())
    # the claude turn's edit shows up as tracked-AI lines and a diff entry
    assert view.dashboard.ai_lines == (2, 0)
    edited = next(s for s in view.dashboard.stats if s.insertions)
    assert edited.sha in view.diffs and view.diffs[edited.sha].startswith("diff --git a/a.py b/a.py")


def test_backtrace_counts_a_forked_conversations_shared_turns_once(monkeypatch, tmp_path):
    # Resuming/rewinding forks a conversation into a NEW session id that replays the earlier turns.
    # The shared turns are the SAME turns (same assistant message id), so they must be counted once —
    # otherwise their lines and tokens are multiplied by the number of forks.
    shared = _turn("shared work", edits=[make_edit("/repo/a.py", "", "x\ny\n", status="added")], assistant_id="m1")
    only_in_fork = _turn("later work", edits=[make_edit("/repo/b.py", "", "z\n", status="added")], assistant_id="m2")
    original = ExportedSession(session_id="s-old", model="claude-opus-4-8", updated=1000, turns=[shared])
    fork = ExportedSession(session_id="s-new", model="claude-opus-4-8", updated=2000, turns=[shared, only_in_fork])
    _patch_discovery(monkeypatch, claude_sessions={"s-old": original, "s-new": fork})

    view = bt.build_backtrace(tmp_path)
    # Three turns were exported across the two sessions; only two distinct turns exist.
    assert view.dashboard.total_commits == 2
    assert view.dashboard.ai_lines == (3, 0)  # 2 (a.py) + 1 (b.py), not 5
    # The fork contributed every shared turn, so the older session adds nothing and isn't counted.
    assert view.session_count == 1


def test_backtrace_keeps_turns_without_an_assistant_id(monkeypatch, tmp_path):
    # Dedup keys on the assistant message id; a turn that has none must not be silently dropped
    # (nor collapsed with other id-less turns).
    a = _turn("one", edits=[make_edit("/repo/a.py", "", "x\n", status="added")], assistant_id="")
    b = _turn("two", edits=[make_edit("/repo/b.py", "", "y\n", status="added")], assistant_id="")
    es = ExportedSession(session_id="c1", model="claude-opus-4-8", updated=2000, turns=[a, b])
    _patch_discovery(monkeypatch, claude_sessions={"c1": es})

    view = bt.build_backtrace(tmp_path)
    assert view.dashboard.total_commits == 2 and view.dashboard.ai_lines == (2, 0)


def test_backtrace_tokens_exclude_total_and_context():
    turn = _turn("p", tokens=TokenUsage(input=10, output=20, cache_read=3))
    tokens = bt._tokens_dict(turn)
    assert tokens == {"input": 10, "output": 20, "cache_read": 3}
    assert "total" not in tokens and "context" not in tokens


def test_backtrace_message_carries_interaction_trace_and_real_metadata():
    turn = _turn("please refactor the parser", agent="I refactored it.", tokens=TokenUsage(input=40, output=90))
    source = bt._Source("claude", "sess-1", 1.0, "/repo", lambda: None)
    exported = ExportedSession(session_id="sess-1", model="claude-opus-4-8", updated=1, turns=[turn])
    message = bt._message(source, exported.session_id, turn)
    # the full user<->agent conversation
    assert "# Interaction Trace" in message
    assert "## User" in message and "please refactor the parser" in message
    assert "## Agent" in message and "I refactored it." in message
    # the real aGiTrack metadata block — no invented fields (no session_name / committer / hash)
    assert "# aGiTrack Metadata" in message
    assert "backend: claude" in message and "model: claude-opus-4-8" in message
    assert "backend_session_id: sess-1" in message
    assert "tokens_since_last_commit_output: 90" in message
    assert "session_name:" not in message and "agitrack_session_id:" not in message


def test_backtrace_trace_shows_only_final_response_like_a_commit():
    # A real aGiTrack commit records ONLY the agent's final response (not intermediate
    # messages or thinking); the backtrace trace must match, so it never leaks internal chatter.
    turn = SessionTurn(
        user_message_id="u",
        assistant_message_id="a",
        user_prompt="do the thing",
        final_response="Here is the finished result.",
        tokens=TokenUsage(input=1, output=1),
        model="claude-opus-4-8",
        agent_messages=["Let me think about this intermediate step…", "Here is the finished result."],
    )
    source = bt._Source("claude", "s1", 1.0, "/repo", lambda: None)
    exported = ExportedSession(session_id="s1", model="claude-opus-4-8", updated=1, turns=[turn])
    message = bt._message(source, exported.session_id, turn)
    assert "Here is the finished result." in message
    assert "intermediate step" not in message  # intermediate agent message is excluded, as in a commit


def test_backtrace_relativizes_edit_paths():
    edit = make_edit("/repo/pkg/mod.py", "a\n", "b\n")
    rel = bt._relativize(edit, ["/repo"])
    assert rel is not None
    assert rel.path == "pkg/mod.py"
    assert "a/pkg/mod.py" in rel.patch and "/repo/pkg" not in rel.patch


def test_backtrace_drops_edits_outside_the_directory():
    # A scratch file in /tmp or a plan under ~/.claude is not a change to THIS repo, so it must not
    # be counted in its AI lines (it used to be, inflating the totals).
    for outside in ("/tmp/scratch/gen.py", "/Users/user/.claude/plans/plan.md"):
        edit = make_edit(outside, "", "x\ny\n", status="added")
        assert bt._relativize(edit, ["/repo"]) is None


def test_backtrace_maps_worktree_edits_onto_repo_paths():
    # Agents work inside aGiTrack worktrees and that work is merged back, so an edit under
    # .agitrack/worktrees/<name>/ IS an edit to the repo's file — not a separate phantom path.
    # The session's base_dir (the worktree) is deeper than the repo, so it must win.
    bases = bt._relativize_bases(Path("/repo"), "/repo/.agitrack/worktrees/crab")
    edit = make_edit("/repo/.agitrack/worktrees/crab/pkg/mod.py", "a\n", "b\n")
    rel = bt._relativize(edit, bases)
    assert rel is not None and rel.path == "pkg/mod.py"

    # Even when only the repo matches (a session recorded elsewhere), the prefix is stripped.
    edit2 = make_edit("/repo/.agitrack/worktrees/candle/pkg/other.py", "a\n", "b\n")
    rel2 = bt._relativize(edit2, ["/repo"])
    assert rel2 is not None and rel2.path == "pkg/other.py"


def test_backtrace_empty_directory(monkeypatch, tmp_path):
    _patch_discovery(monkeypatch)  # no sessions on either backend
    view = bt.build_backtrace(tmp_path)
    assert view.is_empty
    text = bt.render_backtrace_text(tmp_path)
    assert "No local coding-agent history found" in text


# --------------------------------------------------------------------------- serving surfaces


def test_backtrace_html_and_endpoints(monkeypatch, tmp_path):
    edit = make_edit("/repo/a.py", "", "x\ny\n", status="added")
    es = ExportedSession(
        session_id="c1", model="claude-opus-4-8", updated=2000, turns=[_turn("build the thing", edits=[edit])]
    )
    _patch_discovery(monkeypatch, claude_sessions={"c1": es})
    view = bt.build_backtrace(tmp_path)

    html = format_html(view.dashboard, banner_html=bt._banner_html(view), backtrace=True)
    assert "BACKTRACE" in html and "backtracebanner" in html
    assert "__UPDATE_BANNER__" not in html and "__DATA__" not in html

    data = aggregates_payload(view.dashboard)
    assert data["agg"]["total"] == 1
    page = log_page(view.dashboard, offset=0, limit=10)
    entry = page["entries"][0]
    # the virtual sha is a hex object-id-looking string so the front-end offers the diff button
    assert re.fullmatch(r"[0-9a-f]{40}", entry["sha"])
    assert entry["message"] and "# Interaction Trace" in entry["message"]
    assert view.diffs[entry["sha"]].startswith("diff --git a/a.py b/a.py")


def test_backtrace_html_survives_placeholder_tokens_and_script_in_transcript(monkeypatch, tmp_path):
    # Backtracing aGiTrack's own repo replays transcripts that literally mention the page's
    # template tokens (__DATA__, __UPDATE_BANNER__, __REPO__) and HTML like </script>. If the
    # renderer substitutes those tokens after embedding the JSON — or fails to escape </script> —
    # the embedded payload is corrupted, JSON.parse throws, and the whole page renders blank.
    nasty = "fix the __UPDATE_BANNER__/__REPO__ substitution in format_html; guard </script> too __DATA__"
    es = ExportedSession(
        session_id="c1",
        model="claude-opus-4-8",
        updated=2000,
        turns=[_turn(nasty, agent="Done: </script><script>alert(1)</script>")],
    )
    _patch_discovery(monkeypatch, claude_sessions={"c1": es})
    view = bt.build_backtrace(tmp_path)

    html = format_html(view.dashboard, banner_html=bt._banner_html(view), backtrace=True)
    # The real banner filled its slot (the chrome token WAS substituted where it belongs)...
    assert "backtracebanner" in html and "BACKTRACE" in html
    # ...and the embedded JSON is intact: it extends to the FIRST </script> and parses, with the
    # transcript's token/HTML text preserved (as \u-escapes) rather than substituted or truncated.
    # (The tokens legitimately appear in transcript data, so they DO occur in the page — the point
    # is they survive as data instead of corrupting the payload.)
    start = html.index('id="agitrack-data">') + len('id="agitrack-data">')
    payload = html[start : html.index("</script>", start)]
    parsed = json.loads(payload)  # would raise if a later .replace() corrupted the JSON
    message = parsed["log"]["entries"][0]["message"]
    assert "__UPDATE_BANNER__" in message and "__REPO__" in message and "</script>" in message
    # The banner div text must NOT have been injected into the JSON payload (the original bug).
    assert "backtracebanner" not in payload


# --------------------------------------------------------------------------- end-to-end, non-git


# --------------------------------------------------------------------------- file browser


def test_backtrace_file_browser(monkeypatch, tmp_path):
    e1 = make_edit("/repo/a.py", "", "x\ny\n", status="added")
    e2 = make_edit("/repo/a.py", "x\ny\n", "x\nY\nz\n")  # a.py changed twice
    e3 = make_edit("/repo/b.py", "", "1\n", status="added")
    es = ExportedSession(
        session_id="c1",
        model="claude-opus-4-8",
        updated=3000,
        turns=[
            _turn("create a.py and b.py", edits=[e1, e3], assistant_id="t1", ended=1000),
            _turn("tweak a.py", edits=[e2], assistant_id="t2", ended=2000, agent="Adjusted a.py."),
        ],
    )
    _patch_discovery(monkeypatch, claude_sessions={"c1": es})
    view = bt.build_backtrace(tmp_path)

    from agitrack.metrics.files import backtrace_browser

    browser = backtrace_browser(view.dashboard.stats, view.file_edits)
    files = {row["path"]: row for row in browser.files_payload()}
    assert set(files) == {"a.py", "b.py"}
    assert files["a.py"]["changes"] == 2  # a.py has two changes in its history
    assert files["b.py"]["changes"] == 1

    log = browser.file_log_payload("a.py")
    assert len(log["changes"]) == 2
    newest = log["changes"][0]  # newest first
    assert newest["subject"] == "tweak a.py"
    assert "# Interaction Trace" in newest["message"] and "Adjusted a.py." in newest["message"]
    assert newest["tokens"]  # tokens carried through

    diff = browser.file_diff("a.py", newest["sha"])
    assert diff["diff"].startswith("diff --git a/a.py b/a.py")
    # a change's per-file diff is only that file, never the other file in the same turn
    assert "b.py" not in browser.file_diff("a.py", log["changes"][0]["sha"])["diff"]


def test_git_file_browser(tmp_path):
    """The file browser also works for the real dashboard: per-file history over real commits,
    with real per-file diffs."""
    from agitrack.git import GitRepo
    from agitrack.metrics.collect import build_dashboard
    from agitrack.metrics.files import git_browser

    repo = GitRepo.init(tmp_path)
    (repo.repo / "a.py").write_text("one\n", encoding="utf-8")
    repo.stage_paths(["a.py"])
    repo.commit("add a.py")
    (repo.repo / "a.py").write_text("one\ntwo\n", encoding="utf-8")
    (repo.repo / "b.py").write_text("hi\n", encoding="utf-8")
    repo.stage_paths(["a.py", "b.py"])
    repo.commit("extend a.py and add b.py")

    dash = build_dashboard(repo)
    browser = git_browser(repo, dash.stats, "HEAD")
    files = {row["path"]: row for row in browser.files_payload()}
    assert "a.py" in files and "b.py" in files
    assert files["a.py"]["changes"] == 2  # a.py touched by both commits

    log = browser.file_log_payload("a.py")
    assert len(log["changes"]) == 2
    sha = log["changes"][0]["sha"]
    diff = browser.file_diff("a.py", sha)
    assert "diff --git" in diff["diff"] and "a.py" in diff["diff"]
    assert "b.py" not in browser.file_diff("a.py", sha)["diff"]  # per-file: only a.py


def test_git_file_browser_hides_deleted_files(tmp_path):
    """A since-deleted file drops out of the file tab (its changes still counted elsewhere)."""
    from agitrack.git import GitRepo
    from agitrack.metrics.collect import build_dashboard
    from agitrack.metrics.files import git_browser

    repo = GitRepo.init(tmp_path)
    (repo.repo / "keep.py").write_text("a\n", encoding="utf-8")
    (repo.repo / "gone.py").write_text("x\n", encoding="utf-8")
    repo.stage_paths(["keep.py", "gone.py"])
    repo.commit("add both")
    repo._run(["git", "rm", "gone.py"])
    repo.commit("delete gone.py")

    browser = git_browser(repo, build_dashboard(repo).stats, "HEAD")
    paths = {row["path"] for row in browser.files_payload()}
    assert "keep.py" in paths
    assert "gone.py" not in paths  # deleted → hidden from the file tab


def test_backtrace_file_browser_hides_files_absent_on_disk(monkeypatch, tmp_path):
    edit_here = make_edit("a.py", "", "x\n", status="added")
    edit_gone = make_edit("gone.py", "", "y\n", status="added")
    (tmp_path / "a.py").write_text("x\n")  # a.py exists on disk; gone.py does not
    es = ExportedSession(
        session_id="c1",
        model="claude-opus-4-8",
        updated=2000,
        turns=[_turn("make files", edits=[edit_here, edit_gone])],
    )
    _patch_discovery(monkeypatch, claude_sessions={"c1": es})
    view = bt.build_backtrace(tmp_path)

    from agitrack.metrics.files import backtrace_browser

    browser = backtrace_browser(view.dashboard.stats, view.file_edits, directory=view.root)
    paths = {row["path"] for row in browser.files_payload()}
    assert "a.py" in paths and "gone.py" not in paths


def test_merge_edits_by_path_sums_lines_and_keeps_first_touch_order():
    from agitrack.transcripts.edits import merge_edits_by_path, total_lines

    edits = [
        make_edit("x.py", "", "a\n", status="added"),
        make_edit("y.py", "", "q\n", status="added"),
        make_edit("x.py", "a\n", "a\nb\n"),
    ]
    merged = merge_edits_by_path(edits)
    assert [e.path for e in merged] == ["x.py", "y.py"]  # first-touch order
    assert total_lines(merged) == total_lines(edits)  # totals unchanged
    assert merged[0].insertions == 2 and merged[0].patch.count("diff --git") == 2


def test_backtrace_file_browser_shows_one_row_per_file_per_turn(monkeypatch, tmp_path):
    # A turn that calls Edit on the same file several times made ONE change to that file. Listing it
    # once per tool call filled the file log with identical-looking rows (same sha, same prompt).
    e1 = make_edit("a.py", "", "x\n", status="added")
    e2 = make_edit("a.py", "x\n", "x\ny\n")
    e3 = make_edit("a.py", "x\ny\n", "x\ny\nz\n")
    (tmp_path / "a.py").write_text("x\ny\nz\n")
    es = ExportedSession(
        session_id="c1", model="claude-opus-4-8", updated=2000, turns=[_turn("edit a.py thrice", edits=[e1, e2, e3])]
    )
    _patch_discovery(monkeypatch, claude_sessions={"c1": es})
    view = bt.build_backtrace(tmp_path)

    from agitrack.metrics.files import backtrace_browser

    browser = backtrace_browser(view.dashboard.stats, view.file_edits, directory=view.root)
    entry = browser.index["a.py"]
    assert len(entry.changes) == 1  # one turn -> one row, not three
    assert (entry.insertions, entry.deletions) == (3, 0)  # every edit's lines still counted
    assert view.dashboard.ai_lines == (3, 0)
    # The single row's diff still contains all three tool calls' hunks.
    assert browser.file_diff("a.py", entry.changes[0].sha)["diff"].count("diff --git") == 3


def test_backtrace_file_browser_lists_files_with_no_ai_changes(monkeypatch, tmp_path):
    # The file tab browses the whole tree, not just AI-touched files: a file no agent ever edited
    # is listed with zero changes (and sorts below the touched ones).
    edit = make_edit("touched.py", "", "x\n", status="added")
    (tmp_path / "touched.py").write_text("x\n")
    (tmp_path / "untouched.py").write_text("hand written\n")
    es = ExportedSession(
        session_id="c1", model="claude-opus-4-8", updated=2000, turns=[_turn("edit one file", edits=[edit])]
    )
    _patch_discovery(monkeypatch, claude_sessions={"c1": es})
    view = bt.build_backtrace(tmp_path)

    from agitrack.metrics.files import backtrace_browser

    rows = backtrace_browser(view.dashboard.stats, view.file_edits, directory=view.root).files_payload()
    by_path = {row["path"]: row for row in rows}
    assert by_path["touched.py"]["changes"] == 1
    assert by_path["untouched.py"]["changes"] == 0 and by_path["untouched.py"]["ins"] == 0
    assert rows[-1]["path"] == "untouched.py"  # zero-change files sort last


def test_git_file_browser_lists_files_with_no_ai_changes(tmp_path):
    # Same for the live dashboard (-d): every file in the tree is browsable, even one that no
    # commit in the dashboard's scope touched.
    import subprocess

    from agitrack.git import GitRepo
    from agitrack.metrics.files import git_browser

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "d@e.com")
    git("config", "user.name", "D")
    (tmp_path / "a.py").write_text("x\n")
    (tmp_path / "b.py").write_text("y\n")
    git("add", "-A")
    git("commit", "-m", "initial")

    repo = GitRepo.discover(tmp_path)
    # No stats at all: nothing is attributed, yet both files must still be listed.
    rows = git_browser(repo, [], "main").files_payload()
    assert {row["path"] for row in rows} == {"a.py", "b.py"}
    assert all(row["changes"] == 0 for row in rows)


def test_backtrace_tags_already_committed_turns(monkeypatch, tmp_path):
    """Turns already committed to git with aGiTrack metadata (covered by a commit's
    conversation_anchor) are tagged ``tracked`` in the reconstructed log; later turns are not."""
    import subprocess

    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setattr(bt.opencode, "sessions_under", lambda d: [])

    repo = tmp_path / "proj"
    repo.mkdir()
    env = {"GIT_AUTHOR_NAME": "D", "GIT_AUTHOR_EMAIL": "d@x", "GIT_COMMITTER_NAME": "D", "GIT_COMMITTER_EMAIL": "d@x"}

    def git(*args, **kw):
        import os

        return subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True, env={**os.environ, **env}, **kw)

    git("init", "-b", "main")
    project = home / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(repo.resolve()))
    project.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(1, 4):  # 3 turns, assistant ids a1/a2/a3, each Writes calc.py
        rows.append(
            {
                "type": "user",
                "uuid": f"u{i}",
                "cwd": str(repo),
                "timestamp": f"2026-07-0{i}T09:00:00Z",
                "message": {"role": "user", "content": f"turn {i}"},
            }
        )
        rows.append(
            {
                "type": "assistant",
                "uuid": f"a{i}",
                "cwd": str(repo),
                "timestamp": f"2026-07-0{i}T09:00:05Z",
                "message": {
                    "id": f"a{i}",
                    "role": "assistant",
                    "model": "claude-opus-4-8",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "Write",
                            "input": {"file_path": str(repo / "calc.py"), "content": "x\n" * i},
                        },
                        {"type": "text", "text": "done"},
                    ],
                },
            }
        )
    (project / "sess-aaa.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    (repo / "calc.py").write_text("x\nx\nx\n")
    git("add", "-A")
    # A commit covering the session up to turn 2 (conversation_anchor: a2).
    git(
        "commit",
        "-F",
        "-",
        input="<aGiTrack> add calc\n\n# aGiTrack Metadata\ncommit_type: agent\n"
        "backend: claude\nbackend_session_id: sess-aaa\nconversation_anchor: a2\n",
    )

    view = bt.build_backtrace(repo)
    by_turn = {s.subject: s.tracked for s in view.dashboard.stats}
    assert by_turn["turn 1"] is True and by_turn["turn 2"] is True  # covered by the anchor
    assert by_turn["turn 3"] is False  # after the last committed anchor


def test_backtrace_end_to_end_non_git_claude(monkeypatch, tmp_path):
    """Plant a real Claude transcript for a plain (non-git) directory and reconstruct it —
    proving the feature works with no git repo and no prior aGiTrack use."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    # OpenCode discovery would shell out to its CLI; skip it in this filesystem-only test.
    monkeypatch.setattr(opencode, "sessions_under", lambda d: [])

    workdir = tmp_path / "myproject"  # NOT a git repo
    workdir.mkdir()
    project = home / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(workdir.resolve()))
    project.mkdir(parents=True)
    rows = [
        {
            "type": "user",
            "uuid": "u1",
            "cwd": str(workdir),
            "timestamp": "2026-07-08T10:00:00Z",
            "message": {"role": "user", "content": "Create hello.py"},
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "cwd": str(workdir),
            "timestamp": "2026-07-08T10:00:05Z",
            "message": {
                "id": "m1",
                "role": "assistant",
                "model": "claude-opus-4-8",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 120, "output_tokens": 60},
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Write",
                        "input": {"file_path": str(workdir / "hello.py"), "content": 'print("hi")\n'},
                    },
                    {"type": "text", "text": "Created hello.py."},
                ],
            },
        },
    ]
    (project / "abc123.jsonl").write_text("\n".join(json.dumps(r) for r in rows))

    view = bt.build_backtrace(workdir)
    assert not view.is_empty
    assert view.session_count == 1 and view.edited_sessions == 1
    assert view.dashboard.total_commits == 1
    stat = view.dashboard.stats[0]
    assert stat.backend == "claude" and stat.model == "claude-opus-4-8"
    assert stat.insertions == 1 and stat.deletions == 0
    assert stat.tokens.get("input") == 120 and stat.tokens.get("output") == 60
    # path relativized to the directory, trace present, diff served
    assert view.diffs[stat.sha].startswith("diff --git a/hello.py b/hello.py")
    assert "Create hello.py" in stat.message and "## Agent" in stat.message


# --------------------------------------------------------------------------- codex discovery
#
# Codex files its rollouts by DATE under $CODEX_HOME/sessions, not by working directory, so the
# only link between a conversation and the directory it ran in is the ``cwd`` its header records.
# Everything below plants real rollout files (the record shapes are the ones captured from
# codex-cli 0.147.0 in tests/test_codex_session.py) and drives discovery through them.

CODEX_SESSION = "019fe8dc-ca6c-7951-9225-73513aadf083"


def _codex_row(kind, payload, stamp="2026-07-08T10:00:00.000Z"):
    return {"timestamp": stamp, "type": kind, "payload": payload}


def _codex_rollout_rows(cwd: str, *, file_path: str, content: str, prompt: str, reply: str) -> list[dict]:
    """One complete Codex turn: the header that records the cwd, the turn's model, the prompt,
    an applied patch and the token counts, closed by task_complete."""
    return [
        _codex_row(
            "session_meta",
            {"session_id": CODEX_SESSION, "cwd": cwd, "source": "cli", "thread_source": "user"},
        ),
        _codex_row("event_msg", {"type": "task_started", "turn_id": "t1"}),
        _codex_row("turn_context", {"turn_id": "t1", "model": "gpt-5.4-codex", "cwd": cwd}),
        _codex_row("event_msg", {"type": "user_message", "message": prompt}),
        _codex_row(
            "event_msg",
            {"type": "patch_apply_end", "success": True, "changes": {file_path: {"type": "add", "content": content}}},
        ),
        _codex_row(
            "event_msg",
            {
                "type": "token_count",
                "info": {"last_token_usage": {"input_tokens": 120, "cached_input_tokens": 0, "output_tokens": 60}},
            },
        ),
        _codex_row(
            "event_msg",
            {"type": "task_complete", "turn_id": "t1", "last_agent_message": reply},
            stamp="2026-07-08T10:00:05.000Z",
        ),
    ]


def _write_codex_rollout(home: Path, rows: list[dict], *, session_id: str = CODEX_SESSION, day: str = "10") -> Path:
    directory = home / "sessions" / "2026" / "07" / day
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"rollout-2026-07-{day}T10-00-00-{session_id}.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def test_backtrace_end_to_end_non_git_codex(monkeypatch, tmp_path, codex_home):
    """The Codex branch of discovery, end to end: a rollout planted under $CODEX_HOME is found by
    the cwd it RECORDED, and its applied patch reconstructs into a turn with a relativized diff."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(opencode, "sessions_under", lambda d: [])  # would shell out to its CLI

    workdir = tmp_path / "myproject"  # NOT a git repo
    workdir.mkdir()
    _write_codex_rollout(
        codex_home,
        _codex_rollout_rows(
            str(workdir),
            file_path=str(workdir / "hello.py"),
            content='print("hi")\n',
            prompt="Create hello.py",
            reply="Created hello.py.",
        ),
    )

    view = bt.build_backtrace(workdir)

    assert view.session_count == 1 and view.edited_sessions == 1
    assert view.backends == ["codex"]
    stat = view.dashboard.stats[0]
    assert stat.backend == "codex" and stat.model == "gpt-5.4-codex"
    assert stat.insertions == 1 and stat.deletions == 0
    assert stat.tokens.get("input") == 120 and stat.tokens.get("output") == 60
    # The edit path is relativized against the RECORDED cwd — the rollout's own location under
    # $CODEX_HOME relativizes nothing, and using it dropped every reconstructed edit.
    assert view.diffs[stat.sha].startswith("diff --git a/hello.py b/hello.py")
    assert "Create hello.py" in stat.message and "Created hello.py." in stat.message
    assert f"backend_session_id: {CODEX_SESSION}" in stat.message


def test_discover_scopes_codex_sessions_to_the_directory(monkeypatch, tmp_path, codex_home):
    # Every rollout on the machine sits in the same date directory, so scoping is entirely a
    # question of the recorded cwd: a conversation from another project must not be reconstructed
    # into this one's history.
    monkeypatch.setattr(opencode, "sessions_under", lambda d: [])
    here, elsewhere = tmp_path / "here", tmp_path / "elsewhere"
    here.mkdir()
    elsewhere.mkdir()
    rows_here = _codex_rollout_rows(str(here), file_path=str(here / "a.py"), content="x\n", prompt="mine", reply="ok")
    other_id = "019fe900-1111-7000-8000-aaaaaaaaaaaa"
    rows_there = [
        {**row, "payload": {**row["payload"], "session_id": other_id}} if row["type"] == "session_meta" else row
        for row in _codex_rollout_rows(
            str(elsewhere), file_path=str(elsewhere / "b.py"), content="y\n", prompt="theirs", reply="ok"
        )
    ]
    path_here = _write_codex_rollout(codex_home, rows_here)
    _write_codex_rollout(codex_home, rows_there, session_id=other_id, day="11")

    sources = bt._discover(here)

    assert [(s.backend, s.ref_id) for s in sources] == [("codex", CODEX_SESSION)]
    assert sources[0].base_dir == str(here)  # the recorded cwd, not the rollout's own directory
    assert sources[0].watch == (path_here,)  # what the daemon stats to notice new turns
    assert [s.subject for s in bt.build_backtrace(here).dashboard.stats] == ["mine"]


def test_discover_keeps_one_source_per_codex_session_id(monkeypatch, tmp_path, codex_home):
    # A re-imported conversation is filed under TODAY's date directory while the copy it was
    # imported from keeps its own, so discovery sees the same session id twice. Both copies would
    # emit the same virtual shas, doubling every turn in the reconstruction.
    monkeypatch.setattr(opencode, "sessions_under", lambda d: [])
    workdir = tmp_path / "proj"
    workdir.mkdir()
    rows = _codex_rollout_rows(
        str(workdir), file_path=str(workdir / "a.py"), content="x\n", prompt="do it", reply="done"
    )
    _write_codex_rollout(codex_home, rows, day="10")
    _write_codex_rollout(codex_home, rows, day="11")

    assert len(bt._discover(workdir)) == 1
    assert bt.build_backtrace(workdir).dashboard.total_commits == 1


def test_a_codex_subagents_files_are_attributed_to_the_turn_that_delegated_them(monkeypatch, tmp_path, codex_home):
    # A Codex sub-agent runs as its own thread with its own rollout, and that thread is
    # deliberately excluded from discovery (it is not a resumable conversation) — so unless its
    # work is folded into the parent turn, the files it wrote vanish from the reconstruction.
    monkeypatch.setattr(opencode, "sessions_under", lambda d: [])
    workdir = tmp_path / "proj"
    workdir.mkdir()
    child = "019fe8e3-7a9d-7d12-8e2b-da1425a793ce"
    rows = _codex_rollout_rows(
        str(workdir), file_path=str(workdir / "a.py"), content="x\n", prompt="delegate it", reply="delegated"
    )
    rows.insert(
        -1,
        _codex_row(
            "response_item",
            {"type": "function_call", "name": "wait_agent", "arguments": json.dumps({"targets": [child]})},
        ),
    )
    _write_codex_rollout(codex_home, rows)
    _write_codex_rollout(
        codex_home,
        [
            _codex_row(
                "session_meta",
                {"session_id": child, "cwd": str(workdir), "source": "cli", "thread_source": "subagent"},
            ),
            _codex_row(
                "event_msg",
                {
                    "type": "patch_apply_end",
                    "success": True,
                    "changes": {str(workdir / "haiku.txt"): {"type": "add", "content": "one\ntwo\nthree\n"}},
                },
            ),
        ],
        session_id=child,
        day="11",
    )

    view = bt.build_backtrace(workdir)

    assert view.session_count == 1  # the sub-agent's thread is not a session of its own
    stat = view.dashboard.stats[0]
    assert (stat.insertions, stat.deletions) == (4, 0)  # its own a.py plus the delegated haiku.txt
    assert "haiku.txt" in view.diffs[stat.sha]


def test_backtrace_start_restarts_a_running_daemon_on_the_same_port(monkeypatch, tmp_path, capsys):
    # Re-running `agitrack --backtrace` must behave like `agitrack -d`: STOP the old daemon
    # and start a fresh one reusing the previous port, not just print "already running".

    monkeypatch.setattr(bt, "_running_handshake", lambda d: {"pid": 7, "url": "http://127.0.0.1:9998/", "port": 9998})
    terminated: list[int] = []
    import agitrack.metrics.daemon as daemon

    monkeypatch.setattr(daemon, "_terminate_and_wait", lambda pid, *, timeout: terminated.append(pid))
    cleared: list[Path] = []
    monkeypatch.setattr(bt, "_clear_handshake", lambda d: cleared.append(d))
    spawned_cmd: list[str] = []

    class _Proc:
        pid = 4242

    def fake_popen(cmd, **kw):
        spawned_cmd.extend(cmd)
        return _Proc()

    import subprocess

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bt, "_open_log", lambda d: subprocess.DEVNULL)
    monkeypatch.setattr(
        bt, "_wait_for_backtrace", lambda d, p, *, stall_seconds: {"pid": 4242, "url": "http://127.0.0.1:9998/"}
    )
    monkeypatch.setattr(bt, "_maybe_open", lambda url, record, open_browser: None)

    assert bt.start_backtrace_daemon(tmp_path, owner_pid=999, open_browser=False) == 0
    assert terminated == [7]  # the old daemon was stopped first
    assert "--dashboard-port" in spawned_cmd and "9998" in spawned_cmd  # same port requested
    assert cleared == [tmp_path]
    out = capsys.readouterr().out
    assert "Restarting the backtrace daemon" in out


def test_backtrace_cold_start_does_not_request_a_port(monkeypatch, tmp_path):
    # Without a running daemon there is no port to pin; the child binds its default.
    monkeypatch.setattr(bt, "_running_handshake", lambda d: None)
    spawned_cmd: list[str] = []

    class _Proc:
        pid = 4243

    import subprocess

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: (spawned_cmd.extend(cmd), _Proc())[1])
    monkeypatch.setattr(bt, "_open_log", lambda d: subprocess.DEVNULL)
    monkeypatch.setattr(
        bt, "_wait_for_backtrace", lambda d, p, *, stall_seconds: {"pid": 4243, "url": "http://127.0.0.1:8765/"}
    )
    monkeypatch.setattr(bt, "_maybe_open", lambda url, record, open_browser: None)

    assert bt.start_backtrace_daemon(tmp_path, owner_pid=999, open_browser=False) == 0
    assert "--dashboard-port" not in spawned_cmd


def test_turn_tokens_apply_the_input_includes_cache_write_convention():
    # Same convention as commit metadata (issue #14): cache-creation tokens ARE fresh
    # input. Raw API buckets made a cached-heavy turn show fewer input tokens than its
    # prompt had words, with cache_write impossibly above input.
    turn = _turn("p", tokens=TokenUsage(input=5, output=7, cache_write=100, cache_read=1000))
    tokens = bt._tokens_dict(turn)
    assert tokens["input"] == 105  # uncached + cache_write
    assert tokens["cache_write"] == 100 and tokens["cache_read"] == 1000 and tokens["output"] == 7


# --------------------------------------------------------- auto-update (watching transcripts)


def test_watch_signature_separates_files_from_directories(tmp_path):
    """The daemon's cheap poll: a stat-only signature. Files answer "did a session gain
    turns", directories answer "could a session have appeared" — only the latter is worth
    a fresh (expensive) discovery pass."""
    transcript = tmp_path / "sess.jsonl"
    transcript.write_text("one\n", encoding="utf-8")
    source = bt._Source("claude", "s1", 1.0, str(tmp_path), lambda: None, watch=(transcript,))

    files, dirs = bt._watch_signature([source])
    assert str(transcript) in files
    assert str(tmp_path) in dirs

    transcript.write_text("one\ntwo\n", encoding="utf-8")  # the session gained a turn
    grown_files, grown_dirs = bt._watch_signature([source])
    assert grown_files != files
    assert grown_dirs == dirs  # …which is NOT a reason to re-discover

    # A NEW session appears. The directory's own mtime is then put BACK to what it was, which
    # is what Windows effectively does by itself: NTFS does not reliably bump a directory's
    # write time when a file inside it is created, and its st_size is always 0 there. So a
    # signature built from the directory's stat could not see this at all, the daemon never
    # ran a fresh discovery pass, and a reconstruction quietly stopped keeping up.
    before = os.stat(tmp_path)
    (tmp_path / "another.jsonl").write_text("x\n", encoding="utf-8")
    os.utime(tmp_path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert os.stat(tmp_path).st_mtime_ns == before.st_mtime_ns  # the stat really is unchanged

    _, new_dirs = bt._watch_signature([source])
    assert new_dirs != grown_dirs  # …which IS

    (tmp_path / "another.jsonl").unlink()  # and a session going away counts too
    os.utime(tmp_path, ns=(before.st_atime_ns, before.st_mtime_ns))
    _, gone_dirs = bt._watch_signature([source])
    assert gone_dirs != new_dirs


def test_rebuild_reprocesses_only_the_sessions_that_changed(monkeypatch, tmp_path):
    """The memo makes a rebuild proportional to what moved, not to the history's size: a
    session whose transcript is byte-identical is not read again."""
    first = tmp_path / "a.jsonl"
    second = tmp_path / "b.jsonl"
    first.write_text("a\n", encoding="utf-8")
    second.write_text("b\n", encoding="utf-8")
    exports = {
        "a": ExportedSession(session_id="a", model="m", updated=1000, turns=[_turn("first work", assistant_id="m-a")]),
        "b": ExportedSession(session_id="b", model="m", updated=2000, turns=[_turn("second work", assistant_id="m-b")]),
    }
    read: list[str] = []

    def _export(path, collect_edits=False):
        read.append(Path(path).stem)
        return exports[Path(path).stem]

    monkeypatch.setattr(
        claude,
        "sessions_under",
        lambda d: [(SessionRef(id=p.stem, updated=float(i)), p) for i, p in enumerate((first, second))],
    )
    monkeypatch.setattr(claude, "_first_cwd", lambda p: str(tmp_path))
    monkeypatch.setattr(claude, "export_session_at", _export)
    monkeypatch.setattr(opencode, "sessions_under", lambda d: [])

    memo: dict = {}
    sources = bt._discover(tmp_path)
    assert bt.build_backtrace(tmp_path, sources=sources, memo=memo).dashboard.total_commits == 2
    assert sorted(read) == ["a", "b"]

    read.clear()
    assert bt.build_backtrace(tmp_path, sources=sources, memo=memo).dashboard.total_commits == 2
    assert read == []  # nothing changed on disk: nothing re-read

    read.clear()
    second.write_text("b\nmore\n", encoding="utf-8")  # only this session grew
    exports["b"] = ExportedSession(
        session_id="b",
        model="m",
        updated=3000,
        turns=[_turn("second work", assistant_id="m-b"), _turn("third work", assistant_id="m-c")],
    )
    view = bt.build_backtrace(tmp_path, sources=bt._discover(tmp_path), memo=memo)
    assert read == ["b"]  # the untouched session is served from the memo
    assert view.dashboard.total_commits == 3  # …and the new turn is in the view


def test_served_view_follows_the_rebuilt_one(monkeypatch, tmp_path):
    """The handler holds no view of its own: it renders whatever the watcher last built, so
    a rebuild reaches the page without restarting the server."""
    import http.client
    import http.server
    import json as _json
    import threading

    _patch_discovery(
        monkeypatch,
        claude_sessions={
            "s1": ExportedSession(session_id="s1", model="m", updated=1, turns=[_turn("early work", assistant_id="m1")])
        },
    )
    live = {"view": bt.build_backtrace(tmp_path)}
    assert live["view"].dashboard.total_commits == 1

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), bt._make_handler(lambda: live["view"]))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:

        def turns_on_page() -> int:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            conn.request("GET", "/log?limit=50")
            body = _json.loads(conn.getresponse().read().decode("utf-8"))
            conn.close()
            return int(body["total"])

        assert turns_on_page() == 1
        _patch_discovery(
            monkeypatch,
            claude_sessions={
                "s1": ExportedSession(
                    session_id="s1",
                    model="m",
                    updated=2,
                    turns=[_turn("early work", assistant_id="m1"), _turn("later work", assistant_id="m2")],
                )
            },
        )
        live["view"] = bt.build_backtrace(tmp_path)  # what the watcher thread does
        assert turns_on_page() == 2
    finally:
        server.shutdown()
        server.server_close()


def test_a_prompt_the_agent_never_answered_joins_the_turn_that_did(monkeypatch, tmp_path):
    """The reconstruction lists AGENT turns, so a prompt with no reply is not one of its own.

    Interrupting a message (changing your mind, then re-asking) leaves a turn carrying only
    a prompt — no reply, no edits, no tokens — and it was listed as its own entry, so one
    exchange read as two ("…what do you mean…" with zero tokens, then "Please continue."
    with all the work). The unanswered prompt now leads the turn that answered.
    """
    interrupted = _turn("What do you mean by that?", agent="", assistant_id="")
    interrupted.final_response = ""
    interrupted.tokens = TokenUsage()
    answered = _turn("Please continue.", agent="Here is the answer.", assistant_id="m2")
    _patch_discovery(
        monkeypatch,
        claude_sessions={"s1": ExportedSession(session_id="s1", model="m", updated=1, turns=[interrupted, answered])},
    )

    view = bt.build_backtrace(tmp_path)

    assert view.dashboard.total_commits == 1  # one exchange, one entry
    only = view.dashboard.stats[0]
    assert "What do you mean by that?" in only.message and "Please continue." in only.message
    assert "Here is the answer." in only.message


def test_an_unanswered_prompt_with_nothing_after_it_is_not_listed_yet(monkeypatch, tmp_path):
    """The turn currently in flight has no answer to join, so it waits rather than showing
    as a user-only entry — it appears as soon as the agent responds."""
    pending = _turn("Start working on this.", agent="", assistant_id="")
    pending.final_response = ""
    pending.tokens = TokenUsage()
    _patch_discovery(
        monkeypatch,
        claude_sessions={"s1": ExportedSession(session_id="s1", model="m", updated=1, turns=[pending])},
    )
    assert bt.build_backtrace(tmp_path).dashboard.total_commits == 0


def test_an_interrupted_turn_that_did_work_is_still_its_own_entry(monkeypatch, tmp_path):
    """Only prompts that produced NOTHING fold. A turn the agent had started answering —
    tokens spent, files changed — is real history and keeps its own entry."""
    partial = _turn(
        "Do the thing.",
        agent="",
        assistant_id="m1",
        edits=[make_edit("/repo/a.py", "", "x\n", status="added")],
        tokens=TokenUsage(input=100, output=20),
    )
    partial.final_response = ""
    later = _turn("Carry on.", agent="Finished.", assistant_id="m2", started=2000, ended=2005)
    _patch_discovery(
        monkeypatch,
        claude_sessions={"s1": ExportedSession(session_id="s1", model="m", updated=1, turns=[partial, later])},
    )

    view = bt.build_backtrace(tmp_path)

    assert view.dashboard.total_commits == 2
    assert [s.subject for s in view.dashboard.stats] == ["Do the thing.", "Carry on."]


def test_the_daemon_watches_the_codex_day_directory_a_new_rollout_lands_in(codex_home):
    """Codex files rollouts under ``sessions/YYYY/MM/DD/``, so watching only the sessions root
    never sees a new conversation: the root's mtime does not change when a rollout is written
    three levels down. The daemon then reported no work owed and the backtrace view went stale
    until something else forced a rediscovery — the FIRST Codex conversation in a directory (and
    the first of every new day) was the case that needed one most.

    The chain root -> year -> month -> day covers all four ways a rollout can be new.
    """
    day = codex_home / "sessions" / "2026" / "08" / "10"
    day.mkdir(parents=True)
    (day / "rollout-2026-08-10T00-00-00-019f.jsonl").write_text("{}\n", encoding="utf-8")

    roots = bt.codex.watch_roots()

    assert day in roots, "the day directory a new rollout lands in must be watched"
    assert day.parent in roots, "the month directory changes on the first rollout of a new day"
    assert day.parent.parent in roots, "the year directory changes on a new month"
    assert codex_home / "sessions" in roots, "the root changes on a new year"


def test_codex_watch_roots_survive_an_absent_or_empty_store(codex_home, tmp_path):
    # A machine that has never run Codex, and one mid-first-run with the tree half-created.
    assert bt.codex.watch_roots() == [codex_home / "sessions"]
    (codex_home / "sessions" / "2026").mkdir(parents=True)
    assert bt.codex.watch_roots() == [codex_home / "sessions", codex_home / "sessions" / "2026"]


def test_every_backend_root_is_watched_for_newly_appeared_sessions(codex_home, monkeypatch):
    # The regression itself: `_watch_signature` seeded Claude's projects root alone, so a
    # backend whose sessions all post-date the last discovery pass stayed invisible.
    (codex_home / "sessions" / "2026" / "08" / "10").mkdir(parents=True)
    _files, dirs = bt._watch_signature([])

    assert str(codex_home / "sessions") in dirs, dirs
    assert str(codex_home / "sessions" / "2026" / "08" / "10") in dirs, dirs


# --- a new directory at an old path is not the old project --------------------------------------


def _source(tmp_path, name, *, mtime):
    """A discovery source whose transcript file was last written at ``mtime``."""
    import os

    from agitrack.metrics.backtrace import _Source

    path = tmp_path / name
    path.write_text("{}", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return _Source("claude", name, mtime, str(tmp_path), lambda: None, watch=(path,))


def test_sessions_written_before_this_directory_existed_are_set_aside(tmp_path, monkeypatch):
    """Delete a project, create a new one at the same path, and the transcripts do not notice.

    They are keyed by path, so the new project's backtrace was the deleted project's
    conversations: someone else's work, presented as this project's history."""
    from agitrack.metrics import backtrace

    monkeypatch.setattr(backtrace, "_directory_born", lambda directory: 2_000.0)
    old = _source(tmp_path, "before.jsonl", mtime=1_000.0)
    new = _source(tmp_path, "after.jsonl", mtime=3_000.0)

    kept, dropped = backtrace._drop_sessions_predating(tmp_path, [new, old])

    assert [s.ref_id for s in kept] == ["after.jsonl"]
    assert [s.ref_id for s in dropped] == ["before.jsonl"]


def test_nothing_is_set_aside_where_the_filesystem_has_no_creation_time(tmp_path, monkeypatch):
    # Linux mostly does not record one. No signal means no filtering, never a guess.
    from agitrack.metrics import backtrace

    monkeypatch.setattr(backtrace, "_directory_born", lambda directory: 0.0)
    old = _source(tmp_path, "ancient.jsonl", mtime=1.0)

    kept, dropped = backtrace._drop_sessions_predating(tmp_path, [old])

    assert kept == [old] and dropped == []


def test_a_session_still_being_written_survives_the_directory_being_recreated(tmp_path, monkeypatch):
    # Only a transcript that stopped changing BEFORE the directory existed can belong to a
    # previous occupant; one still being appended to is this directory's.
    from agitrack.metrics import backtrace

    monkeypatch.setattr(backtrace, "_directory_born", lambda directory: 2_000.0)
    live = _source(tmp_path, "live.jsonl", mtime=2_000.0)

    kept, dropped = backtrace._drop_sessions_predating(tmp_path, [live])

    assert kept == [live] and dropped == []


def test_a_session_that_cannot_be_stat_ed_is_kept(tmp_path, monkeypatch):
    from agitrack.metrics import backtrace
    from agitrack.metrics.backtrace import _Source

    monkeypatch.setattr(backtrace, "_directory_born", lambda directory: 2_000.0)
    ghost = _Source("claude", "ghost", 1.0, str(tmp_path), lambda: None, watch=(tmp_path / "not-there",))

    kept, dropped = backtrace._drop_sessions_predating(tmp_path, [ghost])

    # This test may only ever remove history it is sure about.
    assert kept == [ghost] and dropped == []


def test_the_escape_hatch_brings_them_back(tmp_path, monkeypatch):
    from agitrack.metrics import backtrace

    monkeypatch.setattr(backtrace, "_directory_born", lambda directory: 2_000.0)
    monkeypatch.setenv("AGITRACK_BACKTRACE_ALL_SESSIONS", "1")
    old = _source(tmp_path, "before.jsonl", mtime=1_000.0)

    kept, dropped = backtrace._drop_sessions_predating(tmp_path, [old])

    assert kept == [old] and dropped == []


def test_setting_sessions_aside_is_said_out_loud(tmp_path):
    """Hiding history is the one thing this view must never do without saying so."""
    from agitrack.metrics import backtrace
    from agitrack.metrics.backtrace import BacktraceView
    from agitrack.metrics.collect import Dashboard

    backtrace._PREDATING[str(tmp_path)] = 3
    try:
        view = BacktraceView(
            directory=str(tmp_path),
            root=tmp_path,
            dashboard=Dashboard(repo=str(tmp_path), branch="main", stats=[]),
            diffs={},
            file_edits={},
            backends=["claude"],
            session_count=1,
        )
        text = view.banner_text()
    finally:
        backtrace._PREDATING.pop(str(tmp_path), None)

    assert "3 session(s) recorded at this path finished before this directory existed" in text
    assert "AGITRACK_BACKTRACE_ALL_SESSIONS=1" in text  # ...and how to see them anyway
