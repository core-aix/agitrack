"""Deliver aGiTrack's session-start hooks to Google Antigravity (``agy``).

WHERE. ``<repo>/.agents/hooks.json``, Antigravity's workspace customization hooks file.
``.agents/`` is in ``git/repo.py``'s ``_NEVER_STAGE_PREFIXES`` and ``.agents/hooks.json`` is in
``config/state.py``'s ``_EXCLUDE_LINES``, so nothing aGiTrack writes here surfaces as an
untracked change or reaches a commit.

FORMAT. Verified directly against live ``agy``: ``.agents/hooks.json`` is a JSON object whose
top-level keys are named hook bundles. Each bundle may declare ``SessionStart`` as a flat list
of ``{"type": "command", "command": "..."}`` handlers. On ``SessionStart``, Antigravity feeds
camelCase metadata on stdin and injects any ``{"injectSteps": [{"systemMessage":
{"systemMessage": "..."}}]}`` printed on stdout straight into the conversation's system
context.

Two separate named hooks live in the file because their LIFETIMES differ (the same split
``claude_settings`` and ``codex_settings`` use):

* ``agitrack-session-note``: the commit-guidance note, installed only while a background
  tracker is running and removed on teardown.
* ``agitrack-autostart``: persistent start-on-session-open hook that restarts the background
  tracker whenever a user opens Antigravity in this repo.

Everything is best-effort: an unreadable or non-JSON ``hooks.json`` belongs to the user and is
left strictly alone.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from agitrack.backends.claude_settings import (
    AGENT_AUTOSTART_FLAG,
    issued_at_clause,
)

# Env var set on aGiTrack's OWN headless `agy` calls (summarizer, lessons, shell mode, model
# listing) so the repo's `.agents/hooks.json` SessionStart hooks never mistake aGiTrack's own
# subprocess for a person opening an interactive session.
INTERNAL_CALL_ENV = "AGITRACK_AGY_INTERNAL"

HOOK_FLAG = "--agy-session-note"
SESSION_START_EVENT = "SessionStart"

SESSION_NOTE_NAME = "agitrack-session-note"
AGENT_AUTOSTART_NAME = "agitrack-autostart"

SESSION_NOTE_HOOK = (SESSION_NOTE_NAME, SESSION_START_EVENT, HOOK_FLAG)
AGENT_AUTOSTART_HOOK = (AGENT_AUTOSTART_NAME, SESSION_START_EVENT, AGENT_AUTOSTART_FLAG)

HOOKS_RELPATH = Path(".agents") / "hooks.json"


def internal_call_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for aGiTrack's own ``agy`` subprocesses so our SessionStart hooks stand down."""
    env = dict(os.environ if base is None else base)
    env[INTERNAL_CALL_ENV] = "1"
    return env


def is_internal_call(env: dict[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get(INTERNAL_CALL_ENV) == "1"


def session_note_payload(note: str) -> str:
    """Antigravity's documented ``SessionStart`` hook output envelope."""
    return json.dumps(
        {"injectSteps": [{"systemMessage": {"systemMessage": note}}]},
        ensure_ascii=False,
    )


def _load(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(path: Path, data: dict[str, Any], *, debug=None) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except OSError as error:
        if debug:
            debug(f"could not write agy hooks at {path}: {error!r}")
        return False
    return True


def _is_tracked_by_git(path: Path) -> bool:
    import subprocess

    from agitrack.proc import console_isolation_kwargs

    try:
        result = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", path.name],
            cwd=path.parent,
            capture_output=True,
            **console_isolation_kwargs(),
        )
    except OSError:
        return True
    return result.returncode == 0


def _hook_matches(bundle: Any, event: str, flag: str) -> bool:
    if not isinstance(bundle, dict):
        return False
    handlers = bundle.get(event)
    if not isinstance(handlers, list):
        return False
    return any(isinstance(h, dict) and flag in str(h.get("command", "")) for h in handlers)


def _hook_command(flags: tuple[str, ...]) -> str:
    from agitrack.proc import agitrack_invocation

    return " ".join(f'"{part}"' for part in [*agitrack_invocation(), *flags])


def install_hook(repo: Path, hook: tuple[str, str, str], *, debug=None) -> bool:
    """Register one of aGiTrack's named hooks in ``<repo>/.agents/hooks.json``."""
    name, event, flag = hook
    path = Path(repo) / HOOKS_RELPATH
    data = _load(path)
    if data is None:
        if debug:
            debug(f"agy hooks at {path} are not usable JSON; leaving them alone")
        return False
    flags = (flag, "--agy-hook") if flag == AGENT_AUTOSTART_FLAG else (flag,)
    data[name] = {event: [{"type": "command", "command": _hook_command(flags)}]}
    return _write(path, data, debug=debug)


def remove_hook(repo: Path, hook: tuple[str, str, str], *, debug=None) -> bool:
    """Remove one of aGiTrack's named hooks from ``<repo>/.agents/hooks.json``, preserving any
    user-defined hooks and deleting the file (and empty ``.agents/``) if ours was all it held."""
    name, event, flag = hook
    path = Path(repo) / HOOKS_RELPATH
    data = _load(path)
    if not data:
        return False
    if name not in data or not _hook_matches(data.get(name), event, flag):
        return False
    data.pop(name, None)
    if data:
        return _write(path, data, debug=debug)
    try:
        if _is_tracked_by_git(path):
            path.write_text("{}\n", encoding="utf-8")
            return True
        path.unlink()
        try:
            path.parent.rmdir()
        except OSError:
            pass  # user has other .agents/ content (rules, skills, mcp_config)
    except OSError as error:
        if debug:
            debug(f"could not update agy hooks at {path}: {error!r}")
        return False
    return True


def hook_is_installed(repo: Path, hook: tuple[str, str, str] = AGENT_AUTOSTART_HOOK) -> bool:
    name, event, flag = hook
    data = _load(Path(repo) / HOOKS_RELPATH)
    if not data:
        return False
    return _hook_matches(data.get(name), event, flag)


def install_commit_guidance_hook(repo: Path, *, debug=None) -> bool:
    return install_hook(repo, SESSION_NOTE_HOOK, debug=debug)


def remove_commit_guidance_hook(repo: Path, *, debug=None) -> bool:
    return remove_hook(repo, SESSION_NOTE_HOOK, debug=debug)


def install_agent_autostart_hook(repo: Path, *, debug=None) -> bool:
    return install_hook(repo, AGENT_AUTOSTART_HOOK, debug=debug)


def remove_agent_autostart_hook(repo: Path, *, debug=None) -> bool:
    return remove_hook(repo, AGENT_AUTOSTART_HOOK, debug=debug)


def print_session_note(cwd: Path | None = None, *, tracker_known_running: bool = False) -> int:
    """Entry point of Antigravity's SessionStart commit-guidance hook (``agitrack --agy-session-note``).

    Silent (prints ``{}`` or nothing and exits 0) when no tracker is running or during aGiTrack's
    own internal ``agy`` subprocesses."""
    if is_internal_call():
        return 0
    from agitrack.backends.proxy_agents import agent_system_note

    if not tracker_known_running:
        try:
            from agitrack.git import GitRepo
            from agitrack.proxy.background import background_tracker_is_running

            if not background_tracker_is_running(GitRepo.discover(Path(cwd) if cwd else Path.cwd())):
                return 0
        except Exception:
            return 0
    print(session_note_payload(agent_system_note(use_worktrees=False) + issued_at_clause()))
    return 0
