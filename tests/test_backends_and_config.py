import json
import os
import types
from pathlib import Path

import pytest

from agitrack.backends.claude import ClaudeBackend
from agitrack.backends.proxy_agents import available_backends, backend_phrase, make_proxy_agent
from agitrack.config import GlobalConfig
from agitrack.config import AgitrackState


def test_available_backends_includes_every_registered_backend():
    assert set(available_backends()) == {"agy", "opencode", "claude", "codex"}


def _label(name: str) -> str:
    from agitrack.backends.proxy_agents import _AGENTS

    return str(getattr(_AGENTS[name], "label"))


def test_backend_phrase_names_every_registered_backend():
    # The prose the user reads must list the backends that actually exist. Hardcoded lists rot
    # silently and rot in the worst direction: before this was derived from the registry, the
    # empty-backtrace message told Codex users "Backtrace reconstructs past Claude or OpenCode
    # sessions", i.e. that their own sessions were unsupported, while sitting on a working
    # Codex parser. Asserting against the registry makes a new backend fail here, loudly.
    phrase = backend_phrase()
    for name in available_backends():
        assert _label(name) in phrase, f"{name} missing from {phrase!r}"
    assert phrase.count(" or ") == 1, "only the final backend is joined by the conjunction"
    assert backend_phrase("and").endswith("and OpenCode")


def test_user_facing_backtrace_text_names_every_backend():
    # The two strings a user hits when backtrace finds nothing — the place the stale list was
    # actually reaching people.
    from agitrack.metrics.backtrace import _empty_message

    message = _empty_message(Path("/tmp/somewhere"))
    for name in available_backends():
        assert _label(name) in message, f"{name} missing from the empty-backtrace message"


def test_opencode_proxy_agent_spawn_command():
    agent = make_proxy_agent("opencode")
    repo = Path("/repo")
    repo_s = str(repo)
    assert agent.name == "opencode"
    assert agent.new_session_id() is None
    assert agent.spawn_command(repo, session_id=None, resume=False) == ["opencode", repo_s]
    assert agent.spawn_command(repo, session_id="s1", resume=True) == ["opencode", "--session", "s1", repo_s]


def test_codex_proxy_agent_spawn_command():
    agent = make_proxy_agent("codex")
    repo = Path("/repo")
    assert agent.name == "codex"
    # Codex mints its own (UUIDv7) thread id and exposes no flag to pin one, so aGiTrack
    # discovers the id after the run rather than choosing it up front.
    assert agent.new_session_id() is None
    # `-C <dir>`, never a positional: Codex's positional argument is the PROMPT, so passing the
    # repo there would submit the directory name as the user's first message.
    assert agent.spawn_command(repo, session_id=None, resume=False) == ["codex", "-C", str(repo)]
    # Resume is a SUBCOMMAND, and it precedes the options.
    assert agent.spawn_command(repo, session_id="019f-abc", resume=True) == [
        "codex",
        "resume",
        "019f-abc",
        "-C",
        str(repo),
    ]
    # A session id without resume must NOT be passed: Codex cannot start a new session under a
    # chosen id, and `codex <id>` would be read as the prompt.
    assert agent.spawn_command(repo, session_id="019f-abc", resume=False) == ["codex", "-C", str(repo)]


def test_codex_proxy_agent_spawn_command_has_no_system_prompt_append():
    # Codex's only system-prompt lever (experimental_instructions_file) REPLACES the agent
    # prompt rather than appending, so sending aGiTrack's note would delete Codex's own coding
    # instructions. The note is therefore not delivered on this backend — a documented gap.
    agent = make_proxy_agent("codex")
    cmd = agent.spawn_command(Path("/repo"), session_id=None, resume=False, commit_guidance=True)
    assert "--append-system-prompt" not in cmd
    assert not any("instructions" in part for part in cmd)


def test_codex_spawn_command_honours_a_launch_wrapper():
    agent = make_proxy_agent("codex")
    repo = Path("/repo")
    assert agent.spawn_command(repo, session_id="s1", resume=True, executable=["w", "codex"]) == [
        "w",
        "codex",
        "resume",
        "s1",
        "-C",
        str(repo),
    ]


