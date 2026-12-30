from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from agitrack.backends.base import TokenUsage


# How long an async sub-agent may go without any recorded activity before it stops counting as
# live (see ``ExportedSession.live_subagent_ids``). Every backend writes a sub-agent's own
# transcript as it works, so a working sub-agent refreshes this constantly and only a genuinely
# long tool call is silent for minutes. The horizon exists solely as a safety valve: a sub-agent
# that died WITHOUT reporting back — killed process, crashed harness — must not defer a repo's
# commits forever. Shared by every backend so the answer to "still running?" does not depend on
# which one the user runs.
SUBAGENT_LIVE_HORIZON_SECONDS = 1800


@dataclass
class SessionTurn:
    user_message_id: str
    assistant_message_id: str
    user_prompt: str
    final_response: str
    tokens: TokenUsage
    model: str | None
    # Every user-facing text message the agent emitted during this turn, in order
    # — the conversational replies a human would read, NOT tool calls, tool
    # results, reasoning, or file edits. ``final_response`` is the last of these;
    # this full list backs the opt-in "include all agent messages" commit trace
    # (off by default). Empty for backends/turns where only the final reply is
    # recovered, in which case the trace falls back to ``final_response``.
    agent_messages: list[str] = field(default_factory=list)
    # Whether the agent's response to this prompt has finished. False while the
    # turn is still mid-flight (the backend's last message was a tool call, not a
    # final answer), so aGiTrack can defer committing until the prompt is fully
    # answered and never split one prompt across several commits. Defaults True so
    # backends that don't report a finish reason keep committing on idle as before.
    complete: bool = True
    # True when the user interrupted this turn (Esc): it will never receive more
    # messages, and any prompts the user had queued behind it were discarded by
    # the backend — so nothing should keep waiting for them.
    interrupted: bool = False
    # Epoch seconds for when the user's prompt began this turn and when the
    # agent's last message arrived — the AI-driven conversation's span. None when
    # the backend transcript carries no timestamps.
    started_at: int | None = None
    ended_at: int | None = None
    # The version of the AGENT HARNESS (the backend CLI) that recorded this turn — Claude Code's
    # `version`, Codex's `cli_version`, OpenCode's `info.version`. Per TURN, not per session,
    # because these CLIs update themselves mid-conversation (aGiTrack's own daemons do exactly
    # that), so one session can span several versions and only the turn knows which one made it.
    # The harness shapes a change as much as the model does: measured on this repository, the
    # ratio of shell calls to editing-tool calls rose from 3:1 to ~10:1 across six weeks of CLI
    # releases with the model and permission mode unchanged — a drift that was invisible in the
    # commits and had to be reconstructed from raw transcripts to be seen at all. None when the
    # backend records no version.
    backend_version: str | None = None
    # The reasoning effort / thinking level the model used for this turn, when the
    # backend transcript reveals it. Neither backend records a numeric budget, so
    # this is a coarse, best-effort signal: a named effort/variant when the export
    # carries one (OpenCode), otherwise ``"on"`` when the turn shows extended
    # thinking / reasoning was active (Claude thinking blocks, OpenCode reasoning
    # tokens). None when nothing about reasoning is recorded — never asserts "off".
    reasoning_effort: str | None = None
    # How many context compactions the backend performed at the start of this turn
    # (the conversation history was summarized to fit the window). A compaction
    # resets what "context" means and shrinks the tokens the turn runs against, so
    # it is recorded to make the turn's token counts interpretable. Almost always 0
    # or 1; only the boundary before a turn is attributed to it.
    compaction_count: int = 0
    # Extra user messages the user QUEUED while the agent was already working on this turn (Claude
    # records them as `attachment` rows, not `user` rows). They belong to THIS turn — the agent's
    # response covers them — but each is a distinct message the user sent after the agent had
    # already said something, so the trace renders each as its OWN ``## User`` heading (rather than
    # merged into ``user_prompt``). Empty for a plain single-prompt turn.
    queued_followups: list[str] = field(default_factory=list)
    # When each of ``queued_followups`` was sent (epoch seconds, None where the transcript gives no
    # time), index for index. A queued message is sent while the turn RUNS, so the turn's own
    # start is the wrong time for it: the dashboard's timeline showed three messages sent minutes
    # apart under one time (seen live).
    queued_followup_times: list[int | None] = field(default_factory=list)
    # The capabilities BEYOND the backend's built-in toolset that this turn actually used —
    # MCP server tools, skills, and sub-agent types. A repo can hand the agent extra tools via
    # MCP servers or plugins, and those shape the change as much as the model does, so the commit
    # must say which were in play (an `mcp__github__create_pr` call is a very different provenance
    # from a plain `Edit`). Deliberately what the turn USED, not what was merely configured:
    # usage is provable from the transcript and is what actually produced the commit.
    # ``mcp_tools`` entries are ``server/tool``; ``mcp_servers`` is derived from them.
    mcp_servers: list[str] = field(default_factory=list)
    mcp_tools: list[str] = field(default_factory=list)
    # Skills are the one capability that OUTLASTS the call that invoked it: loading one injects
    # standing instructions, so every turn until the context is discarded ran under them and lists
    # it. A tool call, by contrast, is over when its result comes back.
    skills: list[str] = field(default_factory=list)
    subagents: list[str] = field(default_factory=list)
    # Plugins whose capabilities the turn used, lifted from the ``<plugin>:<skill>`` namespacing
    # Claude gives a plugin-supplied skill — the only place a plugin names itself in a transcript.
    plugins: list[str] = field(default_factory=list)
    # The file edits the agent made during this turn (Edit/Write/MultiEdit tool calls),
    # recovered from the raw transcript's tool-call inputs — the one signal the plain parse
    # deliberately drops. Populated ONLY when a session is exported with ``collect_edits=True``
    # (the ``--backtrace`` feature): it reconstructs how a past conversation changed files
    # without any git history. Empty for ordinary exports and for turns that edited nothing.
    edits: list[FileEdit] = field(default_factory=list)
    # Why the turn ENDED without the agent finishing, when the backend says so: Codex closes a
    # turn with ``task_complete`` carrying an ``error`` (a usage limit, a failed request) and no
    # final reply. Without it the trace's last ``## Agent`` block is whatever the agent said
    # BEFORE it stopped ("I'll revise the figure..."), which reads as the turn's answer. Empty
    # when the turn ended normally or the backend records no reason.
    error: str = ""
    # Set on a turn the user held DIRECTLY with a sub-agent (see ``transcripts/direct.py``): the
    # id of the sub-agent's own thread, which is also what its commit watermark is keyed on, and
    # the name to show for it. Empty on every turn of the main conversation.
    agent_id: str = ""
    agent_name: str = ""


