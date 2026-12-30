"""What the user says DIRECTLY to a sub-agent is recorded like anything else they say.

Every backend keeps a sub-agent's conversation in a thread of its own, and the main conversation
never holds the words the user typed into it. aGiTrack read those threads for tokens and edits
only, so the message and the answer reached no commit. The rows below are the shapes the real
CLIs wrote (claude 2.1.358, codex-cli 0.180.0, opencode 1.19.5, agy 1.6.6)."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from agitrack.backends.base import TokenUsage
from agitrack.transcripts import agy, claude, codex, opencode
from agitrack.transcripts.types import ExportedSession, SessionTurn, direct_turns_after, merge_direct_turns
from tests.test_agy_session import _add_summary, _init_summaries_db, _write_transcript
from tests.test_background import _init_repo, _runner

BUCKETS = ("input", "output", "reasoning", "cache_read", "cache_write")


def _write(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _subagent_total(session: ExportedSession) -> dict[str, int]:
    """The sub-agent tokens of every turn, main and direct."""
    return {k: sum(getattr(t.tokens, f"subagent_{k}") for t in session.all_turns()) for k in BUCKETS}


# --- Claude ------------------------------------------------------------------


def _claude_reply(uuid, msg, second, text=None, tool=None, *, out=1):
    content = [{"type": "text", "text": text}] if text else []
    if tool:
        name, args = tool
        content.append({"type": "tool_use", "id": f"tool-{uuid}", "name": name, "input": args})
    return {
        "type": "assistant",
        "uuid": uuid,
        "isSidechain": True,
        "timestamp": f"2026-12-30T11:00:{second:02d}.000Z",
        "message": {
            "id": msg,
            "role": "assistant",
            "model": "claude-sonnet-5-6",
            "content": content,
            "stop_reason": "tool_use" if tool else "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": out},
        },
    }


def _claude_user(uuid, second, content, **extra):
    return {
        "type": "user",
        "uuid": uuid,
        "isSidechain": True,
        "timestamp": f"2026-12-30T11:00:{second:02d}.000Z",
        "message": {"role": "user", "content": content},
        **extra,
    }


def _claude_result(uuid, second, tool_uuid):
    return _claude_user(uuid, second, [{"type": "tool_result", "tool_use_id": f"tool-{tool_uuid}", "content": "ok"}])


def _typed_mid_run(uuid, second, text):
    """What the user types into a sub-agent that is working."""
    queued = {"type": "queued_command", "prompt": text, "source_uuid": f"src-{uuid}", "origin": {"kind": "human"}}
    return {
        "type": "attachment",
        "uuid": uuid,
        "isSidechain": True,
        "timestamp": f"2026-12-30T11:00:{second:02d}.000Z",
        "attachment": {**queued, "isMeta": False, "humanTurn": True},
    }


def _typed_when_idle(uuid, second, text):
    """What the user types into a sub-agent that had finished: their words inside a harness note."""
    wrapped = (
        f"The user sent a new message while you were working:\n{text}\n\n"
        "IMPORTANT: After completing your current task, you MUST address the user's message above."
    )
    return _claude_user(uuid, second, wrapped, isMeta=True, origin={"kind": "human"}, shownAs=text)


@pytest.fixture
def claude_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    repo = tmp_path / "repo"
    repo.mkdir()
    project = claude._project_dir(repo)
    main = [
        {**_claude_user("u1", 0, "delegate it"), "isSidechain": False},
        {**_claude_reply("a1", "m1", 1, tool=("Agent", {"prompt": "write alpha"})), "isSidechain": False},
        {**_claude_reply("a2", "m2", 2, "STARTED"), "isSidechain": False},
    ]
    _write(project / "abc.jsonl", main)
    meta = {"agentType": "general-purpose", "description": "Write alpha", "toolUseId": "tool-a1", "spawnDepth": 1}
    sub = project / "abc" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-s1.meta.json").write_text(json.dumps(meta), encoding="utf-8")

    def export(rows):
        _write(sub / "agent-s1.jsonl", rows)
        return claude.export_session(repo, "abc", collect_edits=True)

    return repo, export


def _claude_thread(repo):
    write = lambda name: ("Write", {"file_path": str(repo / name), "content": "x\n"})  # noqa: E731
    return [
        _claude_user("d1", 3, "write alpha"),
        _claude_reply("b1", "n1", 4, tool=write("alpha.txt"), out=10),
        _claude_result("r1", 5, "b1"),
        _typed_mid_run("h1", 6, "also write beta"),
        _claude_reply("b2", "n2", 7, tool=write("beta.txt"), out=20),
        _claude_result("r2", 8, "b2"),
        _claude_reply("b3", "n3", 9, "Wrote both.", out=30),
        _typed_when_idle("h2", 20, "capital of France?"),
        _claude_reply("b4", "n4", 21, "Paris", out=40),
    ]


def test_claude_messages_typed_into_a_subagent_are_turns_of_their_own(claude_repo):
    repo, export = claude_repo
    session = export(_claude_thread(repo))

    (main,) = session.turns
    assert [e.path.rsplit("/", 1)[-1] for e in main.edits] == ["alpha.txt"]  # what was delegated stays put
    assert main.tokens.subagent_output == 10
    first, second = session.direct_turns
    assert (first.user_prompt, first.final_response) == ("also write beta", "Wrote both.")
    assert [e.path.rsplit("/", 1)[-1] for e in first.edits] == ["beta.txt"]
    # The harness's wrapper around a message sent to a finished sub-agent is not the user's words.
    assert (second.user_prompt, second.final_response) == ("capital of France?", "Paris")
    assert {(t.agent_id, t.agent_name) for t in session.direct_turns} == {("s1", "Write alpha")}
    assert _subagent_total(session)["output"] == 100  # every token once, whatever the split
    assert session.live_subagent_ids == []


def _later_turn(repo, second=29):
    """The main agent's next turn, in which it sends its sub-agent a follow-up."""
    path = claude._project_dir(repo) / "abc.jsonl"
    rows = [
        {**_claude_user("u2", second, "ask it for gamma"), "isSidechain": False},
        {**_claude_reply("a3", "m3", second, "Asked."), "isSidechain": False},
    ]
    with path.open("a", encoding="utf-8") as handle:
        handle.writelines(json.dumps(row) + "\n" for row in rows)


