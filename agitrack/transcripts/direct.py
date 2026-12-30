"""What a person said DIRECTLY to a sub-agent.

A sub-agent runs in a thread of its own, and every backend lets a person write to one: Claude
Code and Codex open its thread in the TUI, Antigravity takes ``@name message``, OpenCode takes
``opencode run -s <child session>``. The main conversation never holds those words (at most a
notice that the sub-agent went idle), so reading a sub-agent only for its tokens and edits left
both the message and the answer out of every commit.

Each parser splits a sub-agent's thread that holds such messages into the work the main agent
DELEGATED, which stays with the turn that launched it as before, and the person's EXCHANGES,
each a :class:`SessionTurn` of its own naming the sub-agent (``agent_id``, ``agent_name``). The
helpers here are what the four parsers share. The delegated share is always computed as the
thread's total minus the rest, so nothing is counted twice or lost, whatever the split.

The main agent can also give an existing sub-agent more work in a LATER turn. Left with the turn
that launched it, which a commit had usually recorded by then, that work's tokens and edits
reached no commit, so each such :class:`Handover` goes to the turn that asked for it.

Only the person's own words open an exchange. The task the main agent handed over, its
follow-ups, other agents' messages and the harness's notices all reach a sub-agent looking much
like a user message, and each parser tells them apart by what its backend records about the
sender, never by the text."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from agitrack.backends.base import TokenUsage
from agitrack.transcripts.edits import merge_edits_by_path
from agitrack.transcripts.types import SUBAGENT_LIVE_HORIZON_SECONDS, FileEdit, SessionTurn

_NAME_LIMIT = 60


def clean_name(*candidates: object) -> str:
    """The first usable name among *candidates*, on one line and short enough for a note."""
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        name = " ".join(candidate.replace('"', "").split())
        if name:
            return name if len(name) <= _NAME_LIMIT else name[: _NAME_LIMIT - 3].rstrip() + "..."
    return ""


@dataclass
class Handover:
    """More work the main agent gave an existing sub-agent, at ``at``."""

    at: int
    tokens: TokenUsage = field(default_factory=TokenUsage)
    edits: list[FileEdit] = field(default_factory=list)


@dataclass
class Split:
    """A sub-agent's thread, by whom each part of its work was for."""

    exchanges: list[SessionTurn]
    later: list[Handover]
    # What the turn that launched it delegated: its consumption and edits.
    tokens: TokenUsage
    edits: list[FileEdit]
    # The work each parsed turn went to, in order: an exchange, a handover, or None (the launch).
    owners: list[SessionTurn | Handover | None]
    answering: bool


def split(
    turns: list[SessionTurn],
    total: TokenUsage,
    *,
    from_user: set[str],
    handed: set[str],
    agent_id: str,
    agent_name: str,
    last_write: float | None,
) -> Split:
    """Split a sub-agent's thread, parsed as an ordinary conversation. ``from_user`` and ``handed``
    are the user message ids of the turns the person opened and of those another agent's message
    opened; the first of the latter is the task it was launched with. ``total`` is everything the
    thread spent."""
    exchanges: list[SessionTurn] = []
    later: list[Handover] = []
    edits: list[FileEdit] = []
    owners: list[SessionTurn | Handover | None] = []
    launched = False
    current: Handover | None = None
    for turn in turns:
        if turn.user_message_id in from_user:
            exchanges.append(as_exchange(turn, agent_id=agent_id, agent_name=agent_name))
            owners.append(turn)
            continue
        if turn.user_message_id in handed:
            if launched and turn.started_at is not None:
                current = Handover(turn.started_at)
                later.append(current)
            launched = True
        if current is None:
            edits.extend(turn.edits)
        else:
            current.tokens.add(_as_subagent_tokens(turn.tokens))
            current.edits.extend(turn.edits)
        owners.append(current)
    rest = TokenUsage()
    elsewhere = [part.tokens for part in exchanges] + [part.tokens for part in later]
    for name in TokenUsage._SUM_FIELDS:
        spent = sum(getattr(tokens, name) for tokens in elsewhere)
        setattr(rest, name, max(0, getattr(total, name) - spent))
    answering = bool(turns) and owners[-1] is not None and _still_working(turns[-1], last_write)
    return Split(exchanges, later, rest, edits, owners, answering)


def fold_in(tokens: TokenUsage, edits: list[FileEdit], later: list[Handover]) -> None:
    """Put the handovers of a NESTED sub-agent back with the rest of its work: they were asked
    for by the sub-agent that launched it, whose own work they are part of."""
    for work in later:
        tokens.add(work.tokens)
        edits.extend(work.edits)
    later.clear()


def credit(turns: list[SessionTurn], later: list[Handover]) -> None:
    """Add each handover to the main conversation's turn that was running when it was made."""
    if not turns:
        return
    for work in later:
        asked = [turn for turn in turns if turn.started_at is not None and turn.started_at <= work.at]
        turn = asked[-1] if asked else turns[0]
        turn.tokens.add(work.tokens)
        turn.edits = merge_edits_by_path([*turn.edits, *work.edits])


def as_exchange(turn: SessionTurn, *, agent_id: str, agent_name: str) -> SessionTurn:
    """*turn*, parsed from a sub-agent's thread as an ordinary turn, as an exchange with it."""
    turn.tokens = _as_subagent_tokens(turn.tokens)
    turn.agent_id = agent_id
    turn.agent_name = agent_name or "sub-agent"
    return turn


def _as_subagent_tokens(main: TokenUsage) -> TokenUsage:
    """The tokens of a turn of a sub-agent's thread, in the sub-agent buckets: they are a
    sub-agent's consumption, and its context window is not the main conversation's."""
    return TokenUsage(
        total=main.total,
        subagent_input=main.input + main.subagent_input,
        subagent_output=main.output + main.subagent_output,
        subagent_reasoning=main.reasoning + main.subagent_reasoning,
        subagent_cache_read=main.cache_read + main.subagent_cache_read,
        subagent_cache_write=main.cache_write + main.subagent_cache_write,
    )


def _still_working(last: SessionTurn, last_write: float | None) -> bool:
    """Whether the sub-agent is still working on the last message it was sent. One silent past
    the horizon (killed, or waiting on a permission nobody answers) is not, so it cannot hold
    commits back for good; what it was doing is recorded if it ever ends."""
    if last.complete or last.interrupted:
        return False
    return max(last_write or 0.0, float(last.started_at or 0)) >= time.time() - SUBAGENT_LIVE_HORIZON_SECONDS
