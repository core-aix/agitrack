from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import IO

from agitrack.backends.agy_settings import internal_call_env
from agitrack.backends.base import AgentResult, TokenUsage
from agitrack.proc import UTF8_TEXT, console_isolation_kwargs, resolve_subprocess_command

# Cap a ``bare`` (summarizer / lesson) call so a stalled run cannot hang commit summaries.
_SUMMARIZER_TIMEOUT_SECONDS = 90

# Cheapest reasoning effort for bare (summarizer) runs.
_SUMMARIZER_EFFORT = "low"

# Default permission rule for non-bare headless coding runs (`agitrack --prompt` / shell mode):
# allow file edits/reads without auto-approving arbitrary shell commands (parallels Claude's
# `--permission-mode acceptEdits`). Ignored on bare runs and whenever the user passes their own
# permission/settings/mode flag via backend_args.
_CODING_PERMISSIONS_SETTINGS = json.dumps({"permissions": {"allow": ["write_file(*)", "edit_file(*)", "read_file(*)"]}})

_EFFORT_SUFFIXES = ("-xhigh", "-high", "-medium", "-low", "-max")
_MAX_DIAGNOSTIC_LINES = 12


class AgyBackend:
    name = "agy"

    def __init__(
        self,
        repo: Path,
        *,
        verbose: bool = False,
        backend_args: list[str] | None = None,
        launch_command: list[str] | None = None,
        console_stream=None,
    ) -> None:
        self.repo = repo
        self.verbose = verbose
        self._console = console_stream if console_stream is not None else sys.stdout
        self.backend_args = list(backend_args or [])
        self.launch_command = list(launch_command or [])

    def update_command(self) -> list[str] | None:
        return [*(self.launch_command or ["agy"]), "update"]

    def run(
        self,
        prompt: str,
        *,
        model: str | None,
        session_id: str | None,
        bare: bool = False,
        system_prompt: str | None = None,
        commit_guidance: bool = True,
        timeout_seconds: int | None = None,
    ) -> AgentResult:
        effective_prompt = f"{system_prompt}\n\n{prompt}" if (bare and system_prompt) else prompt
        head = list(self.launch_command or ["agy"])
        command = [*head, "--output-format", "stream-json"]

        pinned_model = _pinned_model(self.backend_args)
        chosen_model = pinned_model or model
        if model and pinned_model is None:
            command.extend(["--model", model])

        if session_id and not bare:
            command.extend(["--resume", session_id])

        if bare:
            command.append("--disable-slash-commands")
            if not _has_flag(self.backend_args, "--effort") and not _model_carries_effort(chosen_model):
                command.extend(["--effort", _SUMMARIZER_EFFORT])
        else:
            if not _has_any_flag(self.backend_args, ("--dangerously-skip-permissions", "--settings", "--mode")):
                command.extend(["--settings", _CODING_PERMISSIONS_SETTINGS])

        command.extend(self.backend_args)
        # Attach with `=` so a prompt starting with `-` is never misparsed as a flag (verified
        # against live `agy`, which errors when `-p` is followed by a flag-shaped token).
        command.append(f"-p={effective_prompt}")

        # Snapshot prior transcript step count before resuming so we can compute exact per-turn
        # tokens even when Antigravity's `result.usage` reports cumulative conversation totals.
        prior_rows = 0
        if session_id and not bare:
            prior_rows = _transcript_row_count(session_id)

        process = subprocess.Popen(
            resolve_subprocess_command(command),
            cwd=self.repo,
            env=internal_call_env(),
            **UTF8_TEXT,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            stdout=subprocess.PIPE,
            **console_isolation_kwargs(detach_stdin=False),
        )
        watchdog: threading.Timer | None = None
        if bare:
            watchdog = threading.Timer(timeout_seconds or _SUMMARIZER_TIMEOUT_SECONDS, process.kill)
            watchdog.daemon = True
            watchdog.start()
        try:
            final_response, parsed_session_id, stream_tokens, result_tokens, error = self._read_events(
                process.stdout, stream_console=not bare
            )
            exit_code = process.wait()
        finally:
            if watchdog is not None:
                watchdog.cancel()

        resolved_session_id = parsed_session_id or session_id
        tokens = self._select_turn_tokens(
            resumed=bool(session_id and not bare),
            session_id=resolved_session_id,
            prior_rows=prior_rows,
            stream_tokens=stream_tokens,
            result_tokens=result_tokens,
        )

        resolved_model = pinned_model or model
        if not resolved_model and resolved_session_id:
            from agitrack.transcripts.agy import session_model

            resolved_model = session_model(resolved_session_id)
        if not resolved_model:
            from agitrack.transcripts.agy import configured_model

            resolved_model = configured_model()
        if resolved_model:
            from agitrack.transcripts.agy import _split_model_and_effort

            resolved_model, _ = _split_model_and_effort(resolved_model)

        if bare and parsed_session_id:
            from agitrack.transcripts.agy import mark_programmatic

            mark_programmatic(parsed_session_id)

        if exit_code != 0 and not final_response.strip() and error:
            final_response = error

        return AgentResult(
            backend=self.name,
            session_id=resolved_session_id,
            model=resolved_model,
            final_response=final_response.strip(),
            exit_code=exit_code,
            tokens=tokens,
        )

    def _select_turn_tokens(
        self,
        *,
        resumed: bool,
        session_id: str | None,
        prior_rows: int,
        stream_tokens: TokenUsage,
        result_tokens: TokenUsage | None,
    ) -> TokenUsage:
        """Pick exact per-turn tokens.

        On a fresh conversation, ``result.usage`` already equals the exact sum of every
        ``PLANNER_RESPONSE`` step in the turn (including thinking_tokens). On a resumed
        conversation, ``result.usage`` is cumulative across all turns, so prefer the new rows
        appended to the session's transcript (or the streamed per-step usages when no local
        transcript is present)."""
        if not resumed:
            if result_tokens is not None and _has_usage(result_tokens):
                return result_tokens
            return stream_tokens
        if session_id and prior_rows > 0:
            delta = _transcript_tokens_since(session_id, prior_rows)
            if delta is not None and _has_usage(delta):
                return delta
        if _has_usage(stream_tokens):
            return stream_tokens
        return result_tokens or TokenUsage()

    def _read_events(
        self, output: IO[str] | None, *, stream_console: bool = True
    ) -> tuple[str, str | None, TokenUsage, TokenUsage | None, str]:
        """Consume ``agy --output-format stream-json`` NDJSON events."""
        if output is None:
            return "", None, TokenUsage(), None, ""

        streamed_text: list[str] = []
        result_response = ""
        errors: list[str] = []
        diagnostics: list[str] = []
        session_id: str | None = None
        stream_tokens = TokenUsage()
        result_tokens: TokenUsage | None = None
        printed_any = False

        for raw_line in output:
            line = raw_line.strip()
            if not line:
                continue
            if not line.startswith("{"):
                diagnostics.append(line)
                del diagnostics[:-_MAX_DIAGNOSTIC_LINES]
                if self.verbose:
                    print(line)
                continue
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue

            cid = event.get("conversation_id")
            if isinstance(cid, str) and cid.strip():
                session_id = cid.strip()

            kind = str(event.get("event") or "")
            if kind == "step_update":
                update = event.get("step_update")
                if not isinstance(update, dict):
                    continue
                ucid = update.get("conversation_id")
                if isinstance(ucid, str) and ucid.strip():
                    session_id = ucid.strip()
                step_type = str(update.get("step_type") or "")
                state = str(update.get("state") or "")
                delta = update.get("text_delta")
                if step_type == "agent_response" and isinstance(delta, str) and delta:
                    streamed_text.append(delta)
                    if stream_console:
                        print(delta, end="", file=self._console, flush=True)
                        printed_any = True
                if state == "DONE" and isinstance(update.get("usage"), dict):
                    stream_tokens.add(self._usage(update["usage"]))
                err = update.get("error")
                if isinstance(err, str) and err.strip():
                    errors.append(err.strip())
                continue

            if kind == "result":
                result = event.get("result")
                if not isinstance(result, dict):
                    continue
                rcid = result.get("conversation_id")
                if isinstance(rcid, str) and rcid.strip():
                    session_id = rcid.strip()
                resp = result.get("response")
                if isinstance(resp, str) and resp.strip():
                    result_response = resp.strip()
                if isinstance(result.get("usage"), dict):
                    result_tokens = self._usage(result["usage"])
                err = result.get("error")
                if isinstance(err, str) and err.strip():
                    errors.append(err.strip())
                continue

            # Tolerate plain `--output-format json` single-object output if ever returned.
            if "status" in event and "response" in event:
                resp = event.get("response")
                if isinstance(resp, str) and resp.strip():
                    result_response = resp.strip()
                if isinstance(event.get("usage"), dict):
                    result_tokens = self._usage(event["usage"])
                err = event.get("error")
                if isinstance(err, str) and err.strip():
                    errors.append(err.strip())

        if printed_any and stream_console:
            joined = "".join(streamed_text)
            if not joined.endswith("\n"):
                print("", file=self._console)

        final_response = result_response or "".join(streamed_text).strip()
        reason = errors[-1] if errors else "\n".join(diagnostics)
        return final_response, session_id, stream_tokens, result_tokens, reason.strip()

    def _usage(self, usage: object) -> TokenUsage:
        """Convert Antigravity's ``usage`` dict into aGiTrack's :class:`TokenUsage`.

        Matches ``agitrack.transcripts.agy._step_tokens``: ``input_tokens`` is fresh input
        (separate from ``cache_read_tokens``), and ``output_tokens`` includes
        ``thinking_tokens``."""
        if not isinstance(usage, dict):
            return TokenUsage()
        inp = _int(usage.get("input_tokens"))
        cache_read = _int(usage.get("cache_read_tokens"))
        cache_write = _int(usage.get("cache_write_tokens"))
        output_total = _int(usage.get("output_tokens"))
        thinking = _int(usage.get("thinking_tokens") or usage.get("reasoning_tokens"))
        context = inp + cache_read
        return TokenUsage(
            context=context or None,
            total=output_total,
            input=inp,
            output=max(0, output_total - thinking),
            reasoning=thinking,
            cache_read=cache_read,
            cache_write=cache_write,
        )


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _has_usage(tokens: TokenUsage) -> bool:
    return bool(tokens.input or tokens.output or tokens.reasoning or tokens.cache_read or tokens.total)


