from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from agitrack.backends.proxy_agents import available_backends, make_proxy_agent
from agitrack.console import ask, progress_ticker, stdin_is_interactive, stdout_is_interactive
from agitrack.proc import resolve_subprocess_command, which_executable

# Per-backend facts used to build a single install hint that covers macOS, Linux, AND
# Windows — so whatever OS a user is on, they see a command that works. ``unix`` is the
# native installer for macOS/Linux; ``npm`` is the cross-platform fallback (needs Node.js).
_BACKEND_INSTALL: dict[str, dict[str, str | None]] = {
    "agy": {
        "label": "Google Antigravity",
        "url": "https://antigravity.google",
        "unix": "curl -fsSL https://antigravity.google/cli/install.sh | bash",
        "windows": "irm https://antigravity.google/cli/install.ps1 | iex",
        "npm": None,
    },
    "claude": {
        "label": "Claude Code",
        "url": "https://docs.claude.com/en/docs/claude-code",
        "unix": "curl -fsSL https://claude.ai/install.sh | bash",
        "npm": "@anthropic-ai/claude-code",
    },
    "codex": {
        "label": "Codex CLI",
        "url": "https://developers.openai.com/codex/cli",
        # The chatgpt.com installer endpoint returns HTTP 403 from some networks (confirmed by
        # two independent live-test runs), so npm — which the same hint already offers and which
        # works everywhere Node does — is the primary suggestion for Codex.
        "unix": "npm install -g @openai/codex",
        "npm": "@openai/codex",
    },
    "opencode": {
        "label": "OpenCode",
        "url": "https://opencode.ai",
        "unix": "curl -fsSL https://opencode.ai/install | bash",
        "npm": "opencode-ai",
    },
}


class BackendUnavailable(RuntimeError):
    """Raised when the selected backend's CLI is not installed and no installed
    alternative was chosen."""


def _executable(name: str) -> str:
    return make_proxy_agent(name).spawn_command(Path("."), session_id=None, resume=False)[0]


def backend_installed(name: str) -> bool:
    # which_executable (not shutil.which) so a Windows backend is "installed" only when a
    # real runnable shim (.exe/.cmd/.bat) exists — not a half-installed npm package that left
    # only an extensionless shell script or a .ps1, which aGiTrack can't actually launch.
    return backend_executable(name) is not None


def backend_executable(name: str) -> str | None:
    """The path to ``name``'s CLI, searching PATH and then the directories the installers use.

    Detection used to be PATH-only, so a working `claude` sitting at ``%APPDATA%\\npm`` or
    ``~/.local/bin`` was reported "not installed" — with a reinstall recipe whose official
    installer drops it in that same directory, so a naive user could loop forever. The damning
    part is that ``_candidate_bin_dirs()`` already hardcodes exactly those paths, with the
    comment "claude.cmd lands here" — but its only call site was INSIDE the install routine,
    after a successful install. It was never consulted when deciding whether one was missing.

    Found-off-PATH also adds the directory to this process's PATH, so the launch that follows
    works rather than reporting success and then failing to spawn."""
    executable = _executable(name)
    found = which_executable(executable)
    if found is not None:
        return found
    for directory in _candidate_bin_dirs(which_executable("npm"), subprocess.run):
        if not directory or not os.path.isdir(directory):
            continue
        candidate = which_executable(os.path.join(directory, executable))
        if candidate is not None:
            _add_dirs_to_path([directory])
            return candidate
    return None


def install_hint(name: str) -> str:
    """A cross-platform (macOS / Linux / Windows) install hint for a missing backend CLI.

    Each part sits on its own block (a blank line between them) so the options are easy to
    tell apart when printed to the user."""
    info = _BACKEND_INSTALL.get(name)
    if info is None:
        return f"Install the '{name}' CLI and make sure it is on your PATH."
    blocks = [
        f"Install {info['label']} ({info['url']}):",
        f"  macOS / Linux:  {info['unix']}",
    ]
    if info.get("windows"):
        blocks.append(f"  Windows (PowerShell):  {info['windows']}")
    if info.get("npm"):
        blocks.append(f"  any OS (with Node.js):  npm install -g {info['npm']}")
        blocks.append(
            "  No Node.js? Install it first — macOS: brew install node · "
            "Linux: your package manager · Windows: winget install OpenJS.NodeJS"
        )
    blocks.append("  Then open a NEW terminal so the updated PATH is picked up.")
    return "\n\n".join(blocks)


