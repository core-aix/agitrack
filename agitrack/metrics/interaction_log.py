"""Export every user-agent interaction the dashboard shows, with timestamps, as a file.

The dashboard's log already holds every conversation aGiTrack recorded: each commit (or each
part of a squash or fold, or each pending turn not yet committed) carries an interaction trace
with the user's messages and the agent's replies, plus when its turn began and ended and, per
message, when it was sent (``user_message_times``). The timeline view shows them a page at a
time; this module writes them all out at once, in the order they happened, for someone who wants
the conversation itself rather than the history of the code (a record for a report, a course,
a review, or another tool).

What to put in the file is the reader's choice (the export dialog on the dashboard), so every
optional piece is named in :data:`INCLUDE_KEYS` and nothing outside the chosen set is written.
Times are rendered in the reader's own time zone when the browser names one.

Read-only and local: it reads the dashboard already built for the page, writes nothing to the
repository, and fetches nothing.
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo

from agitrack.metrics.collect import CommitStat, Dashboard, _iso_epoch

EXPORT_FORMATS = ("markdown", "json", "csv", "text")
DEFAULT_FORMAT = "markdown"

# Every optional piece of the export, as the dialog's checkboxes name them.
#   user     what the user sent
#   agent    what the agent replied
#   notes    aGiTrack's notes in the trace: a background event woke the agent, a turn was
#            still running at the commit, the rest of a turn continues an earlier commit
#   commit   which commit (id and subject) each turn went into, or that it is not committed yet
#   engine   the backend and model each turn ran on
#   session  the backend's session (conversation) id
#   tokens   the tokens each turn spent
#   pending  turns recorded but not yet in a commit
INCLUDE_KEYS = ("user", "agent", "notes", "commit", "engine", "session", "tokens", "pending")
DEFAULT_INCLUDE = frozenset({"user", "agent", "notes", "commit", "engine", "pending"})

_CONTENT_TYPES = {
    "markdown": "text/markdown; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "text": "text/plain; charset=utf-8",
}
_EXTENSIONS = {"markdown": "md", "json": "json", "csv": "csv", "text": "txt"}

# Notes aGiTrack writes into a trace as a blockquote (commits/message.py). They follow a message
# with no heading of their own, so they are told apart from a message that merely QUOTES
# something by how they begin.
_NOTE_OPENINGS = (
    "The agent was woken here by a background event",
    "This turn was still running when this commit was made",
    "Continued from the interaction recorded in the previous commit",
    "The turn ended without a final reply from the agent",
)
_EVENT_OPENING = _NOTE_OPENINGS[0]
_TOKEN_KEYS = ("input", "output", "cache_read", "cache_write", "reasoning")


def parse_include(raw: str | None) -> frozenset[str]:
    """The pieces asked for (a comma-separated list), or the default set when none was given.
    Unknown names are ignored, never an error: a newer page talking to an older daemon still
    gets a file."""
    if raw is None or not raw.strip():
        return DEFAULT_INCLUDE
    return frozenset(part.strip() for part in raw.split(",") if part.strip() in INCLUDE_KEYS)


def resolve_zone(name: str, offset_minutes: int = 0) -> tzinfo:
    """The reader's time zone: by IANA name when this Python can resolve it (every time is then
    right across a daylight-saving change), else the fixed offset the browser reported, else UTC."""
    if name:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(name)
        except Exception:  # unknown name, or no tz database (Windows without tzdata)
            pass
    if offset_minutes and -24 * 60 < offset_minutes < 24 * 60:
        return timezone(timedelta(minutes=offset_minutes))
    return timezone.utc


@dataclass
class Message:
    role: str  # user | agent | note | event
    text: str
    at: float | None  # epoch seconds, None when the record does not say
    approx: bool = False  # the time is the turn's, not this message's own


@dataclass
class Turn:
    """One recorded turn (one interaction-trace record): a commit, a part of a squash or fold, or
    a pending record."""

    started: float | None
    ended: float | None
    sha: str
    subject: str
    pending: bool
    backend: str | None
    model: str | None
    session: str
    tokens: dict[str, int]
    messages: list[Message] = field(default_factory=list)


def _records(stat: CommitStat) -> list[CommitStat]:
    """Every turn record in a commit, oldest first: the commit itself, or each part of a squash or
    fold (recursively). A fold's own lead block is the commit and holds no trace of its own."""
    from agitrack.metrics.web import _is_own_lead

    parts = list(stat.constituents)
    if parts and _is_own_lead(parts[0], stat):
        parts = parts[1:]
    if not parts:
        return [stat]
    return [record for part in parts for record in _records(part)]


