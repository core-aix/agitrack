"""Tests for the Google Antigravity headless backend, proxy agent, hooks, setup, model selection, and pricing."""

from __future__ import annotations

import io
import json
import subprocess
from unittest.mock import patch

from agitrack.backends import agent_hooks, agy_settings, backend_class, backend_name, make_backend
from agitrack.backends.agy import AgyBackend
from agitrack.backends.proxy_agents import make_proxy_agent
from agitrack.backends.setup import install_hint
from agitrack.metrics.pricing import rates_for
from agitrack.proxy import sandbox
from agitrack.summaries.model_select import compatible_summarization_model, list_available_models, smallest_model


class _FakeProcess:
    def __init__(self, lines: list[str], returncode: int = 0) -> None:
        self.stdout = io.StringIO("".join(line + "\n" for line in lines))
        self._returncode = returncode
        self.killed = False

    def wait(self) -> int:
        return self._returncode

    def kill(self) -> None:
        self.killed = True


def test_agy_registered_in_headless_and_proxy_registries(tmp_path):
    assert backend_name("agy") == "agy"
    assert backend_class("agy") is AgyBackend
    backend = make_backend("agy", tmp_path)
    assert isinstance(backend, AgyBackend)
    assert backend.update_command() == ["agy", "update"]

    proxy = make_proxy_agent("agy")
    assert proxy.name == "agy"
    assert proxy.label == "Google Antigravity"
    assert proxy.spawn_command(tmp_path, session_id=None, resume=False) == ["agy"]
    assert proxy.spawn_command(tmp_path, session_id="cid-1", resume=True) == ["agy", "--resume", "cid-1"]
    assert proxy.spawn_command(tmp_path, session_id="cid-1", resume=True, executable=["wrap", "agy"]) == [
        "wrap",
        "agy",
        "--resume",
        "cid-1",
    ]


def test_agy_backend_run_parses_stream_json_and_attaches_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGY_HOME", str(tmp_path / "agy-home"))
    seen_cmd: list[str] = []
    seen_env: dict[str, str] = {}

    events = [
        json.dumps({"event": "init", "conversation_id": "conv-123"}),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-123",
                    "step_index": 1,
                    "state": "ACTIVE",
                    "step_type": "agent_response",
                    "text_delta": "Hello ",
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-123",
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "world!",
                    "usage": {
                        "input_tokens": 2000,
                        "cache_read_tokens": 500,
                        "output_tokens": 40,
                        "thinking_tokens": 15,
                    },
                },
            }
        ),
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-123",
                    "status": "SUCCESS",
                    "response": "Hello world!\n",
                    "usage": {
                        "input_tokens": 2000,
                        "cache_read_tokens": 500,
                        "output_tokens": 40,
                        "thinking_tokens": 15,
                    },
                },
            }
        ),
    ]

    def fake_popen(cmd, **kwargs):
        seen_cmd.extend(cmd)
        seen_env.update(kwargs.get("env") or {})
        return _FakeProcess(events, returncode=0)

    console = io.StringIO()
    with patch("agitrack.backends.agy.subprocess.Popen", side_effect=fake_popen):
        backend = AgyBackend(tmp_path, console_stream=console)
        result = backend.run("Say hi", model="gemini-4-neon-high", session_id=None, bare=False)

    assert result.exit_code == 0
    assert result.backend == "agy"
    assert result.session_id == "conv-123"
    assert result.model == "gemini-4-neon-high"
    assert result.final_response == "Hello world!"
    assert result.tokens.input == 2000
    assert result.tokens.cache_read == 500
    assert result.tokens.context == 2500
    assert result.tokens.reasoning == 15
    assert result.tokens.output == 25
    assert result.tokens.total == 40
    assert "Hello world!" in console.getvalue()
    assert "-p=Say hi" in seen_cmd
    assert "--settings" in seen_cmd
    assert seen_env.get(agy_settings.INTERNAL_CALL_ENV) == "1"


def test_agy_backend_bare_run_uses_low_effort_no_echo_and_marks_programmatic(tmp_path, monkeypatch):
    home = tmp_path / "agy-home"
    home.mkdir()
    monkeypatch.setenv("AGY_HOME", str(home))
    seen_cmd: list[str] = []

    events = [
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "bare-conv-1",
                    "status": "SUCCESS",
                    "response": "Add Antigravity support",
                    "usage": {"input_tokens": 300, "output_tokens": 10, "thinking_tokens": 2, "cache_read_tokens": 0},
                },
            }
        )
    ]

    def fake_popen(cmd, **kwargs):
        seen_cmd.extend(cmd)
        return _FakeProcess(events, returncode=0)

    console = io.StringIO()
    with patch("agitrack.backends.agy.subprocess.Popen", side_effect=fake_popen):
        result = AgyBackend(tmp_path, console_stream=console).run(
            "trace text",
            model=None,
            session_id=None,
            bare=True,
            system_prompt="Summarize in one line.",
        )

    assert result.final_response == "Add Antigravity support"
    assert console.getvalue() == ""  # bare runs never echo to host terminal
    assert "--disable-slash-commands" in seen_cmd
    assert "--effort" in seen_cmd and "low" in seen_cmd
    assert "--settings" not in seen_cmd  # bare runs do not grant write permissions
    assert any(arg.startswith("-p=Summarize in one line.") for arg in seen_cmd)

    from agitrack.transcripts import agy

    assert "bare-conv-1" in agy._programmatic_ids()


