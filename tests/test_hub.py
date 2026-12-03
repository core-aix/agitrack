"""One dashboard, one port, every repository: the registry, the routing, and which view opens.

These cover the pieces that make a single dashboard able to stand in for what used to be a daemon
per repository per view: a user-wide list of repositories, path-based mounts over the existing
scopes, and the rule that decides whether a repository opens on aGiTrack's own tracking or on the
reconstruction of its past agent sessions.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agitrack import repos as repo_registry
from agitrack.git import GitRepo
from agitrack.metrics import hub


@pytest.fixture(autouse=True)
def _isolated_registry(tmp_path, monkeypatch):
    """Keep every test out of the developer's real ~/.agitrack/repos.json."""
    monkeypatch.setenv("AGITRACK_CONFIG_DIR", str(tmp_path / "config"))
    # Routing tests assert WHERE a navigation lands, so the view choice is given all the time it
    # needs; how slow probes are answered has its own tests (which set the budget themselves).
    monkeypatch.setattr(hub, "_CHOOSE_BUDGET_SECONDS", 30.0)


def _repo(tmp_path: Path, name: str, *, armed: bool = True) -> GitRepo:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    repo = GitRepo.init(root)
    (root / "f.txt").write_text("x", encoding="utf-8")
    repo.stage_paths(["f.txt"])
    repo.commit("seed")
    if armed:
        _arm(repo)
    return repo


def _arm(repo: GitRepo) -> None:
    """Install the auto-start pre-commit hook, i.e. make this the ordinary state of a repository
    aGiTrack has been used in: nothing running this second, and a hook that starts a tracker on
    the next commit. The switcher lists a repository on exactly that basis, so a test about
    anything else (slugs, URLs, the daemon union) must not accidentally be a test about a
    repository nothing will ever track again."""
    from agitrack.git import hooks as git_hooks

    hooks_dir = repo.hooks_dir()
    hooks_dir.mkdir(parents=True, exist_ok=True)
    git_hooks.install_autotrack_precommit_hook(hooks_dir, invoke="agitrack", repo_root=str(repo.repo))


# --- the repository registry --------------------------------------------------------------------


def test_a_slug_is_derived_from_the_path_not_handed_out(tmp_path):
    # Every process must compute the same URL for the same repository without asking the hub,
    # which is what makes a printed URL and a served one agree.
    first = repo_registry.slug_for(tmp_path / "alpha")
    assert first == repo_registry.slug_for(tmp_path / "alpha")
    assert first != repo_registry.slug_for(tmp_path / "beta")
    assert first.startswith("alpha-")  # readable half, so a URL is recognisable at a glance


def test_two_repos_with_the_same_name_get_different_slugs(tmp_path):
    (tmp_path / "one" / "src").mkdir(parents=True)
    (tmp_path / "two" / "src").mkdir(parents=True)
    assert repo_registry.slug_for(tmp_path / "one" / "src") != repo_registry.slug_for(tmp_path / "two" / "src")


def test_remembering_a_repo_lists_it_most_recent_first(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    repo_registry.remember(tmp_path / "a")
    repo_registry.remember(tmp_path / "b")

    listed = [entry.name for entry in repo_registry.list_repos()]
    assert listed[0] == "b" and set(listed) == {"a", "b"}


def test_repos_are_ordered_by_when_they_were_last_updated(tmp_path):
    # The switcher's documented convention: most recently UPDATED first, read from each repo's
    # reflog (`.git/logs/HEAD`), which git rewrites on every commit. `last_seen` alone could not
    # order this list — it is "when a tracker last started here", and one self-update sweep
    # restarts every tracker within the same second, collapsing the order to a tie broken by
    # position in the file.
    for name, when in (("stale", 1_000_000), ("newest", 3_000_000), ("middle", 2_000_000)):
        _repo(tmp_path, name)
        repo_registry.remember(tmp_path / name)
        reflog = tmp_path / name / ".git" / "logs" / "HEAD"
        # Stated rather than assumed: the ordering reads this file, so an environment where git
        # does not write it (reflogs disabled) must fail HERE, saying so, instead of further down
        # with an unexplained order.
        assert reflog.is_file(), "git wrote no reflog; last_activity has nothing to order by"
        os.utime(reflog, (when, when))

    assert [entry.name for entry in repo_registry.list_repos()] == ["newest", "middle", "stale"]


def test_a_repo_with_no_commits_is_ordered_by_when_it_was_last_worked_on(tmp_path):
    # A directory with no reflog — opened with `-d` alone, reflogs disabled, or not a git repo at
    # all (listed for its reconstruction) — still has to sit somewhere sensible, so it falls back
    # to `last_seen` rather than to the bottom of the list forever.
    _repo(tmp_path, "committed")
    repo_registry.remember(tmp_path / "committed")
    reflog = tmp_path / "committed" / ".git" / "logs" / "HEAD"
    os.utime(reflog, (1_000_000, 1_000_000))
    (tmp_path / "justopened").mkdir()
    entry = repo_registry.remember(tmp_path / "justopened")  # remembered now, so: most recent

    assert entry.last_seen > 1_000_000
    assert [e.name for e in repo_registry.list_repos()] == ["justopened", "committed"]


def test_a_tracker_restart_does_not_reshuffle_the_switcher(tmp_path):
    # The regression the reflog signal exists for: `remember` bumps `last_seen`, and a tracker
    # records its repo at startup, so a restart sweep re-stamped every repo at once. Ordering on
    # `max(last_seen, reflog)` would have put the whole list back on that tie.
    for name, when in (("older", 1_000_000), ("newer", 2_000_000)):
        _repo(tmp_path, name)
        repo_registry.remember(tmp_path / name)
        reflog = tmp_path / name / ".git" / "logs" / "HEAD"
        os.utime(reflog, (when, when))
    before = [entry.name for entry in repo_registry.list_repos()]

    repo_registry.remember(tmp_path / "older")  # its tracker restarts; nothing was committed

    assert [entry.name for entry in repo_registry.list_repos()] == before == ["newer", "older"]


def test_a_repo_whose_directory_is_gone_is_not_offered(tmp_path):
    (tmp_path / "gone").mkdir()
    repo_registry.remember(tmp_path / "gone")
    (tmp_path / "gone").rmdir()

    # Offering a repository the dashboard cannot open is worse than not offering it.
    assert repo_registry.list_repos() == []


def test_stopping_a_repo_keeps_its_state_but_drops_it_from_the_switcher(tmp_path):
    (tmp_path / "proj").mkdir()
    repo_registry.remember(tmp_path / "proj")
    repo_registry.mark_tracked_seen(tmp_path / "proj")

    repo_registry.set_served(tmp_path / "proj", False)

    assert repo_registry.list_repos() == []
    kept = repo_registry.entry_for(tmp_path / "proj")
    # The entry survives, so the once-only view switch does not happen a second time later.
    assert kept is not None and kept.tracked_seen is True
    repo_registry.remember(tmp_path / "proj")  # working on it again puts it back
    assert [entry.name for entry in repo_registry.list_repos()] == ["proj"]


def test_keys_written_by_a_newer_agitrack_survive_a_save(tmp_path):
    # The file is shared by every version installed, so an unknown key is carried through rather
    # than dropped on the next write.
    (tmp_path / "proj").mkdir()
    repo_registry.remember(tmp_path / "proj")
    path = repo_registry.registry_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    data["repos"][0]["something_from_the_future"] = 7
    path.write_text(json.dumps(data), encoding="utf-8")

    repo_registry.set_view(tmp_path / "proj", repo_registry.BACKTRACE)

    reread = json.loads(path.read_text(encoding="utf-8"))
    assert reread["repos"][0]["something_from_the_future"] == 7
    assert reread["repos"][0]["view"] == "backtrace"


# --- path routing --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/r/proj-abc/", ("active", "proj-abc", "/")),
        ("/b/proj-abc/", ("backtrace", "proj-abc", "/")),
        ("/r/proj-abc/learn/state", ("active", "proj-abc", "/learn/state")),
        ("/b/proj-abc/story", ("backtrace", "proj-abc", "/story")),
    ],
)
def test_a_mount_splits_into_view_slug_and_the_scope_subpath(path, expected):
    # The subpath always starts with "/", so a scope's routing table is identical whether it is
    # mounted in the hub or serving at the root of its own daemon.
    assert hub.split_mount(path) == expected


@pytest.mark.parametrize("path", ["/", "/repos", "/x/proj-abc/", "/r//"])
def test_a_path_that_is_not_a_mount_is_not_treated_as_one(path):
    assert hub.split_mount(path) is None


def test_a_mount_url_always_carries_its_trailing_slash():
    # Load-bearing: every page fetches its data with RELATIVE urls, so "/r/<slug>" without the
    # slash would resolve them one level too high.
    assert hub.mount_path("proj-abc") == "/r/proj-abc/"
    assert hub.mount_path("proj-abc", "backtrace", "learn") == "/b/proj-abc/learn"