@pytest.mark.parametrize("user_talked", [True, False])
def test_claude_a_follow_up_from_the_main_agent_is_its_own_later_turns_work(claude_repo, user_talked):
    # Never the user's words; and its tokens and edits go to the turn that asked, not to the one
    # that launched the sub-agent, which a commit had recorded by then (they were lost, seen live).
    repo, export = claude_repo
    _later_turn(repo)
    rows = [row for row in _claude_thread(repo) if user_talked or row["uuid"] not in ("h1", "h2")]
    gamma = ("Write", {"file_path": str(repo / "gamma.txt"), "content": "x\n"})
    rows += [
        _claude_user("p1", 30, "now write gamma", origin={"kind": "coordinator"}, isMeta=True),
        _claude_reply("b5", "n5", 31, tool=gamma, out=50),
    ]
    session = export(rows)
    assert session.live_subagent_ids == ["s1"]  # working again, so the turn that asked waits for it
    session = export([*rows, _claude_result("r5", 32, "b5"), _claude_reply("b6", "n6", 33, "Wrote gamma.", out=5)])
    assert session.live_subagent_ids == []
    launch, later = session.turns
    assert [t.user_prompt for t in session.direct_turns] == ["also write beta", "capital of France?"] * user_talked
    assert (launch.tokens.subagent_output, later.tokens.subagent_output) == (10 if user_talked else 100, 55)
    assert [Path(e.path).name for e in later.edits] == ["gamma.txt"]
    assert _subagent_total(session)["output"] == 155


def test_claude_a_subagent_nobody_talked_to_is_read_as_before(claude_repo):
    repo, export = claude_repo
    session = export([row for row in _claude_thread(repo) if row["uuid"] not in ("h1", "h2")])
    assert session.direct_turns == []
    assert session.turns[0].tokens.subagent_output == 100
    assert len(session.turns[0].edits) == 2


def test_claude_news_of_a_task_started_for_the_delegated_work_goes_back_to_it(claude_repo):
    # The sub-agent starts a command in the background, the user asks it something meanwhile, and
    # the command finishes afterwards: what it does then is the delegated work, not the exchange.
    repo, export = claude_repo
    note = (
        "<task-notification>\n<task-id>bg1</task-id>\n<tool-use-id>tool-b1</tool-use-id>\n"
        "<status>completed</status>\n</task-notification>"
    )
    session = export(
        [
            _claude_user("d1", 3, "sleep, then write alpha"),
            _claude_reply("b1", "n1", 4, tool=("Bash", {"command": "sleep 9", "run_in_background": True}), out=10),
            _claude_result("r1", 5, "b1"),
            _claude_reply("b2", "n2", 6, "Waiting.", out=1),
            _typed_when_idle("h1", 7, "capital of France?"),
            _claude_reply("b3", "n3", 8, "Paris", out=2),
            _claude_user("t1", 14, note),
            _claude_reply(
                "b4", "n4", 15, tool=("Write", {"file_path": str(repo / "alpha.txt"), "content": "x\n"}), out=20
            ),
            _claude_result("r4", 16, "b4"),
            _claude_reply("b5", "n5", 17, "Wrote alpha.", out=30),
        ]
    )
    (exchange,) = session.direct_turns
    assert (exchange.user_prompt, exchange.final_response, exchange.edits) == ("capital of France?", "Paris", [])
    assert [Path(e.path).name for e in session.turns[0].edits] == ["alpha.txt"]
    assert _subagent_total(session)["output"] == 63