def _split_notes(lines: list[str]) -> tuple[str, list[str]]:
    """A section's own text, and the aGiTrack notes that follow it (blockquote paragraphs opening
    with a known note). Any other blockquote is the speaker's own and stays in the text."""
    paragraphs: list[list[str]] = [[]]
    for line in lines:
        if line.strip():
            paragraphs[-1].append(line)
        elif paragraphs[-1]:
            paragraphs.append([])
    text: list[str] = []
    notes: list[str] = []
    for paragraph in paragraphs:
        if paragraph and all(line.lstrip().startswith(">") for line in paragraph):
            quote = " ".join(line.lstrip()[1:].strip() for line in paragraph).strip()
            if quote.startswith(_NOTE_OPENINGS):
                notes.append(quote)
                continue
        if paragraph:
            text.append("\n".join(paragraph))
    return "\n\n".join(text).strip(), notes


def _note_message(text: str, at: float | None) -> Message:
    return Message("event" if text.startswith(_EVENT_OPENING) else "note", text, at, approx=True)


def _turn_messages(record: CommitStat) -> list[Message]:
    """The record's trace as messages, each with the best time the record gives for it: a user
    message is stamped when it was sent (``user_message_times``) or else when its turn began; an
    agent reply carries no time of its own, so the LAST one is stamped when the turn ended and
    the rest are marked approximate."""
    from agitrack.metrics.web import _trace_roles, _user_message_times

    lead, sections = _trace_roles(record.message)
    started = _iso_epoch(record.started_at)
    ended = _iso_epoch(record.ended_at)
    sent = _user_message_times(record)
    out: list[Message] = []
    _, lead_notes = _split_notes(lead)
    out.extend(_note_message(note, started) for note in lead_notes)
    users = 0
    last_agent = max((k for k, (role, _) in enumerate(sections) if role == "Agent"), default=-1)
    for k, (role, lines) in enumerate(sections):
        text, notes = _split_notes(lines)
        if role == "User":
            at = sent[users] if users < len(sent) and sent[users] else None
            # The turn's opening message was sent when the turn began: the commit leaves
            # `user_message_times` out exactly when it would only repeat that.
            if at is None and users == 0 and not sent:
                at = started
            users += 1
            if text:
                out.append(Message("user", text, at or started, approx=at is None))
        elif role == "Agent" and text:
            exact = k == last_agent and ended is not None
            out.append(Message("agent", text, ended if exact else (ended or started), approx=not exact))
        for note in notes:
            out.append(_note_message(note, ended or started))
    return out


def _session(record: CommitStat) -> str:
    return (record.metadata or {}).get("backend_session_id", "")


def collect_turns(stats: list[CommitStat], include: frozenset[str]) -> list[Turn]:
    """Every turn behind *stats*, in the order it happened. A message two records both carry (a
    commit made while its turn ran, then the record of the turn's rest repeating its prompt, as
    older aGiTrack versions wrote it) is kept once, in the earlier record."""
    turns: list[Turn] = []
    for stat in stats:
        if stat.pending and "pending" not in include:
            continue
        for record in _records(stat):
            messages = _turn_messages(record)
            if not messages:
                continue
            turns.append(
                Turn(
                    started=_iso_epoch(record.started_at),
                    ended=_iso_epoch(record.ended_at),
                    sha=stat.sha,
                    subject=record.subject or stat.subject,
                    pending=stat.pending,
                    backend=record.backend or stat.backend,
                    model=record.model or stat.model,
                    session=_session(record) or _session(stat),
                    tokens=dict(record.tokens or {}),
                    messages=messages,
                )
            )
    turns.sort(key=lambda turn: turn.started or turn.ended or 0.0)
    seen: set[tuple] = set()
    for turn in turns:
        kept: list[Message] = []
        for message in turn.messages:
            # Keyed on WHEN as well as what: the same "yes" sent twice is two messages.
            key = (turn.session, message.role, " ".join(message.text.split()), round(message.at or 0))
            if message.role in ("user", "agent") and message.at is not None:
                if key in seen:
                    continue
                seen.add(key)
            kept.append(message)
        turn.messages = kept
    wanted = {"user": "user", "agent": "agent", "note": "notes", "event": "notes"}
    for turn in turns:
        turn.messages = [m for m in turn.messages if wanted[m.role] in include]
    return [turn for turn in turns if turn.messages]


def _stamp(at: float | None, zone: tzinfo) -> str:
    if at is None:
        return ""
    return datetime.fromtimestamp(at, zone).strftime("%Y-%m-%d %H:%M:%S")