def test_a_mount_without_its_trailing_slash_redirects_rather_than_serving(tmp_path):
    _repo(tmp_path, "proj")
    entry = repo_registry.remember(tmp_path / "proj")
    router = hub.HubRouter()

    response = router.get(f"/r/{entry.slug}", {})

    assert response is not None and response.status == 302
    assert response.headers["Location"] == f"/r/{entry.slug}/"


def test_the_root_sends_you_to_the_repo_you_used_last(tmp_path):
    _repo(tmp_path, "older")
    _repo(tmp_path, "newer")
    repo_registry.remember(tmp_path / "older")
    entry = repo_registry.remember(tmp_path / "newer")
    router = hub.HubRouter()

    response = router.get("/", {})

    assert response.status == 302 and entry.slug in response.headers["Location"]


def test_the_root_explains_itself_when_no_repo_has_been_tracked():
    router = hub.HubRouter()

    response = router.get("/", {})

    assert response.status == 200
    body = response.body.decode("utf-8")
    assert "Nothing to show yet" in body and "agitrack -d" in body


def test_an_unknown_slug_is_a_404_that_says_what_happened(tmp_path):
    router = hub.HubRouter()

    response = router.get("/r/never-heard-of-it/", {})

    assert response.status == 404 and "agitrack stop" in response.body.decode("utf-8")


def test_the_repo_list_is_what_the_switcher_is_built_from(tmp_path):
    _repo(tmp_path, "proj")
    entry = repo_registry.remember(tmp_path / "proj")
    router = hub.HubRouter()

    payload = json.loads(router.get("/repos", {}).body)

    assert payload["repos"][0]["slug"] == entry.slug
    # Both views are offered per repo, so the switcher can keep the current one when it moves.
    assert payload["repos"][0]["active_url"] == f"/r/{entry.slug}/"
    assert payload["repos"][0]["backtrace_url"] == f"/b/{entry.slug}/"


def test_a_repo_with_a_live_tracker_is_offered_even_if_nothing_remembered_it(tmp_path, monkeypatch):
    # THE BUG: `repos.remember` was reachable only through `ensure_hub_for`, so a tracker that
    # opened no dashboard — the autotrack hook, a scripted or non-TTY start, or
    # `open_dashboard_on_start` off — never got an entry and its repo was missing from the
    # switcher for as long as it ran (seen live: a tracker running for hours on a repo the
    # dropdown did not list). A repository aGiTrack is demonstrably tracking is always offered.
    _repo(tmp_path, "headless")
    monkeypatch.setattr("agitrack.daemons.running_repos", lambda **_: [str(tmp_path / "headless")])
    router = hub.HubRouter()

    payload = json.loads(router.get("/repos", {}).body)

    assert [row["name"] for row in payload["repos"]] == ["headless"]
    # ...and it was REMEMBERED as it was added, so the repair happens once and the repo then
    # behaves like any other — it outlives its tracker, exactly like a `-d`-opened repo.
    remembered = repo_registry.entry_for(tmp_path / "headless")
    assert remembered is not None and remembered.served is True
    monkeypatch.setattr("agitrack.daemons.running_repos", lambda **_: [])
    assert [entry.name for entry in repo_registry.list_repos()] == ["headless"]


def test_a_stopped_repo_is_not_resurrected_by_a_surviving_daemon(tmp_path, monkeypatch):
    # `agitrack stop` clearing `served` is an explicit decision, and a switcher that keeps
    # offering a project the user just stopped is ignoring them. Only a repo with NO entry is
    # adopted from the daemon registry, so the outcome does not depend on whether the stop
    # managed to kill the daemon before it cleared the flag.
    _repo(tmp_path, "stopped")
    repo_registry.remember(tmp_path / "stopped")
    repo_registry.set_served(tmp_path / "stopped", False)
    monkeypatch.setattr("agitrack.daemons.running_repos", lambda **_: [str(tmp_path / "stopped")])
    router = hub.HubRouter()

    payload = json.loads(router.get("/repos", {}).body)

    assert payload["repos"] == []
    assert repo_registry.entry_for(tmp_path / "stopped").served is False


def test_the_switcher_still_draws_when_the_daemon_registry_cannot_be_read(tmp_path, monkeypatch):
    # The union is an enhancement, never a precondition: a daemon registry that raises must not
    # cost the user the repositories that ARE remembered.
    _repo(tmp_path, "proj")
    repo_registry.remember(tmp_path / "proj")

    def boom(**_):
        raise OSError("registry unreadable")

    monkeypatch.setattr("agitrack.daemons.running_repos", boom)
    router = hub.HubRouter()

    payload = json.loads(router.get("/repos", {}).body)

    assert [row["name"] for row in payload["repos"]] == ["proj"]


def test_a_live_daemon_for_a_vanished_directory_is_not_offered(tmp_path, monkeypatch):
    # The list exists to be switched between; offering a repo the dashboard cannot open is worse
    # than not offering it (the same rule `list_repos` applies to remembered entries).
    monkeypatch.setattr("agitrack.daemons.running_repos", lambda **_: [str(tmp_path / "gone")])
    router = hub.HubRouter()

    payload = json.loads(router.get("/repos", {}).body)

    assert payload["repos"] == []


def test_a_mounted_repo_serves_the_same_routes_it_would_serve_alone(tmp_path):
    _repo(tmp_path, "proj")
    entry = repo_registry.remember(tmp_path / "proj")
    router = hub.HubRouter()

    assert router.get(f"/r/{entry.slug}/", {}).content_type.startswith("text/html")
    data = json.loads(router.get(f"/r/{entry.slug}/data", {}).body)
    assert "tokens" in data["agg"]
    assert router.get(f"/r/{entry.slug}/learn", {}).content_type.startswith("text/html")
    assert router.get(f"/r/{entry.slug}/nonsense", {}) is None  # a 404 at the edge


# --- there is only ever one hub ------------------------------------------------------------


def test_only_one_hub_can_run_at_a_time(tmp_path, monkeypatch):
    """Two hubs is the failure this lock exists to stop, and it was not hypothetical.

    Two aGiTrack runs starting a second apart both saw no handshake, both spawned, and the port
    scan politely stepped the second around the first: two dashboards on 8765 and 8766, each
    serving a different subset of what the other had cached. The check-then-spawn window cannot be
    closed by checking harder; it needs a lock that both processes can see."""
    from agitrack.git import RepoLock

    incumbent = RepoLock(hub.lock_path())
    assert incumbent.acquire() is True
    try:
        bound: list[object] = []
        monkeypatch.setattr(
            "agitrack.metrics.server.bind_scanning",
            lambda *a, **k: bound.append(1) or pytest.fail("a second hub must never bind a port"),
        )

        # The rival stands down immediately and silently: the incumbent is already serving, so
        # there is nothing to report and nothing to retry.
        assert hub.run_hub_daemon() == 0
        assert bound == []
    finally:
        incumbent.release()


def test_the_lock_lives_next_to_the_handshake(tmp_path):
    # Both are user-wide, because the hub is: one per user, not one per repository.
    assert hub.lock_path().parent == hub.handshake_path().parent
    assert hub.lock_path() != hub.handshake_path()


# --- which view opens ------------------------------------------------------------------------


def test_a_repo_with_no_sessions_opens_on_the_live_dashboard(tmp_path, monkeypatch):
    _repo(tmp_path, "proj")
    repo_registry.remember(tmp_path / "proj")
    monkeypatch.setattr(hub, "_has_backtrace", lambda directory: False)
    monkeypatch.setattr(hub, "_has_tracked_tokens", lambda directory: False)

    assert hub.preferred_view(tmp_path / "proj") == repo_registry.ACTIVE


def test_a_repo_with_sessions_but_nothing_tracked_opens_on_the_backtrace(tmp_path, monkeypatch):
    # An empty live dashboard is the worst possible answer when the history is sitting in the
    # backends' own transcripts.
    _repo(tmp_path, "proj")
    repo_registry.remember(tmp_path / "proj")
    monkeypatch.setattr(hub, "_has_backtrace", lambda directory: True)
    monkeypatch.setattr(hub, "_has_tracked_tokens", lambda directory: False)

    assert hub.preferred_view(tmp_path / "proj") == repo_registry.BACKTRACE