@dataclass
class FileEdit:
    """One file an agent turn changed, reconstructed from a transcript tool call.

    ``patch`` is a git-style unified diff for the single file (``diff --git`` header,
    ``@@`` hunks, ``+``/``-`` lines) so the dashboard's diff view can colour it exactly
    like a real commit's diff. ``insertions``/``deletions`` are the added/removed line
    counts within that patch. A pure whole-file write records the new content as
    insertions (its prior content is not in the transcript, so deletions stay 0)."""

    path: str
    insertions: int
    deletions: int
    patch: str = ""


@dataclass
class ExportedSession:
    session_id: str
    model: str | None
    updated: int | None
    turns: list[SessionTurn]
    # Harness task ids of background tasks that are demonstrably STILL RUNNING: they have
    # streamed an intermediate monitor `<task-notification>` (an <event> payload) with no
    # terminal notification after it. While any are live, ownership of uncommitted tree
    # changes is unknowable (the user and the task can both edit the same files), so the
    # automatic user-commit dialog stands down and shows a warning instead. Judged from
    # the notification stream, not launches: a task finishing while the agent is mid-turn
    # never emits a terminal notification. Claude-only; other backends leave it empty.
    live_background_task_ids: list[str] = field(default_factory=list)
    # Ids of ASYNC SUB-AGENTS the main agent launched that have not reported back yet.
    # An async sub-agent is spawned mid-turn and keeps working after the launching turn
    # ends, so the main agent's closing message reads as a final answer while the work it
    # describes is still being done by someone else — and a commit made there records a
    # finished-looking trace over a half-done tree. While any are live the commit engine
    # DEFERS (see CommitEngine.finish_parse_if_ready), folding the launch turn into the
    # commit that lands once the sub-agents have reported. Populated for the backends whose
    # sub-agents can outlive the launching turn — Claude (async ``Agent``) and Codex
    # (``spawn_agent`` with no ``wait_agent``); OpenCode's ``task`` returns the child's result
    # to the calling turn, so its turn cannot end while a sub-agent runs and the list stays empty.
    live_subagent_ids: list[str] = field(default_factory=list)
    # What the user said DIRECTLY to this conversation's sub-agents, each exchange a turn of its
    # own (``SessionTurn.agent_id`` set), oldest first. Kept apart from ``turns`` because each
    # sub-agent's thread moves on its own: an exchange can end after a main turn that began later,
    # so one watermark could not say which of the two lists' turns are recorded.
    direct_turns: list[SessionTurn] = field(default_factory=list)

    def all_turns(self) -> list[SessionTurn]:
        """The main conversation's turns and the direct exchanges, in the order they began."""
        return merge_direct_turns(self.turns, self.direct_turns)


@dataclass
class SessionRef:
    """A lightweight reference to one of a repository's backend sessions, used
    to list, discover, and switch the session aGiTrack tracks."""

    id: str
    updated: float  # epoch seconds; newest wins
    label: str | None = None
    # True when the conversation was driven by a program (the Agent SDK, `claude -p`)
    # rather than typed by a human. Such transcripts are work an agent fanned out, not a
    # conversation to track or resume — see `agitrack.transcripts.claude.list_sessions`.
    programmatic: bool = False


