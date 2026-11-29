"""Confine the agent's filesystem writes to its session worktree.

aGiTrack runs each backend agent with its working directory set to a git worktree,
but nothing stops the agent from writing elsewhere through absolute paths — in
particular into the base repository that contains the worktree, which silently
bypasses aGiTrack's change tracking and worktree isolation.

Two enforcement mechanisms are supported:

* **macOS** — wrap the backend in ``sandbox-exec`` with a profile that allows
  everything except writing inside the base repo's working tree, re-allowing only
  the repo's ``.git`` (so the worktree can still commit) and the session worktree
  itself.
* **Linux** — wrap the backend in ``bubblewrap`` (``bwrap``): mirror the whole
  host filesystem read-write, re-bind the base repo read-only, then re-bind the
  repo's ``.git`` and *this* session's worktree read-write on top (later binds
  win). Bubblewrap needs unprivileged user namespaces; on hosts where those are
  blocked (e.g. Ubuntu's ``kernel.apparmor_restrict_unprivileged_userns``) the
  runtime probe in :func:`_bwrap_works` fails and confinement reports itself
  unavailable rather than breaking the agent.

In both cases the agent can still *read* base files, so it keeps full context.

Confinement targets the **base repo** only. It must never get in the way of the
backend coding agent updating *itself* — Claude Code and OpenCode both self-update
in place by rewriting their own install/state directories (e.g. ``claude`` stages a
download under ``~/.claude/downloads`` and swaps the launcher in ``~/.local/bin``;
``opencode`` replaces its binary under ``~/.opencode``). Those trees normally sit in
``$HOME`` outside the repo, but the sandbox carves them out **explicitly** anyway
(see :func:`agent_writable_dirs`) so an update keeps working even when an agent is
installed under the repo or reached through a symlink the deny rule would otherwise
cover — and so the intent ("the agent's own toolchain is never part of what we
confine") is recorded rather than relying on the base-repo deny happening to miss it.

Where no working sandbox is available, :func:`wrap_command` returns the command
unchanged and the caller falls back to warning when the base working tree is
touched.
"""

from __future__ import annotations

import functools
import os
from agitrack.env import getenv_compat
import shutil
import subprocess
import sys

_DISABLE_VALUES = {"0", "off", "false", "no"}


def is_enabled() -> bool:
    """Whether worktree confinement is requested (the ``AGITRACK_SANDBOX`` env var
    overrides everything; default on)."""
    value = (getenv_compat("SANDBOX") or "").strip().lower()
    if value in _DISABLE_VALUES:
        return False
    return True


# ----------------------------------------------------------------------------
# Mechanism detection
# ----------------------------------------------------------------------------


def _have_sandbox_exec() -> bool:
    """macOS ``sandbox-exec`` is present."""
    return sys.platform == "darwin" and shutil.which("sandbox-exec") is not None