def test_claude_a_subagent_still_answering_the_user_holds_commits_like_a_working_one(claude_repo):
    repo, export = claude_repo
    session = export(_claude_thread(repo)[:5])  # it has written beta and not reported
    assert session.direct_turns[0].complete is False
    assert session.live_subagent_ids == ["s1"]


# --- Codex -------------------------------------------------------------------

MAIN, CHILD = "019fe8e3-0000-7d12-8e2b-da1425a793c1", "019fe8e3-0000-7d12-8e2b-da1425a793c2"


def _codex(kind, payload, second):
    return {"timestamp": f"2026-12-30T11:00:{second:02d}.000Z", "type": kind, "payload": payload}


def _codex_said(text, second, turn, *, client_id=None):
    """A message as Codex stores it: a model-input row that does not say who sent it, and the item
    that does (only a message typed by the user carries a ``client_id``)."""
    content = [{"type": "input_text", "text": text}]
    item = {"type": "UserMessage", "id": f"i{second}", "content": [{"type": "text", "text": text}]}
    if client_id:
        item["client_id"] = client_id
    return [
        _codex("response_item", {"type": "message", "role": "user", "content": content}, second),
        _codex("event_msg", {"type": "item_completed", "thread_id": CHILD, "turn_id": turn, "item": item}, second),
    ]


def _codex_spent(out, second):
    usage = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": out, "reasoning_output_tokens": 0}
    info = {"last_token_usage": usage, "total_token_usage": usage}
    return _codex("event_msg", {"type": "token_count", "info": info}, second)


def _codex_done(turn, text, second):
    return _codex("event_msg", {"type": "task_complete", "turn_id": turn, "last_agent_message": text}, second)


def _codex_edit(name, second):
    changes = {f"/repo/{name}": {"type": "add", "content": "x\n"}}
    return _codex("event_msg", {"type": "patch_apply_end", "success": True, "changes": changes}, second)


def _codex_started(turn, asked_by, second):
    origin = {"turn_id": turn, "parent_turn_id": asked_by}
    return _codex("event_msg", {"type": "task_started", "turn_id": turn, "turn_attribution": origin}, second)


def _codex_export(tmp_path, monkeypatch, child_rows, *, waits=False):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    day = tmp_path / "codex" / "sessions" / "2026" / "12" / "30"
    spawn = {"type": "function_call_output", "output": json.dumps({"agent_id": CHILD, "nickname": "Dalton"})}
    parent = [
        _codex("session_meta", {"id": MAIN, "session_id": MAIN, "cwd": "/repo", "thread_source": "user"}, 0),
        _codex("event_msg", {"type": "task_started", "turn_id": "t1"}, 0),
        _codex("event_msg", {"type": "user_message", "message": "delegate it"}, 0),
        _codex("response_item", spawn, 1),
        _codex_done("t1", "STARTED", 2),
        _codex("event_msg", {"type": "task_started", "turn_id": "t2"}, 50),
        _codex("event_msg", {"type": "user_message", "message": "thanks"}, 50),
    ]
    if waits:
        call = {"type": "function_call", "name": "wait_agent", "arguments": json.dumps({"targets": [CHILD]})}
        parent.append(_codex("response_item", call, 51))
    parent.append(_codex_done("t2", "Any time.", 52))
    path = _write(day / f"rollout-2026-12-30T11-00-00-{MAIN}.jsonl", parent)
    child = [
        _codex(
            "session_meta",
            {
                "id": CHILD,
                "session_id": MAIN,
                "cwd": "/repo",
                "thread_source": "subagent",
                "source": {"subagent": {"thread_spawn": {"parent_thread_id": MAIN, "agent_nickname": "Dalton"}}},
            },
            3,
        ),
        _codex_started("c1", "t1", 3),
        *_codex_said("write gamma", 3, "c1"),
        *child_rows,
    ]
    _write(day / f"rollout-2026-12-30T11-00-03-{CHILD}.jsonl", child)
    return codex.export_session_at(path, session_id=MAIN, collect_edits=True)