def test_claude_proxy_agent_spawn_command_uses_session_id_and_resume():
    from agitrack.backends.proxy_agents import AGENT_SYSTEM_NOTE

    agent = make_proxy_agent("claude")
    assert agent.name == "claude"
    # Claude picks an explicit session id so aGiTrack knows which transcript to read.
    assert len(agent.new_session_id()) == 36
    # The coding agent is told aGiTrack auto-commits (Claude supports --append-system-prompt),
    # so it doesn't self-commit; the note follows the session/resume flags.
    note = ["--append-system-prompt", AGENT_SYSTEM_NOTE]
    assert agent.spawn_command(Path("/repo"), session_id="u1", resume=False) == ["claude", "--session-id", "u1", *note]
    assert agent.spawn_command(Path("/repo"), session_id="u1", resume=True) == ["claude", "--resume", "u1", *note]
    assert agent.spawn_command(Path("/repo"), session_id=None, resume=False) == ["claude", *note]
    assert "aGiTrack" in AGENT_SYSTEM_NOTE and "git commit" in AGENT_SYSTEM_NOTE
    # In the default worktree model the note also explains that the agent's working directory
    # IS the worktree under .agitrack/worktrees/ (so edits belong there, not in the base repo)
    # and that aGiTrack handles BOTH the commit and the merge into the current branch;
    # spawn_command defaults to that variant. The path separator matches the host OS (so the
    # note's paths line up with what the agent actually sees in its cwd).
    assert f".agitrack{os.sep}worktrees{os.sep}" in AGENT_SYSTEM_NOTE
    assert "working directory" in AGENT_SYSTEM_NOTE
    assert "commit and the merge" in AGENT_SYSTEM_NOTE  # both, not just one
    assert "base repository" in AGENT_SYSTEM_NOTE  # tells the agent not to edit base directly
    assert "pull request" in AGENT_SYSTEM_NOTE  # pushing is allowed for PRs/CI
    assert "separate remote branch" in AGENT_SYSTEM_NOTE  # push target may differ from the worktree branch
    assert "correct that note" in AGENT_SYSTEM_NOTE  # override + fix any conflicting saved memory
    # ...and that the agent's FINAL message is published in the commit, so it must not name
    # projects or paths outside this repository. aGiTrack redacts the other-repo names it KNOWS
    # (commits/foreign.py), but only the agent knows what it just looked at, and only the agent
    # can keep a project it merely described out of the summary.
    assert "final message" in AGENT_SYSTEM_NOTE
    assert "outside your current working directory" in AGENT_SYSTEM_NOTE
    # It constrains what the agent WRITES, never what it may look at: read as "do not leave this
    # directory" it would refuse work the user asked for.
    assert "read, run and reason about whatever the task needs" in AGENT_SYSTEM_NOTE
    # Under --no-worktree the worktree-merge clause is replaced by a clause that POSITIVELY
    # states the agent edits the checked-out branch in its current directory (so a session that
    # switched here from worktree mode isn't left ambiguous), but names no worktree PATH.
    from agitrack.backends.proxy_agents import agent_system_note

    no_wt = agent_system_note(use_worktrees=False)
    assert f".agitrack{os.sep}worktrees{os.sep}" not in no_wt  # never points at a worktree dir
    assert ".agitrack" not in no_wt  # no aGiTrack-internal path at all in this mode
    assert "no separate worktree" in no_wt  # but it IS explicit that there's no worktree here
    assert "current working directory" in no_wt  # and where the agent works instead
    assert "commit and the merge" not in no_wt  # the worktree merge explanation is gone
    assert "git commit" in no_wt
    assert "pull request" in no_wt  # the push allowance lives in the shared intro, so it stays
    assert "final message" in no_wt  # the keep-it-to-this-repo clause is shared by both models
    cmd = agent.spawn_command(Path("/repo"), session_id="u1", resume=False, use_worktrees=False)
    assert cmd == ["claude", "--session-id", "u1", "--append-system-prompt", no_wt]
    # commit_guidance=False (--no-commit-guidance) omits the note entirely.
    assert agent.spawn_command(Path("/repo"), session_id=None, resume=False, commit_guidance=False) == ["claude"]
    assert "--append-system-prompt" not in agent.spawn_command(
        Path("/repo"), session_id="u1", resume=True, commit_guidance=False
    )