@functools.cache
def _bwrap_works() -> bool:
    """Whether ``bwrap`` is installed *and* can actually create a sandbox here.

    Presence of the binary is not enough: bubblewrap needs unprivileged user
    namespaces, which several hardened kernels (notably Ubuntu 24.04 with
    ``kernel.apparmor_restrict_unprivileged_userns=1``) deny. We run a cheap
    no-op sandbox once and cache the result, so a blocked host degrades to the
    warn-on-base-edit fallback instead of failing every backend launch.
    """
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return False
    true_bin = shutil.which("true") or "/bin/true"
    try:
        result = subprocess.run(
            [bwrap, "--dev-bind", "/", "/", "--", true_bin],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _have_bwrap() -> bool:
    """Linux ``bubblewrap`` is present and usable."""
    return sys.platform.startswith("linux") and _bwrap_works()


def is_available() -> bool:
    """Whether this platform can enforce confinement right now."""
    return _have_sandbox_exec() or _have_bwrap()


# ----------------------------------------------------------------------------
# Backend agent self-update carve-out
# ----------------------------------------------------------------------------


# The coding-agent CLIs aGiTrack drives. Their self-update writes land under a small
# set of well-known per-user trees, plus wherever the executable itself resolves
# (covers npm-global / Homebrew / custom prefixes the static list can't predict).
def _backend_exes() -> tuple[str, ...]:
    """The backend CLI executables, from the backend registry — not a hand-written tuple,
    which silently omits a newly added agent and denies it its self-update carve-out."""
    from agitrack.backends.proxy_agents import available_backends
    from agitrack.backends.setup import _executable

    return tuple(_executable(name) for name in available_backends())


def _xdg_dir(var: str, *default: str) -> str:
    home = os.path.expanduser("~")
    return os.environ.get(var) or os.path.join(home, *default)


def agent_writable_dirs() -> list[str]:
    """Directories a backend coding agent writes to when it updates itself in place.

    Returned paths are realpath-resolved (so a symlinked ``~/.claude`` matches the
    real path the kernel checks writes against) and de-duplicated. The sandbox keeps
    these writable so a backend self-update is never blocked by worktree confinement.
    Covers Claude Code, Codex and OpenCode across native, npm-global, and Homebrew installs:
    the static XDG/HOME roots they use, plus the resolved location of each CLI on PATH.
    """
    home = os.path.expanduser("~")
    data = _xdg_dir("XDG_DATA_HOME", ".local", "share")
    state = _xdg_dir("XDG_STATE_HOME", ".local", "state")
    config = _xdg_dir("XDG_CONFIG_HOME", ".config")
    cache = _xdg_dir("XDG_CACHE_HOME", ".cache")

    candidates = [
        os.path.join(home, ".local", "bin"),  # native launcher symlink (claude)
        os.path.join(home, ".claude"),  # claude config + ~/.claude/downloads staging
        os.path.join(home, ".opencode"),  # opencode install root (bin + node_modules)
        # codex keeps BOTH its config and its versioned standalone install here
        # (~/.codex/packages/standalone/releases/<version>/), so `codex update` writes
        # under this root; the ~/.local/bin launcher it repoints is already covered above.
        os.path.join(home, ".codex"),
        # Antigravity CLI keeps its conversations, brain transcripts, config and updater under
        # ~/.gemini/antigravity-cli (plus shared ~/.gemini/config); keep ~/.gemini writable.
        os.path.join(home, ".gemini"),
    ]
    backend_exes = _backend_exes()
    for tool in backend_exes:
        candidates += [os.path.join(root, tool) for root in (data, state, config, cache)]
    # Wherever the CLIs actually resolve — the launcher dir and the install dir the
    # launcher points at (e.g. claude's versioned native install, an npm-global bin).
    for exe in backend_exes:
        found = shutil.which(exe)
        if not found:
            continue
        candidates.append(os.path.dirname(found))
        candidates.append(os.path.dirname(os.path.realpath(found)))

    resolved: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        real = os.path.realpath(path)
        if real and real != os.sep and real not in seen:
            seen.add(real)
            resolved.append(real)
    return resolved


def _within(path: str, root: str) -> bool:
    """Whether realpath ``path`` is ``root`` or nested inside it."""
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # different drives / not comparable
        return False


# ----------------------------------------------------------------------------
# macOS: sandbox-exec profile
# ----------------------------------------------------------------------------


def _quote(path: str) -> str:
    return path.replace("\\", "\\\\").replace('"', '\\"')


def build_profile(base: str, worktree: str, allowed_paths: list[str] | None = None) -> str:
    """A ``sandbox-exec`` profile: allow everything, then deny writes inside the
    base repo *and* the worktrees root (so sibling sessions are off-limits too),
    then re-allow the repo's ``.git``, *this* session's worktree, the backend
    agent's own install/update dirs, and any user-specified ``allowed_paths``.
    Later rules win, so the worktree allow overrides the worktrees-root deny, and
    the agent-toolchain / allowed-path allows override the base deny for any path
    that happens to live under the repo (keeping a backend self-update working and
    honoring explicit write carve-outs)."""
    base = os.path.realpath(base)
    worktree = os.path.realpath(worktree)
    worktrees_root = os.path.dirname(worktree)  # sibling sessions live alongside
    lines = [
        "(version 1)",
        "(allow default)",
        f'(deny file-write* (subpath "{_quote(base)}"))',
        f'(deny file-write* (subpath "{_quote(worktrees_root)}"))',
        f'(allow file-write* (subpath "{_quote(os.path.join(base, ".git"))}"))',
        f'(allow file-write* (subpath "{_quote(worktree)}"))',
    ]
    # Keep the backend coding agent able to update itself: re-allow writes to its
    # install/state/config/download dirs even when they sit under the base repo.
    for path in agent_writable_dirs():
        lines.append(f'(allow file-write* (subpath "{_quote(path)}"))')
    # User-specified write carve-outs (config / --allowed-edit-paths). subpath rules
    # work even for paths that don't exist yet, so the agent can create files there.
    for path in allowed_paths or []:
        lines.append(f'(allow file-write* (subpath "{_quote(os.path.realpath(path))}"))')
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# Linux: bubblewrap command
# ----------------------------------------------------------------------------


def build_bwrap_command(base: str, worktree: str, allowed_paths: list[str] | None = None) -> list[str]:
    """A ``bwrap`` prefix that mirrors the host filesystem read-write, re-binds
    the base repo read-only (covering sibling worktrees), then re-binds the
    repo's ``.git``, *this* session's worktree, and any user-specified
    ``allowed_paths`` read-write on top. Bind order matters: later binds layer over
    earlier ones, so the worktree/``.git``/allowed binds must follow the base
    read-only bind to win. (bwrap can only bind paths that already exist, so an
    allowed path under the read-only base must exist to become writable — unlike
    the macOS profile, which carves out non-existent paths too.)"""
    base = os.path.realpath(base)
    worktree = os.path.realpath(worktree)
    git_dir = os.path.join(base, ".git")
    args = [
        "bwrap",
        "--dev-bind",
        "/",
        "/",  # mirror the whole host, read-write
        "--ro-bind",
        base,
        base,  # ...but the base repo (and its worktrees) read-only
    ]
    if os.path.isdir(git_dir):
        args += ["--bind", git_dir, git_dir]  # re-allow commits into the repo's .git
    args += [
        "--bind",
        worktree,
        worktree,  # re-allow this session's worktree
    ]
    # Re-allow the backend agent's own install/update dirs. Dirs outside the base
    # repo are already read-write via the top ``--dev-bind / /``; only the ones that
    # live *under* the read-only base need re-binding (and only if they exist —
    # bwrap errors on a missing bind source) so a backend self-update isn't blocked.
    for path in agent_writable_dirs():
        if _within(path, base) and os.path.exists(path):
            args += ["--bind", path, path]
    # User-specified write carve-outs. A path outside the base is already read-write
    # via the top ``--dev-bind / /``; only existing paths under the read-only base
    # need re-binding (bwrap errors on a missing bind source).
    for path in allowed_paths or []:
        real = os.path.realpath(path)
        if _within(real, base) and os.path.exists(real):
            args += ["--bind", real, real]
    args += [
        "--chdir",
        worktree,
        "--die-with-parent",
        "--",
    ]
    return args


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------


def will_confine(*, base: str, worktree: str) -> bool:
    """Whether :func:`wrap_command` will actually confine a command for this base/worktree pair.

    Callers need to know this BEFORE building the command, because confinement changes what the
    command itself should say: a backend that runs its own OS sandbox (Codex's seatbelt) has to
    be told to stand down, since sandboxes don't nest — see
    ``ProxyRunner._relax_nested_backend_sandbox``. Asking after the fact means comparing command
    lists, which is exactly the kind of check that breaks the moment a wrapper changes shape.
    """
    if not is_enabled():
        return False
    if os.path.realpath(worktree) == os.path.realpath(base):
        return False  # legacy in-place session: nothing to isolate
    return _have_sandbox_exec() or _have_bwrap()


def wrap_command(command: list[str], *, base: str, worktree: str, allowed_paths: list[str] | None = None) -> list[str]:
    """Wrap ``command`` so its writes are confined to ``worktree`` (plus the
    repo's ``.git`` and any ``allowed_paths``) within ``base``. Returns the command
    unchanged when confinement is disabled, unavailable, or unnecessary (worktree ==
    base)."""
    if not command or not is_enabled():
        return command
    if os.path.realpath(worktree) == os.path.realpath(base):
        return command  # legacy in-place session: nothing to isolate
    if _have_sandbox_exec():
        return ["sandbox-exec", "-p", build_profile(base, worktree, allowed_paths), *command]
    if _have_bwrap():
        return [*build_bwrap_command(base, worktree, allowed_paths), *command]
    return command


def status_line() -> str:
    """One line describing what confinement is ACTUALLY in effect right now.

    C11: on stock Ubuntu 24.04 (``kernel.apparmor_restrict_unprivileged_userns=1``) bwrap cannot
    create a sandbox, aGiTrack silently falls back to the advisory path, and nothing in the TUI,
    in ``-s``, or in the status bar said which mode was in effect — so a whole run looked
    confined while a ``!``-bash write into the base checkout succeeded. What looked like
    enforcement was the agent choosing to comply. The fallback is a reasonable degradation; being
    unable to find out which one you are in is not.
    """
    if not is_enabled():
        return "Confinement: off (AGITRACK_SANDBOX)."
    if is_available():
        mechanism = "sandbox-exec" if _have_sandbox_exec() else "bubblewrap"
        return f"Confinement: enforced by the OS sandbox ({mechanism}) — the agent can only write its own worktree."
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        why = (
            "bubblewrap is installed but cannot create a sandbox here (unprivileged user "
            "namespaces are denied — e.g. kernel.apparmor_restrict_unprivileged_userns=1)"
        )
    elif sys.platform.startswith("linux"):
        why = "bubblewrap (bwrap) is not installed"
    elif os.name == "nt":
        why = "Windows has no equivalent sandbox"
    else:
        why = "no sandbox is available on this platform"
    return (
        f"Confinement: ADVISORY only — {why}.\n"
        "  A commit-time guard still stops the agent committing into the base repo, but nothing "
        "prevents it WRITING there."
    )