def test_the_switch_to_the_live_dashboard_happens_once_and_then_never_again(tmp_path, monkeypatch):
    _repo(tmp_path, "proj")
    directory = tmp_path / "proj"
    repo_registry.remember(directory)
    monkeypatch.setattr(hub, "_has_backtrace", lambda d: True)
    monkeypatch.setattr(hub, "_has_tracked_tokens", lambda d: False)
    assert hub.preferred_view(directory) == repo_registry.BACKTRACE
    repo_registry.set_view(directory, repo_registry.BACKTRACE)

    # The first tracked commit carrying token counts flips it, unasked...
    monkeypatch.setattr(hub, "_has_tracked_tokens", lambda d: True)
    assert hub.preferred_view(directory) == repo_registry.ACTIVE
    assert repo_registry.entry_for(directory).tracked_seen is True

    # ...and after that the user's own choice stands, however many times it is asked.
    repo_registry.set_view(directory, repo_registry.BACKTRACE)
    assert hub.preferred_view(directory) == repo_registry.BACKTRACE
    assert hub.preferred_view(directory) == repo_registry.BACKTRACE


def test_opening_a_view_remembers_it(tmp_path):
    _repo(tmp_path, "proj")
    entry = repo_registry.remember(tmp_path / "proj")
    router = hub.HubRouter()

    router.get(f"/b/{entry.slug}/", {})

    assert repo_registry.entry_for(tmp_path / "proj").view == repo_registry.BACKTRACE


# --- what the live dashboard says about the other one ------------------------------------------


def test_an_empty_repo_says_there_is_nothing_to_show(tmp_path, monkeypatch):
    from agitrack.metrics.pending import empty_state

    monkeypatch.setattr("agitrack.metrics.pending._has_sessions", lambda directory: False)

    state = empty_state(tmp_path, commits=0, tracked=False)

    assert state["kind"] == "nothing" and "nothing to show" in state["text"]


def test_a_repo_with_only_manual_commits_says_it_has_no_agent_history(tmp_path, monkeypatch):
    from agitrack.metrics.pending import empty_state

    monkeypatch.setattr("agitrack.metrics.pending._has_sessions", lambda directory: False)

    state = empty_state(tmp_path, commits=4, tracked=False)

    # The commits below are the repository's real content, so they stay; what is missing is the
    # agent attribution, and that is what the message is about.
    assert state["kind"] == "no-sessions" and "No traceable coding-agent sessions" in state["text"]


def test_a_tracked_repo_gets_no_empty_state(tmp_path):
    from agitrack.metrics.pending import empty_state

    assert empty_state(tmp_path, commits=10, tracked=True) == {}


def test_sessions_with_no_tracked_commit_are_reported_as_work_worth_committing(tmp_path, monkeypatch):
    from agitrack.metrics import pending

    monkeypatch.setattr(
        pending, "_discover", lambda directory: [], raising=False
    )  # replaced below; keeps the import honest
    monkeypatch.setattr(
        "agitrack.metrics.backtrace._discover",
        lambda directory: [type("S", (), {"ref_id": "ses-1"})(), type("S", (), {"ref_id": "ses-2"})()],
    )
    monkeypatch.setattr("agitrack.metrics.backtrace._committed_anchors", lambda directory: {"ses-1": {"m1"}})

    work = pending.pending_work(tmp_path)

    assert work.sessions == 1 and not work.exact
    assert "1 past agent session" in pending.notice_text(work)


def test_a_built_reconstruction_gives_an_exact_turn_count(tmp_path):
    from agitrack.metrics import pending

    def stat(tracked, session):
        return type("Stat", (), {"tracked": tracked, "backend_session_id": session})()

    view = type(
        "View",
        (),
        {"dashboard": type("D", (), {"stats": [stat(True, "a"), stat(False, "a"), stat(False, "b")]})()},
    )()

    work = pending.pending_work(tmp_path, view)

    assert work.exact and work.turns == 2 and work.sessions == 2
    assert "2 agent turns across 2 conversations" in pending.notice_text(work)


def test_nothing_pending_says_nothing(tmp_path):
    from agitrack.metrics import pending

    assert pending.notice_text(pending.PendingWork()) == ""


# --- every way into the dashboard has an answer ------------------------------------------------


def test_a_missing_directory_names_the_path_and_stops(tmp_path, capsys):
    from agitrack import cli

    assert cli.main(["-d", "--repo", str(tmp_path / "nope")]) == 1
    out = capsys.readouterr().out
    assert "does not exist" in out and "nope" in out


def test_a_file_instead_of_a_directory_says_which_it_is(tmp_path, capsys):
    from agitrack import cli

    target = tmp_path / "a-file.txt"
    target.write_text("x", encoding="utf-8")

    assert cli.main(["-d", "--repo", str(target)]) == 1
    out = capsys.readouterr().out
    assert "is a file, not a project directory" in out


def test_a_plain_directory_with_no_history_gets_the_two_commands_that_change_that(tmp_path, capsys):
    from agitrack import cli

    plain = tmp_path / "plain"
    plain.mkdir()
    monkey_free = cli  # the probe below is what decides; no sessions exist under tmp_path

    assert monkey_free.main(["-d", "--repo", str(plain)]) == 1
    out = capsys.readouterr().out
    assert "not a Git repository" in out
    assert "git init" in out and "agitrack" in out
    # The raw git sentence is not echoed back: it was the whole unhelpful answer before.
    assert "Not a Git repository:" not in out


def test_a_non_git_directory_with_sessions_shows_the_backtrace_instead(tmp_path, monkeypatch, capsys):
    # The reconstruction needs no git at all, so refusing here would withhold the one view that
    # can answer the question.
    from agitrack import cli

    plain = tmp_path / "explored"
    plain.mkdir()
    monkeypatch.setattr("agitrack.metrics.suggest.has_backtrace_history", lambda directory: True)
    opened: dict = {}
    monkeypatch.setattr(
        "agitrack.metrics.hub.open_dashboard",
        lambda directory, **kw: opened.update(directory=directory, **kw) or 0,
    )

    assert cli.main(["-d", "--repo", str(plain)]) == 0
    assert opened["view"] == repo_registry.BACKTRACE
    out = capsys.readouterr().out
    assert "showing the BACKTRACE view instead" in out
    assert "git init" in out  # ...and how to make it a tracked project


def test_backtrace_on_a_missing_directory_says_so(tmp_path, capsys):
    from agitrack import cli

    assert cli.main(["--backtrace", "--repo", str(tmp_path / "gone")]) == 1
    assert "does not exist" in capsys.readouterr().out


def test_a_dashboard_that_will_not_start_says_where_to_look(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hub, "ensure_hub_for", lambda directory, **kw: ("", "active"))

    assert hub.open_dashboard(tmp_path) == 1
    out = capsys.readouterr().out
    assert "did not start" in out
    assert "dashboard.log" in out  # the actual reason lives there
    assert "tracking does not depend on the dashboard" in out  # ...and nothing else is broken


def test_the_menu_calls_the_dashboard_entry_dashboard_only():
    from agitrack import modes

    entry = modes.mode_by_name("dashboard")
    # Every other mode opens the dashboard too, so an entry called just "dashboard" made the
    # look-only option read as the way to get one.
    assert "only" in entry.headline
    assert "without starting any tracking" in entry.summary


# --- switching repository picks that repo's view ------------------------------------------------


def test_switching_repository_lands_on_the_view_that_suits_it(tmp_path, monkeypatch):
    """Carrying the current view across is what lands you on another project's empty page."""
    _repo(tmp_path, "tracked")
    _repo(tmp_path, "untracked")
    repo_registry.remember(tmp_path / "tracked")
    other = repo_registry.remember(tmp_path / "untracked")
    # The one being switched TO has nothing tracked but sessions to reconstruct.
    monkeypatch.setattr(hub, "_has_tracked_tokens", lambda d: "untracked" not in str(d))
    monkeypatch.setattr(hub, "_has_backtrace", lambda d: True)
    router = hub.HubRouter()

    # The switcher navigates to /go/<slug>/, from wherever it currently is.
    response = router.get(hub.choose_path(other.slug), {})

    assert response.status == 302
    assert response.headers["Location"] == f"/b/{other.slug}/"


def test_switching_keeps_the_page_you_were_reading(tmp_path, monkeypatch):
    _repo(tmp_path, "proj")
    entry = repo_registry.remember(tmp_path / "proj")
    monkeypatch.setattr(hub, "_has_tracked_tokens", lambda d: True)
    router = hub.HubRouter()

    response = router.get(hub.choose_path(entry.slug, "learn"), {})

    assert response.headers["Location"] == f"/r/{entry.slug}/learn"


def test_the_repo_list_offers_the_view_choosing_url(tmp_path):
    _repo(tmp_path, "proj")
    entry = repo_registry.remember(tmp_path / "proj")
    router = hub.HubRouter()

    row = json.loads(router.get("/repos", {}).body)["repos"][0]

    assert row["go_url"] == f"/go/{entry.slug}/"


def test_switching_to_a_repo_that_is_gone_says_so(tmp_path):
    router = hub.HubRouter()

    response = router.get(hub.choose_path("never-heard-of-it"), {})

    assert response.status == 404


