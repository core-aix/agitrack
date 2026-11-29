import pytest

import agitrack.backends.setup as bs
from agitrack.backends.setup import BackendUnavailable, ensure_installed_backend, select_default_backend
from agitrack.backends.proxy_agents import available_backends
from agitrack.config import GlobalConfig


class FakeConfig:
    def __init__(self):
        self._backend = None
        self.saved = []
        self.summarization_model: str | None = None

    @property
    def default_backend(self):
        return self._backend

    @default_backend.setter
    def default_backend(self, value):
        self._backend = value
        self.saved.append(value)


def _inputs(*values):
    iterator = iter(values)
    return lambda _prompt: next(iterator)


def test_available_backends_is_alphabetical():
    # Sorted, and every registered backend is present. Asserted as a property rather than a
    # literal list so registering a backend doesn't require editing this test — the ordering
    # is what the first-run menu's numbering depends on.
    assert available_backends() == sorted(available_backends())
    assert {"claude", "codex", "opencode"} <= set(available_backends())


def test_backend_installed_uses_executable_lookup(monkeypatch):
    # backend_installed resolves through which_executable (Windows-aware), not raw shutil.which.
    monkeypatch.setattr(bs, "which_executable", lambda exe: "/usr/bin/" + exe if exe == "claude" else None)
    assert bs.backend_installed("claude") is True
    assert bs.backend_installed("opencode") is False


def test_select_default_backend_all_installed_defaults_to_first(monkeypatch):
    # All installed: nothing to install, but the user IS asked which to make the default;
    # a bare Enter (empty) takes the first listed backend.
    monkeypatch.setattr(bs, "backend_installed", lambda name: True)
    first = available_backends()[0]
    config = FakeConfig()
    chosen = select_default_backend(config, input_fn=_inputs(""), output_fn=lambda _s: None)
    assert chosen == first
    assert config.saved == [first]


def test_select_default_backend_two_installed_user_picks_second(monkeypatch):
    # All installed: the choose-default prompt lets the user pick #2 as the default. The menu is
    # the alphabetical backend list, so the expected name is read from it rather than hard-coded
    # — registering a backend renumbers the menu and would otherwise silently invert this test.
    monkeypatch.setattr(bs, "backend_installed", lambda name: True)
    second = available_backends()[1]
    config = FakeConfig()
    chosen = select_default_backend(config, input_fn=_inputs("2"), output_fn=lambda _s: None)
    assert chosen == second
    assert config.saved == [second]


def test_select_default_backend_single_list_only(monkeypatch):
    # The backends are listed exactly ONCE (with install status); the default is chosen from
    # that same list — no duplicate "Agent backends" / "Which … default" listings.
    monkeypatch.setattr(bs, "backend_installed", lambda name: True)
    first = available_backends()[0]
    config = FakeConfig()
    lines: list[str] = []
    chosen = select_default_backend(config, input_fn=_inputs(""), output_fn=lines.append)
    assert chosen == first
    assert sum(1 for line in lines if "claude (installed)" in line) == 1  # listed only once


def test_select_default_backend_enter_keeps_installed_default(monkeypatch):
    # Exactly one backend installed (opencode): Enter accepts it as the default (it's the listed
    # default) without installing anything.
    monkeypatch.setattr(bs, "backend_installed", lambda name: name == "opencode")
    config = FakeConfig()
    chosen = select_default_backend(
        config,
        input_fn=_inputs(""),
        output_fn=lambda _s: None,
        install_fn=lambda name, input_fn, output_fn: pytest.fail("Enter on the installed default must not install"),
    )
    assert chosen == "opencode"


def test_select_default_backend_explains_how_to_switch(monkeypatch):
    # After the default is chosen, the user is told how to change it later: per-run --backend
    # and the in-app settings menu (repo or global scope).
    monkeypatch.setattr(bs, "backend_installed", lambda name: True)
    lines: list[str] = []
    select_default_backend(FakeConfig(), input_fn=_inputs("1"), output_fn=lines.append)
    text = "\n".join(lines)
    assert "--backend" in text
    assert "Settings" in text and "scope" in text.lower()


def test_select_default_backend_skip_keeps_installed_default(monkeypatch):
    # claude installed, opencode not; user is asked but presses Enter to skip → default claude.
    monkeypatch.setattr(bs, "backend_installed", lambda name: name == "claude")
    config = FakeConfig()
    chosen = select_default_backend(
        config,
        input_fn=_inputs(""),  # skip installing opencode
        output_fn=lambda _s: None,
        install_fn=lambda name, input_fn, output_fn: pytest.fail("skip must not install anything"),
    )
    assert chosen == "claude"


