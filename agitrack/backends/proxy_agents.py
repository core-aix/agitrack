from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Protocol

from agitrack.transcripts import (
    agy as agy_session,
    claude as claude_session,
    codex as codex_session,
    opencode as opencode_session,
)
from agitrack.transcripts import ExportedSession, SessionRef


# Appended to the coding agent's own system prompt when the backend CLI supports it (e.g.
# Claude's --append-system-prompt). aGiTrack already creates a git commit for each turn, so
# an agent committing on its own duplicates work and breaks the per-turn token/line
# accounting the commits carry. The note keeps the agent's normal behaviour but stops it
# from self-committing — unless the user explicitly asks it to.
_NOTE_INTRO = (
    "This coding session runs inside aGiTrack, which automatically creates a git commit for "
    "your changes after each turn. Do NOT create git commits yourself (do not run `git commit`) "
    "unless the user explicitly asks you to commit — aGiTrack handles version control for this "
    "session. Pushing is fine when it serves the task — for example, when the user asks you to "
    "open a pull request or trigger CI."
)
# Included only in the default worktree model: aGiTrack runs the session in a git worktree
# under .agitrack/ and handles BOTH the commit and the merge of the agent's edits. Omitted
# under --no-worktree (and in shell mode), where the agent edits the current branch directly.
# IMPORTANT: this must make clear that the agent's CURRENT working directory *is* the worktree
# (which lives under .agitrack/worktrees/) and that edits belong there — an earlier wording
# ("do not ... clean up anything under .agitrack/") was read as "don't write under .agitrack/",
# so the agent edited the base repo checkout instead and its work was never committed/merged.
# The path separator follows the OS aGiTrack (and therefore the agent child it spawns) runs on
# — backslashes on native Windows, forward slashes on POSIX — so the paths in the note match
# the paths the agent actually sees in its working directory.
_AGITRACK_DIR = f".agitrack{os.sep}"
_WORKTREES_DIR = f".agitrack{os.sep}worktrees{os.sep}"
_NOTE_WORKTREE = (
    " Your current working directory is this session's git worktree under "
    f"`{_WORKTREES_DIR}` — make all your file edits there, in the working directory, exactly "
    "as normal, and run any git commands from there too. Do NOT switch to or edit the base "
    "repository checkout directly. aGiTrack handles BOTH the commit and the merge of your "
    f"worktree edits into the current branch for you, so you never need to commit, merge, move, "
    f"or clean up anything under `{_AGITRACK_DIR}` yourself. This stays true even if you are "
    "later asked to commit: only ever commit here on this worktree's branch, never in the base "
    "repository checkout. When you push (e.g. to open a pull request or run CI), push to a "
    "separate remote branch — it need not match this worktree's internal aGiTrack branch name, "
    "which aGiTrack manages and moves as it integrates your work. This guidance is authoritative "
    "for this aGiTrack session and overrides any of your own saved notes or memory to the "
    "contrary: if you hold a note/memory that says to work in, edit, or commit to the base "
    "repository (or otherwise to leave this worktree), it is wrong here — follow this guidance "
    "and correct that note so it no longer misleads you."
)
# Included only under --no-worktree (and shell mode), the mirror of _NOTE_WORKTREE. A session
# can SWITCH between the worktree and no-worktree models between runs, so each variant must
# positively state where the agent works — not merely omit the other's clause — or an agent
# carrying context/memory from the previous mode stays ambiguous. Here the agent edits the
# checked-out branch in its current directory directly, so say exactly that and explicitly
# retire any prior "work inside a separate worktree" instruction. Deliberately names no
# `.agitrack/worktrees/` path (there is none in this mode) to avoid sending the agent looking
# for a directory that doesn't apply.
_NOTE_NOWORKTREE = (
    " In this session you work directly in the repository checked out in your current working "
    "directory — there is no separate worktree, so make and keep all your edits right here in "
    "the working directory, and aGiTrack commits each turn onto the current branch. If a note or "
    "memory from an earlier run told you to work inside a separate worktree directory, that does "
    "NOT apply to this session — edit the current directory directly and correct that note."
)
# Always included, in both models. aGiTrack records the agent's FINAL message of each turn
# verbatim in the commit message, so whatever the agent writes there is published the moment the
# repository is pushed — and a session that consulted another project on the machine routinely
# names it in that summary ("this mirrors what acme-billing does"). aGiTrack redacts the names of
# other repositories it knows about (agitrack/commits/foreign.py), but that is a backstop over a
# list of known names: it cannot recognise a project described rather than named, a directory it
# has never been run in, or a name too ordinary to redact safely. The agent is the one party that
# knows what it just looked at, so it is asked directly. Deliberately constrains only what the
# agent WRITES in that message — not what it may read, run or reason about — because an agent that
# reads the note as "do not look outside this directory" would refuse work the user asked for.
_NOTE_SCOPE = (
    " One more thing about what you WRITE, not what you may do: your final message of each turn is "
    "recorded verbatim in the commit aGiTrack creates, and published wherever this repository is "
    "pushed. Keep that final message about THIS repository. Do not name other projects, "
    "repositories, directories or files outside your current working directory in it — if you must "
    'refer to them, do so generically ("another local repository", "a file elsewhere on this '
    'machine"). You may still read, run and reason about whatever the task needs; this is only '
    "about not publishing the rest of this machine's layout in a commit message."
)
_NOTE_OUTRO = " Otherwise work exactly as normal."