# --- is aGiTrack actually running here? --------------------------------------------------------


def test_the_dashboard_reports_the_repos_running_mode(tmp_path, monkeypatch):
    from agitrack.metrics.server import RepoScope

    repo = _repo(tmp_path, "proj")
    monkeypatch.setattr("agitrack.proxy.background._live_background_pid", lambda r: 4242, raising=False)
    monkeypatch.setattr(
        "agitrack.proxy.background._read_handshake",
        lambda r: {"mode": "auto commits", "backend": "claude"},
        raising=False,
    )

    state = json.loads(RepoScope(repo).get("/state", {}).body)

    assert state["running"] is True and state["kind"] == "background"
    assert "background" in state["label"] and "auto commits" in state["label"]
    assert "4242" in state["detail"]


def test_the_running_check_also_carries_the_version_serving_it(tmp_path):
    """The page reloads itself when the backend it talks to has been updated underneath it, and
    it learns that from THIS poll rather than one of its own: the dashboard already asks every
    few seconds whether aGiTrack is running here, so the version rides along on an answer the
    page is waiting for anyway."""
    from agitrack import __version__
    from agitrack.metrics.server import RepoScope
    from agitrack.versioning import version_line

    repo = _repo(tmp_path, "versioned")

    state = json.loads(RepoScope(repo).get("/state", {}).body)

    # The same string `agitrack --version` prints — one install must not answer "which version
    # is this?" differently depending on where it is asked, and on a source checkout the commit
    # is the part that actually distinguishes two runs between releases.
    assert state["agitrack_version"] == version_line()
    assert state["agitrack_version"].startswith(__version__)


def test_a_repo_nothing_is_tracking_says_so_and_how_to_start(tmp_path, monkeypatch):
    from agitrack.metrics.server import RepoScope

    repo = _repo(tmp_path, "idle", armed=False)
    monkeypatch.setattr("agitrack.proxy.background._live_background_pid", lambda r: None, raising=False)
    monkeypatch.setattr("agitrack.proxy.background._read_proxy_status", lambda r: None, raising=False)

    state = json.loads(RepoScope(repo).get("/state", {}).body)

    assert state["running"] is False and state["label"] == "not tracking"
    # A dashboard that only says "off" leaves the reader with nowhere to go.
    assert "agitrack" in state["detail"]


def test_a_repo_that_will_track_itself_on_the_next_commit_does_not_say_off(tmp_path, monkeypatch):
    """An idle repository and a finished one are different states, and calling both "not
    tracking" was wrong in the direction that costs work: with the auto-start hook installed, the
    next commit records the agent's turns, and a reader told "not tracking" would go and start
    something."""
    from agitrack.metrics.server import RepoScope

    repo = _repo(tmp_path, "armed")  # armed by default: the ordinary post-`agitrack -b` state
    monkeypatch.setattr("agitrack.proxy.background._live_background_pid", lambda r: None, raising=False)
    monkeypatch.setattr("agitrack.proxy.background._read_proxy_status", lambda r: None, raising=False)

    state = json.loads(RepoScope(repo).get("/state", {}).body)

    assert state["running"] is False and state["armed"] is True
    assert state["kind"] == "armed" and state["label"] == "auto-start armed"
    assert "next" in state["detail"] and "commit" in state["detail"]


def test_an_unreadable_repo_reports_not_tracking_rather_than_breaking_the_page(tmp_path):
    from agitrack.proxy.background import running_mode

    broken = type("R", (), {"repo": tmp_path / "gone"})()

    assert running_mode(broken)["running"] is False


def test_the_backtrace_of_a_non_repository_says_it_cannot_be_tracked(tmp_path):
    from agitrack.metrics.backtrace import BacktraceScope

    scope = object.__new__(BacktraceScope)
    scope.learn_repo = None
    state = json.loads(BacktraceScope.get(scope, "/state", {}).body)

    assert state["running"] is False and state["label"] == "not a repository"
    assert "git init" in state["detail"]