def test_claude_note_names_concrete_worktree_and_base_paths(tmp_path):
    # Regression: an agent that addresses files by absolute path (not just the cwd) needs the
    # concrete worktree AND base-repo paths to know which tree is off-limits — the relative
    # `.agitrack/worktrees/` hint alone let the agent edit the base repo and strand its work.
    from agitrack.backends.proxy_agents import agent_system_note

    base = tmp_path / "repo"
    worktree = base / ".agitrack" / "worktrees" / "sess"
    worktree.mkdir(parents=True)

    note = agent_system_note(use_worktrees=True, worktree=worktree, base_repo=base)
    # Both absolute paths are named, with an explicit "edit under the worktree, base is read-only".
    assert str(worktree.resolve()) in note
    assert str(base.resolve()) in note
    assert "read-only" in note
    # And spawn_command threads them (repo == the worktree in worktree mode).
    agent = make_proxy_agent("claude")
    cmd = agent.spawn_command(worktree, session_id="u1", resume=False, base_repo=base)
    appended = cmd[cmd.index("--append-system-prompt") + 1]
    assert str(worktree.resolve()) in appended and str(base.resolve()) in appended

    # Without base_repo the clause is omitted (back-compat: the plain worktree note).
    assert str(base.resolve()) not in agent_system_note(use_worktrees=True)
    # No-worktree note never carries concrete paths even if they are passed.
    assert str(base.resolve()) not in agent_system_note(use_worktrees=False, worktree=worktree, base_repo=base)
    # A legacy in-place session (worktree == base) has nothing to distinguish, so no clause.
    same = agent_system_note(use_worktrees=True, worktree=base, base_repo=base)
    assert "read-only" not in same


def test_worktree_and_noworktree_notes_are_each_self_clear_across_a_switch():
    # A session can switch between the worktree and no-worktree models between runs. Each note
    # must self-describe its mode so the agent is never left carrying the other mode's rule:
    # the worktree note sends edits INTO the worktree and away from the base; the no-worktree
    # note sends edits into the current directory and explicitly retires the worktree rule.
    from agitrack.backends.proxy_agents import agent_system_note

    wt = agent_system_note(use_worktrees=True)
    nowt = agent_system_note(use_worktrees=False)
    assert wt != nowt
    # Worktree variant: edit in the worktree, do NOT edit the base repo checkout.
    assert "worktree" in wt and "base repository" in wt
    # No-worktree variant: edit the current directory directly, and no worktree rule lingers.
    assert "no separate worktree" in nowt and "current working directory" in nowt
    assert "base repository" not in nowt  # no "don't touch base" rule when the cwd IS the repo
    # Neither note leaves the agent without a clear place to work: both name where edits go.
    assert "working directory" in wt and "working directory" in nowt
    # Both retire a stale contrary memory, so a switch can't be overridden by an old note.
    assert "correct that note" in wt and "correct that note" in nowt


def test_opencode_proxy_agent_spawn_command_has_no_system_prompt_append():
    # OpenCode's interactive TUI exposes no flag to append to the system prompt, so the
    # note is not added there ("if there is this option" — there isn't for OpenCode).
    agent = make_proxy_agent("opencode")
    repo = Path("/repo")
    cmd = agent.spawn_command(repo, session_id="s1", resume=True)
    assert "--append-system-prompt" not in cmd
    assert cmd == ["opencode", "--session", "s1", str(repo)]


def test_spawn_command_executable_replaces_backend_binary():
    # A custom launch command (e.g. a wrapper) replaces the backend executable head,
    # while the backend's own flags are still appended after it.
    claude = make_proxy_agent("claude")
    cmd = claude.spawn_command(
        Path("/repo"), session_id="u1", resume=True, commit_guidance=False, executable=["somewrapper", "claude"]
    )
    assert cmd == ["somewrapper", "claude", "--resume", "u1"]
    # No session id, no resume: just the wrapper head.
    assert claude.spawn_command(
        Path("/repo"), session_id=None, resume=False, commit_guidance=False, executable=["somewrapper", "claude"]
    ) == ["somewrapper", "claude"]

    opencode = make_proxy_agent("opencode")
    repo = Path("/repo")
    repo_s = str(repo)
    assert opencode.spawn_command(repo, session_id="s1", resume=True, executable=["w", "opencode"]) == [
        "w",
        "opencode",
        "--session",
        "s1",
        repo_s,
    ]
    # executable=None keeps the default binary head.
    assert opencode.spawn_command(repo, session_id=None, resume=False, executable=None) == [
        "opencode",
        repo_s,
    ]


def test_headless_backends_launch_command_replaces_binary():
    # The headless backends (shell mode / summarizer) build their command head from
    # launch_command when given, falling back to the bare binary otherwise.
    from agitrack.backends.opencode import OpenCodeBackend

    claude = ClaudeBackend("/repo", launch_command=["somewrapper", "claude"])
    assert claude.launch_command == ["somewrapper", "claude"]
    oc = OpenCodeBackend("/repo")
    assert oc.launch_command == []