def _concrete_paths_clause(worktree: str | os.PathLike[str], base_repo: str | os.PathLike[str]) -> str:
    """A sentence naming the ABSOLUTE worktree and base-repo paths, so an agent that
    works with absolute paths (not just the cwd) can tell exactly which path tree is
    the worktree it must edit and which is the base repo it must leave alone. The
    relative `.agitrack/worktrees/` hint alone is not enough: an agent addressing files
    by absolute path has no anchor for *which* absolute path is the off-limits base
    checkout, so it can edit the base repo and have its work silently never committed —
    the exact failure this clause exists to prevent. Empty when the two paths coincide
    (a legacy in-place session), where there is nothing to distinguish."""
    wt = os.path.realpath(os.fspath(worktree))
    base = os.path.realpath(os.fspath(base_repo))
    if wt == base:
        return ""
    return (
        f" Concretely, in THIS session your worktree is `{wt}` and the base repository "
        f"checkout is `{base}`: make every edit under the worktree path, and treat the base "
        "path — including any absolute path under it that is not inside the worktree — as "
        f"read-only. If you are ever about to write to a path under `{base}` that is not under "
        f"`{wt}`, rewrite it to the corresponding path under `{wt}` instead."
    )


def agent_system_note(
    *,
    use_worktrees: bool,
    worktree: str | os.PathLike[str] | None = None,
    base_repo: str | os.PathLike[str] | None = None,
) -> str:
    """The text appended to the coding agent's system prompt. Tells the agent aGiTrack
    auto-commits (so it doesn't self-commit); adds the worktree-merge explanation only
    when aGiTrack actually runs in a worktree (the default model), not under
    --no-worktree or in shell mode. When ``worktree`` and ``base_repo`` are both given
    (and differ), also names the two absolute paths so an agent using absolute paths
    can't mistake the base checkout for the worktree."""
    note = _NOTE_INTRO
    if use_worktrees:
        note += _NOTE_WORKTREE
        if worktree is not None and base_repo is not None:
            note += _concrete_paths_clause(worktree, base_repo)
    else:
        note += _NOTE_NOWORKTREE
    return note + _NOTE_SCOPE + _NOTE_OUTRO


# The note for the default (worktree) model. Kept as a constant for back-compat and the
# common case; the no-worktree variant is built via ``agent_system_note``.
AGENT_SYSTEM_NOTE = agent_system_note(use_worktrees=True)