def merge_direct_turns(turns: list[SessionTurn], direct: list[SessionTurn]) -> list[SessionTurn]:
    """*direct* placed among *turns* by when each began, neither list reordered within itself. A
    main turn still RUNNING goes last whatever it began before: the record of it stops mid-way,
    and an exchange written after it would read as its continuation."""
    if not direct:
        return list(turns)
    merged = list(turns)
    running = merged.pop() if merged and not (merged[-1].complete or merged[-1].interrupted) else None
    at = 0
    for exchange in sorted(direct, key=lambda turn: turn.started_at or 0):
        began = exchange.started_at or 0
        while at < len(merged) and (merged[at].started_at or 0) <= began:
            at += 1
        merged.insert(at, exchange)
        at += 1
    return merged if running is None else [*merged, running]


def direct_turns_after(
    session: ExportedSession,
    mark_for: Callable[[str], tuple[str | None, float | None]],
    *,
    main_mark: str | None,
    main_marked_at: float | None,
) -> list[SessionTurn]:
    """The direct exchanges not recorded yet, oldest first.

    Each sub-agent's thread has its own watermark, ``mark_for(agent_id) -> (message id, marked
    at)``, read exactly as the main conversation's is. A thread with none was either never talked
    to before now, or was talked to while an aGiTrack that did not record it was running; what
    ended before the main conversation's own watermark is the latter, already in history, and is
    not claimed after the fact."""
    if not session.direct_turns:
        return []
    floor = main_marked_at
    if main_mark and floor is None:
        marked = next((t for t in session.turns if main_mark in (t.assistant_message_id, t.user_message_id)), None)
        marked = marked or (session.turns[-1] if session.turns else None)
        floor = (marked.ended_at or marked.started_at) if marked else None
    threads: dict[str, list[SessionTurn]] = {}
    for turn in session.direct_turns:
        threads.setdefault(turn.agent_id, []).append(turn)
    fresh: list[SessionTurn] = []
    for agent_id, turns in threads.items():
        mark, marked_at = mark_for(agent_id)
        if mark:
            thread = ExportedSession(session_id=agent_id, model=None, updated=None, turns=turns)
            fresh.extend(turns_after(thread, mark, marked_at=marked_at))
        elif main_mark and floor:
            fresh.extend(t for t in turns if not turn_over(t) or (t.ended_at or t.started_at or floor) >= floor)
        else:
            fresh.extend(turns)
    return sorted(fresh, key=lambda turn: turn.started_at or 0)


def turn_over(turn: SessionTurn) -> bool:
    """Whether the turn can receive nothing more (finished, or stopped by the user)."""
    return turn.complete or turn.interrupted


def turns_after(
    session: ExportedSession, last_message_id: str | None, *, marked_at: float | None = None
) -> list[SessionTurn]:
    """The turns not yet covered by the ``last_message_id`` watermark.

    A watermark matching a turn's ASSISTANT id marks that whole turn committed: return
    what follows. A watermark matching only a turn's USER id is different: it is stored
    when a turn was FORCE-committed before the agent replied (a backend crash, an exit
    finalize, a tracker restart). If that turn NOW carries an assistant response, the
    agent continued the very same turn after the commit — its final message and edits
    exist nowhere in history — so the turn itself is returned too, letting it commit in
    its completed form (the engine's partial-turn record keeps its tokens counted once).
    A user-id watermark on a turn still without a reply behaves as before: nothing new
    to export.

    A watermark that is SET but matches no turn boundary must never mean "export
    everything": a context compaction can reshape turn boundaries so the marked id ends
    up inside a merged turn, and the full-export fallback then re-committed a 20-day
    conversation as one 31M-token commit (2026-07-25). Instead fall back to the time the
    mark was recorded (``marked_at``): only turns that BEGAN after it are new. A turn
    carrying NO timestamps is unknowable and errs toward export (real transcripts always
    stamp times; only synthetic ones don't). Without even a recorded timestamp (legacy
    state), return just the newest turn — worst case one turn re-commits, and tracking
    re-anchors on its id."""
    if not last_message_id:
        return session.turns
    for index, turn in enumerate(session.turns):
        if turn.assistant_message_id == last_message_id:
            return session.turns[index + 1 :]
        if turn.user_message_id == last_message_id:
            if turn.assistant_message_id and turn.final_response:
                return session.turns[index:]  # the turn continued past its force-commit
            return session.turns[index + 1 :]
    if marked_at:
        return [
            turn
            for turn in session.turns
            if (turn.started_at or turn.ended_at) is None or (turn.started_at or turn.ended_at or 0) > marked_at
        ]
    return session.turns[-1:]