# --- automatic installation -------------------------------------------------------------
#
# When a chosen backend isn't installed, aGiTrack can install it for the user (they opt in
# at the prompt). It installs ONLY the one backend the user picked, and works on macOS,
# Linux, and Windows: the backend's official install script on POSIX (self-contained, no
# Node needed), npm everywhere, and a winget Node bootstrap on Windows where npm is absent.
# The freshly-installed CLI's directory is added to THIS process's PATH so it's runnable at
# once — the OS installers update the registry/profile PATH, which only new shells inherit.


def _npm_command(which: Callable[[str], str | None]) -> str | None:
    """The npm executable to use, or None. Falls back to Node's well-known Windows install
    dir so a just-installed Node is found before the shell PATH is refreshed."""
    found = which("npm")
    if found:
        return found
    if os.name == "nt":
        for base in (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"), r"C:\Program Files"):
            if base:
                candidate = os.path.join(base, "nodejs", "npm.cmd")
                if os.path.isfile(candidate):
                    return candidate
    return None


def _install_node_with_winget(
    output_fn: Callable[[str], None],
    run: Callable[..., subprocess.CompletedProcess],
    which: Callable[[str], str | None],
) -> str | None:
    """Best-effort Node.js install via winget (Windows only, when npm is missing). Returns
    the npm command afterwards, or None when winget is unavailable or the install fails."""
    if os.name != "nt":
        return None
    winget = which("winget")
    if not winget:
        return None
    output_fn("\nNode.js (needed to install the agent CLI) was not found; installing it with winget…")
    output_fn("This can take a few minutes and installs silently. Please wait…\n")
    try:
        with progress_ticker("still installing Node.js", output_fn=output_fn):
            run(
                resolve_subprocess_command(
                    [
                        winget,
                        "install",
                        "-e",
                        "--id",
                        "OpenJS.NodeJS",
                        "--silent",
                        "--accept-package-agreements",
                        "--accept-source-agreements",
                    ]
                ),
                timeout=900,
            )
    except (OSError, subprocess.SubprocessError):
        return None
    output_fn("")  # close any partial line winget left behind
    return _npm_command(which)


def _npm_global_bin(npm: str, run: Callable[..., subprocess.CompletedProcess]) -> str | None:
    """The directory npm puts global CLI shims in (`npm prefix -g`, plus `/bin` on POSIX)."""
    try:
        result = run(resolve_subprocess_command([npm, "prefix", "-g"]), capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(result, "returncode", 1) != 0:
        return None
    prefix = (getattr(result, "stdout", "") or "").strip()
    if not prefix:
        return None
    return prefix if os.name == "nt" else os.path.join(prefix, "bin")


def _candidate_bin_dirs(npm: str | None, run: Callable[..., subprocess.CompletedProcess]) -> list[str]:
    """Directories a freshly-installed backend CLI may live in, to add to PATH so it
    resolves without restarting aGiTrack."""
    home = os.path.expanduser("~")
    dirs: list[str] = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            dirs.append(os.path.join(appdata, "npm"))  # npm global prefix (claude.cmd lands here)
        for base in (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"), r"C:\Program Files"):
            if base:
                dirs.append(os.path.join(base, "nodejs"))
    else:
        dirs += [
            os.path.join(home, ".local", "bin"),  # claude's AND codex's official installer target
            os.path.join(home, ".opencode", "bin"),  # opencode's installer target
            os.path.join(home, ".codex", "bin"),  # codex's standalone package tree
            os.path.join(home, "bin"),
            "/usr/local/bin",
            "/opt/homebrew/bin",
        ]
    if npm:
        global_bin = _npm_global_bin(npm, run)
        if global_bin:
            dirs.append(global_bin)
    return dirs


def _add_dirs_to_path(dirs: list[str]) -> None:
    existing = os.environ.get("PATH", "")
    parts = existing.split(os.pathsep) if existing else []
    additions = [d for d in dirs if d and os.path.isdir(d) and d not in parts]
    if additions:
        os.environ["PATH"] = os.pathsep.join([*additions, *parts])


def _installed_bin_dir(name: str) -> str | None:
    """The directory the freshly-installed backend CLI actually landed in, resolved from the
    executable itself rather than guessed — that is the one directory worth putting on the
    user's PATH (the candidate list above is deliberately broad and mostly irrelevant here)."""
    found = which_executable(_executable(name))
    return os.path.dirname(found) if found else None


def _offer_path_for(
    name: str,
    label: str,
    *,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> None:
    """After a successful install, offer to make the CLI reachable from the user's other
    terminals too. Best-effort and never fatal: the backend already runs under aGiTrack, so
    nothing here may stand between the user and their session."""
    from agitrack.path_setup import offer_to_persist_path

    try:
        directory = _installed_bin_dir(name)
        if not directory:
            return
        offer_to_persist_path(
            directory,
            label=label,
            command=_executable(name),
            input_fn=input_fn,
            output_fn=output_fn,
            # Editing the user's profile needs their consent, so without a terminal to ask
            # on (a scripted/piped run) it only prints what to do by hand.
            interactive=stdin_is_interactive() and stdout_is_interactive(),
        )
    except Exception as error:  # a PATH convenience must never break the install it follows
        output_fn(f"  (could not check your PATH: {error})\n")


def _install_plan(name: str, info: dict, npm: str | None, which: Callable[[str], str | None]):
    """Ordered (description, command) install attempts for the current OS. POSIX prefers the
    backend's self-contained official installer (no Node needed); npm is the cross-platform
    fallback, and PowerShell handles native Windows installers where there is no npm package."""
    # The command is either an arg list or, for a Windows .cmd shim (npm.cmd), a fully-quoted
    # command-LINE string from resolve_subprocess_command — subprocess.run accepts both.
    plan: list[tuple[str, list[str] | str]] = []
    if os.name != "nt" and info.get("unix") and which("bash") and which("curl"):
        plan.append((info["unix"], ["bash", "-lc", info["unix"]]))
    if os.name == "nt" and info.get("windows"):
        shell = which("pwsh") or which("powershell")
        if shell:
            plan.append((info["windows"], [shell, "-NoProfile", "-Command", info["windows"]]))
    if npm and info.get("npm"):
        plan.append((f"npm install -g {info['npm']}", resolve_subprocess_command([npm, "install", "-g", info["npm"]])))
    return plan


def install_backend(
    name: str,
    *,
    input_fn: Callable[[str], str] = ask,
    output_fn: Callable[[str], None] = print,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
    persist_path: bool = True,
) -> bool:
    """Install the single backend CLI `name` automatically (the user opted in at the prompt).

    Cross-platform: the backend's official install script on macOS/Linux, npm everywhere,
    with a winget Node bootstrap on Windows when npm is absent. On success the installed
    CLI's directory is added to this process's PATH so it runs immediately — no restart —
    and, with the user's consent, to their shell profile / user PATH so the command also
    works in their OTHER terminals (see agitrack/path_setup.py; ``persist_path=False`` skips
    that offer for callers with no terminal to ask on).
    Returns True only when the backend is actually runnable afterwards. Never raises."""
    info = _BACKEND_INSTALL.get(name)
    if info is None:
        output_fn(install_hint(name))
        return False
    npm = _npm_command(which)
    plan = _install_plan(name, info, npm, which)
    if not plan and info.get("npm"):
        # Nothing to run with (e.g. Windows without Node) — install Node/npm via winget so
        # there's a way to install the backend at all.
        npm = _install_node_with_winget(output_fn, run, which)
        plan = _install_plan(name, info, npm, which)
    if not plan:
        output_fn(f"Could not install {info['label']} automatically.\n")
        output_fn(install_hint(name))
        return False
    for description, command in plan:
        # A leading blank line separates this step from whatever ran before it, and the
        # "may take a while" note plus the ticker keep the terminal from looking frozen:
        # these installers download hundreds of megabytes and can print NOTHING for minutes.
        output_fn(f"\nInstalling {info['label']} — {description}")
        output_fn("This can take several minutes and may show no output while it downloads. Please wait…\n")
        try:
            with progress_ticker(f"still installing {info['label']}", output_fn=output_fn):
                result = run(command, timeout=900)
        except (OSError, subprocess.SubprocessError) as error:
            output_fn(f"\n  that attempt failed: {error}\n")
            continue
        # The installer's own output may end mid-line; close it so the next message (and the
        # next question) starts on a line of its own.
        output_fn("")
        if getattr(result, "returncode", 1) != 0:
            output_fn("  that attempt did not complete successfully.\n")
            continue
        _add_dirs_to_path(_candidate_bin_dirs(npm, run))
        if backend_installed(name):
            # npm leaves a .ps1 shim too; make sure PowerShell's execution policy won't block
            # the user from running it (aGiTrack itself uses the .cmd via cmd.exe). No-op off
            # Windows.
            from agitrack.system_tools import ensure_powershell_execution_policy

            ensure_powershell_execution_policy(output_fn)
            output_fn(f"\n{info['label']} installed.\n")
            if persist_path:
                _offer_path_for(name, info.get("label") or name, input_fn=input_fn, output_fn=output_fn)
            return True
    output_fn(f"\n{info['label']} could not be made runnable automatically.\n")
    output_fn(install_hint(name))
    return False


def select_default_backend(
    config,
    *,
    input_fn: Callable[[str], str] = ask,
    output_fn: Callable[[str], None] = print,
    install_fn: Callable[..., bool] = install_backend,
) -> str:
    """First-run backend setup. Lists each agent backend ONCE with its install status, then asks
    which to use as the DEFAULT in a single prompt. The number selects the default coding agent;
    a not-yet-installed choice is installed first (if that install is declined or fails it stays
    the default; the launch-time gate then offers to SWITCH to an installed backend or prints
    manual instructions — it does not install, see ensure_installed_backend). Pressing
    Enter accepts the default — the first installed backend, or the first listed when none is
    installed yet (then installed at launch). Saves and returns the chosen default, then explains
    how to change it later."""
    names = available_backends()
    while True:
        installed = [name for name in names if backend_installed(name)]
        # Two leading newlines so this section is visually separated from the preceding startup
        # output (the update prompt / git-identity setup): the first ends any partial line a
        # subprocess left behind, the second leaves a blank line before the list.
        output_fn("\n\nAgent backends:")
        for index, name in enumerate(names, start=1):
            output_fn(f"  {index}. {name} ({'installed' if name in installed else 'not installed'})")
        default_index = (names.index(installed[0]) + 1) if installed else 1
        hint = "; a not-installed choice is installed first" if len(installed) < len(names) else ""
        answer = input_fn(
            f"\nWhich coding agent should aGiTrack use by default? "
            f"Enter a number [1-{len(names)}] (default {default_index}){hint}: "
        ).strip()
        if not answer:
            # Accept the default WITHOUT installing — a not-yet-installed default is left to the
            # launch-time gate, preserving the "skip now, install at launch" path.
            chosen = names[default_index - 1]
            break
        if answer.isdigit() and 1 <= int(answer) <= len(names):
            chosen = names[int(answer) - 1]
            if chosen not in installed:
                # CONFIRM FIRST. Typing a number used to run `curl … | bash` immediately — no
                # y/N, no abort, the only disclosure a trailing clause on the question above —
                # so a user picking the agent they PLANNED to use later got an unannounced
                # ~291 MB download piped from the network into a shell. Declining is not a
                # dead end: the choice is still saved, and the launch-time gate offers to
                # install it when they actually start a session.
                hint = install_hint(chosen)
                output_fn(f"\n{chosen} is not installed yet.\n\n{hint}\n")
                consent = input_fn(f"Install {chosen} now? [y/N]: ").strip().lower()
                if consent.startswith("y"):
                    # The same input_fn is handed down so the installer's own questions (notably
                    # the PATH offer that follows it) are drained and answerable exactly like this.
                    install_fn(chosen, input_fn=input_fn, output_fn=output_fn)
                else:
                    output_fn(
                        f"Not installing. {chosen} stays your default — aGiTrack offers to "
                        "install it again when you start a session, or install it yourself with "
                        "the command above."
                    )
            break
        output_fn("Please enter a valid number, or press Enter for the default.")
    config.default_backend = chosen
    _explain_default_backend_switching(chosen, output_fn=output_fn)
    return chosen


def _explain_default_backend_switching(default: str, *, output_fn: Callable[[str], None]) -> None:
    """After the default is chosen, tell the user it is saved and how to switch it later — for
    a single run, or persistently for this repo or globally via the in-app settings menu."""
    output_fn(f"\nDefault coding agent set to {default}.")
    output_fn("You can change it later:")
    output_fn("  - for a single run:           agitrack --backend <" + "|".join(available_backends()) + ">")
    output_fn("  - for this repo or globally:  open the aGiTrack menu (Ctrl-G by default) -> Settings ->")
    output_fn('                                "Default coding agent", choosing repo or global scope when saving.')


def select_default_summarizer_model(
    config,
    backend_name: str,
    *,
    input_fn: Callable[[str], str] = ask,
    output_fn: Callable[[str], None] = print,
) -> None:
    """First-run setup (after the backend is chosen) for the model aGiTrack uses to summarize
    each commit, saved as the global default.

    The default depends on whether the backend has a known size ordering:

    * **Claude** — summarization is a cheap task, so default to the smallest (Haiku) tier. The
      user is still offered the larger tiers (and "same as the session model"), defaulting to
      the smallest.
    * **Backends with no known size ordering (e.g. OpenCode)** — there is no meaningful
      "smallest" to recommend, so default to the SAME model as the coding session
      (``summarization_model = None``) without prompting.

    Silently leaves the default unchanged when the backend's models can't be listed."""
    from agitrack.summaries.model_select import list_available_models, smallest_model

    models = list_available_models(backend_name)
    if not models:
        return
    smallest = smallest_model(backend_name, models)
    if smallest is None:
        # No known size ordering (e.g. OpenCode): summarize with the SAME model as the coding
        # session rather than guessing a tier. ``None`` means "use the session model" at run
        # time (see ProxyRunner._make_summarizer). Don't prompt — there's nothing meaningful to
        # choose between, and the previous behaviour of defaulting to an arbitrary first listed
        # model was wrong.
        config.summarization_model = None
        output_fn(
            f"\naGiTrack will summarize each commit with the same {backend_name} model as your "
            "coding session (change it later via the menu → Settings)."
        )
        return
    ordered = [smallest, *(m for m in models if m != smallest)]
    output_fn("\n\nChoose the model aGiTrack uses to summarize each commit (a cheap task):")
    for index, model in enumerate(ordered, start=1):
        tag = "  (smallest — recommended)" if model == smallest else ""
        output_fn(f"  {index}. {model}{tag}")
    same_index = len(ordered) + 1
    output_fn(f"  {same_index}. Same as the agent's session model")
    raw = input_fn(f"\nEnter a number [1-{same_index}] (default 1): ").strip()
    choice = raw or "1"
    if not choice.isdigit() or not 1 <= int(choice) <= same_index:
        config.summarization_model = ordered[0]  # invalid input → the recommended default
        return
    picked = int(choice)
    config.summarization_model = None if picked == same_index else ordered[picked - 1]


def ensure_installed_backend(
    name: str,
    config,
    *,
    interactive: bool,
    input_fn: Callable[[str], str] = ask,
    output_fn: Callable[[str], None] = print,
) -> str:
    """Make sure the backend that is about to run is installed before launching it. This is a
    launch-time GATE, not an installer: aGiTrack does not install backends at runtime
    (that's the MSI installer on Windows, or first-run on macOS/Linux). If the backend is
    missing, show manual install instructions and let the user install it themselves and
    retry, or switch to an already-installed backend. Returns the backend to use; raises
    BackendUnavailable otherwise."""
    if backend_installed(name):
        return name
    if not interactive:
        raise BackendUnavailable(f"Backend '{name}' is not installed.\n{install_hint(name)}")

    names = available_backends()
    while True:
        if backend_installed(name):
            return name
        output_fn(f"\n\nThe selected backend '{name}' is not installed.\n")
        output_fn(install_hint(name))
        installed = [other for other in names if backend_installed(other)]
        prompt = "\nPress Enter after installing it to retry"
        if installed:
            prompt += f", type a backend to switch to ({', '.join(installed)})"
        prompt += ", or 'q' to quit: "
        answer = input_fn(prompt).strip().lower()
        if answer in {"q", "quit"}:
            raise BackendUnavailable(f"Backend '{name}' is not installed.")
        if answer in installed:
            config.default_backend = answer
            return answer
        # Otherwise loop and re-check whether `name` is now installed.


def _label(name: str) -> str:
    info = _BACKEND_INSTALL.get(name)
    label = info.get("label") if info else None
    return label or name