def _iso(at: float | None, zone: tzinfo) -> str | None:
    return None if at is None else datetime.fromtimestamp(at, zone).isoformat(timespec="seconds")


def _zone_label(zone: tzinfo) -> str:
    key = getattr(zone, "key", None)
    if key:
        return key
    name = datetime.now(zone).strftime("%Z")
    return name or "UTC"


def _engine(turn: Turn) -> str:
    return " / ".join(part for part in (turn.backend, turn.model) if part)


def _token_line(tokens: dict[str, int]) -> str:
    return ", ".join(f"{key.replace('_', ' ')} {tokens[key]:,}" for key in _TOKEN_KEYS if tokens.get(key))


_ROLE_LABELS = {"user": "User", "agent": "Agent", "note": "Note", "event": "Event"}


def _when(message: Message, zone: tzinfo) -> str:
    stamp = _stamp(message.at, zone)
    if not stamp:
        return "time unknown"
    return ("~" if message.approx else "") + stamp


def _render_markdown(turns: list[Turn], include: frozenset[str], header: dict, zone: tzinfo) -> str:
    lines = [f"# Interaction log: {header['repo']}", ""]
    lines.append(f"- branch: {header['branch']}")
    lines.append(f"- exported: {header['exported']} ({header['zone']})")
    lines.append(f"- turns: {len(turns)}, messages: {sum(len(t.messages) for t in turns)}")
    if header.get("filters"):
        lines.append(f"- filters: {header['filters']}")
    lines += ["", "Times marked ~ are the turn's, not the message's own.", ""]
    for turn in turns:
        title = _stamp(turn.started or turn.ended, zone) or "time unknown"
        bits = [title]
        if "engine" in include and _engine(turn):
            bits.append(_engine(turn))
        if "commit" in include:
            bits.append("not committed yet" if turn.pending else f"commit {turn.sha[:8]}")
        lines += ["", "## " + " · ".join(bits), ""]
        if "commit" in include and turn.subject:
            lines.append(f"Subject: {turn.subject}  ")
        if "session" in include and turn.session:
            lines.append(f"Session: `{turn.session}`  ")
        if "tokens" in include and _token_line(turn.tokens):
            lines.append(f"Tokens: {_token_line(turn.tokens)}  ")
        for message in turn.messages:
            label = _ROLE_LABELS[message.role]
            lines += ["", f"**{label}** ({_when(message, zone)}):", ""]
            if message.role in ("note", "event"):
                lines.append("> " + message.text)
            else:
                lines.append(message.text)
    return "\n".join(lines).rstrip() + "\n"


def _render_text(turns: list[Turn], include: frozenset[str], header: dict, zone: tzinfo) -> str:
    lines = [
        f"Interaction log: {header['repo']} ({header['branch']})",
        f"Exported {header['exported']} ({header['zone']}); times marked ~ are the turn's, not the message's own.",
    ]
    if header.get("filters"):
        lines.append(f"Filters: {header['filters']}")
    for turn in turns:
        bits = []
        if "commit" in include:
            bits.append("not committed yet" if turn.pending else f"commit {turn.sha[:8]}: {turn.subject}")
        if "engine" in include and _engine(turn):
            bits.append(_engine(turn))
        if "session" in include and turn.session:
            bits.append(f"session {turn.session}")
        if "tokens" in include and _token_line(turn.tokens):
            bits.append(f"tokens: {_token_line(turn.tokens)}")
        lines += ["", "=" * 72]
        if bits:
            lines.append(" | ".join(bits))
        for message in turn.messages:
            lines += ["", f"[{_when(message, zone)}] {_ROLE_LABELS[message.role].upper()}:", message.text]
    return "\n".join(lines).rstrip() + "\n"


def _turn_fields(turn: Turn, include: frozenset[str], zone: tzinfo) -> dict:
    out: dict = {"started_at": _iso(turn.started, zone), "ended_at": _iso(turn.ended, zone)}
    if "commit" in include:
        out.update({"commit": None if turn.pending else turn.sha, "subject": turn.subject, "pending": turn.pending})
    if "engine" in include:
        out.update({"backend": turn.backend, "model": turn.model})
    if "session" in include:
        out["session"] = turn.session or None
    if "tokens" in include:
        out["tokens"] = turn.tokens
    return out