def _codex_talk():
    return [
        _codex_edit("gamma.txt", 4),
        _codex_spent(10, 5),
        *_codex_said("also write delta", 6, "c1", client_id="k1"),
        _codex_edit("delta.txt", 7),
        _codex_spent(20, 8),
        *_codex_said("and be quick", 9, "c1", client_id="k2"),
        _codex_spent(30, 10),
        _codex_done("c1", "Done both.", 11),
        # A later task the MAIN agent sent: identical, but for the missing client id.
        _codex("event_msg", {"type": "task_started", "turn_id": "c2"}, 20),
        *_codex_said("reply with bar", 20, "c2"),
        _codex_spent(40, 21),
        _codex_done("c2", "bar", 22),
        _codex("event_msg", {"type": "task_started", "turn_id": "c3"}, 30),
        *_codex_said("capital of France?", 30, "c3", client_id="k3"),
        _codex_spent(50, 31),
        _codex_done("c3", "Paris", 32),
    ]


def test_codex_a_follow_up_from_the_main_agent_is_its_own_later_turns_work(tmp_path, monkeypatch):
    rows = [
        _codex_spent(10, 5),
        _codex_done("c1", "Done.", 6),
        _codex_started("c2", "t2", 51),
        *_codex_said("write zeta", 51, "c2"),
        _codex_edit("zeta.txt", 52),
        _codex_spent(20, 53),
        _codex_done("c2", "Wrote it.", 54),
    ]
    session = _codex_export(tmp_path, monkeypatch, rows, waits=True)
    assert session.direct_turns == []
    assert [t.tokens.subagent_output for t in session.turns] == [10, 20]
    assert [[Path(e.path).name for e in t.edits] for t in session.turns] == [[], ["zeta.txt"]]


def test_codex_messages_typed_into_a_subagent_are_turns_of_their_own(tmp_path, monkeypatch):
    session = _codex_export(tmp_path, monkeypatch, _codex_talk())
    first, second = session.direct_turns
    assert (first.user_prompt, first.queued_followups) == ("also write delta", ["and be quick"])
    assert first.final_response == "Done both."
    assert [Path(e.path).name for e in first.edits] == ["delta.txt"]
    assert (second.user_prompt, second.final_response) == ("capital of France?", "Paris")
    assert {(t.agent_id, t.agent_name) for t in session.direct_turns} == {(CHILD, "Dalton")}
    launch, later = session.turns
    assert [Path(e.path).name for e in launch.edits] == ["gamma.txt"] and later.edits == []
    assert (launch.tokens.subagent_output, later.tokens.subagent_output) == (50, 0)
    assert _subagent_total(session)["output"] == 150


@pytest.mark.parametrize("waits", [False, True])
def test_codex_a_subagents_work_is_counted_once_on_the_turn_that_launched_it(tmp_path, monkeypatch, waits):
    # Only a turn that WAITED on a sub-agent used to count it, so one nothing waited on spent
    # tokens no commit ever recorded.
    session = _codex_export(tmp_path, monkeypatch, [_codex_spent(10, 5), _codex_done("c1", "Done.", 6)], waits=waits)
    assert session.direct_turns == []
    assert [t.tokens.subagent_output for t in session.turns] == [10, 0]


# --- OpenCode ----------------------------------------------------------------


def _oc_user(mid, text, second):
    created = 1_798_628_400_000 + second * 1000
    return {
        "info": {"id": mid, "role": "user", "time": {"created": created}},
        "parts": [{"type": "text", "text": text}],
    }


def _oc_reply(mid, text, second, *, out, parts=()):
    created = 1_798_628_400_000 + second * 1000
    info = {"id": mid, "role": "assistant", "finish": "stop", "time": {"created": created, "completed": created + 500}}
    info["tokens"] = {"input": 0, "output": out}
    said = {"type": "text", "text": text, "metadata": {"phase": "final_answer"}}
    return {"info": info, "parts": [*parts, said]}


def _oc_task(child, prompt):
    state = {
        "status": "completed",
        "input": {"description": "helper", "prompt": prompt, "subagent_type": "general"},
        "metadata": {"parentSessionId": "P", "sessionId": child},
    }
    return {"type": "tool", "tool": "task", "state": state}