def test_select_default_backend_installs_chosen_uninstalled(monkeypatch):
    # First backend installed, the rest not; the user picks '2' as the default → that backend is
    # installed first AND becomes the default (one unified prompt: the number is the default).
    first, second = available_backends()[:2]
    installs = []
    monkeypatch.setattr(bs, "backend_installed", lambda name: name == first or name in installs)
    config = FakeConfig()
    # "2" picks it; "y" confirms the install, which is no longer implicit — typing a number
    # used to run `curl … | bash` immediately, with no y/N and no abort.
    chosen = select_default_backend(
        config,
        input_fn=_inputs("2", "y"),
        output_fn=lambda _s: None,
        install_fn=lambda name, input_fn, output_fn: installs.append(name) or True,
    )
    assert installs == [second]
    assert chosen == second


def test_ensure_installed_backend_returns_installed_backend(monkeypatch):
    monkeypatch.setattr(bs, "backend_installed", lambda name: True)
    assert ensure_installed_backend("opencode", FakeConfig(), interactive=True) == "opencode"


def test_ensure_installed_backend_switches_to_installed_alternative(monkeypatch):
    monkeypatch.setattr(bs, "backend_installed", lambda name: name == "claude")
    config = FakeConfig()
    resolved = ensure_installed_backend(
        "opencode", config, interactive=True, input_fn=_inputs("claude"), output_fn=lambda _s: None
    )
    assert resolved == "claude"
    assert config.saved == ["claude"]


def test_ensure_installed_backend_non_interactive_raises(monkeypatch):
    monkeypatch.setattr(bs, "backend_installed", lambda name: False)
    with pytest.raises(BackendUnavailable):
        ensure_installed_backend("opencode", FakeConfig(), interactive=False)


def test_ensure_installed_backend_quit_raises(monkeypatch):
    monkeypatch.setattr(bs, "backend_installed", lambda name: False)
    with pytest.raises(BackendUnavailable):
        ensure_installed_backend(
            "opencode", FakeConfig(), interactive=True, input_fn=_inputs("q"), output_fn=lambda _s: None
        )


def test_global_config_has_default_backend(tmp_path):
    config = GlobalConfig(tmp_path / "config.json")
    assert config.has_default_backend() is False
    config.default_backend = "claude"
    assert GlobalConfig(tmp_path / "config.json").has_default_backend() is True


def test_select_default_summarizer_model_saves_recommended_smallest(monkeypatch):
    import agitrack.summaries.model_select as ms
    from agitrack.backends.setup import select_default_summarizer_model

    monkeypatch.setattr(
        ms, "list_available_models", lambda name: ["claude-haiku-4-5-20251001", "claude-sonnet-4-6", "claude-opus-4-8"]
    )
    config = FakeConfig()
    # Default (1) is the smallest (Haiku), saved as the global summarizer model.
    select_default_summarizer_model(config, "claude", input_fn=_inputs(""), output_fn=lambda _s: None)
    assert config.summarization_model == "claude-haiku-4-5-20251001"


def test_select_default_summarizer_model_same_as_session(monkeypatch):
    import agitrack.summaries.model_select as ms
    from agitrack.backends.setup import select_default_summarizer_model

    monkeypatch.setattr(ms, "list_available_models", lambda name: ["claude-haiku-4-5-20251001", "claude-sonnet-4-6"])
    config = FakeConfig()
    # The last option ("same as session") clears the model → None.
    select_default_summarizer_model(config, "claude", input_fn=_inputs("3"), output_fn=lambda _s: None)
    assert config.summarization_model is None


def test_select_default_summarizer_model_noop_when_models_unlistable(monkeypatch):
    import agitrack.summaries.model_select as ms
    from agitrack.backends.setup import select_default_summarizer_model

    monkeypatch.setattr(ms, "list_available_models", lambda name: [])
    config = FakeConfig()
    config.summarization_model = "preset"
    select_default_summarizer_model(config, "opencode", input_fn=_inputs(), output_fn=lambda _s: None)
    assert config.summarization_model == "preset"  # left unchanged, no prompt shown


def test_select_default_summarizer_model_opencode_defaults_to_session_model(monkeypatch):
    # OpenCode has no known size ordering (smallest_model → None), so the summarizer defaults to
    # the SAME model as the coding session (summarization_model = None) WITHOUT prompting —
    # rather than the old behaviour of picking an arbitrary first-listed model.
    import agitrack.summaries.model_select as ms
    from agitrack.backends.setup import select_default_summarizer_model

    monkeypatch.setattr(ms, "list_available_models", lambda name: ["openai/gpt-x", "anthropic/claude-y"])
    config = FakeConfig()
    config.summarization_model = "preset"

    def _no_input(_prompt):
        pytest.fail("the OpenCode summarizer default must not prompt")

    select_default_summarizer_model(config, "opencode", input_fn=_no_input, output_fn=lambda _s: None)
    assert config.summarization_model is None  # None = use the session/coding model at run time