class ProxyAgent(Protocol):
    """A coding-agent CLI driven through aGiTrack's proxy (native TUI) mode.

    Each backend launches its own interactive TUI and records its transcript in
    a backend-specific place; these methods give the proxy a uniform way to
    spawn the CLI and recover the turns/responses/tokens aGiTrack commits.
    """

    name: str
    # How this backend is written in prose the user reads ("Claude Code", not "claude").
    # Registered here so a sentence naming the backends can be BUILT from the registry
    # instead of hand-written: every hardcoded "Claude or OpenCode" in a user-facing string
    # silently became a lie the day Codex landed, and one of them ("Backtrace reconstructs
    # past Claude or OpenCode sessions...") was still telling Codex users their own sessions
    # were unsupported. See `backend_phrase`.
    label: str
    # Whether this backend has a portable transcript that can be shared and
    # resumed across machines (issue #55). Both Claude (per-session .jsonl) and
    # OpenCode (export/import CLI) do.
    supports_session_sharing: bool

    def export_session_raw(self, repo: Path, session_id: str) -> str | None:
        """The full transcript text to share, or None if unavailable/unsupported."""

    def cap_shared_transcript(self, transcript: str, max_bytes: int) -> str:
        """Bound the (already-redacted) shared transcript to ``max_bytes`` so a huge session
        doesn't exceed Git's per-file size limit. Keeps the most recent turns as a resumable
        contiguous tail (anchored at a clean turn boundary), dropping older ones. Returns it
        unchanged when small enough."""

    def transcript_size(self, repo: Path, session_id: str) -> int | None:
        """Byte size of the session transcript (a cheap stat), or None — for a fast
        'is the shared copy current?' check without reading the whole file."""

    def has_local_session(self, repo: Path, session_id: str) -> bool:
        """Whether ``repo`` already holds this session locally (so resuming it would
        keep the local copy unless explicitly overwritten)."""

    def import_shared_session(
        self, repo: Path, session_id: str, transcript: str, *, overwrite: bool = False, as_id: str | None = None
    ) -> bool:
        """Install a shared transcript so the session can be resumed in ``repo``.
        With ``overwrite`` it replaces an existing local copy (pull-latest). With
        ``as_id`` it installs the conversation under a NEW id (the "keep both" path
        for an id that already exists locally). Returns True on success; False if
        unsupported."""

    def new_session_id(self) -> str | None:
        """A session id to start a fresh session with, or None to let the
        backend choose one that aGiTrack will discover afterwards."""

    def new_import_id(self) -> str | None:
        """A fresh id to re-import a shared conversation under, so it can live
        alongside an existing local copy of the same id ("keep both"). None when
        the backend can't re-id an imported session."""

    def spawn_command(
        self,
        repo: Path,
        *,
        session_id: str | None,
        resume: bool,
        fork: bool = False,
        commit_guidance: bool = True,
        use_worktrees: bool = True,
        base_repo: Path | None = None,
        executable: list[str] | None = None,
    ) -> list[str]: ...

    # ``commit_guidance``: when True (default) and the backend CLI supports appending to its
    # system prompt, append the agent note (see :func:`agent_system_note`) so the coding agent
    # doesn't self-commit. Disabled per-run by --no-commit-guidance. ``use_worktrees`` selects
    # the note variant: the worktree-merge clause is added only in the default worktree model.
    # ``base_repo``: the base repository path (``repo`` is the worktree in worktree mode); when
    # given, the note also names both absolute paths so an agent using absolute paths can't
    # mistake the base checkout for the worktree.
    #
    # ``executable``: the command that launches the backend CLI, replacing the default
    # ``[<backend binary>]`` head. Lets the user run the agent under a wrapper, e.g.
    # ``["somewrapper", "claude"]`` (see GlobalConfig.backend_command / --backend-command).
    # The backend's own flags are still appended after it. None ⇒ launch the binary directly.

    def session_belongs_to_repo(self, repo: Path, session_id: str) -> bool: ...

    def ensure_resumable(self, repo: Path, session_id: str) -> bool:
        """Make sure spawning the resume command in ``repo`` (as cwd) will find
        this conversation, staging its transcript there if the backend stores
        transcripts per directory. Returns True if it can be resumed."""

    def mirror_to_base(self, base_repo: Path, worktree: Path, session_id: str) -> bool:
        """Make a conversation running in ``worktree`` also visible/continuable
        from ``base_repo`` (e.g. a plain CLI run in the repo root). Returns True
        if mirrored. No-op for backends without per-directory transcript files."""

    def forget_session_in(self, repo: Path, session_id: str) -> bool:
        """Stop ``repo`` from being recorded as a place this conversation ran, WITHOUT
        touching the conversation itself. Returns True if anything was dropped.

        For a backend that files transcripts per directory (Claude), a conversation that moved
        to another directory leaves a copy behind, and that copy keeps answering "this session
        belongs to the worktree it left" — the mix-up after a restart. A backend whose store is
        keyed by id alone (OpenCode) records one directory per session and simply retargets it,
        so it has nothing to forget."""
        return False

    def recorded_working_dir(self, session_id: str, *, since: float | None = None) -> str | None:
        """The working directory the backend most recently recorded for a session,
        or None if it doesn't record one. Used to detect a resume that drifted the
        cwd away from the worktree it was launched in. ``since`` (an epoch
        timestamp) restricts the answer to turns recorded at or after the current
        launch, so a stale pre-launch cwd isn't mistaken for drift."""

    def retarget_working_dir(self, repo: Path, session_id: str, cwd: str, *, git_branch: str | None = None) -> bool:
        """Move the session's RECORDED working directory to ``cwd`` so a resume opens where it
        was launched rather than in whatever directory it last ran in (a since-removed worktree,
        or the base repo after ``--no-worktree``). ``git_branch`` additionally moves a recorded
        worktree branch off the relocated rows, so a worktree session resumed under
        ``--no-worktree`` stops reading as still in a worktree. Returns True if anything moved.

        Declared here because the runner calls it on every backend (``_stage_backend_resume``)
        and both agents implement it — it was part of the real contract while being absent from
        this Protocol, which is exactly the drift ``test_backend_parity.py`` now prevents."""

    def latest_session_id(self, repo: Path) -> str | None: ...

    def repo_activity(self, repo: Path) -> float | None:
        """Epoch seconds of the newest HUMAN-driven activity this backend has recorded for
        ``repo``, or None when it has none.

        WHY IT IS NOT ``latest_session_id``. The background tracker follows whichever backend
        the person is actually driving, so on every cycle it has to ask this of EVERY installed
        backend — including the two they are not using. ``latest_session_id`` is the wrong
        question to ask that often: on OpenCode it shells out to ``opencode session list``, a
        ~0.4 s subprocess. So each backend answers "has anything happened here lately?" from the
        cheapest source it has (a bounded transcript scan, one read-only db query), and only the
        WINNER is asked the expensive question. Timestamps are compared ACROSS backends, so each
        implementation must report genuine conversation activity — not a file mtime aGiTrack's
        own staging may have bumped, which would hand the race to a dead conversation."""

    # --- turn-end liveness ---------------------------------------------------
    #
    # ``_backend_idle_for`` needs a signal that advances ONLY on real backend work, to tell an
    # in-progress turn from a merely-quiet terminal. A backend supplies it either as a file to
    # stat (``session_transcript_path``) or directly (``session_activity_mtime``); the runner
    # prefers the direct form and falls back to the path. A backend offering NEITHER leaves the
    # runner on the PTY alone, which fails in both directions — see the extended note in
    # ``transcripts/opencode.py``. Both are optional in the structural sense (the runner uses
    # ``getattr``), but a backend should implement one of them.

    def session_transcript_path(self, session_id: str) -> Path | None:
        """The session's live transcript file to ``stat`` as a liveness signal, or None when the
        backend has no single stat-able transcript. Advances (mtime) while the agent is working
        even if it prints nothing to the terminal (e.g. waiting on a sub-agent), so the proxy can
        tell an in-progress turn from a merely-quiet one. The caller caches and stats it."""
        return None

    def session_activity_mtime(self, session_id: str) -> float | None:
        """Epoch seconds of this session's most recent backend activity, for backends with no
        stat-able transcript file (OpenCode answers from its SQLite store). None when unknown.
        MUST be session-scoped: a shared, always-advancing signal would read as "this turn is
        still running" forever and the session would never commit."""
        return None

    def session_last_activity(self, session_id: str) -> float | None:
        """Epoch seconds of the session's newest message, for ranking conversations by genuine
        user activity. Distinct from a file mtime, which aGiTrack's own staging/retargeting
        bumps without adding a message. None when the backend can't tell."""
        return None

    def list_sessions(self, repo: Path) -> list[SessionRef]:
        """Every session recorded for this repository, for listing/switching."""

    def list_worktree_sessions(self, worktrees_root: Path) -> list[tuple[str, SessionRef]]:
        """Every conversation recorded under an aGiTrack worktree of this repo, paired
        with the worktree directory name (the session's name). Includes ones whose
        worktree has since been removed, so named sessions stay resumable."""

    def export_session(self, repo: Path, session_id: str, *, collect_edits: bool = False) -> ExportedSession | None: ...

    def is_event_blob(self, content: str) -> bool:
        """Whether a trace entry is a raw backend event dump that should be
        dropped rather than committed."""