def _pinned_model(backend_args: list[str]) -> str | None:
    for index, arg in enumerate(backend_args):
        if arg == "--model" and index + 1 < len(backend_args):
            return backend_args[index + 1]
        if arg.startswith("--model="):
            return arg.split("=", 1)[1] or None
    return None


def _has_flag(backend_args: list[str], flag: str) -> bool:
    return any(arg == flag or arg.startswith(f"{flag}=") for arg in backend_args)


def _has_any_flag(backend_args: list[str], flags: tuple[str, ...]) -> bool:
    return any(_has_flag(backend_args, flag) for flag in flags)


def _model_carries_effort(model: str | None) -> bool:
    if not model:
        return False
    lowered = model.strip().lower()
    return any(lowered.endswith(suffix) for suffix in _EFFORT_SUFFIXES)


def _transcript_row_count(session_id: str) -> int:
    from agitrack.transcripts.agy import _read_rows, session_transcript_path

    path = session_transcript_path(session_id)
    if path is None:
        return 0
    return len(_read_rows(path))


def _transcript_tokens_since(session_id: str, start_index: int) -> TokenUsage | None:
    from agitrack.transcripts.agy import _read_rows, _step_tokens, session_transcript_path

    path = session_transcript_path(session_id)
    if path is None:
        return None
    rows = _read_rows(path)
    if len(rows) <= start_index:
        return None
    total = TokenUsage()
    for row in rows[start_index:]:
        if str(row.get("type") or "").upper() == "PLANNER_RESPONSE":
            total.add(_step_tokens(row))
    return total