def test_backtrace_with_no_sessions_explains_itself_in_the_terminal(tmp_path, monkeypatch, capsys):
    """Opening a browser onto an empty reconstruction says "nothing here" in the least useful
    place available."""
    from agitrack import cli

    monkeypatch.setattr("agitrack.metrics.suggest.has_backtrace_history", lambda directory: False)
    monkeypatch.setattr(
        hub, "open_dashboard", lambda *a, **k: pytest.fail("an empty reconstruction must not open a browser")
    )

    assert cli.main(["--backtrace", "--repo", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "No local coding-agent history found" in out
    # ...and the two things a reader can act on: why it might be empty, and what fills it.
    assert "different directory" in out
    assert "pick a mode" in out


def test_the_repo_list_carries_each_repos_tracking_state(tmp_path, monkeypatch):
    """A list of bare names cannot answer "which of my projects is actually being tracked?"."""
    _repo(tmp_path, "live")
    _repo(tmp_path, "idle")
    repo_registry.remember(tmp_path / "live")
    repo_registry.remember(tmp_path / "idle")
    monkeypatch.setattr(
        "agitrack.proxy.background.running_mode",
        lambda repo: (
            {"running": True, "armed": False, "kind": "background", "label": "tracking · background", "detail": "d"}
            if repo.repo.name == "live"
            else {"running": False, "armed": True, "kind": "armed", "label": "auto-start armed", "detail": "next"}
        ),
    )
    router = hub.HubRouter()

    rows = {r["name"]: r for r in json.loads(router.get("/repos", {}).body)["repos"]}

    assert rows["live"]["running"] is True and rows["live"]["state"] == "background"
    # Armed, not running: listed, and NOT spelled the same as a repo nothing will track again.
    assert rows["idle"]["running"] is False and rows["idle"]["state"] == "auto-start"
    # The full sentence rides along for the row's tooltip.
    assert rows["idle"]["state_detail"] == "next"


def test_a_repo_nothing_runs_in_and_nothing_will_is_not_offered(tmp_path):
    """The switcher fills up with dead scratch directories otherwise.

    A repository is listed while aGiTrack is doing something for it or would: tracking it now, or
    armed to start on the next commit. One that is neither — and that nobody has opened here — is
    finished with, and after a few months of temporary repositories the dropdown was mostly them.
    The ENTRY is kept, not deleted: working in the repo again brings it straight back."""
    _repo(tmp_path, "armed")
    _repo(tmp_path, "done", armed=False)
    repo_registry.remember(tmp_path / "armed")
    repo_registry.remember(tmp_path / "done")
    router = hub.HubRouter()

    rows = json.loads(router.get("/repos", {}).body)["repos"]

    assert [row["name"] for row in rows] == ["armed"]
    # Dropped from the LISTING only. The registry still has it, so it comes back on its own.
    assert repo_registry.entry_for(tmp_path / "done") is not None


def test_an_unlisted_repo_comes_back_the_moment_it_is_opened(tmp_path):
    # Otherwise `agitrack -d` in an untracked project would open a dashboard whose own switcher
    # denies the project exists — and there would be no way back to it.
    _repo(tmp_path, "done", armed=False)
    entry = repo_registry.remember(tmp_path / "done")
    router = hub.HubRouter()
    assert json.loads(router.get("/repos", {}).body)["repos"] == []

    router.get(f"/r/{entry.slug}/", {})  # someone opens it

    rows = json.loads(router.get("/repos", {}).body)["repos"]
    assert [row["name"] for row in rows] == ["done"]
    assert rows[0]["state"] == "off"  # listed because it is open, and honest about being off


def test_the_root_lands_on_a_repo_the_switcher_actually_offers(tmp_path):
    # A page whose header lists everything except the repository it is showing is arguing with
    # itself; `/` picks the most recent LISTED repo rather than the most recent remembered one.
    _repo(tmp_path, "armed")
    _repo(tmp_path, "done", armed=False)
    repo_registry.remember(tmp_path / "armed")
    repo_registry.remember(tmp_path / "done")  # most recent, but not offered
    router = hub.HubRouter()

    response = router.get("/", {})

    assert repo_registry.slug_for(tmp_path / "armed") in response.headers["Location"]


def test_a_live_daemon_keeps_a_repo_listed_even_with_no_handshake_to_describe_it(tmp_path, monkeypatch):
    # The two sources can disagree: a tracker that died without clearing its files leaves a stale
    # handshake, and one that never wrote one leaves none. A repository aGiTrack is demonstrably
    # running on may never be missing from the switcher, so the disagreement resolves toward
    # listing it.
    _repo(tmp_path, "headless", armed=False)
    repo_registry.remember(tmp_path / "headless")
    monkeypatch.setattr("agitrack.daemons.running_repos", lambda **_: [str(tmp_path / "headless")])
    router = hub.HubRouter()

    rows = json.loads(router.get("/repos", {}).body)["repos"]

    assert [row["name"] for row in rows] == ["headless"]
    # What is certain is that something runs there; the mode is not invented.
    assert rows[0]["running"] is True and rows[0]["state"] == "tracking"


def test_a_stopped_repo_is_not_armed_even_if_its_hooks_survived(tmp_path):
    """`agitrack stop` removes the hooks, but it cannot reach a backend that has already loaded
    its plugin, and a user can restore a hook file from their dotfiles. The RECORDED stop is the
    authority — so a stopped repo does not come back to the switcher wearing "auto-start"."""
    from agitrack import tracking_gap
    from agitrack.proxy.background import autostart_armed

    repo = _repo(tmp_path, "stopped")  # hooks installed and left in place
    assert autostart_armed(repo.repo) is True

    tracking_gap.mark_stopped(repo.repo)

    assert autostart_armed(repo.repo) is False


def test_auto_start_turned_off_by_preference_is_not_armed(tmp_path, monkeypatch):
    # The hook can only start a tracker that `_autostart_daemon_args` agrees to start, and that
    # refuses outright when the preference is off. "Armed" has to mean the same thing here.
    from agitrack.proxy.background import autostart_armed

    repo = _repo(tmp_path, "prefoff")
    assert autostart_armed(repo.repo) is True

    monkeypatch.setattr("agitrack.config.GlobalConfig.autotrack_hook", "off", raising=False)

    assert autostart_armed(repo.repo) is False


def test_armedness_is_read_from_a_worktree_without_asking_git(tmp_path):
    # The hooks are the REPOSITORY's, shared with every linked worktree, and the switcher resolves
    # them from the filesystem alone — a `git` subprocess per row is not something to put on the
    # path of drawing a dropdown.
    from agitrack.git import hooks as git_hooks

    repo = _repo(tmp_path, "main")
    worktree = tmp_path / "wt"
    repo._run(["git", "worktree", "add", "-q", str(worktree), "-b", "side"], check=False)

    resolved = git_hooks.hooks_dir_for_path(worktree)
    assert resolved is not None and resolved.resolve() == repo.hooks_dir().resolve()


def test_a_directory_that_is_not_a_repository_has_no_hooks_dir(tmp_path):
    # A caller that cannot find the hooks must conclude "not armed", never "armed".
    from agitrack.git import hooks as git_hooks

    plain = tmp_path / "plain"
    plain.mkdir()
    assert git_hooks.hooks_dir_for_path(plain) is None


def test_a_repos_state_is_read_from_its_path_without_opening_a_repository(tmp_path):
    """Putting git on the path of drawing a dropdown would make the switcher the slowest control
    on the page, and some listed directories are not repositories at all."""
    from agitrack.proxy.background import running_mode_for

    plain = tmp_path / "not-a-repo"
    plain.mkdir()

    state = running_mode_for(plain)

    assert state["running"] is False and state["label"] == "not tracking"


@pytest.mark.parametrize(
    "state,expected",
    [
        ({"running": False}, "off"),
        ({"running": True, "kind": "background", "label": "tracking · background · auto commits"}, "background"),
        (
            {"running": True, "kind": "background", "label": "tracking · background · manual commits"},
            "background · manual",
        ),
        ({"running": True, "kind": "interactive", "label": "tracking · interactive · auto commits"}, "interactive"),
        ({"running": True, "kind": "unknown", "label": "tracking"}, "tracking"),
    ],
)
def test_the_row_label_keeps_only_what_differs_between_repositories(state, expected):
    # "tracking · background · auto commits" reads well on its own line in the header and is far
    # too long next to twenty repository names.
    assert hub._short_state(state) == expected


# --- the header status must not lag ------------------------------------------------------------


def _run_background(tmp_path, monkeypatch, *, daemon_code=0):
    """Drive `agitrack -b` far enough to see the launcher's ordering, and record it."""
    from agitrack import cli

    _repo(tmp_path, "proj")
    order: list[str] = []
    monkeypatch.setattr(
        "agitrack.proxy.background.start_background_daemon",
        lambda repo, **kw: (order.append("tracker started"), daemon_code)[1],
    )
    monkeypatch.setattr(cli, "_open_dashboard_on_start", lambda *a, **k: order.append("dashboard opened"))
    monkeypatch.setattr(cli, "_maybe_prompt_background_hook", lambda *a, **k: None)
    cli.main(["-b", "--repo", str(tmp_path / "proj"), "--backend", "claude", "--yes"])
    return order


def test_background_mode_starts_the_tracker_before_opening_the_dashboard(tmp_path, monkeypatch):
    """Opening the browser first meant the page asked "is aGiTrack running here?" of a tracker
    that did not exist yet, was told no, and sat on that answer until a manual refresh."""
    assert _run_background(tmp_path, monkeypatch) == ["tracker started", "dashboard opened"]


def test_a_tracker_that_fails_to_start_does_not_open_a_browser(tmp_path, monkeypatch):
    # A failed start is news that belongs in the terminal, not behind a page saying "not tracking".
    assert _run_background(tmp_path, monkeypatch, daemon_code=1) == ["tracker started"]


def test_the_state_is_live_the_moment_the_launcher_returns(tmp_path, monkeypatch):
    """The property the ordering buys: by the time the dashboard is opened, the answer is real.

    `start_background_daemon` waits for the tracker's handshake, and that handshake is exactly
    what the header's status reads."""
    from agitrack.proxy.background import background_handshake_path, running_mode_for

    directory = tmp_path / "proj"
    (directory / ".agitrack").mkdir(parents=True)
    import json
    import os

    background_handshake_path(type("R", (), {"repo": directory})()).write_text(
        json.dumps({"pid": os.getpid(), "mode": "auto commits", "backend": "claude"}), encoding="utf-8"
    )

    state = running_mode_for(directory)

    assert state["running"] is True and "background" in state["label"]


# --- starting a tracking mode shows the tracking ------------------------------------------------


def test_starting_a_tracker_opens_the_tracked_view_even_if_the_backtrace_was_last_seen(tmp_path, monkeypatch):
    """`agitrack -b` is the user saying "record this from now on", and the reconstruction is
    emphatically not that: it is the inferred history of what happened BEFORE. A remembered
    preference for the backtrace was still winning, so starting a tracker on a fully tracked
    repository opened the one view that could not show the work about to be recorded."""
    _repo(tmp_path, "proj")
    directory = tmp_path / "proj"
    repo_registry.remember(directory)
    repo_registry.mark_tracked_seen(directory)
    repo_registry.set_view(directory, repo_registry.BACKTRACE)
    monkeypatch.setattr(hub, "_has_tracked_tokens", lambda d: True)
    monkeypatch.setattr(hub, "_has_backtrace", lambda d: True)

    # Just looking still honours the remembered choice...
    assert hub.preferred_view(directory) == repo_registry.BACKTRACE
    # ...but starting to track overrides it, and the choice is updated to match.
    assert hub.preferred_view(directory, starting_tracking=True) == repo_registry.ACTIVE
    assert repo_registry.entry_for(directory).view == repo_registry.ACTIVE


def test_starting_a_tracker_on_an_untracked_repo_still_shows_its_reconstruction(tmp_path, monkeypatch):
    # A first-ever run on an old project has nothing to show in the tracked view yet, and its
    # history is sitting in the transcripts. That rule is unchanged.
    _repo(tmp_path, "old")
    directory = tmp_path / "old"
    repo_registry.remember(directory)
    monkeypatch.setattr(hub, "_has_tracked_tokens", lambda d: False)
    monkeypatch.setattr(hub, "_has_backtrace", lambda d: True)

    assert hub.preferred_view(directory, starting_tracking=True) == repo_registry.BACKTRACE


def test_a_git_failure_never_reads_as_nothing_tracked(tmp_path):
    """A contended index.lock while the tracker commits is not an answer of "no history"."""
    from agitrack.metrics.suggest import has_tracked_tokens

    class Failing:
        repo = tmp_path

        def _run(self, *a, **k):
            return type("R", (), {"stdout": "", "returncode": 128})()

    # Answering "nothing tracked" here sends a fully tracked repository to the reconstruction.
    assert has_tracked_tokens(Failing()) is True


def test_gits_ordinary_no_match_is_still_an_answer(tmp_path):
    from agitrack.metrics.suggest import has_tracked_tokens

    class NoMatch:
        repo = tmp_path

        def _run(self, *a, **k):
            return type("R", (), {"stdout": "", "returncode": 1})()

    assert has_tracked_tokens(NoMatch()) is False


def test_a_directory_that_is_not_a_repository_has_nothing_tracked(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()

    assert hub._has_tracked_tokens(plain) is False


# --- one dashboard tab, not one per repository --------------------------------------------------


def test_an_open_dashboard_tab_is_steered_instead_of_opening_another():
    clients = hub._Clients()
    clients.ping("tab-1", "/r/one/", "")
    taken: list[str] = []

    def tab():
        # The page's next ping picks the navigation up.
        taken.append(clients.ping("tab-1", "/r/one/", ""))

    import threading

    threading.Timer(0.05, tab).start()
    assert clients.navigate("/r/two/") is not None
    assert taken == ["/r/two/"]


def test_a_story_or_learn_tab_is_left_where_the_reader_put_it():
    # Somewhere the reader chose to be, about a repository they chose. Steering it would take
    # that away, so those get a new tab instead.
    clients = hub._Clients()
    clients.ping("tab-story", "/r/one/story", "story")
    clients.ping("tab-learn", "/r/one/learn", "learn")

    assert clients.navigate("/r/two/", timeout=0.2) is None


def test_a_tab_that_has_gone_does_not_swallow_the_navigation():
    # Queueing into a tab closed a second ago would leave the user with no window at all.
    clients = hub._Clients()
    clients.ping("tab-1", "/r/one/", "")
    clients.close("tab-1")

    assert clients.navigate("/r/two/", timeout=0.2) is None


def test_a_tab_that_stopped_answering_is_given_up_on():
    clients = hub._Clients()
    clients.ping("tab-1", "/r/one/", "")  # registered, then never pings again

    assert clients.navigate("/r/two/", timeout=0.2) is None
    # ...and the abandoned instruction is dropped, so it cannot fire later out of context.
    assert clients.ping("tab-1", "/r/one/", "") == ""


def test_the_most_recently_active_dashboard_tab_is_the_one_steered():
    clients = hub._Clients()
    clients.ping("older", "/r/one/", "")
    clients.ping("newer", "/r/two/", "")
    taken: list[str] = []

    import threading

    threading.Timer(0.05, lambda: taken.append(clients.ping("newer", "/r/two/", ""))).start()
    assert clients.navigate("/r/three/") is not None
    assert taken == ["/r/three/"]


def test_the_right_tab_is_steered_even_when_the_clock_cannot_tell_them_apart():
    """`time.monotonic()` is ~15.6ms coarse on Windows, so two tabs pinging inside one tick get
    an identical timestamp. Ordering by that timestamp then fell through to comparing client IDS,
    steering the alphabetically-last tab instead of the one you were just looking at. CI caught
    it; a counter cannot tie."""
    clients = hub._Clients()
    clients.ping("zzz-opened-first", "/r/one/", "")
    clients.ping("aaa-opened-second", "/r/two/", "")
    # What a coarse clock produces, without freezing the real one out from under every other
    # thread in the process: two pings that are indistinguishable by time.
    for record in clients._seen.values():
        record["seen"] = 1000.0

    # The LAST tab to ping, whatever it happens to be called.
    assert clients._pick_dashboard() == "aaa-opened-second"


def test_liveness_still_comes_from_the_clock(monkeypatch):
    # Only the ORDERING moved to a counter. Whether a page is alive at all is still a question
    # about elapsed time, which coarse resolution cannot get wrong.
    clients = hub._Clients()
    clients.ping("tab-1", "/r/one/", "")
    monkeypatch.setattr(hub, "_CLIENT_TTL_SECONDS", -1.0)

    assert clients.snapshot() == []


def test_a_stale_tab_is_forgotten(monkeypatch):
    clients = hub._Clients()
    clients.ping("tab-1", "/r/one/", "")
    monkeypatch.setattr(hub, "_CLIENT_TTL_SECONDS", -1.0)

    assert clients.snapshot() == []


def test_the_hub_answers_the_pages_and_the_launcher(tmp_path):
    router = hub.HubRouter()

    assert json.loads(router.post("/clients", {"id": "t", "path": "/r/x/", "page": ""}).body) == {"navigate": ""}
    assert json.loads(router.get("/clients", {}).body)["clients"] == [{"page": "", "path": "/r/x/"}]
    # Nothing is listening for a story tab, so the launcher is told to open its own.
    assert json.loads(router.post("/navigate", {"url": "/r/y/"}).body)["navigated"] in (True, False)
    assert json.loads(router.post("/clients", {"id": "t", "closing": True}).body) == {"ok": True}
    assert json.loads(router.get("/clients", {}).body)["clients"] == []


# --- the steered tab is brought forward ---------------------------------------------------------


def test_the_steered_tab_reports_which_browser_it_is_in():
    """A page cannot raise itself: `window.focus()` is ignored without a user gesture in every
    current browser, by design. So the ask comes from aGiTrack's own process, and it needs to know
    WHICH browser to ask for on a machine with several open."""
    clients = hub._Clients()
    clients.ping("tab", "/r/one/", "", "firefox")
    import threading

    threading.Timer(0.05, lambda: clients.ping("tab", "/r/one/", "", "firefox")).start()

    assert clients.navigate("/r/two/") == "firefox"


def test_a_tab_that_did_not_say_which_browser_still_steers():
    # An older page, or one whose user agent says nothing useful. Steering it is still right;
    # only the raise is skipped.
    clients = hub._Clients()
    clients.ping("tab", "/r/one/", "")
    import threading

    threading.Timer(0.05, lambda: clients.ping("tab", "/r/one/", "")).start()

    assert clients.navigate("/r/two/") == ""


def test_nothing_steered_means_nothing_raised():
    clients = hub._Clients()

    assert clients.navigate("/r/two/", timeout=0.2) is None


def test_a_tab_throttled_to_one_ping_a_minute_still_counts_as_open():
    """The tab worth reusing is hidden by definition: the user opened the dashboard and went back
    to the terminal. Every current browser throttles a hidden tab's timers to about one tick a
    minute, so at the 15-second TTL this used to have, the tab was outside the window most of the
    time and the launcher opened yet another one."""
    clients = hub._Clients()
    clients.ping("tab-1", "/r/one/", "", "chrome")
    clients._seen["tab-1"]["seen"] -= 60.0  # one throttled tick ago

    assert clients.candidate_browser() == "chrome"


def test_a_tab_that_really_has_stopped_answering_is_still_given_up_on():
    clients = hub._Clients()
    clients.ping("tab-1", "/r/one/", "", "chrome")
    clients._seen["tab-1"]["seen"] -= hub._CLIENT_TTL_SECONDS + 1.0

    assert clients.candidate_browser() is None


def test_a_hub_that_just_started_waits_for_its_tabs_to_say_they_are_there():
    """Nothing is persisted, so a hub the launcher itself just started has an empty registry while
    every tab still open is a ping away from saying so. Answering "nothing is open" inside that
    window is how the first session after a hub restart put a second tab next to the one already
    showing the dashboard."""
    import threading

    clients = hub._Clients()
    assert clients.candidate_browser() is None  # cold, and asked without a grace period

    threading.Timer(0.1, lambda: clients.ping("tab-1", "/r/one/", "", "safari")).start()

    assert clients.candidate_browser(wait=2.0) == "safari"


def test_the_grace_period_is_not_paid_when_a_tab_is_already_known(monkeypatch):
    # Asserted by CAUSE rather than by the clock (see AGENTS.md): the grace period is a sleep, and
    # a launcher with an answer in hand must not sleep at all before using it.
    clients = hub._Clients()
    clients.ping("tab-1", "/r/one/", "", "chrome")
    monkeypatch.setattr(hub.time, "sleep", lambda seconds: pytest.fail("waited with a tab already known"))

    assert clients.candidate_browser(wait=5.0) == "chrome"


def test_the_candidate_endpoint_reports_the_tab_without_queueing_anything():
    router = hub.HubRouter()
    router.clients.ping("tab-1", "/r/one/", "", "chrome")

    answer = json.loads(router.get("/steer-candidate", {}).body.decode("utf-8"))
    assert answer == {"found": True, "browser": "chrome"}
    # Asking must not consume anything: the launcher still has to send the navigation.
    assert router.clients.ping("tab-1", "/r/one/", "", "chrome") == ""


def test_the_candidate_endpoint_bounds_the_wait_it_is_asked_for():
    # The value becomes a sleep inside a request handler, so a caller that asks for an hour must
    # not be able to hold a hub thread for an hour.
    assert hub._float_param({"wait": ["3600"]}, "wait") == 10.0
    assert hub._float_param({"wait": ["-5"]}, "wait") == 0.0
    assert hub._float_param({"wait": ["soon"]}, "wait") == 0.0
    assert hub._float_param({}, "wait") == 0.0


class _FakeHub:
    """The two endpoints the launcher talks to, and a log of what it did in which order.

    The order is the point of the test: the browser has to be raised BEFORE the navigation is
    waited for, or the hidden tab it is meant to wake never answers in time."""

    def __init__(self, *, found=True, browser="firefox", navigated=True, has_candidate_endpoint=True):
        self.found, self.browser, self.navigated = found, browser, navigated
        self.has_candidate_endpoint = has_candidate_endpoint
        self.log: list[tuple[str, str]] = []

    class _Response:
        def __init__(self, payload):
            self.payload = payload

        def read(self):
            return json.dumps(self.payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(self, request, *args, **kwargs):
        import urllib.error

        url = request.full_url
        if "/steer-candidate" in url:
            self.log.append(("candidate", url))
            if not self.has_candidate_endpoint:
                raise urllib.error.HTTPError(url, 404, "not found", {}, None)  # type: ignore[arg-type]
            return self._Response({"found": self.found, "browser": self.browser})
        self.log.append(("navigate", url))
        return self._Response({"navigated": self.navigated, "browser": self.browser})

    def install(self, monkeypatch):
        monkeypatch.setattr("urllib.request.urlopen", self.urlopen)
        monkeypatch.setattr(
            "agitrack.metrics.server.raise_browser_window",
            lambda family="": self.log.append(("raise", family)) or True,
        )
        return self


def test_the_browser_is_raised_before_the_navigation_is_waited_for(monkeypatch):
    """Every current browser throttles timers in a hidden tab to about one tick a minute, and a
    hidden tab is the only kind there is to steer. Queueing a navigation and waiting a few seconds
    for a tab in that state to notice is waiting for something that will not happen; raising its
    window first is what lets it answer at all."""
    fake = _FakeHub().install(monkeypatch)

    assert hub._steer_open_tab({"url": "http://127.0.0.1:8765/"}, "/r/two/") is True
    assert [what for what, _ in fake.log] == ["candidate", "raise", "navigate"]
    assert ("raise", "firefox") in fake.log


def test_nothing_open_means_no_navigation_is_even_asked_for(monkeypatch):
    fake = _FakeHub(found=False, browser="").install(monkeypatch)
    monkeypatch.setattr(
        "agitrack.metrics.server.raise_browser_window",
        lambda family="": pytest.fail("nothing is open, so there is no window to raise"),
    )

    assert hub._steer_open_tab({"url": "http://127.0.0.1:8765/"}, "/r/two/") is False
    assert [what for what, _ in fake.log] == ["candidate"]


def test_an_older_hub_still_steers_the_way_it_used_to(monkeypatch):
    """A hub already running from a previous version has no `/steer-candidate`. Falling back to
    "ask, then raise" keeps the tab reuse working across the update that introduced the other
    order, instead of opening a second tab until the hub is restarted."""
    fake = _FakeHub(has_candidate_endpoint=False).install(monkeypatch)

    assert hub._steer_open_tab({"url": "http://127.0.0.1:8765/"}, "/r/two/") is True
    assert [what for what, _ in fake.log] == ["candidate", "navigate", "raise"]


def test_the_cold_hub_grace_is_asked_of_the_hub_not_slept_off_locally(monkeypatch):
    # The hub is the one that can see the tabs check in, so the wait belongs there: the launcher
    # says how long it is prepared to wait and the hub answers as soon as something appears.
    fake = _FakeHub().install(monkeypatch)

    hub._steer_open_tab({"url": "http://127.0.0.1:8765/"}, "/r/two/", wait_for_client=3.0)

    assert "wait=3" in fake.log[0][1]


def test_no_window_is_raised_when_no_tab_was_steered(monkeypatch):
    fake = _FakeHub(navigated=False).install(monkeypatch)
    monkeypatch.setattr(
        "agitrack.metrics.server.raise_browser_window",
        lambda family="": fake.log.append(("raise", family)) or True,
    )

    assert hub._steer_open_tab({"url": "http://127.0.0.1:8765/"}, "/r/two/") is False
    # The pre-raise happened (a tab was there to wake); nothing is raised for a navigation that
    # nobody took, because there is no window holding the page.
    assert [what for what, _ in fake.log] == ["candidate", "raise", "navigate"]


def test_a_browser_that_is_not_running_is_never_launched(monkeypatch):
    """The point is to bring a window forward, not to start a browser nobody had open."""
    from agitrack.metrics import server

    monkeypatch.setattr(server, "_running_macos_apps", lambda: {"Finder", "Firefox"})
    launched: list[list[str]] = []
    monkeypatch.setattr(server.subprocess, "run", lambda cmd, **k: launched.append(cmd))

    assert server._raise_macos("chrome") is False
    assert launched == []  # no Chromium browser is running, so nothing was asked to open
    assert server._raise_macos("firefox") is True
    assert launched and launched[0][:2] == ["open", "-a"]


def test_raising_a_window_never_asks_macos_for_automation_permission(monkeypatch):
    """`System Events` would pop "Terminal wants to control System Events" on first use: a
    permission dialog nobody asked for, in service of a side errand."""
    from agitrack.metrics import server

    seen: list[list[str]] = []

    class Result:
        stdout = "/Applications/Firefox.app/Contents/MacOS/firefox\n"

    monkeypatch.setattr(server.subprocess, "run", lambda cmd, **k: seen.append(cmd) or Result())

    server._running_macos_apps()

    assert seen and seen[0][0] == "ps"
    assert not any("osascript" in part for cmd in seen for part in cmd)


def test_a_remote_or_headless_host_has_no_window_to_raise(monkeypatch):
    from agitrack.metrics import server

    monkeypatch.setattr(server, "browser_is_local", lambda: False)

    assert server.raise_browser_window("firefox") is False


def test_an_unknown_browser_raises_nothing_rather_than_guessing():
    """Trying each running browser in turn raised whichever came first in the list rather than
    the one holding the tab. With Safari showing the dashboard and Firefox merely running, it
    raised Firefox — and Firefox had no window open, so `open -a` made a blank one."""
    from agitrack.metrics import server

    assert server.raise_browser_window("") is False


def test_a_browser_family_is_read_off_the_request_when_the_page_does_not_say():
    """A tab loaded before the page learned to report its browser says nothing, and it is still
    the tab that has to be raised. The header is on every request either way."""
    from agitrack.metrics.server import browser_family_from_user_agent

    safari = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
    )
    chrome = "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"

    assert browser_family_from_user_agent(safari) == "safari"
    # Order matters: Chrome's user agent also contains "Safari", and every Chromium browser
    # contains "Chrome".
    assert browser_family_from_user_agent(chrome) == "chrome"
    assert browser_family_from_user_agent(chrome + " Edg/120.0") == "edge"
    assert browser_family_from_user_agent("") == ""


def test_the_page_that_does_say_is_believed_over_the_header(tmp_path):
    # The body wins when it is there: the page knows things a user agent cannot say (Brave
    # reports itself as Chrome), and the header is only the gap-filler.
    router = hub.HubRouter()
    router.post("/clients", {"id": "t", "path": "/r/x/", "page": "", "browser": "firefox"})

    import threading

    threading.Timer(0.05, lambda: router.post("/clients", {"id": "t", "path": "/r/x/", "page": ""})).start()
    assert router.clients.navigate("/r/y/") == "firefox"


# --- a failed update restart must not be how the dashboard dies -------------------------------


class _FakeHubServer:
    """Stands in for the bound HTTP server so the daemon's restart loop can be driven without
    opening a port. ``on_serve`` is what ends each ``serve_forever``."""

    def __init__(self, on_serve):
        self.server_address = ("127.0.0.1", 8765)
        self._on_serve = on_serve

    def serve_forever(self):
        self._on_serve(self)

    def shutdown(self):
        pass

    def server_close(self):
        pass


class _StopTheLoop(Exception):
    """Breaks out of the daemon's endless serve/restart loop at a known iteration."""


def _drive_hub(monkeypatch, *, spawn, acquire_results=None, iterations=2):
    """Run the REAL ``run_hub_daemon`` loop with the port, the update watch and the replacement
    spawn faked out. Returns (bind count, captured stdout lines, lock call log)."""
    from agitrack.git import lock as lock_module

    binds: list[int] = []
    calls: list[str] = []
    fired = {"n": 0}
    captured: dict = {}

    def fake_watch(stop, on_update, **kwargs):
        captured["on_update"] = on_update
        return None

    def on_serve(_server):
        binds.append(1)
        if len(binds) >= iterations:
            raise _StopTheLoop
        fired["n"] += 1
        captured["on_update"]("new-fingerprint")  # an update landed: ask for a restart

    class _Lock:
        def __init__(self, path):
            self.path = path

        def acquire(self, *, retry_seconds: float = 0.0) -> bool:
            calls.append("acquire")
            if acquire_results:
                return acquire_results.pop(0)
            return True

        def release(self) -> None:
            calls.append("release")

    monkeypatch.setattr(lock_module, "RepoLock", _Lock)
    monkeypatch.setattr("agitrack.git.RepoLock", _Lock)
    monkeypatch.setattr("agitrack.update.restart.watch_for_update", fake_watch)
    monkeypatch.setattr("agitrack.metrics.server.bind_scanning", lambda factory, *a, **k: _FakeHubServer(on_serve))
    monkeypatch.setattr(hub, "_spawn_hub", spawn)
    monkeypatch.setattr(hub, "_write_handshake", lambda record: None)
    monkeypatch.setattr(hub, "clear_handshake", lambda: None)
    monkeypatch.setattr(hub, "running_hub", lambda: None)
    return binds, calls, captured


def test_a_failed_update_restart_keeps_the_dashboard_serving(tmp_path, monkeypatch, capsys):
    """The invariant: a restart that fails leaves the PREVIOUS version running. The hub used to
    honour that only by accident — it looped back and served on, but having permanently given up
    the lock that makes it single."""
    binds, calls, _ = _drive_hub(monkeypatch, spawn=lambda: None)  # the replacement never starts

    with pytest.raises(_StopTheLoop):
        hub.run_hub_daemon()

    assert len(binds) == 2, "the hub must bind again and keep serving, not exit"
    out = capsys.readouterr().out
    assert "update restart failed" in out, "a hub that quietly failed its update reads as one that died"


def test_a_failed_update_restart_takes_the_lock_back(tmp_path, monkeypatch, capsys):
    """The lock is handed over before spawning the replacement so the two do not deadlock. When
    the replacement never arrives it has to be taken BACK: serving on without it let the next
    `agitrack -d` walk in through a free lock and start a second hub on a second port."""
    binds, calls, _ = _drive_hub(monkeypatch, spawn=lambda: None)

    with pytest.raises(_StopTheLoop):
        hub.run_hub_daemon()

    # Startup acquire, hand-over release, then the take-back before serving again.
    assert calls == ["acquire", "release", "acquire"]


def test_a_spawn_that_raises_is_not_how_the_dashboard_dies(tmp_path, monkeypatch, capsys):
    # `_spawn_hub` answers None for the OSError it expects; anything else it raises used to come
    # straight out of the daemon's loop and end the process.
    def explode():
        raise RuntimeError("no fork for you")

    binds, _calls, _ = _drive_hub(monkeypatch, spawn=explode)

    with pytest.raises(_StopTheLoop):
        hub.run_hub_daemon()

    assert len(binds) == 2


def test_a_late_successor_makes_the_old_hub_stand_down(tmp_path, monkeypatch, capsys):
    """The other half of taking the lock back: if a replacement DID come up, just later than the
    verification window, it holds the lock and is the hub now. Serving on beside it would be the
    two-hub state all over again, so this one exits instead."""
    binds, calls, _ = _drive_hub(
        monkeypatch,
        spawn=lambda: None,
        acquire_results=[True, False],  # startup succeeds; the take-back finds the successor
    )

    assert hub.run_hub_daemon() == 0  # a clean exit, not an exception and not a second bind

    assert len(binds) == 1
    assert "exiting rather than serving beside it" in capsys.readouterr().out


def test_a_folder_taken_off_the_served_list_stops_being_watched(tmp_path, monkeypatch):
    """A built backtrace keeps a thread re-reading its folder's transcripts. Nothing ever stopped
    it: a folder opened once (a whole ~/Code, by mistake) was watched until the hub restarted,
    whatever the user then stopped. `agitrack stop` records the stop in the registry; the mount
    notices, drops the view and ends the watcher."""
    import threading

    from agitrack import repos as repo_registry
    from agitrack.metrics import hub

    monkeypatch.setattr(hub, "_UNSERVED_CHECK_SECONDS", 0.01)
    mounts = hub._Mounts()
    stop = threading.Event()
    mounts._backtrace["slug"] = object()
    mounts._backtrace_live["slug"] = {"view": None, "stop": stop}
    served = {"value": True}

    class Entry:
        @property
        def served(self):
            return served["value"]

    monkeypatch.setattr(repo_registry, "entry_for", lambda _d: Entry())
    watcher = threading.Thread(target=mounts._drop_once_unserved, args=("slug", tmp_path, stop))
    watcher.start()
    stop.wait(0.1)
    assert not stop.is_set() and mounts.is_open("slug")  # still served: left alone

    served["value"] = False
    watcher.join(timeout=5)
    assert not watcher.is_alive()
    assert stop.is_set() and not mounts.is_open("slug")


# --- never a blank tab while the hub works -------------------------------------------------------


def test_a_slow_view_choice_answers_at_once_with_a_page_that_finishes_the_redirect(tmp_path, monkeypatch):
    # Reported: opening a repository sometimes showed a blank page for a while. Choosing the view
    # asks git whether anything is tracked and, if not, whether sessions exist to reconstruct
    # (2.3 s measured on aGiTrack's own repository), and the redirect waited for all of it.
    import threading

    _repo(tmp_path, "proj")
    entry = repo_registry.remember(tmp_path / "proj")
    release = threading.Event()
    monkeypatch.setattr(hub, "_has_tracked_tokens", lambda d: release.wait(10) and False)
    monkeypatch.setattr(hub, "_has_backtrace", lambda d: True)
    monkeypatch.setattr(hub, "_CHOOSE_BUDGET_SECONDS", 0.0)
    router = hub.HubRouter()

    page = router.get(hub.choose_path(entry.slug), {})
    assert page.status == 200 and page.content_type.startswith("text/html")
    body = page.body.decode()
    assert 'id="preboot"' in body or "id='preboot'" in body
    assert f"/go/{entry.slug}/?resolve=1" in body

    monkeypatch.setattr(hub, "_CHOOSE_RESOLVE_WAIT_SECONDS", 0.0)
    assert json.loads(router.get(hub.choose_path(entry.slug), {"resolve": ["1"]}).body) == {"ready": False}
    monkeypatch.setattr(hub, "_CHOOSE_RESOLVE_WAIT_SECONDS", 10.0)
    release.set()
    answer = json.loads(router.get(hub.choose_path(entry.slug), {"resolve": ["1"]}).body)
    assert answer == {"ready": True, "url": f"/b/{entry.slug}/"}


def test_a_backtrace_being_built_serves_a_loading_page_at_once(tmp_path, monkeypatch):
    # The reconstruction used to be built INSIDE the request for the page: a blank tab for as
    # long as it took (minutes on a long history). The page now answers at once and polls.
    import threading

    _repo(tmp_path, "proj")
    entry = repo_registry.remember(tmp_path / "proj")
    release = threading.Event()

    class _Scope:
        def get(self, path, query):
            from agitrack.metrics.routing import json_response

            return json_response({"path": path, "built": True})

    def slow_build(self, slug, directory, progress=None):
        progress(2, 5, "exporting")
        release.wait(10)
        return _Scope()

    monkeypatch.setattr(hub._Mounts, "_build_backtrace", slow_build)
    router = hub.HubRouter()

    page = router.get(f"/b/{entry.slug}/", {})
    assert page.status == 200 and b"reconstructing proj" in page.body and b"build-progress" in page.body

    status = json.loads(router.get(f"/b/{entry.slug}/build-progress", {}).body)
    for _ in range(100):
        if status.get("phase") == "exporting":
            break
        import time

        time.sleep(0.01)
        status = json.loads(router.get(f"/b/{entry.slug}/build-progress", {}).body)
    assert status["building"] is True and (status["done"], status["total"]) == (2, 5)

    # Data an already-open tab asks for still waits for the build, then gets the real answer.
    answers: list = []
    waiter = threading.Thread(target=lambda: answers.append(router.get(f"/b/{entry.slug}/data", {})))
    waiter.start()
    release.set()
    waiter.join(10)
    assert json.loads(answers[0].body) == {"path": "/data", "built": True}
    assert json.loads(router.get(f"/b/{entry.slug}/build-progress", {}).body) == {"ready": True}
    assert json.loads(router.get(f"/b/{entry.slug}/", {}).body) == {"path": "/", "built": True}


def test_a_failed_backtrace_build_is_reported_and_retried(tmp_path, monkeypatch):
    _repo(tmp_path, "proj")
    entry = repo_registry.remember(tmp_path / "proj")
    calls: list[int] = []

    def broken(self, slug, directory, progress=None):
        calls.append(1)
        raise ValueError("no transcripts readable")

    monkeypatch.setattr(hub._Mounts, "_build_backtrace", broken)
    router = hub.HubRouter()
    router.get(f"/b/{entry.slug}/", {})
    mounts = router.mounts
    for _ in range(200):
        if not mounts._building:
            break
        import time

        time.sleep(0.01)
    # The loading page shows the error instead of reloading into the same failure forever...
    status = json.loads(router.get(f"/b/{entry.slug}/build-progress", {}).body)
    assert status == {"ready": False, "building": False, "error": "ValueError: no transcripts readable"}
    # ...and asking for the page again (a reload) tries once more.
    router.get(f"/b/{entry.slug}/", {})
    for _ in range(200):
        if len(calls) == 2:
            break
        import time

        time.sleep(0.01)
    assert len(calls) == 2