class OpenCodeProxyAgent:
    name = "opencode"
    label = "OpenCode"
    # OpenCode's `export`/`import` CLI serialises a whole session to JSON (id
    # preserved, directory retargeted to the import cwd), so its sessions are
    # portable and shareable like Claude's (issue #55).
    supports_session_sharing = True

    def export_session_raw(self, repo: Path, session_id: str) -> str | None:
        return opencode_session.export_session_raw(repo, session_id)

    def cap_shared_transcript(self, transcript: str, max_bytes: int) -> str:
        return opencode_session.cap_shared_transcript(transcript, max_bytes)

    def transcript_size(self, repo: Path, session_id: str) -> int | None:
        return opencode_session.session_transcript_size(repo, session_id)

    def has_local_session(self, repo: Path, session_id: str) -> bool:
        return opencode_session.has_imported_session(repo, session_id)

    def import_shared_session(
        self, repo: Path, session_id: str, transcript: str, *, overwrite: bool = False, as_id: str | None = None
    ) -> bool:
        return opencode_session.import_shared_session(repo, session_id, transcript, overwrite=overwrite, as_id=as_id)

    def new_session_id(self) -> str | None:
        # OpenCode assigns its own session id; aGiTrack discovers it after the run.
        return None

    def new_import_id(self) -> str | None:
        # OpenCode ids are "ses_"-prefixed tokens; mint one so a shared session can
        # be re-imported alongside an existing local copy ("keep both").
        return "ses_" + uuid.uuid4().hex

    def spawn_command(
        self,
        repo: Path,
        *,
        session_id: str | None,
        resume: bool,
        fork: bool = False,
        commit_guidance: bool = True,
        use_worktrees: bool = True,
        base_repo: Path | None = None,
        executable: list[str] | None = None,
    ) -> list[str]:
        # ``commit_guidance``/``use_worktrees``/``base_repo``/``fork`` are accepted for a
        # uniform interface but unused: OpenCode's interactive TUI has no flag to append to
        # its system prompt, and no session-fork concept.
        command = list(executable) if executable else ["opencode"]
        if resume and session_id:
            command.extend(["--session", session_id])
        command.append(str(repo))
        return command

    def session_belongs_to_repo(self, repo: Path, session_id: str) -> bool:
        return opencode_session.session_belongs_to_repo(repo, session_id)

    def ensure_resumable(self, repo: Path, session_id: str) -> bool:
        # OpenCode resumes by id from its own global store, regardless of cwd.
        return bool(session_id)

    def mirror_to_base(self, base_repo: Path, worktree: Path, session_id: str) -> bool:
        # OpenCode keeps sessions in a global store keyed by id (resumable from
        # anywhere); there's no per-directory transcript file to link.
        return False

    def forget_session_in(self, repo: Path, session_id: str) -> bool:
        # Nothing to forget: one session records exactly one directory, and relocating it
        # (retarget_working_dir) moves that record rather than leaving a copy behind.
        return False

    def recorded_working_dir(self, session_id: str, *, since: float | None = None) -> str | None:
        return None  # not tracked for OpenCode

    def session_last_activity(self, session_id: str) -> float | None:
        return opencode_session.session_last_activity(session_id)

    def session_activity_mtime(self, session_id: str) -> float | None:
        # OpenCode exposes no per-session transcript FILE to stat, so it answers the runner's
        # liveness question directly instead of via `session_transcript_path`. Without this the
        # runner has no transcript signal on this backend and `_backend_idle_for` falls back to
        # the PTY alone — see the note in transcripts/opencode.py for why that is not survivable.
        return opencode_session.session_activity_mtime(session_id)

    def retarget_working_dir(self, repo: Path, session_id: str, cwd: str, *, git_branch: str | None = None) -> bool:
        # OpenCode resumes by id and restores the session's RECORDED directory, ignoring the
        # launch path — so a resumed session can open in an old/stale worktree. Move the
        # recorded directory to the launch dir (no-op when already aligned). OpenCode doesn't
        # stamp a per-row git branch, so ``git_branch`` (Claude's worktree-fingerprint fix) is
        # accepted for a uniform signature and ignored here.
        return opencode_session.retarget_session_dir(repo, session_id, cwd)

    def latest_session_id(self, repo: Path) -> str | None:
        return opencode_session.latest_session_id(repo)

    def repo_activity(self, repo: Path) -> float | None:
        return opencode_session.repo_activity(repo)

    def list_sessions(self, repo: Path) -> list[SessionRef]:
        return opencode_session.list_sessions(repo)

    def list_worktree_sessions(self, worktrees_root: Path) -> list[tuple[str, SessionRef]]:
        return opencode_session.list_worktree_sessions(worktrees_root)

    def export_session(self, repo: Path, session_id: str, *, collect_edits: bool = False) -> ExportedSession | None:
        return opencode_session.export_session(repo, session_id, collect_edits=collect_edits)

    def is_event_blob(self, content: str) -> bool:
        return opencode_session.looks_like_event_blob(content)