def test_backend_command_config_string_and_dict(tmp_path):
    path = tmp_path / "config.json"
    # A bare string applies to whichever backend is launched (single-backend setup).
    path.write_text(json.dumps({"backend_command": "somewrapper claude"}))
    config = GlobalConfig(path)
    assert config.backend_command("claude") == ["somewrapper", "claude"]
    assert config.backend_command("opencode") == ["somewrapper", "claude"]

    # An object keyed by backend name wraps each backend differently; an unlisted
    # backend gets no wrapper.
    path.write_text(json.dumps({"backend_command": {"claude": "wrap claude", "opencode": "wrap oc -x"}}))
    config = GlobalConfig(path)
    assert config.backend_command("claude") == ["wrap", "claude"]
    assert config.backend_command("opencode") == ["wrap", "oc", "-x"]
    assert config.backend_command("other") == []

    # Unset / invalid (unbalanced quote) ⇒ launch the binary directly, never raise.
    assert GlobalConfig(tmp_path / "absent.json").backend_command("claude") == []
    path.write_text(json.dumps({"backend_command": 'wrap "unbalanced'}))
    assert GlobalConfig(path).backend_command("claude") == []


def test_make_proxy_agent_raises_on_unknown_backend():
    # An unknown/stale backend name must surface loudly, not silently launch
    # OpenCode (which contradicts the configured default).
    with pytest.raises(ValueError) as excinfo:
        make_proxy_agent("nonsense")
    assert "nonsense" in str(excinfo.value)


def test_global_config_default_backend_persists(tmp_path):
    path = tmp_path / "config.json"
    config = GlobalConfig(path)
    # No silent fallback: an unconfigured default reads as None (the caller must
    # prompt/error), rather than quietly resolving to a hardcoded backend.
    assert config.default_backend is None
    assert config.has_default_backend() is False
    config.default_backend = "claude"
    assert GlobalConfig(path).default_backend == "claude"
    assert json.loads(path.read_text())["default_backend"] == "claude"


def test_timings_default_when_unset(tmp_path):
    from agitrack.config import DEFAULT_TIMINGS

    config = GlobalConfig(tmp_path / "config.json")
    assert config.timings == DEFAULT_TIMINGS
    # A fresh copy, not the module-level dict (so callers can't mutate the defaults).
    assert config.timings is not DEFAULT_TIMINGS


def test_timings_override_subset_from_config(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"timings": {"base_poll_seconds": 30}}))
    timings = GlobalConfig(path).timings
    assert timings["base_poll_seconds"] == 30.0  # overridden, coerced to float
    assert timings["background_poll_seconds"] == 2.0  # untouched key keeps its default


def test_timings_ignore_invalid_values(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "timings": {
                    "base_poll_seconds": -5,
                    "child_idle_seconds": "soon",
                    "file_stable_seconds": True,
                    "parse_cooldown_seconds": 0,
                }
            }
        )
    )
    timings = GlobalConfig(path).timings
    # Non-positive, wrong-type, and bool values all fall back to the defaults.
    assert timings["base_poll_seconds"] == 3.0
    assert timings["child_idle_seconds"] == 4.0
    assert timings["file_stable_seconds"] == 8.0
    assert timings["parse_cooldown_seconds"] == 10.0


def test_state_uses_default_backend_and_remembers_sessions(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    state = AgitrackState(repo, default_backend="claude")
    assert state.backend == "claude"

    state.backend_session_id = "claude-session"
    state.remember_backend_session()
    state.backend = "opencode"
    state.backend_session_id = "opencode-session"
    state.remember_backend_session()

    assert state.stored_backend_session("claude") == "claude-session"
    assert state.stored_backend_session("opencode") == "opencode-session"
    # Survives a reload from disk.
    reloaded = AgitrackState(repo, default_backend="claude")
    assert reloaded.stored_backend_session("claude") == "claude-session"


def test_claude_backend_parses_json_result():
    backend = ClaudeBackend(Path("."))
    output = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "the answer",
            "session_id": "sess-xyz",
            "modelUsage": {"claude-opus-4-8": {"inputTokens": 1}},
            "usage": {
                "input_tokens": 12,
                "output_tokens": 34,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 5,
            },
        }
    )
    response, session_id, model, tokens = backend._parse_output(output)
    assert response == "the answer"
    assert session_id == "sess-xyz"
    assert model == "claude-opus-4-8"
    assert tokens.output == 34
    assert tokens.context == 12 + 100 + 5
    assert tokens.cache_read == 100