def test_opencode_messages_sent_to_a_subagents_session_are_turns_of_their_own(tmp_path, monkeypatch):
    info = {"directory": str(tmp_path), "time": {"updated": 1_798_628_500_000}}
    task, again, later = _oc_task("C", "write alpha"), _oc_task("C", "say bar"), _oc_task("C", "say baz")
    parent = {
        "info": {"id": "P", **info},
        "messages": [
            _oc_user("u1", "delegate", 0),
            _oc_reply("a1", "DONE", 1, out=1, parts=[task, again]),
            _oc_user("u2", "once more", 20),
            _oc_reply("a2", "DONE", 21, out=1, parts=[later]),
        ],
    }
    child = {
        "info": {"id": "C", "parentID": "P", "title": "helper (@general subagent)", **info},
        "messages": [
            _oc_user("c1", "write alpha", 1),
            _oc_reply("d1", "Wrote it.", 2, out=10),
            _oc_user("c2", "say bar", 3),  # the main agent again, through `task`'s task_id
            _oc_reply("d2", "bar", 4, out=20),
            _oc_user("c3", "capital of France?", 5),
            _oc_reply("d3", "Paris", 6, out=30),
            _oc_user("c4", "say baz", 21),
            _oc_reply("d4", "baz", 22, out=40),
        ],
    }
    monkeypatch.setattr(opencode, "_export_data", lambda repo, sid: {"P": parent, "C": child}.get(sid))
    session = opencode._export_session_uncached(tmp_path, "P", collect_edits=True)
    (exchange,) = session.direct_turns
    assert (exchange.user_prompt, exchange.final_response) == ("capital of France?", "Paris")
    assert (exchange.agent_id, exchange.agent_name) == ("C", "helper")
    # The follow-up in a later turn is that turn's; the one in the launching turn stays there.
    assert [t.tokens.subagent_output for t in session.turns] == [30, 40]
    assert exchange.tokens.subagent_output == 30
    # A headless run adds a sub-agent's session whole: nothing was split off it there.
    assert opencode.subagent_session_usage(tmp_path, "C", set()).subagent_output == 100


# --- Antigravity -------------------------------------------------------------


def _agy(step, kind, source, content="", *, out=None, tool=None):
    row = {
        "step_index": step,
        "type": kind,
        "source": source,
        "status": "DONE",
        "created_at": f"2026-12-30T11:00:{step:02d}Z",
        "content": content,
    }
    if tool:
        row["tool_calls"] = [{"name": tool[0], "args": {k: json.dumps(v) for k, v in tool[1].items()}}]
    if out is not None:
        row["output_tokens"] = out
    return row


def _agy_message(sender, text):
    return f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-30T11:00:00Z sender={sender} priority=MESSAGE_PRIORITY_HIGH content={text}\n</SYSTEM_MESSAGE>"


def _agy_said(step, text):
    return _agy(step, "USER_INPUT", "USER_EXPLICIT", f"<USER_REQUEST>\n{text}\n</USER_REQUEST>")


KID = "019fe8e3-0000-4d12-8e2b-da1425a793c3"


def test_agy_messages_addressed_to_a_subagent_are_turns_of_their_own(tmp_path, monkeypatch):
    home = tmp_path / "agy"
    home.mkdir()
    monkeypatch.setattr(agy, "_agy_home", lambda: home)
    con = _init_summaries_db(home)
    _add_summary(con, "main", tmp_path)
    _add_summary(con, KID, tmp_path, parent="main", depth=1)
    con.commit()
    launched = f'Created the following subagent:\n{{\n  "conversationId":  "{KID}"\n}}'
    path = _write_transcript(
        home,
        "main",
        [
            _agy_said(0, "delegate it"),
            _agy(1, "PLANNER_RESPONSE", "MODEL", out=1, tool=("invoke_subagent", {"TypeName": "helper"})),
            _agy(2, "GENERIC", "MODEL", launched),
            _agy(3, "PLANNER_RESPONSE", "MODEL", "STARTED", out=1),
            # The news that the sub-agent answered the user wakes the main agent.
            _agy(20, "SYSTEM_MESSAGE", "SYSTEM", _agy_message("system", f"Subagent {KID} has gone idle.")),
            _agy(21, "PLANNER_RESPONSE", "MODEL", "The helper is idle.", out=2),
            _agy_said(30, "ask it for gamma"),
            _agy(31, "PLANNER_RESPONSE", "MODEL", "Asked.", out=3),
        ],
    )
    write = lambda name: ("write_file", {"Path": str(tmp_path / name), "Content": "x\n"})  # noqa: E731
    _write_transcript(
        home,
        KID,
        [
            _agy(1, "SYSTEM_MESSAGE", "SYSTEM", _agy_message("main", "sleep, then write alpha")),
            _agy(2, "PLANNER_RESPONSE", "MODEL", out=10, tool=("run_command", {"CommandLine": "sleep 9"})),
            _agy(3, "GENERIC", "MODEL", f"Tool is running as a background task with task id: {KID}/task-3"),
            _agy_said(4, "also write beta"),
            _agy(5, "PLANNER_RESPONSE", "MODEL", out=20, tool=write("beta.txt")),
            _agy(6, "GENERIC", "MODEL", "Created file."),
            _agy(7, "PLANNER_RESPONSE", "MODEL", "Wrote beta.", out=30),
            # The delegated command finishes only now: what follows is the delegated work again.
            _agy(
                8,
                "SYSTEM_MESSAGE",
                "SYSTEM",
                _agy_message(f"{KID}/task-3", f'Task id "{KID}/task-3" finished with result: ok'),
            ),
            _agy(9, "PLANNER_RESPONSE", "MODEL", out=40, tool=write("alpha.txt")),
            _agy(10, "GENERIC", "MODEL", "Created file."),
            _agy(11, "PLANNER_RESPONSE", "MODEL", "Wrote alpha.", out=50),
            _agy(32, "SYSTEM_MESSAGE", "SYSTEM", _agy_message("main", "write gamma")),
            _agy(33, "PLANNER_RESPONSE", "MODEL", out=60, tool=write("gamma.txt")),
            _agy(34, "GENERIC", "MODEL", "Created file."),
            _agy(35, "PLANNER_RESPONSE", "MODEL", "Wrote gamma.", out=70),
        ],
    )
    session = agy.export_session_at(path, session_id="main", collect_edits=True)
    (exchange,) = session.direct_turns
    assert (exchange.user_prompt, exchange.final_response) == ("also write beta", "Wrote beta.")
    assert (exchange.agent_id, exchange.agent_name) == (KID, "helper")
    assert [Path(e.path).name for e in exchange.edits] == ["beta.txt"]
    launch, woken, later = session.turns
    assert later.tokens.subagent_output == 130 and [Path(e.path).name for e in later.edits] == ["gamma.txt"]
    assert launch.final_response == "STARTED" and [Path(e.path).name for e in launch.edits] == ["alpha.txt"]
    assert (launch.tokens.subagent_output, exchange.tokens.subagent_output) == (100, 50)
    # Its own turn: left in the finished one it moved a message a commit may already have recorded.
    assert (woken.user_prompt, woken.final_response) == ("(background task completed)", "The helper is idle.")
    assert (launch.tokens.output, woken.tokens.output) == (2, 2)