def _render_json(turns: list[Turn], include: frozenset[str], header: dict, zone: tzinfo) -> str:
    payload = {
        **header,
        "include": sorted(include),
        "turns": [
            {
                **_turn_fields(turn, include, zone),
                "messages": [
                    {"role": m.role, "at": _iso(m.at, zone), "approximate_time": m.approx, "text": m.text}
                    for m in turn.messages
                ],
            }
            for turn in turns
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _render_csv(turns: list[Turn], include: frozenset[str], header: dict, zone: tzinfo) -> str:
    columns = ["time", "approximate_time", "role", "text"]
    if "commit" in include:
        columns += ["commit", "subject", "pending"]
    if "engine" in include:
        columns += ["backend", "model"]
    if "session" in include:
        columns.append("session")
    if "tokens" in include:
        columns += [f"turn_tokens_{key}" for key in _TOKEN_KEYS]
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for turn in turns:
        for m in turn.messages:
            row: list = [_iso(m.at, zone) or "", "yes" if m.approx else "no", m.role, m.text]
            if "commit" in include:
                row += ["" if turn.pending else turn.sha, turn.subject, "yes" if turn.pending else "no"]
            if "engine" in include:
                row += [turn.backend or "", turn.model or ""]
            if "session" in include:
                row.append(turn.session)
            if "tokens" in include:
                row += [turn.tokens.get(key, 0) for key in _TOKEN_KEYS]
            writer.writerow(row)
    return buffer.getvalue()


_RENDERERS = {"markdown": _render_markdown, "json": _render_json, "csv": _render_csv, "text": _render_text}
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def export_log(
    dash: Dashboard,
    stats: list[CommitStat],
    *,
    fmt: str = DEFAULT_FORMAT,
    include: frozenset[str] = DEFAULT_INCLUDE,
    zone: tzinfo = timezone.utc,
    repo_name: str = "",
    filters: str = "",
    now: datetime | None = None,
) -> tuple[str, str, str]:
    """The interactions behind *stats* as ``(body, content type, file name)``."""
    fmt = fmt if fmt in _RENDERERS else DEFAULT_FORMAT
    turns = collect_turns(stats, include)
    moment = (now or datetime.now(timezone.utc)).astimezone(zone)
    header = {
        "repo": repo_name or "repository",
        "branch": dash.branch or "HEAD",
        "exported": moment.strftime("%Y-%m-%d %H:%M:%S"),
        "zone": _zone_label(zone),
        "filters": filters,
    }
    body = _RENDERERS[fmt](turns, include, header, zone)
    stem = _UNSAFE_NAME.sub("-", f"agitrack-log-{header['repo']}-{moment.strftime('%Y%m%d-%H%M')}").strip("-")
    return body, _CONTENT_TYPES[fmt], f"{stem}.{_EXTENSIONS[fmt]}"


def export_response(dash: Dashboard, query: dict[str, list[str]], *, repo_name: str):
    """The ``/export-log`` route, shared by the live dashboard and the backtrace view.

    ``scope=filtered`` (the default) exports what the page shows: the filter bar's committer,
    backend, model, advanced conditions and date range, and the log's search. ``scope=all``
    exports the branch's whole history."""
    from agitrack.metrics.routing import Response
    from agitrack.metrics.web import _filter_stats, _text_filtered, parse_meta_filters

    def one(key: str) -> str:
        values = query.get(key) or [""]
        return values[0] or ""

    def number(key: str) -> int:
        raw = one(key)
        return int(raw) if raw.lstrip("-").isdigit() else 0

    include = parse_include(query.get("include", [None])[0])
    zone = resolve_zone(one("tz"), number("tzoff"))
    described: list[str] = []
    if one("scope") == "all":
        stats = list(dash.stats)
    else:
        author, backend, model = one("author"), one("backend"), one("model")
        meta = parse_meta_filters(query.get("meta") or [])
        frm, to = number("from"), number("to")
        stats = _filter_stats(dash, author=author, backend=backend, model=model, frm=frm, to=to, meta=meta)
        stats = _text_filtered(stats, one("q"), one("qin") or "subject")
        named = (("committer", author), ("backend", backend), ("model", model))
        described += [f"{name} {value}" for name, value in named if value]
        described += [f"{key} {op} {value}" for key, op, value in meta]
        if frm or to:
            described.append("dates " + " to ".join(_stamp(t, zone)[:10] if t else "..." for t in (frm, to)))
        if one("q"):
            described.append(f'search "{one("q")}" in {one("qin") or "subject"}')
    body, content_type, filename = export_log(
        dash,
        stats,
        fmt=one("format"),
        include=include,
        zone=zone,
        repo_name=repo_name,
        filters="; ".join(described),
    )
    return Response(
        content_type=content_type,
        body=body.encode("utf-8"),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