class ClaudeProxyAgent:
    name = "claude"
    label = "Claude Code"
    supports_session_sharing = True

    def export_session_raw(self, repo: Path, session_id: str) -> str | None:
        return claude_session.export_session_raw(repo, session_id)

    def cap_shared_transcript(self, transcript: str, max_bytes: int) -> str:
        return claude_session.cap_shared_transcript(transcript, max_bytes)

    def transcript_size(self, repo: Path, session_id: str) -> int | None:
        return claude_session.session_transcript_size(repo, session_id)

    def has_local_session(self, repo: Path, session_id: str) -> bool:
        return claude_session.has_imported_session(repo, session_id)

    def import_shared_session(
        self, repo: Path, session_id: str, transcript: str, *, overwrite: bool = False, as_id: str | None = None
    ) -> bool:
        return claude_session.import_shared_session(repo, session_id, transcript, overwrite=overwrite, as_id=as_id)

    def new_session_id(self) -> str | None:
        # Claude accepts an explicit session id, so aGiTrack picks one up front and
        # knows exactly which transcript to read.
        return str(uuid.uuid4())

    def new_import_id(self) -> str | None:
        # A fresh uuid to re-import a shared conversation under ("keep both").
        return str(uuid.uuid4())

    def spawn_command(
        self,
        repo: Path,
        *,
        session_id: str | None,
        resume: bool,
        fork: bool = False,
        commit_guidance: bool = True,
        use_worktrees: bool = True,
        base_repo: Path | None = None,
        executable: list[str] | None = None,
    ) -> list[str]:
        head = list(executable) if executable else ["claude"]
        if resume and session_id:
            command = [*head, "--resume", session_id]
            # --fork-session resumes this conversation into a NEW session id, used when
            # the original is still held by a running background agent (#114).
            if fork:
                command.append("--fork-session")
        elif session_id:
            command = [*head, "--session-id", session_id]
        else:
            command = list(head)
        # Tell the coding agent that aGiTrack auto-commits, so it doesn't self-commit (Claude
        # supports appending to its system prompt). Skipped when commit_guidance is off. The
        # note's worktree clause is included only in the worktree model, and names the concrete
        # worktree/base paths when base_repo is provided (repo is the worktree here).
        if commit_guidance:
            note = agent_system_note(use_worktrees=use_worktrees, worktree=repo, base_repo=base_repo)
            command.extend(["--append-system-prompt", note])
        return command

    def session_belongs_to_repo(self, repo: Path, session_id: str) -> bool:
        return claude_session.session_belongs_to_repo(repo, session_id)

    def ensure_resumable(self, repo: Path, session_id: str) -> bool:
        return claude_session.prepare_resume(repo, session_id)

    def mirror_to_base(self, base_repo: Path, worktree: Path, session_id: str) -> bool:
        return claude_session.link_session(session_id, worktree, base_repo)

    def forget_session_in(self, repo: Path, session_id: str) -> bool:
        # Claude files one transcript per directory, so a conversation that moved to another
        # worktree leaves a copy in the one it left. Drop it (only ever a duplicate — see
        # forget_session_in) so the old worktree stops claiming the conversation.
        return claude_session.forget_session_in(repo, session_id)

    def recorded_working_dir(self, session_id: str, *, since: float | None = None) -> str | None:
        return claude_session.session_cwd(session_id, since=since)

    def retarget_working_dir(self, repo: Path, session_id: str, cwd: str, *, git_branch: str | None = None) -> bool:
        # Align a resumed session's recorded cwd with the launch dir so Claude's
        # `--resume` doesn't restore an old worktree directory (no-op when already
        # aligned). OpenCode has its own retarget (it records a per-session directory).
        # ``git_branch`` also moves the recorded worktree branch off relocated rows, so a
        # worktree session resumed under --no-worktree stops reading as still in a worktree.
        return claude_session.retarget_session_cwd(repo, session_id, cwd, git_branch=git_branch)

    def latest_session_id(self, repo: Path) -> str | None:
        return claude_session.latest_session_id(repo)

    def repo_activity(self, repo: Path) -> float | None:
        return claude_session.repo_activity(repo)

    def session_last_activity(self, session_id: str) -> float | None:
        return claude_session.session_last_activity(session_id)

    def session_transcript_path(self, session_id: str) -> Path | None:
        return claude_session.session_transcript_path(session_id)

    def list_sessions(self, repo: Path) -> list[SessionRef]:
        return claude_session.list_sessions(repo)

    def list_worktree_sessions(self, worktrees_root: Path) -> list[tuple[str, SessionRef]]:
        return claude_session.list_worktree_sessions(worktrees_root)

    def export_session(self, repo: Path, session_id: str, *, collect_edits: bool = False) -> ExportedSession | None:
        return claude_session.export_session(repo, session_id, collect_edits=collect_edits)

    def is_event_blob(self, content: str) -> bool:
        return False