# --- what is recorded --------------------------------------------------------


def _main(n, prompt, reply, at, **extra):
    return SessionTurn(
        f"u{n}", f"a{n}", prompt, reply, TokenUsage(total=5, output=5), "m", started_at=at, ended_at=at + 1, **extra
    )


def _direct(n, prompt, reply, at, *, out=7, agent="s1", **extra):
    tokens = TokenUsage(total=out, subagent_output=out)
    who = {"agent_id": agent, "agent_name": f"helper {agent}"}
    return SessionTurn(f"du{n}", f"da{n}", prompt, reply, tokens, "m", started_at=at, ended_at=at + 1, **who, **extra)


def _session(turns, direct, *, live=()):
    return ExportedSession("s", "m", None, turns, direct_turns=direct, live_subagent_ids=list(live))


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo.repo), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def tracker(tmp_path):
    runner, repo, state, backend = _runner(tmp_path, manual=True)
    runner._manual.setup()
    runner._load_tracked_head()
    count = iter(range(1000))

    def record(session, **options):
        (tmp_path / "work.txt").write_text(f"{next(count)}\n")
        backend.sessions["s"], backend.latest = session, "s"
        runner._process_once(**options)

    def commit():
        (tmp_path / "work.txt").write_text(f"{next(count)}\n")
        _git(repo, "add", "work.txt")
        _git(repo, "commit", "-m", "mine")
        return _git(repo, "log", "-1", "--format=%B")

    return record, commit, state


def _tokens(message, name):
    prefix = f"tokens_since_last_commit_{name}: "
    return sum(int(line[len(prefix) :]) for line in message.splitlines() if line.startswith(prefix))


NOW = int(time.time()) - 600


def test_a_direct_message_and_its_reply_are_recorded_once_and_say_who_they_were_with(tracker):
    record, commit, state = tracker
    turns, direct = [_main(1, "delegate it", "STARTED", NOW)], [_direct(1, "also write beta", "Wrote beta.", NOW + 5)]
    record(_session(turns, direct))
    record(_session(turns, direct))  # polled again, nothing new
    message = commit()
    trace = " ".join(message.replace("\n>", "\n").split())
    assert "## User also write beta" in trace and "## Agent Wrote beta." in trace
    assert 'Said directly between the user and the sub-agent "helper s1", not the main agent.' in trace
    assert message.count("also write beta") == message.count("Wrote beta.") + 1  # subject and trace, one record
    assert (_tokens(message, "output"), _tokens(message, "subagent_output")) == (5, 7)
    assert "conversation_anchor: a1" in message and "direct_anchors: da1" in message
    # The sub-agent's thread has its own watermark; the conversation's never moves for it.
    assert state.backend_message_id_for("s") == "a1" and state.backend_message_id_for("s1") == "da1"
    assert state.last_backend_message_id == "a1"

    record(_session(turns, [*direct, _direct(2, "capital of France?", "Paris", NOW + 60)]))
    message = commit()
    assert "capital of France?" in message and "also write beta" not in message
    assert (_tokens(message, "output"), _tokens(message, "subagent_output")) == (0, 7)
    assert "## User" not in commit()


