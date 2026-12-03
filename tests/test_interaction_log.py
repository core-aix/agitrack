"""The dashboard's interaction-log export (agitrack/metrics/interaction_log.py, `/export-log`).

Built on a real temp repository with real aGiTrack commit messages, so the export reads exactly
what the dashboard reads."""

from __future__ import annotations

import csv
import io
import json
import subprocess
from pathlib import Path

from agitrack.commits import build_agent_commit_message
from agitrack.git import GitRepo
from agitrack.metrics.interaction_log import DEFAULT_INCLUDE, parse_include, resolve_zone
from agitrack.metrics.server import RepoScope

T0 = 1_792_685_674  # a fixed moment, so the rendered times are known


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _repo(tmp_path: Path) -> GitRepo:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    return GitRepo(tmp_path)


def _turn(repo: GitRepo, n: int, trace: list[dict], *, started: int, ended: int, backend: str = "claude") -> None:
    (repo.repo / "a.txt").write_text(f"change {n}\n", encoding="utf-8")
    _git(repo.repo, "add", "a.txt")
    message = build_agent_commit_message(
        latest_prompt=trace[0]["content"],
        trace=trace,
        backend=backend,
        backend_session_id=f"session-{backend}",
        agitrack_session_id="sid",
        model="opus" if backend == "claude" else "gpt-5",
        token_usage={"output": 10 * n, "input": 5},
        session_name="s",
        started_at=started,
        ended_at=ended,
    )
    _git(repo.repo, "commit", "-q", "-m", message)


def _seeded(tmp_path: Path) -> GitRepo:
    repo = _repo(tmp_path)
    _turn(
        repo,
        1,
        [
            {"role": "user", "content": "Add a greeting", "at": T0},
            {"role": "user", "content": "In French, please", "at": T0 + 60, "starts_turn": False},
            {"role": "agent", "content": "Added `bonjour` to a.txt."},
        ],
        started=T0,
        ended=T0 + 120,
    )
    _turn(
        repo,
        2,
        [
            {"role": "user", "content": "Now make it louder", "at": T0 + 600},
            {"role": "agent", "content": "Made it BONJOUR."},
        ],
        started=T0 + 600,
        ended=T0 + 660,
        backend="codex",
    )
    return repo


def _export(repo: GitRepo, **params: str):
    query = {key: [value] for key, value in params.items()}
    response = RepoScope(repo).get("/export-log", query)
    assert response is not None and response.status == 200
    return response


def test_the_export_lists_every_message_in_order_with_when_it_was_sent(tmp_path):
    repo = _seeded(tmp_path)
    response = _export(repo, format="json", tz="UTC")
    assert response.content_type.startswith("application/json")
    assert 'attachment; filename="agitrack-log-' in response.headers["Content-Disposition"]
    data = json.loads(response.body)
    messages = [(m["role"], m["text"], m["at"], m["approximate_time"]) for t in data["turns"] for m in t["messages"]]
    assert messages == [
        ("user", "Add a greeting", "2026-10-22T16:14:34+00:00", False),
        ("user", "In French, please", "2026-10-22T16:15:34+00:00", False),
        ("agent", "Added `bonjour` to a.txt.", "2026-10-22T16:16:34+00:00", False),
        ("user", "Now make it louder", "2026-10-22T16:24:34+00:00", False),
        ("agent", "Made it BONJOUR.", "2026-10-22T16:25:34+00:00", False),
    ]
    assert [(t["backend"], t["model"]) for t in data["turns"]] == [("claude", "opus"), ("codex", "gpt-5")]
    assert "tokens" not in data["turns"][0]  # not asked for by default


def test_only_what_was_chosen_goes_into_the_file(tmp_path):
    repo = _seeded(tmp_path)
    data = json.loads(_export(repo, format="json", tz="UTC", include="user,tokens").body)
    assert {m["role"] for t in data["turns"] for m in t["messages"]} == {"user"}
    turn = data["turns"][0]
    assert turn["tokens"]["output"] == 10
    assert "backend" not in turn and "commit" not in turn

    text = _export(repo, format="markdown", tz="UTC", include="agent").body.decode()
    assert "Made it BONJOUR." in text
    assert "Add a greeting" not in text
    assert "commit " not in text.split("Times marked", 1)[1]


def test_the_export_follows_the_page_filters_unless_the_whole_branch_is_asked_for(tmp_path):
    repo = _seeded(tmp_path)
    filtered = json.loads(_export(repo, format="json", tz="UTC", backend="codex").body)
    assert [m["text"] for t in filtered["turns"] for m in t["messages"]] == ["Now make it louder", "Made it BONJOUR."]
    assert filtered["filters"] == "backend codex"

    searched = json.loads(_export(repo, format="json", tz="UTC", q="french", qin="user").body)
    assert len(searched["turns"]) == 1

    everything = json.loads(_export(repo, format="json", tz="UTC", backend="codex", scope="all").body)
    assert len(everything["turns"]) == 2


def test_csv_and_text_carry_one_message_per_row_in_the_readers_time_zone(tmp_path):
    repo = _seeded(tmp_path)
    # The page always sends the zone's offset beside its name: Windows Python has no tz database,
    # so there the name cannot be resolved and the offset is what places the times.
    rows = list(csv.reader(io.StringIO(_export(repo, format="csv", tz="Europe/London", tzoff="60").body.decode())))
    assert rows[0][:4] == ["time", "approximate_time", "role", "text"]
    assert rows[1][:4] == ["2026-10-22T17:14:34+01:00", "no", "user", "Add a greeting"]
    assert len(rows) == 6

    text = _export(repo, format="text", tz="UTC").body.decode()
    assert "[2026-10-22 16:24:34] USER:\nNow make it louder" in text


def test_include_parsing_and_zone_fallbacks():
    assert parse_include(None) == DEFAULT_INCLUDE
    assert parse_include("user,bogus") == frozenset({"user"})
    assert resolve_zone("Not/AZone", 90).utcoffset(None).total_seconds() == 5400
    assert resolve_zone("", 0).utcoffset(None).total_seconds() == 0


def test_the_page_asks_for_what_the_dialog_chose_with_the_filters_it_shows(tmp_path):
    # Runs the real dashboard script under node: the request the dialog makes carries the
    # format, the chosen pieces, the reader's zone, the filter bar and the log search, and
    # "the whole branch" drops every filter but the branch.
    from tests.test_dashboard import _boot_the_page

    shown = _boot_the_page(
        tmp_path,
        answers={"log": None, "data": None},
        then="""
state.backend = "codex"; state.q = "french"; state.qin = "user";
const filtered = exportQuery({scope: "filtered", format: "csv", zone: "utc", include: ["user", "agent"]});
const all = exportQuery({scope: "all", format: "json", zone: "utc", include: ["user"]});
globalThis.out = {filtered, all};
""",
    )
    filtered = dict(pair.split("=", 1) for pair in shown["out"]["filtered"].split("&"))
    assert filtered["format"] == "csv" and filtered["include"] == "user%2Cagent" and filtered["tz"] == "UTC"
    assert filtered["backend"] == "codex" and filtered["q"] == "french" and filtered["qin"] == "user"
    assert "backend=" not in shown["out"]["all"] and "scope=all" in shown["out"]["all"]


def test_the_dashboard_offers_the_export_dialog(tmp_path):
    from agitrack.metrics.web import shell_html

    page = shell_html(_repo(tmp_path))
    assert 'id="exportlog"' in page and 'id="exportdlg"' in page
    for piece in ("user", "agent", "notes", "pending", "commit", "engine", "session", "tokens"):
        assert f'name="include" value="{piece}"' in page