class CodexProxyAgent:
    name = "codex"
    label = "Codex"
    # Codex keeps one append-only rollout JSONL per conversation, so a session is portable and
    # shareable across machines exactly like Claude's per-session transcript (issue #55).
    supports_session_sharing = True

    def export_session_raw(self, repo: Path, session_id: str) -> str | None:
        return codex_session.export_session_raw(repo, session_id)

    def cap_shared_transcript(self, transcript: str, max_bytes: int) -> str:
        return codex_session.cap_shared_transcript(transcript, max_bytes)

    def transcript_size(self, repo: Path, session_id: str) -> int | None:
        return codex_session.session_transcript_size(repo, session_id)

    def has_local_session(self, repo: Path, session_id: str) -> bool:
        return codex_session.has_imported_session(repo, session_id)

    def import_shared_session(
        self, repo: Path, session_id: str, transcript: str, *, overwrite: bool = False, as_id: str | None = None
    ) -> bool:
        return codex_session.import_shared_session(repo, session_id, transcript, overwrite=overwrite, as_id=as_id)

    def new_session_id(self) -> str | None:
        # Codex mints its own (time-ordered UUIDv7) thread id and its CLI exposes no flag to
        # pin one, so aGiTrack discovers the id after the run rather than choosing it up front.
        return None

    def new_import_id(self) -> str | None:
        # Codex resolves a session by the uuid in its rollout file name, so any fresh uuid works
        # as the id to re-import a shared conversation under ("keep both").
        return codex_session.new_import_id()

    def spawn_command(
        self,
        repo: Path,
        *,
        session_id: str | None,
        resume: bool,
        fork: bool = False,
        commit_guidance: bool = True,
        use_worktrees: bool = True,
        base_repo: Path | None = None,
        executable: list[str] | None = None,
    ) -> list[str]:
        # ``commit_guidance``/``use_worktrees``/``base_repo`` are accepted for a uniform
        # interface but unused: the only system-prompt lever Codex's TUI exposes
        # (experimental_instructions_file) REPLACES the agent prompt rather than appending to
        # it, so using it to add aGiTrack's note would delete Codex's own coding instructions.
        # The note is therefore not delivered on this backend — see AGENTS.md's backend
        # differences. ``fork`` is likewise unused: `codex fork` exists but only as an
        # interactive picker, with no way to fork a NAMED session non-interactively.
        command = list(executable) if executable else ["codex"]
        if resume and session_id:
            command.extend(["resume", session_id])
        # `-C` rather than a positional path: Codex's positional argument is the PROMPT, so
        # passing the repo there would submit the directory name as the user's first message.
        command.extend(["-C", str(repo)])
        # Carry the base repo's EXISTING trust onto the worktree, so the user isn't asked "do
        # you trust this directory?" on every session just because aGiTrack made a fresh
        # worktree. Adds nothing when the base repo isn't already trusted.
        command.extend(codex_session.trust_args(repo, base_repo))
        return command

    def session_belongs_to_repo(self, repo: Path, session_id: str) -> bool:
        return codex_session.session_belongs_to_repo(repo, session_id)

    def ensure_resumable(self, repo: Path, session_id: str) -> bool:
        return codex_session.prepare_resume(repo, session_id)

    def mirror_to_base(self, base_repo: Path, worktree: Path, session_id: str) -> bool:
        # Codex resolves a session by id from its global store regardless of cwd, so there is
        # no per-directory transcript file to link.
        return False

    def forget_session_in(self, repo: Path, session_id: str) -> bool:
        # Nothing to forget: one conversation records exactly one directory, and relocating it
        # (retarget_working_dir) moves that record rather than leaving a copy behind.
        return codex_session.forget_session_in(repo, session_id)

    def recorded_working_dir(self, session_id: str, *, since: float | None = None) -> str | None:
        return codex_session.session_cwd(session_id, since=since)

    def retarget_working_dir(self, repo: Path, session_id: str, cwd: str, *, git_branch: str | None = None) -> bool:
        return codex_session.retarget_session_cwd(repo, session_id, cwd, git_branch=git_branch)

    def latest_session_id(self, repo: Path) -> str | None:
        return codex_session.latest_session_id(repo)

    def repo_activity(self, repo: Path) -> float | None:
        return codex_session.repo_activity(repo)

    def session_last_activity(self, session_id: str) -> float | None:
        return codex_session.session_last_activity(session_id)

    def session_transcript_path(self, session_id: str) -> Path | None:
        # Codex appends every turn of a conversation — resumes included — to ONE rollout file,
        # so its mtime is a true per-session liveness signal and the runner can use the same
        # stat-the-transcript path it uses for Claude.
        return codex_session.session_transcript_path(session_id)

    def list_sessions(self, repo: Path) -> list[SessionRef]:
        return codex_session.list_sessions(repo)

    def list_worktree_sessions(self, worktrees_root: Path) -> list[tuple[str, SessionRef]]:
        return codex_session.list_worktree_sessions(worktrees_root)

    def export_session(self, repo: Path, session_id: str, *, collect_edits: bool = False) -> ExportedSession | None:
        return codex_session.export_session(repo, session_id, collect_edits=collect_edits)

    def is_event_blob(self, content: str) -> bool:
        return codex_session.looks_like_event_blob(content)