def test_a_commit_made_while_a_subagent_answers_the_user_holds_what_was_said_so_far(tracker):
    record, commit, state = tracker
    main = [_main(1, "delegate it", "STARTED", NOW)]
    running = _direct(1, "write epsilon", "On it.", NOW + 5, out=3, complete=False, agent_messages=["On it."])
    record(_session(main, [running], live=["s1"]))
    assert state.backend_message_id_for("s") is None  # a working sub-agent holds the poll back...
    record(_session(main, [running], live=["s1"]), require_complete=False, at_commit=True)
    first = commit()  # ...but never a commit being made now
    assert "This turn was still running when this commit was made" in first
    done = _direct(1, "write epsilon", "Written.", NOW + 5, out=10, agent_messages=["On it.", "Written."])
    record(_session(main, [done]))
    second = commit()
    trace = second.split("# Interaction Trace")[1]
    assert "Continued from the interaction recorded in the previous commit" in trace
    assert "Written." in trace and "On it." not in trace and "## User" not in trace
    assert "sub-agent" in trace
    assert _tokens(first, "subagent_output") + _tokens(second, "subagent_output") == 10
    assert _tokens(first, "output") + _tokens(second, "output") == 5


def test_talk_that_predates_recording_it_is_not_claimed_after_an_update():
    old, new = _direct(1, "old", "x", NOW), _direct(2, "new", "y", NOW + 100)
    other = _direct(3, "other agent", "z", NOW + 110, agent="s2")
    session = _session([_main(1, "a", "b", NOW + 50)], [old, new, other])
    marks = {"s2": (None, None)}
    fresh = direct_turns_after(
        session, lambda agent: marks.get(agent, (None, None)), main_mark="a1", main_marked_at=NOW + 51
    )
    assert [t.user_prompt for t in fresh] == ["new", "other agent"]
    # A conversation recorded for the first time takes everything, as its own turns are.
    assert len(direct_turns_after(session, lambda agent: (None, None), main_mark=None, main_marked_at=None)) == 3
    marks["s1"] = ("da2", None)
    fresh = direct_turns_after(session, lambda a: marks.get(a, (None, None)), main_mark="a1", main_marked_at=NOW + 51)
    assert [t.user_prompt for t in fresh] == ["other agent"]


def test_a_main_turn_still_running_is_placed_after_the_exchanges():
    running = _main(2, "go on", "", NOW + 1, complete=False)
    merged = merge_direct_turns([_main(1, "a", "b", NOW), running], [_direct(1, "q", "r", NOW + 9)])
    assert [t.user_prompt for t in merged] == ["a", "q", "go on"]


def test_words_said_to_a_subagent_while_tracking_was_off_reach_no_commit(tracker, monkeypatch):
    from agitrack.proxy.commit_engine import CommitEngine

    record, commit, state = tracker
    monkeypatch.setattr(CommitEngine, "_tracking_floor", lambda self: NOW + 50)
    direct = [_direct(1, "said while off", "x", NOW + 10), _direct(2, "said after", "y", NOW + 60)]
    record(_session([_main(1, "delegate it", "STARTED", NOW + 55)], direct))
    message = commit()
    assert "said after" in message and "said while off" not in message
    assert _tokens(message, "subagent_output") == 7


# --- where it is shown -------------------------------------------------------