def test_claude_backend_bare_run_strips_tools_memory_and_system_prompt(monkeypatch, tmp_path):
    # A bare run (the summarizer) must add the flags that drop Claude Code's tool schemas,
    # MCP servers, project/user memory, and the large default system prompt — so the only
    # input is the caller's prompt. A normal run must NOT add them.
    import subprocess

    captured: dict = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        return types.SimpleNamespace(
            stdout=json.dumps({"type": "result", "result": "ok", "session_id": "s"}), stderr="", returncode=0
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    # Inspect the LOGICAL command flags: force a passthrough so resolve_subprocess_command
    # doesn't wrap a real .cmd shim (when claude is installed locally) into a cmd.exe /c STRING.
    # The .cmd→string quoting is covered separately in test_proc.py.
    monkeypatch.setattr("agitrack.proc._IS_WINDOWS", False)
    backend = ClaudeBackend(tmp_path)

    backend.run(
        "summarize this", model="claude-haiku-4-5-20251001", session_id=None, bare=True, system_prompt="BE A SUMMARIZER"
    )
    cmd = captured["command"]
    assert "--tools" in cmd and cmd[cmd.index("--tools") + 1] == ""  # all tools disabled
    assert "--strict-mcp-config" in cmd  # no MCP servers
    assert "--setting-sources" in cmd and cmd[cmd.index("--setting-sources") + 1] == ""  # no CLAUDE.md/skills
    # The caller's system prompt is used (the summarizer's instruction), replacing the
    # default agent system prompt.
    assert cmd[cmd.index("--system-prompt") + 1] == "BE A SUMMARIZER"
    # The summarizer (bare) is NOT told aGiTrack auto-commits — it isn't a coding run.
    assert "--append-system-prompt" not in cmd

    backend.run("do real work", model=None, session_id=None)  # bare defaults to False
    normal = captured["command"]
    assert "--tools" not in normal and "--system-prompt" not in normal and "--strict-mcp-config" not in normal
    # A coding run (not bare) IS told aGiTrack auto-commits, so it doesn't self-commit.
    # Shell mode runs on the repo directly (no worktree), so the worktree clause is omitted.
    from agitrack.backends.proxy_agents import agent_system_note

    assert normal[normal.index("--append-system-prompt") + 1] == agent_system_note(use_worktrees=False)

    # ...but commit_guidance=False (--no-commit-guidance) omits it on a coding run too.
    backend.run("do real work", model=None, session_id=None, commit_guidance=False)
    assert "--append-system-prompt" not in captured["command"]


def test_claude_backend_windows_feeds_prompt_via_stdin_and_flattens_system(monkeypatch, tmp_path):
    # On Windows the backend runs through cmd.exe (the npm .cmd shim), which TRUNCATES a
    # command-line argument at its first newline. The multi-line prompt must therefore go via
    # STDIN, and the multi-line system prompt must be flattened to a single line — otherwise
    # summarization receives a garbled prompt (the Windows "garbage commit message" bug).
    import subprocess

    from agitrack.backends import claude as claude_mod

    monkeypatch.setattr(claude_mod, "_IS_WINDOWS", True)
    # Drive the Windows stdin/flatten logic (claude_mod._IS_WINDOWS) but keep the captured
    # command a plain list: force resolve_subprocess_command (proc._IS_WINDOWS) to pass through,
    # so a locally-installed claude.cmd isn't wrapped into a cmd.exe /c string here.
    monkeypatch.setattr("agitrack.proc._IS_WINDOWS", False)
    captured: dict = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["input"] = kwargs.get("input")
        return types.SimpleNamespace(
            stdout=json.dumps({"type": "result", "result": "ok", "session_id": "s"}), stderr="", returncode=0
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = ClaudeBackend(tmp_path)
    prompt = "Interaction trace:\nline two\nline three\n\nSummary:"
    backend.run(prompt, model=None, session_id=None, bare=True, system_prompt="BE A\nSUMMARIZER\nNOW")

    cmd = captured["command"]
    assert prompt not in cmd  # the multi-line prompt is NOT a (truncatable) argument...
    assert captured["input"] == prompt  # ...it is fed on stdin instead
    assert "-p" in cmd  # print mode still set (no positional)
    system = cmd[cmd.index("--system-prompt") + 1]
    assert "\n" not in system and system == "BE A SUMMARIZER NOW"  # flattened to one line


def test_opencode_backend_windows_feeds_prompt_via_stdin(monkeypatch, tmp_path):
    # Same Windows cmd.exe truncation applies to OpenCode: the multi-line message must go via
    # STDIN (verified: `opencode run --format json` reads the prompt from stdin), not as a
    # positional argument that cmd.exe would cut at its first newline.
    import io
    import subprocess
    import time

    from agitrack.backends.opencode import OpenCodeBackend
    from agitrack.backends import opencode as opencode_mod

    monkeypatch.setattr(opencode_mod, "_IS_WINDOWS", True)
    captured: dict = {}
    written: list[str] = []

    class _FakeStdin:
        def write(self, text):
            written.append(text)

        def close(self):
            pass

    class _FakePopen:
        def __init__(self, command, **kwargs):
            captured["command"] = command
            captured["stdin"] = kwargs.get("stdin")
            self.stdin = _FakeStdin()
            self.stdout = io.StringIO("")  # no events; the test only checks how the prompt is passed

        def wait(self):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    backend = OpenCodeBackend(tmp_path)
    prompt = "Interaction trace:\nline two\nline three\n\nSummary:"
    backend.run(prompt, model=None, session_id=None, bare=True, system_prompt="BE A SUMMARIZER")

    cmd = captured["command"]
    folded = f"BE A SUMMARIZER\n\n{prompt}"  # bare run folds the instruction into the message
    assert folded not in cmd  # not a positional argument
    assert captured["stdin"] is subprocess.PIPE  # stdin pipe was opened
    for _ in range(100):  # the prompt is written on a daemon thread
        if written:
            break
        time.sleep(0.01)
    assert "".join(written) == folded


def test_claude_backend_bare_run_is_timeout_capped(monkeypatch, tmp_path):
    # A bare (summarizer) call passes a timeout so a hung backend can't block this session's
    # next summary forever; a normal coding run stays uncapped (timeout=None).
    import subprocess

    captured: dict = {}

    def fake_run(command, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        return types.SimpleNamespace(
            stdout=json.dumps({"type": "result", "result": "ok", "session_id": "s"}), stderr="", returncode=0
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = ClaudeBackend(tmp_path)

    backend.run("summarize this", model=None, session_id=None, bare=True)
    assert captured["timeout"] is not None and captured["timeout"] > 0

    backend.run("do real work", model=None, session_id=None)
    assert captured["timeout"] is None  # interactive turns are not capped


def test_claude_backend_bare_run_timeout_returns_unusable_result(monkeypatch, tmp_path):
    # When the bare call times out, run() returns a non-zero result (not a raised exception)
    # so the summarizer falls back to the prompt-based message and the worker thread frees up.
    import subprocess

    def fake_run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout") or 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = ClaudeBackend(tmp_path)

    result = backend.run("summarize this", model="m", session_id="s", bare=True)
    assert result.exit_code != 0
    assert result.final_response == ""


def test_backends_expose_self_update_command(tmp_path):
    # aGiTrack runs these from its UNCONFINED proxy (automatic backend update) so a brew-based
    # updater isn't nested inside the agent's macOS sandbox. A user launch wrapper is honored.
    from agitrack.backends.opencode import OpenCodeBackend

    assert ClaudeBackend(tmp_path).update_command() == ["claude", "update"]
    assert OpenCodeBackend(repo=tmp_path).update_command() == ["opencode", "upgrade"]
    assert OpenCodeBackend(repo=tmp_path, launch_command=["wrap", "opencode"]).update_command() == [
        "wrap",
        "opencode",
        "upgrade",
    ]


def test_claude_backend_tolerates_leading_logs():
    backend = ClaudeBackend(Path("."))
    output = "starting up\n" + json.dumps({"type": "result", "result": "hi", "session_id": "s"})
    response, session_id, _model, _tokens = backend._parse_output(output)
    assert response == "hi"
    assert session_id == "s"


def test_claude_backend_picks_main_model_from_multi_model_usage():
    # Issue #24: modelUsage can contain several models for one invocation (e.g.
    # a Haiku sub-agent alongside the main model). The recorded model — which
    # also becomes --model on later runs — must be the main conversation model
    # (most output), not whichever dict key happens to come first.
    backend = ClaudeBackend(Path("."))
    output = json.dumps(
        {
            "type": "result",
            "result": "done",
            "session_id": "sess-1",
            "modelUsage": {
                "claude-haiku-4-5-20251001": {"inputTokens": 900, "outputTokens": 80},
                "claude-opus-4-8": {"inputTokens": 5000, "outputTokens": 2200},
            },
        }
    )
    _response, _session_id, model, _tokens = backend._parse_output(output)
    assert model == "claude-opus-4-8"

    # And it is not just "the larger usage dict last": reverse the ordering.
    output = json.dumps(
        {
            "type": "result",
            "result": "done",
            "session_id": "sess-1",
            "modelUsage": {
                "claude-opus-4-8": {"inputTokens": 5000, "outputTokens": 2200},
                "claude-haiku-4-5-20251001": {"inputTokens": 900, "outputTokens": 80},
            },
        }
    )
    _response, _session_id, model, _tokens = backend._parse_output(output)
    assert model == "claude-opus-4-8"


def test_claude_backend_prefers_explicit_top_level_model():
    backend = ClaudeBackend(Path("."))
    output = json.dumps(
        {
            "type": "result",
            "result": "done",
            "session_id": "sess-1",
            "model": "claude-opus-4-8",
            "modelUsage": {"claude-haiku-4-5-20251001": {"outputTokens": 999}},
        }
    )
    _response, _session_id, model, _tokens = backend._parse_output(output)
    assert model == "claude-opus-4-8"


def test_claude_backend_model_falls_back_to_total_volume():
    # No output recorded (e.g. cached/aborted turn): fall back to overall
    # token volume rather than dict order.
    backend = ClaudeBackend(Path("."))
    output = json.dumps(
        {
            "type": "result",
            "result": "done",
            "session_id": "sess-1",
            "modelUsage": {
                "claude-haiku-4-5-20251001": {"inputTokens": 10},
                "claude-opus-4-8": {"inputTokens": 800},
            },
        }
    )
    _response, _session_id, model, _tokens = backend._parse_output(output)
    assert model == "claude-opus-4-8"


def test_menu_key_defaults_and_validation(tmp_path):
    from agitrack.config import GlobalConfig

    config = GlobalConfig(tmp_path / "config.json")
    assert config.menu_key == "ctrl-g"
    assert config.menu_key_byte == b"\x07"
    assert config.menu_key_label == "Ctrl-G"
    assert config.is_shift_modified is False

    # A configured key is normalized and converted to its control byte.
    config.data["menu_key"] = "Ctrl+P"
    assert config.menu_key == "ctrl-p"
    assert config.menu_key_byte == b"\x10"
    assert config.menu_key_label == "Ctrl-P"
    assert config.is_shift_modified is False

    # Conflicting or invalid values fall back to the default, so a config
    # typo can never lock the user out of the menu.
    for bad in ("ctrl-c", "ctrl-m", "ctrl-i", "ctrl-j", "ctrl-h", "shift-g", "g", 7, None):
        config.data["menu_key"] = bad
        assert config.menu_key == "ctrl-g"


def test_menu_key_helpers_normalize_and_describe():
    from agitrack.config import settings as s

    # Canonicalization rejects invalid/reserved keys (so the startup picker can say no).
    assert s.normalize_menu_key("CTRL-G") == "ctrl-g"
    assert s.normalize_menu_key("Ctrl+Shift+G") == "ctrl+shift+g"
    for bad in ("ctrl-c", "ctrl-h", "ctrl-i", "ctrl-j", "ctrl-m", "g", "nonsense", 7, None):
        assert s.normalize_menu_key(bad) is None
    # Labels and the bytes aGiTrack matches against stdin.
    assert s.menu_key_label_for("ctrl-g") == "Ctrl-G"
    assert s.menu_key_label_for("ctrl+shift+g") == "Ctrl+Shift-G"
    assert s.menu_key_bytes_for("ctrl-g") == b"\x07"
    assert s.menu_key_bytes_for("ctrl-o") == b"\x0f"
    assert s.menu_key_bytes_for("ctrl+shift+g") == b"\x1b[103;6u"
    assert s.menu_key_is_shift("ctrl+shift+g") is True
    assert s.menu_key_is_shift("ctrl-g") is False


def test_menu_key_conflict_detection_and_suggestions():
    from agitrack.config import settings as s

    # Ctrl-G is flagged only inside VS Code (which binds it to "Go to Line").
    assert s.detect_menu_key_conflict("ctrl-g", {"TERM_PROGRAM": "vscode"})
    assert s.detect_menu_key_conflict("ctrl-g", {"VSCODE_INJECTION": "1"})
    assert s.detect_menu_key_conflict("ctrl-g", {"TERM_PROGRAM": "iTerm.app"}) is None
    assert s.detect_menu_key_conflict("ctrl-o", {"TERM_PROGRAM": "vscode"}) is None
    # Suggestions skip the current key and any that also conflict with the host.
    suggestions = s.suggest_menu_keys("ctrl-o", {"TERM_PROGRAM": "vscode"})
    assert "ctrl-o" not in suggestions
    assert all(s.normalize_menu_key(k) == k for k in suggestions)
    assert 1 <= len(suggestions) <= 3


def test_menu_key_shift_modified(tmp_path):
    from agitrack.config import GlobalConfig

    config = GlobalConfig(tmp_path / "config.json")

    # Test ctrl+shift+g format
    config.data["menu_key"] = "ctrl+shift+g"
    assert config.menu_key == "ctrl+shift+g"
    assert config.is_shift_modified is True
    assert config.menu_key_byte == b""  # Empty for shift-modified keys
    assert config.menu_key_sequence == b"\x1b[103;6u"  # CSI 103 ; 6 u (g=103, modifiers=6)
    assert config.menu_key_label == "Ctrl+Shift-G"

    # Test normalization
    config.data["menu_key"] = "Ctrl+Shift+P"
    assert config.menu_key == "ctrl+shift+p"
    assert config.is_shift_modified is True
    assert config.menu_key_sequence == b"\x1b[112;6u"  # p=112
    assert config.menu_key_label == "Ctrl+Shift-P"

    # Test that plain ctrl-<letter> still works
    config.data["menu_key"] = "ctrl-y"
    assert config.menu_key == "ctrl-y"
    assert config.is_shift_modified is False
    assert config.menu_key_byte == b"\x19"
    assert config.menu_key_sequence == b"\x19"  # Same as byte for plain keys
    assert config.menu_key_label == "Ctrl-Y"


# --- use_worktrees config (#9) ----------------------------------------------


def test_use_worktrees_defaults_true(tmp_path, monkeypatch):
    monkeypatch.setenv("AGITRACK_CONFIG_DIR", str(tmp_path))
    assert GlobalConfig().use_worktrees is True


def test_use_worktrees_config_opt_out(tmp_path, monkeypatch):
    monkeypatch.setenv("AGITRACK_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.json").write_text('{"use_worktrees": false}')
    assert GlobalConfig().use_worktrees is False


# --- no hand-written backend lists anywhere the user can see one ---------------------------
# Adding Codex left a trail of literal "claude / opencode" lists that nothing failed on: the
# settings menu offered three backends under a label that said the choice was Claude or
# OpenCode, `--help` advertised two, the learn page's engine picker could not offer a backend
# it did not list, and the learn page told Codex users their sessions were unsupported. Each of
# these pins a list to the registry so the next backend cannot repeat it.


def test_the_settings_menu_backend_label_names_every_backend():
    from proxy_helpers import make_runner

    runner = make_runner()
    entry = next(item for item in runner._settings_specs() if item["key"] == "default_backend")

    assert entry["options"] == available_backends()
    for name in available_backends():
        assert _label(name) in entry["label"]


def test_the_cli_help_epilog_names_every_backend(capsys):
    from agitrack.cli import main

    main(["--help"])  # argparse prints help and main returns; it does not raise
    help_text = capsys.readouterr().out

    for name in available_backends():
        assert name in help_text.split("Unrecognized arguments")[-1]


def test_the_backend_help_passthrough_resolves_every_backend():
    # `agitrack -- --help` used a literal name->executable map; a backend missing from it was
    # rejected as "Unknown backend" even though the rest of aGiTrack ran it fine.
    from agitrack.cli import _backend_command

    for name in available_backends():
        assert _backend_command(name)
    assert _backend_command("not-a-backend") is None


def test_the_sandbox_self_update_carve_out_covers_every_backend():
    from agitrack.proxy import sandbox

    assert set(sandbox._backend_exes()) == {
        make_proxy_agent(name).spawn_command(Path("."), session_id=None, resume=False)[0]
        for name in available_backends()
    }


def test_the_learn_pages_engine_picker_offers_every_backend(tmp_path):
    from agitrack.metrics.learn import learn_html

    html = learn_html(tmp_path)

    for name in available_backends():
        assert f'<option value="{name}">{name}</option>' in html


def test_the_storyline_engine_picker_offers_every_backend(tmp_path):
    from agitrack.metrics.story import story_html

    html = story_html(tmp_path)

    for name in available_backends():
        assert f'<option value="{name}">{name}</option>' in html


def test_the_learn_page_never_tells_a_backends_user_they_are_unsupported(tmp_path):
    # Both copies of the "run --backtrace instead" notice — the server-rendered one and the
    # browser-side one — named only Claude Code and OpenCode, i.e. told a Codex user their
    # sessions could not be reconstructed. They can.
    from agitrack.metrics.learn import _no_trace_message, learn_html

    message = _no_trace_message(0)
    html = learn_html(tmp_path)
    for name in available_backends():
        assert _label(name) in message
        assert _label(name) in html


def test_every_registered_backend_has_a_live_smoke_model():
    # The live suite (tests/test_live_backends.py, opt-in via `-m live`) is the only thing that
    # notices a backend CLI changing its output format. A backend added without an entry in its
    # model map gets no live coverage at all — and this guard runs in the default suite, where
    # the live tests themselves are deselected.
    import test_live_backends

    assert set(test_live_backends._SMOKE_MODELS) == set(test_live_backends._BACKENDS)
    assert set(test_live_backends._BACKENDS) == set(available_backends())