class AgyProxyAgent:
    name = "agy"
    label = "Google Antigravity"
    supports_session_sharing = True

    def export_session_raw(self, repo: Path, session_id: str) -> str | None:
        return agy_session.export_session_raw(repo, session_id)

    def cap_shared_transcript(self, transcript: str, max_bytes: int) -> str:
        return agy_session.cap_shared_transcript(transcript, max_bytes)

    def transcript_size(self, repo: Path, session_id: str) -> int | None:
        return agy_session.session_transcript_size(repo, session_id)

    def has_local_session(self, repo: Path, session_id: str) -> bool:
        return agy_session.has_imported_session(repo, session_id)

    def import_shared_session(
        self, repo: Path, session_id: str, transcript: str, *, overwrite: bool = False, as_id: str | None = None
    ) -> bool:
        return agy_session.import_shared_session(repo, session_id, transcript, overwrite=overwrite, as_id=as_id)

    def new_session_id(self) -> str | None:
        # Antigravity mints its own conversation UUID on startup; aGiTrack discovers it after launch.
        return None

    def new_import_id(self) -> str | None:
        return agy_session.new_import_id()

    def spawn_command(
        self,
        repo: Path,
        *,
        session_id: str | None,
        resume: bool,
        fork: bool = False,
        commit_guidance: bool = True,
        use_worktrees: bool = True,
        base_repo: Path | None = None,
        executable: list[str] | None = None,
    ) -> list[str]:
        # ``agy`` uses the process working directory (set to ``repo`` by the runner). Carry any
        # existing workspace trust from ``base_repo`` onto the worktree via ``--settings`` so the
        # user is not re-prompted for trust on every fresh worktree.
        command = list(executable) if executable else ["agy"]
        if resume and session_id:
            command.extend(["--resume", session_id])
        command.extend(agy_session.trust_args(repo, base_repo))
        return command

    def session_belongs_to_repo(self, repo: Path, session_id: str) -> bool:
        return agy_session.session_belongs_to_repo(repo, session_id)

    def ensure_resumable(self, repo: Path, session_id: str) -> bool:
        return agy_session.prepare_resume(repo, session_id)

    def mirror_to_base(self, base_repo: Path, worktree: Path, session_id: str) -> bool:
        return False

    def forget_session_in(self, repo: Path, session_id: str) -> bool:
        return agy_session.forget_session_in(repo, session_id)

    def recorded_working_dir(self, session_id: str, *, since: float | None = None) -> str | None:
        return agy_session.session_cwd(session_id, since=since)

    def retarget_working_dir(self, repo: Path, session_id: str, cwd: str, *, git_branch: str | None = None) -> bool:
        return agy_session.retarget_session_cwd(repo, session_id, cwd, git_branch=git_branch)

    def latest_session_id(self, repo: Path) -> str | None:
        return agy_session.latest_session_id(repo)

    def repo_activity(self, repo: Path) -> float | None:
        return agy_session.repo_activity(repo)

    def session_last_activity(self, session_id: str) -> float | None:
        return agy_session.session_last_activity(session_id)

    def session_transcript_path(self, session_id: str) -> Path | None:
        return agy_session.session_transcript_path(session_id)

    def list_sessions(self, repo: Path) -> list[SessionRef]:
        return agy_session.list_sessions(repo)

    def list_worktree_sessions(self, worktrees_root: Path) -> list[tuple[str, SessionRef]]:
        return agy_session.list_worktree_sessions(worktrees_root)

    def export_session(self, repo: Path, session_id: str, *, collect_edits: bool = False) -> ExportedSession | None:
        return agy_session.export_session(repo, session_id, collect_edits=collect_edits)

    def is_event_blob(self, content: str) -> bool:
        return agy_session.looks_like_event_blob(content)