def test_the_timeline_names_the_subagent_and_shows_its_reply_not_the_main_agents(tmp_path):
    from agitrack.commits import build_agent_commit_message
    from agitrack.commits.message import DIRECT_TALK_NOTE, TRACE_EVENT_ROLE, TRACE_NOTE_ROLE
    from agitrack.metrics.collect import build_dashboard
    from agitrack.metrics.web import log_page
    from tests.test_dashboard import _render_log

    repo = _init_repo(tmp_path)

    def commit(*trace):
        (tmp_path / "f.txt").write_text(f"{time.time_ns()}\n")
        repo._run(["git", "add", "f.txt"])
        repo.commit(
            build_agent_commit_message(
                latest_prompt="x",
                trace=[dict(zip(("role", "content"), entry)) for entry in trace],
                backend="claude",
                backend_session_id="s",
                agitrack_session_id="sid",
                model="m",
                token_usage={"output": 1},
            )
        )

    helper = (TRACE_NOTE_ROLE, DIRECT_TALK_NOTE.format(name="Write-alpha then a rather long description of it"))
    name = "Write-alpha then a rather long description of it"
    event = (TRACE_EVENT_ROLE, "(background task completed)")
    running = (
        TRACE_NOTE_ROLE,
        "This turn was still running when this commit was made. The rest of it is recorded in a later commit.",
    )
    continued = (
        TRACE_NOTE_ROLE,
        "Continued from the interaction recorded in the previous commit, which the agent made.",
    )
    commit(
        ("user", "MAIN ask"),
        ("agent", "I'll report when the helper is done."),
        ("user", "HELPER ask"),
        helper,
        ("agent", "Helper reply."),
        event,
        ("agent", "The helper has replied to somebody."),
    )
    commit(("user", "HELPER long"), helper, ("agent", "Working on it."), running)
    commit(event, ("agent", "MAIN news."))
    commit(continued, helper, ("agent", "Helper finished."))

    page = log_page(build_dashboard(repo), view="timeline")
    turns = {p: (t, str(s)) for e in page["entries"] for t in e["turns"] for p, s in zip(t["prompts"], t["sections"])}
    assert set(turns) == {"MAIN ask", "HELPER ask", "HELPER long"}  # no note read as the user's words
    turn, sec = turns["HELPER ask"]
    assert turn["agents"] == {sec: name}
    # The main agent, woken by the news, is not the helper's reply going on.
    assert sec not in turn.get("after_event", {}) and sec not in turn.get("later", {})
    turn, sec = turns["HELPER long"]
    assert turn["later"][sec]["text"] == "Helper finished."

    probe = (
        "const _r = renderLog; renderLog = () => { _r(); const out = {};"
        " for(const c of LOGPAGE.entries) for(const t of (c.turns || [])) t.prompts.forEach((p, k) =>"
        " { out[p] = traceAnswer(messageAtPath(c, t.path), t.sections[k]); });"
        " $('commitlog').innerHTML += '@@' + JSON.stringify(out); };"
    )
    drawn = _render_log(page["entries"], tmp_path, setup='LOGTAB = "timeline"; ' + probe)
    html, answers = drawn.split("@@", 1)
    answers = json.loads(answers)
    assert answers["MAIN ask"]["text"] == "I'll report when the helper is done."
    assert answers["HELPER ask"]["text"].startswith("Helper reply.") and "somebody" not in answers["HELPER ask"]["text"]
    assert answers["HELPER long"]["text"] == "Working on it."  # the notes that end it are not its words
    assert html.count("sent directly to this sub-agent") == 2


def test_the_export_and_the_prompt_list_leave_the_note_out_of_the_users_words():
    from agitrack.commits.message import DIRECT_TALK_NOTE, direct_talk_name, split_trace_notes
    from agitrack.metrics.collect import _extract_user_prompts

    note = "> " + DIRECT_TALK_NOTE.format(name="helper")
    assert split_trace_notes(f"also write beta\n\n{note}\n")[0] == "also write beta"
    assert direct_talk_name(split_trace_notes(f"x\n\n{note}")[1]) == "helper"
    quoted = "look at this\n\n> a line the user quoted"
    assert split_trace_notes(quoted) == (quoted, [])
    assert _extract_user_prompts(f"# Interaction Trace\n\n## User\n\nalso write beta\n\n{note}\n\n## Agent\n\nok") == [
        "also write beta"
    ]


def test_the_backtrace_knows_which_exchanges_a_commit_already_holds(tmp_path, monkeypatch):
    # Each thread has its own anchor in the commit: an exchange that began after the last main
    # turn the commit covers, but is in it, was offered again by `--backtrace commit`.
    from agitrack.metrics import backtrace as bt
    from agitrack.metrics import backtrace_commit

    session = _session(
        [_main(1, "a", "b", NOW), _main(2, "later", "c", NOW + 90)],
        [_direct(1, "held", "x", NOW + 10), _direct(2, "not held", "y", NOW + 50)],
    )

    class Source:
        ref_id, backend = "s", "claude"

        def export(self):
            return session

    monkeypatch.setattr(bt, "_committed_anchors", lambda root: {"s": {"a1", "da1"}})
    monkeypatch.setattr(bt, "_discover", lambda root: [Source()])
    tracked = backtrace_commit._already_committed_turns(tmp_path)
    held = [
        t.user_prompt
        for i, t in enumerate(session.all_turns())
        if backtrace_commit._is_tracked(tracked, t.agent_id or "s", i, bt._turn_key("claude", t.assistant_message_id))
    ]
    assert held == ["a", "held"]


@pytest.mark.routing
def test_a_subagent_being_talked_to_makes_its_conversation_active(tmp_path, monkeypatch):
    # Codex writes only the sub-agent's own file, so the conversation looked unchanged and a
    # tracker following it from another repository never read it again.
    _codex_export(tmp_path, monkeypatch, _codex_talk())
    parent, child = (next((tmp_path / "codex").rglob(f"*{sid}.jsonl")) for sid in (MAIN, CHILD))
    os.utime(parent, (NOW - 9000, NOW - 9000))
    os.utime(child, (NOW, NOW))
    ((ref, cwd, path),) = codex.recent_sessions(NOW - 100)
    assert (ref.id, ref.updated, cwd, path) == (MAIN, NOW, "/repo", parent)