def test_agy_settings_hooks_install_preserve_user_and_clean_up(tmp_path):
    # Pre-existing user hook in .agents/hooks.json must survive our install & removal
    theirs = {"user-linter": {"PostToolUse": [{"matcher": "write_file", "hooks": [{"command": "./lint.sh"}]}]}}
    (tmp_path / ".agents").mkdir()
    (tmp_path / agy_settings.HOOKS_RELPATH).write_text(json.dumps(theirs), encoding="utf-8")

    assert agent_hooks.install_commit_guidance(tmp_path, "agy") is True
    assert agent_hooks.install_agent_autostart(tmp_path, "agy") is True
    assert "agy" in agent_hooks.installed_autostart_backends(tmp_path)

    data = json.loads((tmp_path / agy_settings.HOOKS_RELPATH).read_text(encoding="utf-8"))
    assert "user-linter" in data
    assert agy_settings.SESSION_NOTE_NAME in data
    assert agy_settings.AGENT_AUTOSTART_NAME in data
    note_cmd = data[agy_settings.SESSION_NOTE_NAME]["SessionStart"][0]["command"]
    auto_cmd = data[agy_settings.AGENT_AUTOSTART_NAME]["SessionStart"][0]["command"]
    assert "--agy-session-note" in note_cmd
    assert "--autostart-on-agent" in auto_cmd
    assert "--agy-hook" in auto_cmd

    assert agent_hooks.remove_commit_guidance(tmp_path) is True
    assert agent_hooks.remove_agent_autostart(tmp_path) is True
    assert agent_hooks.installed_autostart_backends(tmp_path) == []

    remaining = json.loads((tmp_path / agy_settings.HOOKS_RELPATH).read_text(encoding="utf-8"))
    assert remaining == theirs


def test_agy_settings_deletes_hooks_file_when_ours_alone(tmp_path):
    assert agy_settings.install_agent_autostart_hook(tmp_path) is True
    assert (tmp_path / agy_settings.HOOKS_RELPATH).exists()
    assert agy_settings.remove_agent_autostart_hook(tmp_path) is True
    assert not (tmp_path / agy_settings.HOOKS_RELPATH).exists()
    assert not (tmp_path / ".agents").exists()


def test_agy_session_note_payload_shape_and_internal_suppression(capsys, monkeypatch):
    monkeypatch.delenv(agy_settings.INTERNAL_CALL_ENV, raising=False)
    assert agy_settings.print_session_note(tracker_known_running=True) == 0
    payload = json.loads(capsys.readouterr().out)
    msg = payload["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "aGiTrack" in msg

    monkeypatch.setenv(agy_settings.INTERNAL_CALL_ENV, "1")
    assert agy_settings.print_session_note(tracker_known_running=True) == 0
    assert capsys.readouterr().out == ""


def test_agy_model_selection_and_pricing():
    fake_stdout = (
        "\r⠋ Fetching available models...\rgemini-4-neon-high             Gemini 4 Neon (High)\n"
        "gemini-3.8-flash-high          Gemini 3.8 Flash (High)\n"
        "gemini-3.8-flash-low           Gemini 3.8 Flash (Low)\n"
        "claude-opus-5-5-high           Claude Opus 5.5 (High)\n"
    )
    fake_proc = subprocess.CompletedProcess(["agy", "models"], returncode=0, stdout=fake_stdout, stderr="")
    with patch("agitrack.summaries.model_select.subprocess.run", return_value=fake_proc):
        models = list_available_models("agy")

    assert models[0] == "gemini-3.8-flash-low"
    assert smallest_model("agy", models) == "gemini-3.8-flash-low"
    assert compatible_summarization_model("agy", "gemini-3.8-flash-low") == "gemini-3.8-flash-low"
    assert compatible_summarization_model("agy", "anthropic/claude-haiku-4-5") is None

    # Effort suffixes strip cleanly onto the bundled price table
    neon = rates_for("agy", "gemini-4-neon-high")
    assert neon is not None and neon.input > 0 and neon.output > 0
    flash = rates_for("agy", "gemini-3.8-flash-low")
    assert flash is not None and flash.input < neon.input
    claude_on_agy = rates_for("agy", "claude-opus-5-5-high")
    assert claude_on_agy is not None and claude_on_agy.input > 0


def test_agy_install_hint_and_sandbox_writable_dir():
    hint = install_hint("agy")
    assert "Google Antigravity" in hint
    assert "antigravity.google" in hint
    assert "install.sh" in hint
    assert "install.ps1" in hint
    assert "npm install" not in hint

    writable = sandbox.agent_writable_dirs()
    assert any(p.endswith(".gemini") for p in writable)