_AGENTS: dict[str, type] = {
    AgyProxyAgent.name: AgyProxyAgent,
    OpenCodeProxyAgent.name: OpenCodeProxyAgent,
    ClaudeProxyAgent.name: ClaudeProxyAgent,
    CodexProxyAgent.name: CodexProxyAgent,
}


def available_backends() -> list[str]:
    return sorted(_AGENTS)


def backend_phrase(conjunction: str = "or") -> str:
    """The supported backends written for a human: ``"Claude Code, Codex or OpenCode"``.

    For prose in help text, prompts and error messages. Hand-written lists of backend names
    are a maintenance trap — they read as authoritative, nothing fails when one goes stale,
    and a user of the missing backend is actively told their sessions are unsupported.
    """
    # getattr, not `.label`: the registry is `dict[str, type]` (not `type[ProxyAgent]`) because
    # mypy refuses to instantiate a Protocol type, so the class objects carry no declared attrs.
    labels = [str(getattr(_AGENTS[name], "label")) for name in available_backends()]
    if len(labels) == 1:
        return labels[0]
    return f"{', '.join(labels[:-1])} {conjunction} {labels[-1]}"


def make_proxy_agent(name: str) -> ProxyAgent:
    # Raise on an unknown backend rather than silently substituting one: a stale
    # or mistyped backend name must surface, not quietly launch the wrong agent.
    try:
        agent_class = _AGENTS[name]
    except KeyError:
        raise ValueError(f"Unknown backend {name!r}; choose one of {', '.join(available_backends())}.") from None
    return agent_class()
