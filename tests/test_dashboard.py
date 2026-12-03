"""`agit --dashboard` (#54): repo metrics computed from aGiTrack commit metadata.

The collector reads everything from `git log` alone, so the tests build a real
repository whose history contains every commit kind the classifier knows:
untracked (plain git), user (commit_type: user), agent (commit_type: agent,
with token metadata), backend-made commits covered by a merge-shaped cover
commit (#58), and an agent-merge.
"""

import pytest
from pathlib import Path

import json
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

import agitrack.metrics as metrics
from agitrack import cli
from agitrack.commits import build_agent_commit_message, build_agent_merge_message, build_user_commit_message
from agitrack.commits.message import build_in_flight_trailer
from agitrack.git import GitRepo
from agitrack.metrics import build_dashboard, build_server, dashboard_data, render_dashboard, render_html
from agitrack.metrics.collect import CommitStat, resolve_committers

# Binds real TCP ports. Pinned to a single xdist worker (see the `xdist_group` marker note in
# pyproject.toml): ports are a GLOBAL resource, so concurrent workers race for them — the
# consecutive-allocation tests assert that base+1 and base+2 are still free, which another
# worker can falsify between choosing the base and binding it. Unlike a slow test this cannot
# be fixed by waiting longer; the contention has to be removed.
pytestmark = pytest.mark.xdist_group("net")


def _write_lines(repo: GitRepo, name: str, count: int) -> None:
    (repo.repo / name).write_text("".join(f"line {i}\n" for i in range(count)), encoding="utf-8")
    repo.stage_paths([name])


def _agent_message(prompt: str, *, tokens: dict | None = None, covered: list[str] | None = None) -> str:
    return build_agent_commit_message(
        latest_prompt=prompt,
        trace=[{"role": "user", "content": prompt}, {"role": "agent", "content": "done"}],
        backend="claude",
        backend_session_id="ses-1",
        agitrack_session_id="agit-1",
        model="claude-opus-4-8",
        token_usage=tokens,
        covered_commits=covered,
    )


_TOKENS = {
    "context": 100,
    "total": 50,
    "input": 1000,
    "output": 50,
    "reasoning": 0,
    "cache_read": 0,
    "cache_write": 0,
}


def _demo_repo(tmp_path: Path) -> GitRepo:
    repo = GitRepo.init(tmp_path)  # seed commit: untracked

    _write_lines(repo, "human.txt", 10)
    repo.commit("plain human commit")  # untracked

    _write_lines(repo, "user.txt", 4)
    repo.commit(build_user_commit_message(message="save my edits", agitrack_session_id="agit-1"))  # user

    _write_lines(repo, "agent.txt", 20)
    repo.commit(_agent_message("add the feature", tokens=_TOKENS))  # agent, 1050 in / 50 out

    # Backend-made commit covered by a merge-shaped cover commit (#58).
    turn_start = repo.rev_parse("HEAD")
    _write_lines(repo, "backend.txt", 8)
    repo.commit("backend made this itself")
    backend_sha = repo.rev_parse("HEAD")
    repo.cover_commit(
        _agent_message("refactor the parser", tokens=_TOKENS, covered=[repo.short_sha(backend_sha)]),
        first_parent=turn_start,
        second_parent=backend_sha,
    )

    repo.commit_message("HEAD")  # sanity: readable
    repo._run(
        ["git", "commit", "--allow-empty", "-F", "-"],
        input_text=build_agent_merge_message(
            session_name="s1",
            base_branch="main",
            source_branch="agitrack/claude/s1/t1",
            agitrack_session_id="agit-1",
            backend="claude",
        ),
    )  # agent-merge
    return repo


def test_dashboard_links_to_website_and_github(tmp_path):
    # The dashboard is something users keep open, so it links to the project website and repo.
    from agitrack.metrics.web import shell_html

    repo = GitRepo.init(tmp_path)
    repo._run(["git", "commit", "--allow-empty", "-m", "seed"])
    html = shell_html(repo)
    assert 'href="http://agitrack.core-aix.org/"' in html
    assert 'href="https://github.com/core-aix/agitrack"' in html


def _seeded(tmp_path):
    repo = GitRepo.init(tmp_path)
    repo._run(["git", "commit", "--allow-empty", "-m", "seed"])
    return repo


def test_backtrace_log_explains_what_the_entries_are(tmp_path):
    # The backtrace log LOOKS like a commit log but holds reconstructed turns, so the page
    # must say so at the top of the section. The explainer ships hidden in the shared
    # template and is unhidden only under the BACKTRACE flag (hideFabricatedChrome).
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    assert 'id="logintro" hidden' in html
    assert "reconstructed agent turn" in html
    assert "subject line of each entry is the user prompt</b> that started that turn" in html
    assert "--backtrace commit</code> bakes the rest" in html
    unhide = html.index('$("logintro"); if(li) li.hidden = false')
    assert html.index("if(!BACKTRACE) return;") < unhide  # backtrace-only, hidden on the live page


def test_boot_loader_is_not_hidden_by_the_body_state_class(tmp_path):
    # The loader ELEMENT and the <body> STATE flag both use "booting". A bare
    # `.booting{display:none}` rule therefore matched the body itself the moment the
    # script added the class — hiding the entire page, loader included, for the whole
    # /data crunch (a black tab with no message). Loader rules must be scoped to the
    # element id so the body can never match them.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    assert "\n.booting{" not in html  # a bare class RULE would match body.booting again
    assert "#booting{display:none" in html
    assert "body.booting #booting{display:flex}" in html
    assert "reading commit history" in html


def test_log_pager_has_numbered_pages_first_last_and_a_goto_box(tmp_path):
    # One-click-per-page newer/older made deep jumps tedious. The pager renders numbered
    # page buttons (windowed with … gaps on big logs), first/last jump buttons, and a
    # go-to-page box. Jumps compute offset as (page-1)*limit — always an exact PAGE_SIZE
    # multiple, which the static demo's pre-baked log-<sort>-<offset>.json files rely on.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    for control in ('id="log-first"', 'id="log-prev"', 'id="log-next"', 'id="log-last"', 'id="log-goto"'):
        assert control in html
    assert "pnum" in html and 'class="pgap"' in html
    assert "(p-1)*limit" in html  # offsets stay PAGE_SIZE multiples for the demo
    assert ".pager button.current[disabled]" in html  # current page stays lit, not greyed
    # A page fetch can take seconds — a floating spinner (same look as the filter badge)
    # appears under the page selector while the new page loads.
    assert 'id="pgloading"' in html
    assert html.index('id="pgloading"') > html.index('id="log-last"')  # anchored in the selector
    assert ".pgload{right:auto;left:0" in html  # floats below-left, not at the filter bar spot


def test_backtrace_lines_card_admits_undercount_and_drops_nontracked(tmp_path):
    # Backtrace line counts are reconstructed from the transcript's edit tool calls only, so
    # they can miss changes made other ways (shell commands, formatters). The tracked-lines
    # card says so in backtrace mode, and the non-tracked card/bar — always zero there, since
    # every reconstructed turn is agent work — is dropped instead of shown as a dead zero.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    assert "may miss some edits" in html
    assert "ways a transcript does not record as edits" in html
    assert 'BACKTRACE ? "" : card("non-tracked lines"' in html
    assert '(BACKTRACE ? "" : lineRow("Non-tracked"' in html


def test_commit_message_paragraphs_reflow_when_the_column_is_narrower(tmp_path):
    # Commit messages are hard-wrapped by the writer (~72 chars). Rendered in a column
    # narrower than that, every source line wrapped AGAIN and the text read as ragged
    # fragments. Consecutive lines are now ONE paragraph whose source breaks are <br>s,
    # and a paragraph the layout wraps further hides them (the space before each <br> is
    # what joins the words). A blank line still starts a new paragraph, and the metadata
    # block keeps its breaks always — they are structure, not prose.
    from agitrack.metrics.web import shell_html

    html = _seeded(tmp_path) and shell_html(_seeded(tmp_path))
    assert 'join(" <br>")' in html  # lines of one paragraph, breaks kept as <br>
    assert '<p class="mdp${inMeta?" keep":""}">' in html  # metadata paragraphs opt out
    assert "/agitrack\\s+metadata/i.test(h[2])" in html  # …detected from the heading
    assert "p.mdp.reflow br{display:none}" in html
    assert "function reflowParagraphs(root)" in html
    assert "tops.length > breaks + 1" in html  # more line boxes than source lines => wrapped
    assert "reflowParagraphs(document), 150" in html  # re-decided on resize


def test_timeline_messages_and_squashed_parts_reflow_too(tmp_path):
    # The timeline's user messages are rendered by the same Markdown renderer as a commit
    # message, but outside a ".dmsg" box: a rule scoped to ".dmsg" marked their paragraphs
    # for reflow and never hid the breaks. A squashed part is a closed <details> when its
    # commit opens, and a browser that does not lay out closed content (Safari) measured it as
    # fitting, so it is measured again the moment it is opened. Checked in headless Chrome at
    # phone width against this repository's own history: 40 of 40 timeline paragraphs and
    # 19 of 19 part paragraphs reflowed, against 0 and 0 before.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    assert "\np.mdp.reflow br{display:none}" in html  # not scoped to .dmsg
    assert ".dmsg.md p.mdp.reflow br" not in html
    assert '$("commitlog").addEventListener("toggle"' in html
    assert 'e.target.matches("details.part") && e.target.open) reflowParagraphs(e.target)' in html


def test_a_timeline_message_that_only_just_overflows_is_shown_whole(tmp_path):
    # A clamped message carries its own "show all" line, so a message whose hidden part is no
    # taller than that line got SHORTER when "show all" was pressed. Such a message is shown
    # whole from the start. Checked in headless Chrome over six pages of this repository's
    # timeline: 6 such messages at 390px and 2 at 1280px before, none after.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    assert "body.scrollHeight <= body.clientHeight + (more ? more.offsetHeight : 0) + 2" in html
    # Once shown whole, a long message can be collapsed again with the same button.
    assert 'more.textContent = cut ? "show all" : "collapse";' in html
    assert ".tprompt.clamp .tmore,.tprompt.long .tmore{display:inline}" in html
    # While an opened long message is on screen its "collapse" floats at the bottom of the
    # screen. That only works because the page clips sideways overflow with `clip`: `hidden`
    # on html and body made body a scroll container, and a sticky element stuck to it instead
    # (checked in headless Chrome: the button sat at the message's end, off screen).
    assert ".tprompt.long:not(.clamp) .tmore{display:inline-block;position:sticky;bottom:10px;" in html
    assert "html,body{overflow-x:hidden;overflow-x:clip}" in html


def test_phone_layout_uses_the_full_width(tmp_path):
    # A 24px gutter each side costs ~12% of a phone's width; on phones the page, log rows
    # and panels shave their horizontal padding to the minimum so the content owns the screen.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    assert ".wrap{padding-left:6px;padding-right:6px}" in html
    assert ".log{padding-left:18px}" in html  # the timeline rail narrows with it
    assert ".entry::before,.tprompt::before{left:-17.5px}" in html  # …dots stay centred on the rail
    # A subject with no spaces (a shell command, a long flag) must break rather than push
    # the row past the screen — that gave the whole page a horizontal scrollbar.
    assert "overflow-wrap:anywhere}" in html.split(".entry .ksub{", 1)[1][:120]
    assert ".entry .ksub{min-width:0;flex-basis:100%}" in html


def test_expanded_commit_message_has_no_box_and_reads_the_same_everywhere(tmp_path):
    # The expanded message was drawn as a bordered, inset panel inside the already-indented
    # detail — wasted width and read as a nested box on a phone. The rule is also no longer
    # scoped to the commit log: the FILES view renders the same element and matched none of
    # it, so its messages came out in the page's much larger body font.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    assert ".dmsg{font-size:12.5px" in html  # one rule, both views
    assert ".entry .detail .dmsg{" not in html  # …not scoped to the commit log any more
    box = html.split(".dmsg{", 1)[1].split("}", 1)[0]
    assert "border:" not in box and "background:" not in box  # no frame, no inset panel
    # …and no scroll region of its own: a message that scrolled separately from the page
    # read as a framed pane and left the #trace deep link with two things to scroll.
    assert "max-height" not in box and "overflow" not in box
    # …and the expanded detail draws no vertical rule of its own — the log's timeline rail
    # already runs beside every entry, so a second stripe was redundant.
    detail = html.split(".entry .detail{", 1)[1].split("}", 1)[0]
    assert "border-left" not in detail and "padding-left:14px" in detail


def test_footer_is_just_the_name_and_the_two_links(tmp_path):
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    footer = html.split("<footer>", 1)[1].split("</footer>", 1)[0]
    assert "agent + git tracking" not in footer and "metrics from commit metadata" not in footer
    assert "aGiTrack" in footer and ">website<" in footer and ">GitHub<" in footer


def test_backtrace_explains_an_empty_diff_instead_of_claiming_no_changes(tmp_path):
    # An empty diff means different things in the two views. On the live dashboard the
    # commit really changed nothing. In a RECONSTRUCTION it usually means the change was
    # made in a way the transcript never recorded as an edit — a shell command, a
    # formatter, a generated file — since only the agent's file-editing tool calls are
    # readable after the fact. "no changes to show" would simply be untrue there.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    assert "BACKTRACE ? BACKTRACE_NO_DIFF :" in html  # the live wording is untouched
    assert "No file changes were recovered for this turn." in html
    assert "shell commands" in html and "formatters" in html  # …why it can be missing
    assert "Run your agent through <b>aGiTrack</b> from now on" in html  # …and the fix


def test_first_paint_never_fetches_the_shared_ref(tmp_path, monkeypatch):
    # The "/" response must not wait on the network: a slow shared-sessions fetch kept the
    # browser on a blank tab for seconds, before any loading screen could even arrive.
    # The recurring /data polls still fetch, so teammates' shares appear moments later.
    from agitrack.metrics.web import shell_html
    from agitrack.sessions import SharedSessionStore

    def boom(self):
        raise AssertionError("shell_html must not fetch the shared ref")

    monkeypatch.setattr(SharedSessionStore, "fetch_throttled", boom)
    assert "loading the aGiTrack dashboard" in shell_html(_seeded(tmp_path))


def test_dashboard_is_usable_at_phone_width(tmp_path):
    # The filter bar was a never-wrap sticky row whose five selects forced a ~1040px
    # document, so on a phone the WHOLE page scrolled sideways. It must wrap when the
    # window is narrow, drop stickiness on phones (a wrapped sticky bar covers half the
    # screen), and the demo banner's <code> chip must render the same on every page.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    # The DASHBOARD's own narrow-screen block. There is more than one at this width now (the
    # shared layer sets the side padding for all three pages), so this finds the block by what
    # it contains rather than by being the first one in the file.
    phone = html.split(".controls{position:relative;flex-wrap:wrap", 1)[1]
    # The inline top offset stackStickyBanner() sets for the sticky desktop bar must be
    # neutralized here: on the relative phone bar it shoved the bar down, leaving a
    # banner-sized blank gap at the top of narrow backtrace pages.
    assert "top:auto !important" in phone.split("}", 1)[0]
    # The banner's <code> chip is styled once for all three pages (agitrack/metrics/ui.py),
    # so this asserts the SHARED rule reached the rendered page.
    assert ".backtracebanner code,.btbanner code,.updatebanner code{color:var(--fg)" in html


def test_a_banner_never_covers_the_server_unreachable_notice(tmp_path):
    """The offline notice must stay visible on a backtrace dashboard.

    It used to position itself independently (`fixed`, z-40) while the backtrace/update banners
    were `sticky` z-60, so the banner painted straight over "can't reach the server" — hiding it
    at the one moment it matters most. All top notices now share ONE sticky strip and stack.
    """
    from agitrack.metrics.web import format_html

    html = format_html(
        build_dashboard(_seeded(tmp_path)),
        banner_html='<div class="backtracebanner">&#9194; BACKTRACE.</div>',
        backtrace=True,
    )
    strip = html.split('<div class="topbanners">', 1)[1].split('<div class="wrap">', 1)[0]
    # BOTH notices live in the one strip, offline first, so they stack instead of overlapping.
    assert 'id="neterror"' in strip and "backtracebanner" in strip
    assert strip.index('id="neterror"') < strip.index("backtracebanner")
    # In-flow children: nothing inside the strip may position itself over a sibling.
    assert ".topbanners{position:sticky;top:0;z-index:60}" in html
    assert ".topbanners>*{position:static}" in html
    assert "position:fixed" not in html.split(".neterror{", 1)[1].split("}", 1)[0]
    # The filter bar offsets below the WHOLE strip, and re-measures when a notice toggles.
    assert 'const strip = document.querySelector(".topbanners")' in html
    assert "restackControls()" in html.split("function setOffline", 1)[1][:400]


def test_subject_truncation_cuts_at_word_ends(tmp_path):
    # A long subject must not be chopped mid-word: the cut backs up to the last space inside
    # the cap (hard cut only when a single word fills more than half the line), then "…".
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    trunc = html[html.index("const truncSubject") : html.index("function setOffline")]
    assert 'lastIndexOf(" ")' in trunc
    assert "SUBJECT_MAX/2" in trunc
    assert 'cut.trimEnd()+"…"' in trunc


def test_page_shows_a_loading_screen_before_the_whole_document_arrives(tmp_path):
    # The dashboard used to be a blank WHITE page until the last of ~90 KB had landed and its
    # script had run — worst over a remote/forwarded connection, where it just looked broken.
    # A pre-boot overlay must be paintable from the markup alone: no script, no web font, no
    # dependence on the main stylesheet, and early enough in the document to arrive first.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    assert "__PREBOOT_CSS__" not in html and "__PREBOOT_HTML__" not in html  # tokens substituted
    css_at, overlay_at = html.index("#preboot{"), html.index('id="preboot"')
    assert css_at < html.index("<style>\n:root")  # styled before the ~28 KB main stylesheet
    assert overlay_at < html.index('id="neterror"')  # and first thing in the body
    # Visible without running anything: the message is plain text under a plain stylesheet.
    assert "loading the aGiTrack dashboard" in html
    assert "remote or forwarded connection" in html
    # Removed once the real chrome is up, so it can't linger over the loaded page.
    assert 'document.getElementById("preboot")' in html and "pb.remove()" in html


def test_web_fonts_never_block_the_first_paint(tmp_path):
    # A cross-origin <link rel=stylesheet> holds up rendering until it responds — seconds on a
    # slow link, and a hang on a host that can't reach fonts.googleapis.com at all. media="print"
    # takes it off the critical path; the onload puts the fonts back the moment they arrive.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    blocking = [
        line
        for line in html.splitlines()
        if "fonts.googleapis.com/css2" in line and 'media="print"' not in line and "<noscript>" not in line
    ]
    assert blocking == []  # no render-blocking font stylesheet left
    assert "this.media='all'" in html  # ...and the fonts still apply once fetched
    assert '<noscript><link href="https://fonts.googleapis.com' in html  # script-less fallback


def test_learn_page_gets_the_same_loading_screen(tmp_path):
    from agitrack.metrics.learn import learn_html

    html = learn_html(tmp_path)
    assert "__PREBOOT_CSS__" not in html and "__FONT_LINKS__" not in html
    assert "loading the learn page" in html  # worded for the page it is on
    assert 'media="print"' in html
    assert "pb.remove()" in html


def test_log_tabs_are_amber_in_both_states_with_the_selected_one_filled(tmp_path):
    # The unselected commits/files tab used to be dim grey, which reads as DISABLED rather than
    # clickable. Both tabs now carry the same amber as the reset button, and the selected one is
    # distinguished by a lit-up background — never by being the only coloured one.
    from agitrack.metrics.web import shell_html

    repo = GitRepo.init(tmp_path)
    repo._run(["git", "commit", "--allow-empty", "-m", "seed"])
    css = shell_html(repo)
    base = next(line for line in css.splitlines() if line.startswith(".logtab{"))
    active = next(line for line in css.splitlines() if line.startswith(".logtab.active{"))
    assert "var(--amber)" in base and "var(--fg-dim)" not in base  # unselected: amber, not grey
    assert "background:transparent" in base  # ...and unfilled, so the selected one stands out
    assert "background:var(--amber)" in active  # selected: the lit-up background
    assert "color:var(--ink)" in active  # dark text on it, so the label stays legible


def test_agitrack_integration_merge_is_classified_as_ops_not_untracked(tmp_path):
    repo = GitRepo.init(tmp_path)
    # aGiTrack's own auto-merge bringing base into a session turn branch.
    repo._run(
        ["git", "commit", "--allow-empty", "-m", "Merge branch 'dev' into agit/claude/session-1/t2"],
    )

    dash = build_dashboard(repo)
    ops = next(s for s in dash.stats if s.subject.startswith("Merge branch"))
    assert ops.kind == "agitrack-ops"  # an aGiTrack control, not stray untracked work
    assert dash.count("agitrack-ops") == 1
    assert ops.kind in ("agent", "covered", "agent-merge", "user", "agitrack-ops")
    # It counts toward aGiTrack coverage, and is not lumped into non-tracked lines.
    assert dash.nontracked_lines == (0, 0)


def test_in_flight_commit_referenced_by_covered_commits_counts_once(tmp_path):
    # An in-flight commit (commit_type: agent, but in_flight: true — attribution only) that a
    # later folded commit accounts for via covered_commits must be classified "covered", not
    # "agent". Otherwise its lines count twice in the by-backend view: once as its own agent
    # bucket, once added to the covering commit. Same rule as a backend-made cover commit —
    # only a FULLY tracked commit accounts for itself.
    repo = GitRepo.init(tmp_path)  # seed

    # The agent commits its own work mid-turn; the hook folds an in-flight block onto it (6 lines).
    _write_lines(repo, "mid.txt", 6)
    trailer = build_in_flight_trailer(
        agitrack_session_id="agit-1", backend="claude", backend_session_id="ses-1", model="claude-opus-4-8", prompt="x"
    )
    repo.commit("Agent's own mid-turn commit\n\n" + trailer)
    in_flight_sha = repo.rev_parse("HEAD")

    # The turn completes and aGiTrack folds it, listing the mid-turn commit in covered_commits (3 lines).
    _write_lines(repo, "rest.txt", 3)
    repo.commit(_agent_message("finish the work", tokens=_TOKENS, covered=[repo.short_sha(in_flight_sha)]))

    dash = build_dashboard(repo)
    in_flight = next(s for s in dash.stats if s.sha == in_flight_sha)
    assert in_flight.kind == "covered"  # accounted for by the fold, not an independent agent commit
    assert dash.count("covered") == 1 and dash.count("agent") == 1  # one covered, one covering
    # Its 6 lines are counted exactly once as AI work — via the covering commit — never doubled.
    assert dash.ai_lines == (6 + 3, 0)
    assert dash.by_backend["claude"]["insertions"] == 6 + 3


def test_dashboard_classifies_every_commit_kind(tmp_path):
    dash = build_dashboard(_demo_repo(tmp_path))

    kinds = {stat.kind for stat in dash.stats}
    assert kinds == {"untracked", "user", "agent", "covered", "agent-merge"}
    assert dash.count("agent") == 2  # the regular agent commit + the cover commit
    assert dash.count("covered") == 1  # the backend-made commit, identified via covered_commits
    assert dash.count("untracked") == 2  # seed + plain human commit
    assert dash.total_commits == 7
    assert dash.tracked_commits == 5
    assert abs(dash.coverage - 5 / 7) < 1e-9


def test_dashboard_splits_lines_into_tracked_ai_and_nontracked(tmp_path):
    dash = build_dashboard(_demo_repo(tmp_path))

    ai_ins, _ = dash.ai_lines
    nt_ins, _ = dash.nontracked_lines
    # aGiTrack-tracked AI: agent.txt (20) + backend.txt (8, via the covered commit);
    # the cover commit itself is a merge and contributes no numstat — no double
    # count.
    assert ai_ins == 28
    # Non-tracked: the user commit (user.txt, 4) + the plain commit (human.txt,
    # 10). We do not claim these as "human" — a user commit's lines may still be
    # AI-produced off the record; they are simply not tracked as AI.
    assert nt_ins == 14


def test_a_metadata_block_quoted_inside_the_trace_is_not_real_metadata(tmp_path):
    # THE BUG: an agent that pastes a metadata block into its reply — inside a ``` fence, to show
    # what it produced — puts a second `# aGiTrack Metadata` line into the commit. Nothing told
    # the quoted one from the real one, and it broke three things at once: the commit was read as
    # a SQUASH (the dashboard showed the whole message and then a single "squashed" item repeating
    # it), the quote became a bogus constituent, and its aligned sample line was parsed as a
    # backend NAME — a phantom backend "codex          model: ... reasoning_effort: on" that also
    # explained why that model never reached the by-model breakdown.
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "quoted.txt", 20)
    message = (
        "<aGiTrack> explain the metadata format\n\n"
        "Here is what a turn records:\n\n"
        "```\n"
        "# aGiTrack Metadata\n"
        "backend: codex          model: gpt-5.6-luna     reasoning_effort: on\n"
        "```\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: claude-opus-5\n"
        "tokens_since_last_commit_output: 40\n"
    )
    repo.commit(message)

    dash = build_dashboard(repo)
    stat = next(s for s in dash.stats if s.subject.startswith("<aGiTrack> explain"))

    assert stat.constituents == []  # one commit, not a squash
    assert stat.backend == "claude"  # the real block wins; the quoted one is prose
    assert stat.model == "claude-opus-5"
    assert list(dash.by_backend) == ["claude"]
    assert stat.tokens["output"] == 40


def test_a_squash_shows_every_commit_as_its_own_item_and_keeps_its_own_message(tmp_path):
    # THE BUG: constituents were split on metadata blocks, so every commit between two aGiTrack
    # commits collapsed into ONE item labelled with the first of them (a real squash folded seven
    # dependency merges into a single entry), and the first item began at line 0 — swallowing the
    # PR title, which the merge's own message still carried in full as well.
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "squashed.txt", 10)
    message = (
        "Batch of fixes (#42)\n\n"
        "* deps: bump left-pad\n\nBumps left-pad.\n\n"
        "* deps: bump right-pad\n\nBumps right-pad.\n\n"
        "* <aGiTrack> did agent work\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\n"
        "tokens_since_last_commit_output: 1000\n"
    )
    repo.commit(message)

    squashed = next(s for s in build_dashboard(repo).stats if s.subject.startswith("Batch"))

    assert [c.subject for c in squashed.constituents] == [
        "deps: bump left-pad",
        "deps: bump right-pad",
        "<aGiTrack> did agent work",
    ]
    # The merge's own message is the PR title and nothing below it.
    assert squashed.message == "Batch of fixes (#42)"
    assert "left-pad" not in squashed.message
    # A squashed commit carrying no metadata was never aGiTrack-tracked; only the agent one is.
    assert [c.kind for c in squashed.constituents] == ["untracked", "untracked", "agent"]
    assert squashed.tokens["output"] == 1000  # counted once, from the one commit that has them


def test_a_summary_bullet_list_is_not_mistaken_for_a_squashed_commit(tmp_path):
    # A model writing a `* ` list in a commit summary must not manufacture extra "commits".
    # git's squash format puts a BLANK line after each bullet and a prose list does not — the
    # discriminator, measured over 400 commits of real history: 18/18 squash bullets are followed
    # by a blank, 0/40 prose bullets are.
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "one.txt", 10)
    message = (
        "Two real commits (#7)\n\n"
        "* <aGiTrack> first\n\n"
        "What changed:\n"
        "* a bullet in the summary\n"
        "* another bullet\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\ntokens_since_last_commit_output: 5\n\n"
        "* <aGiTrack> second\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\ntokens_since_last_commit_output: 7\n"
    )
    repo.commit(message)

    squashed = next(s for s in build_dashboard(repo).stats if s.subject.startswith("Two real"))

    assert [c.subject for c in squashed.constituents] == ["<aGiTrack> first", "<aGiTrack> second"]
    assert squashed.tokens["output"] == 12


def test_squash_parses_constituents_and_counts_their_tokens(tmp_path):
    # A squash / PR-merge message concatenates several original commits' metadata
    # blocks. The dashboard parses each one back out so their tokens and
    # model/backend usage are counted — they are not lost in the aggregate.
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "squashed.txt", 500)
    message = (
        "Stability improvements (#9)\n\n"
        "* did agent work\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: claude-opus-4-8\n"
        "tokens_since_last_commit_output: 1000\ntokens_since_last_commit_input: 500\n\n"
        "* my own edit\n\n"
        "# aGiTrack Metadata\ncommit_type: user\nagit_session_id: s1\n"
    )
    repo.commit(message)

    dash = build_dashboard(repo)
    squashed = next(s for s in dash.stats if s.subject.startswith("Stability"))
    # Two original commits recovered from the concatenated blocks.
    assert [c.kind for c in squashed.constituents] == ["agent", "user"]
    # The squash is tracked AI work (it contains agent work) and its single
    # combined diff counts as AI; the agent original's tokens are counted.
    assert squashed.kind == "agent"
    assert squashed.tokens["output"] == 1000
    assert dash.token_totals["output"] == 1000
    assert dash.ai_lines[0] == 500
    assert dash.nontracked_lines == (0, 0)
    # Usage is attributed to the original's model/backend, not lost.
    assert dash.by_model["claude-opus-4-8"]["output_tokens"] == 1000
    assert dash.by_model["claude-opus-4-8"]["commits"] == 1
    assert dash.by_backend["claude"]["commits"] == 1


def test_the_backend_and_model_filters_look_inside_a_squash(tmp_path):
    # One commit can hold turns run on different backends and models (a GitHub squash, or a
    # commit that folded several turns), but it is labelled with the dominant part's alone, so
    # filtering on the other one dropped it. The filters now judge a squash by its parts: it
    # stays when any part matches, the panels count only the matching parts' tokens, the log
    # keeps the whole commit and marks the parts that matched, and the dropdowns offer every
    # backend and model a part ran on.
    import json as _json

    from agitrack.metrics.server import RepoScope
    from agitrack.metrics.web import aggregates_payload, log_page

    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "squashed.txt", 10)
    repo.commit(
        "Mixed work (#9)\n\n"
        "* claude did most of it\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: claude-opus-4-8\n"
        "tokens_since_last_commit_output: 1000\ntokens_since_last_commit_input: 500\n\n"
        "* codex did a bit\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: codex\nmodel: gpt-5.5\n"
        "tokens_since_last_commit_output: 40\ntokens_since_last_commit_input: 20\n"
    )
    _write_lines(repo, "plain.txt", 3)
    repo.commit(
        "<aGiTrack> plain\n\n# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: claude-opus-4-8\n"
        "tokens_since_last_commit_output: 7\n"
    )
    dash = build_dashboard(repo)
    squash = next(s for s in dash.stats if s.subject.startswith("Mixed"))
    assert (squash.backend, squash.model) == ("claude", "claude-opus-4-8")  # labelled with the dominant part

    opts = aggregates_payload(dash)["options"]
    assert "codex" in opts["backends"] and "gpt-5.5" in opts["models"]

    for query in ({"backend": "codex"}, {"model": "gpt-5.5"}):
        agg = aggregates_payload(dash, **query)["agg"]
        assert agg["total"] == 1
        assert agg["tokens"]["output"] == 40  # the codex part only, not the claude part's 1000
        assert set(agg["by_backend"]) == {"codex"} and set(agg["by_model"]) == {"gpt-5.5"}
        log = log_page(dash, **query)
        (entry,) = log["entries"]
        assert entry["subject"].startswith("Mixed")
        assert entry["engine_matches"] == 1 and len(entry["parts"]) == 2  # whole commit, one part marked
        assert [bool(p.get("engine_match")) for p in entry["parts"]] == [True, False]  # newest first

    claude = aggregates_payload(dash, backend="claude")["agg"]
    assert claude["total"] == 2 and claude["tokens"]["output"] == 1007
    assert aggregates_payload(dash, backend="opencode")["agg"]["total"] == 0
    assert "engine_matches" not in log_page(dash)["entries"][0]  # no filter, no marks

    # The squash's row says how many of its parts ran on the filtered model.
    drawn = _render_log(
        log_page(dash, model="gpt-5.5")["entries"], tmp_path, setup='LOGTAB = "commits"; state.model = "gpt-5.5"; '
    )
    assert "1 on this model" in drawn

    # The live endpoints answer the same way.
    scope = RepoScope(repo)
    body = _json.loads(scope.get("/log", {"model": ["gpt-5.5"]}).body)
    assert [e["subject"] for e in body["entries"]] == ["Mixed work (#9)"]


def test_a_filtered_timeline_shows_only_what_was_asked_of_the_matching_parts(tmp_path):
    # With a backend or model filter, a squash is in the timeline for its matching parts, so only
    # THEIR messages are shown, each naming the backend/model it was asked of. Opening the commit
    # still shows every part (the matching ones marked), and the message links still point at the
    # right place in it.
    from agitrack.metrics.web import log_page

    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "squashed.txt", 10)
    repo.commit(
        "Mixed work (#9)\n\n"
        "* claude part\n\n# Interaction Trace\n\n## User\n\nAPPLE question\n\n## Agent\n\nok\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: claude-opus-4-8\n"
        "agent_started_at: 2026-11-20T10:00:00Z\ntokens_since_last_commit_output: 1000\n\n"
        "* codex part\n\n# Interaction Trace\n\n## User\n\nBANANA question\n\n## Agent\n\nok\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: codex\nmodel: gpt-5.5\n"
        "agent_started_at: 2026-11-20T11:00:00Z\ntokens_since_last_commit_output: 40\n"
    )
    dash = build_dashboard(repo)

    def messages(page):
        out = []
        for i, seq in page["items"]:
            if seq:
                prompts = [(p, t) for t in page["entries"][i]["turns"] for p in t["prompts"]]
                out.append(prompts[seq - 1])
        return out

    whole = log_page(dash, view="timeline")
    assert sorted(p for p, _ in messages(whole)) == ["APPLE question", "BANANA question"]

    for query in ({"backend": "codex"}, {"model": "gpt-5.5"}):
        page = log_page(dash, view="timeline", **query)
        found = messages(page)
        assert [p for p, _ in found] == ["BANANA question"]
        assert (found[0][1]["backend"], found[0][1]["model"]) == ("codex", "gpt-5.5")
        (entry,) = page["entries"]
        assert len(entry["parts"]) == 2 and entry["engine_matches"] == 1  # the commit stays whole
        assert found[0][1]["path"] == [0]  # newest-first parts: the codex part is shown first

    claude = messages(log_page(dash, view="timeline", backend="claude"))
    assert [p for p, _ in claude] == ["APPLE question"]

    # Each message names the backend / model it was asked of.
    drawn = _render_log(
        log_page(dash, view="timeline", model="gpt-5.5")["entries"],
        tmp_path,
        setup='LOGTAB = "timeline"; state.model = "gpt-5.5"; ',
    )
    assert "BANANA" in drawn and "APPLE" not in drawn
    assert '<span class="teng" title="asked of the backend / model you filtered by">gpt-5.5</span>' in drawn
    # Unfiltered, a commit holding turns from two backends names each message's backend too.
    whole_drawn = _render_log(log_page(dash, view="timeline")["entries"], tmp_path, setup='LOGTAB = "timeline"; ')
    assert ">claude · claude-opus-4-8</span>" in whole_drawn and ">codex · gpt-5.5</span>" in whole_drawn


def test_a_subagent_block_an_older_version_repeated_on_every_turn_is_counted_once(tmp_path):
    # Before nested sub-agents were followed to their delegating turn, one nested tree's tokens
    # were written into every turn recorded after it (102 records in a real conversation, so
    # every commit read about $23). The dashboard counts the block once per conversation: the
    # first record keeps it, later copies keep only their own turn's tokens, a fold's total is
    # recomputed, and a different conversation's identical-looking block is left alone.
    def block(session: str, output: int, sub: bool) -> str:
        lines = [
            "# aGiTrack Metadata",
            "commit_type: agent",
            "backend: claude",
            "model: claude-opus-4-8",
            f"backend_session_id: {session}",
            f"tokens_since_last_commit_output: {output}",
        ]
        if sub:
            lines += [
                "tokens_since_last_commit_subagent_input: 1333359",
                "tokens_since_last_commit_subagent_cache_read: 25576357",
                "tokens_since_last_commit_subagent_output: 565540",
            ]
        return "\n".join(lines) + "\n"

    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "a.txt", 1)
    repo.commit("<aGiTrack> delegated\n\n" + block("s1", 10, True))
    _write_lines(repo, "a.txt", 2)
    repo.commit("<aGiTrack> next\n\n" + block("s1", 20, True))
    _write_lines(repo, "a.txt", 3)
    repo.commit(
        "my fold\n\n"
        + block("s1", 1, False).replace("commit_type: agent", "commit_type: user")
        + "\n<aGiTrack> one\n\n"
        + block("s1", 30, True)
        + "\n<aGiTrack> two\n\n"
        + block("s1", 40, True)
    )
    _write_lines(repo, "a.txt", 4)
    repo.commit("<aGiTrack> elsewhere\n\n" + block("s2", 50, True))

    stats = {s.subject: s for s in build_dashboard(repo).stats}
    assert stats["<aGiTrack> delegated"].tokens["subagent_output"] == 565540  # the first keeps it
    assert stats["<aGiTrack> next"].tokens.get("subagent_output", 0) == 0
    assert stats["<aGiTrack> next"].tokens["output"] == 20  # its own turn's tokens stay
    fold = stats["my fold"]
    assert fold.tokens.get("subagent_output", 0) == 0 and fold.tokens["output"] == 71
    assert stats["<aGiTrack> elsewhere"].tokens["subagent_output"] == 565540  # another conversation
    totals = build_dashboard(repo).token_totals
    assert totals["output"] == 10 + 20 + 71 + 50
    assert totals["subagent_output"] == 2 * 565540  # once per conversation


def test_same_commit_in_multiple_squashes_counts_tokens_once(tmp_path):
    # An original commit can be rolled into more than one squash (a branch is
    # squash-merged, then that result squashed again). Its metadata block — and so
    # its tokens — is copied into every squash; the dashboard must count it once.
    repo = GitRepo.init(tmp_path)

    def block(started_at: str, output: int) -> str:
        return (
            "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: claude-opus-4-8\n"
            f"agent_started_at: {started_at}\n"
            f"tokens_since_last_commit_output: {output}\ntokens_since_last_commit_input: 1\n"
        )

    shared = block("2026-06-01T00:00:00Z", 1000)

    # Two genuine squashes (each concatenates >1 metadata block) that both contain
    # the shared turn — the byte-identical block is what marks it as one commit.
    _write_lines(repo, "first.txt", 100)
    repo.commit(
        "First squash (#1)\n\n* shared agent work\n\n"
        + shared
        + "\n* only in first\n\n"
        + block("2026-06-02T00:00:00Z", 20)
    )
    _write_lines(repo, "second.txt", 200)
    repo.commit(
        "Second squash (#2)\n\n* shared agent work\n\n"
        + shared
        + "\n* only in second\n\n"
        + block("2026-06-03T00:00:00Z", 7)
    )

    dash = build_dashboard(repo)
    first = next(s for s in dash.stats if s.subject.startswith("First"))
    second = next(s for s in dash.stats if s.subject.startswith("Second"))

    # The older squash keeps the shared turn; the newer one drops the repeat and is
    # left with only its own distinct turn.
    assert first.tokens["output"] == 1020
    assert [c.tokens.get("output") for c in second.constituents] == [7]
    assert second.tokens["output"] == 7
    # Counted once across the repo (1000 + 20 + 7), not 2027, in both totals and rollup.
    assert dash.token_totals["output"] == 1027
    assert dash.by_model["claude-opus-4-8"]["output_tokens"] == 1027


def test_dashboard_sums_tokens_and_efficiency(tmp_path):
    dash = build_dashboard(_demo_repo(tmp_path))

    totals = dash.token_totals
    assert totals["input"] == 2000  # two agent commits, 1000 input tokens each
    assert totals["output"] == 100
    assert dash.lines_per_1k_output_tokens == (28 + 0) / 100 * 1000


def test_token_hierarchy_folds_subagents_into_base_categories(tmp_path):
    # Each base category's headline is main-agent + sub-agent; the sub-agent share (and,
    # for input, the cache-write share) is an indented subset, never a separate top-level row.
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "a.txt", 5)
    repo.commit(
        "agent turn\n\n* w\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: claude-opus-4-8\n"
        "tokens_since_last_commit_input: 1000\ntokens_since_last_commit_output: 50\n"
        "tokens_since_last_commit_cache_write: 800\n"
        "tokens_since_last_commit_subagent_input: 200\ntokens_since_last_commit_subagent_output: 20\n"
    )

    dash = build_dashboard(repo)
    by_label = {c["label"]: c for c in dash.token_breakdown["categories"]}
    assert by_label["input"]["total"] == 1200  # 1000 main + 200 sub-agent
    assert by_label["output"]["total"] == 70  # 50 + 20
    input_subsets = {s["label"]: s["value"] for s in by_label["input"]["subsets"]}
    assert input_subsets == {"cache write": 800, "sub-agents": 200}  # both subsets of input

    text = render_dashboard(repo)
    assert "input: 1,200" in text and "of which sub-agents: 200" in text
    assert "subagent input" not in text  # sub-agents are an annotation, not their own category


def test_token_hierarchy_works_for_opencode_shaped_tokens(tmp_path):
    # Both backends feed the SAME TokenUsage fields through the same (backend-agnostic)
    # metadata writer, so the hierarchy is identical for each. OpenCode additionally
    # reports reasoning tokens separately (Claude folds thinking into output), so its
    # panel gains a reasoning row — proving the same presentation covers both.
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "a.txt", 5)
    usage = {
        "context": 100,
        "total": 80,
        "input": 100,
        "output": 50,
        "reasoning": 30,
        "cache_read": 5000,
        "cache_write": 40,
        "subagent_input": 20,
        "subagent_output": 10,
        "subagent_reasoning": 5,
        "subagent_cache_read": 200,
        "subagent_cache_write": 8,
    }
    repo.commit(
        build_agent_commit_message(
            latest_prompt="do it",
            trace=[{"role": "user", "content": "do it"}, {"role": "agent", "content": "done"}],
            backend="opencode",
            backend_session_id="ses_x",
            agitrack_session_id="agit-1",
            model="anthropic/claude-opus-4-8",
            token_usage=usage,
        )
    )

    dash = build_dashboard(repo)
    cats = {c["label"]: c for c in dash.token_breakdown["categories"]}
    # input headline folds in the writer's cache-write convention (140 main + 28 sub-agent).
    assert cats["input"]["total"] == 168
    assert {s["label"]: s["value"] for s in cats["input"]["subsets"]} == {"cache write": 48, "sub-agents": 28}
    assert cats["output"]["total"] == 60
    assert cats["reasoning"]["total"] == 35  # OpenCode reports reasoning separately
    assert {s["label"]: s["value"] for s in cats["reasoning"]["subsets"]} == {"sub-agents": 5}
    assert cats["cache read"]["total"] == 5200

    text = render_dashboard(repo)
    assert "reasoning: 35" in text and "of which sub-agents: 5" in text


def test_dashboard_groups_by_backend_model_and_author(tmp_path):
    dash = build_dashboard(_demo_repo(tmp_path))

    backend = dash.by_backend["claude"]
    assert backend["commits"] == 2
    # The cover commit's bucket includes the covered backend commit's lines.
    assert backend["insertions"] == 28
    assert dash.by_model["claude-opus-4-8"]["commits"] == 2
    (author_stats,) = dash.by_author.values()
    assert author_stats["commits"] == 7
    assert author_stats["agitrack_commits"] == 5
    # The agent/covered lines this committer git-authored are reported as
    # AI-driven (28); their user + plain commits are non-tracked (4 + 10), never
    # claimed as their own human lines.
    assert author_stats["ai_insertions"] == 28
    assert author_stats["nontracked_insertions"] == 14


def test_dashboard_omits_unknown_and_synthetic_backend_model(tmp_path):
    # A backend/model that's a "no real value" placeholder — the writer's "unknown"
    # or Claude's "<synthetic>" marker — must not form its own row in the by-backend /
    # by-model breakdowns; the turn is omitted from them instead.
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "good.txt", 10)
    repo.commit(
        "Good turn\n\n* work\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: claude-opus-4-8\n"
        "tokens_since_last_commit_output: 100\ntokens_since_last_commit_input: 50\n"
    )
    _write_lines(repo, "unk.txt", 10)
    repo.commit(
        "Unknown turn\n\n* work\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: unknown\nmodel: unknown\n"
        "tokens_since_last_commit_output: 10\ntokens_since_last_commit_input: 5\n"
    )
    _write_lines(repo, "syn.txt", 10)
    repo.commit(
        "Synthetic turn\n\n* work\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: <synthetic>\n"
        "tokens_since_last_commit_output: 7\ntokens_since_last_commit_input: 3\n"
    )

    dash = build_dashboard(repo)

    assert set(dash.by_backend) == {"claude"}  # the unknown-backend turn is dropped
    # The synthetic-model turn still has a real backend, so it counts under claude.
    assert dash.by_backend["claude"]["commits"] == 2
    assert set(dash.by_model) == {"claude-opus-4-8"}  # unknown + <synthetic> models dropped
    # The text dashboard never prints the placeholders either.
    text = render_dashboard(repo)
    assert "unknown:" not in text and "<synthetic>" not in text


def test_render_dashboard_contains_all_sections(tmp_path):
    text = render_dashboard(_demo_repo(tmp_path))

    for heading in (
        "aGiTrack Dashboard",
        "Coverage",
        "Code changes",
        "Tokens",
        "By backend",
        "By model",
        "By committer",
    ):
        assert heading in text
    assert "aGiTrack-tracked commits: 5/7" in text
    assert "claude-opus-4-8" in text
    # Lines are split only two ways now — tracked AI vs non-tracked — with no
    # "human" category, since a user commit's lines may still be AI-produced.
    assert "aGiTrack-tracked AI:" in text
    assert "Non-tracked:" in text
    assert "Human (" not in text and "human (own code)" not in text


def test_text_dashboard_shows_cache_write_as_a_subset_of_input(tmp_path):
    # Cache-write is shown as an indented "of which" subset of input, and the note
    # clarifying the input/cache-read billing convention appears only when there are
    # cache tokens; otherwise the panel stays quiet.
    cached = GitRepo.init(tmp_path / "cached")
    _write_lines(cached, "a.txt", 5)
    cached.commit(_agent_message("do it", tokens={**_TOKENS, "cache_write": 800}))
    text = render_dashboard(cached)
    assert "of which cache write: 800" in text  # nested under input, not a top-level line
    assert "note: input counts processed tokens" in text

    plain = GitRepo.init(tmp_path / "plain")
    _write_lines(plain, "b.txt", 5)
    plain.commit(_agent_message("do it", tokens=_TOKENS))  # cache_write == 0, cache_read == 0
    plain_text = render_dashboard(plain)
    assert "note: input counts processed tokens" not in plain_text
    assert "of which cache write" not in plain_text


def test_pr_merge_commit_does_not_double_count_the_cover_turn(tmp_path):
    """A GitHub-style merge that inherits the cover commit's message (and so its
    metadata block) must not be counted as a second turn (#58 regression). It is
    still shown as a commit — so the dashboard's commit total matches GitHub's —
    but with the inherited tokens/trace stripped, so nothing is counted twice."""
    repo = GitRepo.init(tmp_path)

    _write_lines(repo, "agent.txt", 20)
    cover_message = _agent_message("add the feature", tokens=_TOKENS)
    repo.commit(cover_message)
    cover_sha = repo.rev_parse("HEAD")

    base = build_dashboard(repo)

    # Integrate the branch with a real merge commit whose message is a verbatim
    # copy of the cover commit's — exactly what GitHub does on PR merge.
    repo._run(["git", "checkout", "-q", "-b", "base", "HEAD~1"])
    repo._run(
        ["git", "merge", "--no-ff", "-m", cover_message, cover_sha],
    )

    merged = build_dashboard(repo)

    # Figures counted once (on the cover parent), not doubled by the merge.
    assert merged.token_totals == base.token_totals
    assert merged.count("agent") == base.count("agent")
    assert merged.by_backend["claude"]["output_tokens"] == base.by_backend["claude"]["output_tokens"]
    # But the merge commit itself is retained (count matches GitHub), just neutralized:
    # no leftover metadata that would re-count the turn.
    merge_sha = repo.rev_parse("HEAD")
    merge_stat = next(stat for stat in merged.stats if stat.sha == merge_sha)
    assert merge_stat.kind != "agent"
    assert merge_stat.tokens == {} and merge_stat.covered_commits == []
    assert len(merged.stats) == len(base.stats) + 1  # exactly one new commit: the merge, retained


# --- committer identity merging ------------------------------------------------


def _person(name: str, email: str, kind: str = "agent") -> CommitStat:
    return CommitStat(sha=name + email, author=name, email=email, subject="", kind=kind)


def test_resolve_committers_merges_name_variants_sharing_an_email():
    stats = [
        _person("Pat Example", "pat@example.com"),
        _person("Pat Example", "pat@example.com"),
        _person("Patricia Example", "pat@example.com"),
    ]
    labels = resolve_committers(stats)
    # One identity, labelled with the most frequent name.
    assert set(labels.values()) == {"Pat Example"}


def test_resolve_committers_bridges_personal_and_noreply_via_login():
    stats = [
        _person("dev", "octodev@example.com"),
        _person("Dev Example", "octodev@users.noreply.github.com"),
    ]
    labels = resolve_committers(stats)
    # Same GitHub login across a personal email and a no-reply address (the
    # personal email's local-part matches the login) → one identity, labelled
    # with the login plus the person's first name from their git author name.
    assert set(labels.values()) == {"octodev (Dev)"}


def test_resolve_committers_uses_email_login_hint_for_unpushed_commits():
    # `gh` can't map a fresh, unpushed commit (no sha_logins entry) and the email is
    # not a no-reply address, so without a hint it stays a bare name. The email→login
    # hint (the current user's known GitHub ID, supplied by the proxy dashboard) labels
    # it with their login anyway.
    stats = [_person("Mona", "mona@personal.test")]
    assert set(resolve_committers(stats).values()) == {"Mona"}
    labels = resolve_committers(stats, None, {"mona@personal.test": "octocat"})
    assert set(labels.values()) == {"octocat (Mona)"}


def test_email_login_hint_reaches_filtered_per_committer_panel(tmp_path):
    # The filter dropdown reads the unfiltered dashboard while the per-committer panel
    # reads a *filtered* copy; both must carry the email→login hint, or the panel shows
    # a bare name while the dropdown shows the GitHub ID (the reported mismatch).
    from agitrack.metrics.collect import build_dashboard
    from agitrack.metrics.web import _filtered_dashboard, aggregates_payload

    repo = GitRepo.init(tmp_path)
    (tmp_path / "f.txt").write_text("x", encoding="utf-8")
    repo.stage_paths(["f.txt"])
    repo.commit(build_user_commit_message(message="seed", agitrack_session_id="s"))

    dash = build_dashboard(repo, email_logins={_git_email(repo): "octocat"})
    # The filtered copy keeps the hint…
    assert _filtered_dashboard(dash, dash.stats).email_logins == dash.email_logins
    # …so the by-committer panel keys carry the login, matching the filter list.
    payload = aggregates_payload(dash)
    committers = set(payload["options"]["committers"])
    by_committer = set(payload["agg"]["by_committer"])
    assert by_committer <= committers  # no panel label is missing from the filter list
    assert any("octocat" in label for label in by_committer)


def _git_email(repo) -> str:
    return repo._run(["git", "config", "user.email"], check=False).stdout.strip().lower()


def test_build_server_accepts_email_logins_hint(tmp_path):
    # The hint threads through build_server → handler → build_dashboard without error.
    repo = GitRepo.init(tmp_path)
    (tmp_path / "f.txt").write_text("x", encoding="utf-8")
    repo.stage_paths(["f.txt"])
    repo.commit(build_user_commit_message(message="seed", agitrack_session_id="s"))
    server = build_server(repo, email_logins={"Someone@Example.com": "octocat"})
    try:
        # Emails are lowercased so the hint matches git's lowercased author email.
        assert server.RequestHandlerClass.scope.email_logins == {"someone@example.com": "octocat"}
    finally:
        server.server_close()


def test_resolve_committers_merges_same_name_across_two_emails():
    stats = [
        _person("Sam Sample", "sam@sample.test"),
        _person("Sam Sample", "sam.sample@example.com"),
    ]
    # No login signal, but the identical name yields the same label, so the two
    # collapse to one committer downstream.
    assert set(resolve_committers(stats).values()) == {"Sam Sample"}


def test_resolve_committers_keeps_distinct_people_apart():
    stats = [
        _person("Alice Example", "alice@example.com"),
        _person("Bob Example", "bob@example.com"),
    ]
    assert len(set(resolve_committers(stats).values())) == 2


def test_resolve_committers_uses_github_logins_when_provided():
    a = _person("Pat", "pat@personal.test")
    b = _person("Patricia Example", "pat.example@work.test")
    # gh maps both commits to the same login despite unrelated names/emails; the
    # label is the login with the first name (preferring the "First Last" variant).
    labels = resolve_committers([a, b], {a.sha: "patexample", b.sha: "patexample"})
    assert set(labels.values()) == {"patexample (Patricia)"}


def test_committer_label_omits_first_name_when_it_just_repeats_the_login():
    # When the only git name IS the login (no separate human first name), the label
    # is the bare login — no redundant "octocat (octocat)".
    a = _person("octocat", "octocat@personal.test")
    labels = resolve_committers([a], {a.sha: "octocat"})
    assert set(labels.values()) == {"octocat"}


def test_committer_label_without_a_login_is_just_the_name():
    # No GitHub login resolvable → fall back to the most frequent git name, with no
    # parenthetical (the name is already the primary identity).
    labels = resolve_committers([_person("Sam Sample", "sam@sample.test")])
    assert set(labels.values()) == {"Sam Sample"}


# --- co-author trailers (multiple committers per commit, #54) ------------------


def test_parse_co_authors_extracts_humans_and_drops_ai_and_bots():
    from agitrack.metrics.collect import _parse_co_authors

    body = (
        "Add a feature\n\n"
        "Co-authored-by: Alice Example <alice@example.com>\n"
        "Co-Authored-By: Bob Example <bob@users.noreply.github.com>\n"
        "Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>\n"
        "Co-authored-by: github-actions[bot] <github-actions[bot]@users.noreply.github.com>\n"
        "Co-authored-by: Alice Example <alice@example.com>\n"  # duplicate
    )
    assert _parse_co_authors(body) == [
        ("Alice Example", "alice@example.com"),
        ("Bob Example", "bob@users.noreply.github.com"),
    ]


def _co_authored_dashboard(subject: str):
    from agitrack.metrics.collect import Dashboard

    stat = CommitStat(
        sha="s1",
        author="Alex Doe",
        email="alex@example.com",
        subject=subject,
        kind="agent",
        timestamp=1_700_000_000,
        co_authors=[("Robin Roe", "robin@example.com")],
        # A real commit carries lines; a committer credited only on line-less commits is now
        # dropped from the filter, which is incidental to what these co-author tests check.
        insertions=9,
        deletions=2,
    )
    return Dashboard(repo="r", branch="main", stats=[stat]), stat


def test_co_authored_commit_is_filterable_under_every_committer():
    from agitrack.metrics import dashboard_data

    dash, stat = _co_authored_dashboard("Pair feature")
    # Both the primary author and the co-author are committers of this one commit.
    assert set(dash.committers_of(stat)) == {"Alex Doe", "Robin Roe"}
    data = dashboard_data(dash)
    # Both surface as filter options, and the commit lists both committers.
    assert {"Alex Doe", "Robin Roe"} <= set(data["committers"])
    entry = next(c for c in data["commits"] if c["subject"] == "Pair feature")
    assert set(entry["committers"]) == {"Alex Doe", "Robin Roe"}


def test_bot_and_ai_primary_authors_are_not_committers():
    from agitrack.metrics.collect import Dashboard
    from agitrack.metrics.web import _options

    bot = CommitStat(
        sha="b1",
        author="github-actions[bot]",
        email="41898282+github-actions[bot]@users.noreply.github.com",
        subject="Automated release",
        kind="untracked",
    )
    # Lines given explicitly: a committer contributing none is now dropped from the breakdown
    # and the filter (see test_a_committer_with_no_lines_is_dropped...), which is incidental to
    # what this test is about.
    human = CommitStat(
        sha="h1",
        author="Alex Doe",
        email="alex@example.com",
        subject="Real work",
        kind="agent",
        insertions=5,
        deletions=1,
    )
    dash = Dashboard(repo="r", branch="main", stats=[bot, human])
    # The bot is the primary author but is not a committer: empty here, absent
    # from the filter options and the per-committer breakdown.
    assert dash.committers_of(bot) == []
    assert dash.committers_of(human) == ["Alex Doe"]
    assert _options(dash)["committers"] == ["Alex Doe"]
    assert "github-actions[bot]" not in dash.by_author


def test_a_committer_with_no_lines_is_dropped_from_the_breakdown_and_the_filter():
    from agitrack.metrics.collect import Dashboard
    from agitrack.metrics.web import _options

    # `git log --numstat` reports nothing for a MERGE commit — deliberately, so a turn's lines
    # are counted once on the commits that introduced them. Somebody whose only commits here are
    # merges therefore showed up as a row of all zeros, and as a filter option that selects
    # commits with no lines to show either. Having commits is not the same as having contributed.
    merger = CommitStat(sha="m1", author="t", email="t@example.com", subject="Merge branch 'dev'", kind="untracked")
    real = CommitStat(
        sha="a1",
        author="Alex Doe",
        email="alex@example.com",
        subject="Real work",
        kind="agent",
        insertions=12,
        deletions=3,
    )
    dash = Dashboard(repo="r", branch="main", stats=[merger, real])

    assert "t" not in dash.by_author
    assert "Alex Doe" in dash.by_author
    # The filter offers exactly what the breakdown shows — one set, so they cannot disagree.
    assert dash.committers_with_lines() == {"Alex Doe"}
    assert _options(dash)["committers"] == ["Alex Doe"]


def test_a_committer_is_kept_when_any_of_their_commits_carries_lines():
    from agitrack.metrics.collect import Dashboard
    from agitrack.metrics.web import _options

    # Only a committer with NOTHING is dropped: a merge alongside real work must not hide them.
    merge = CommitStat(sha="m1", author="t", email="t@example.com", subject="Merge", kind="untracked")
    work = CommitStat(
        sha="w1", author="t", email="t@example.com", subject="A fix", kind="user", insertions=4, deletions=1
    )
    dash = Dashboard(repo="r", branch="main", stats=[merge, work])

    assert dash.by_author["t"]["commits"] == 2  # both commits still counted for them
    assert dash.by_author["t"]["nontracked_insertions"] == 4
    assert _options(dash)["committers"] == ["t"]


def test_filter_stats_matches_any_committer():
    from agitrack.metrics.web import _filter_stats, _options

    dash, _ = _co_authored_dashboard("Shared work")
    # Filtering on the co-author (not the primary git author) still returns it...
    for who in ("Robin Roe", "Alex Doe"):
        matched = _filter_stats(dash, author=who, backend="", model="", frm=0, to=0)
        assert [s.subject for s in matched] == ["Shared work"], who
    # ...and both names appear as selectable committer options.
    assert {"Alex Doe", "Robin Roe"} <= set(_options(dash)["committers"])


def test_resolve_logins_falls_back_to_empty_without_gh(monkeypatch, tmp_path):
    from agitrack.metrics import github

    github._reset_cache_for_tests()
    monkeypatch.setattr(github.shutil, "which", lambda _name: None)  # gh not installed
    repo = GitRepo.init(tmp_path)
    # No gh → empty mapping (never raises), so callers fall back to the heuristic.
    assert github.resolve_logins(repo) == {}


def test_gh_status_reports_missing_unauth_and_ok(monkeypatch):
    from agitrack.metrics import github

    # Not installed.
    monkeypatch.setattr(github.shutil, "which", lambda _name: None)
    assert github.gh_status() == "missing"
    assert github.gh_available() is False

    # Installed but the auth check fails (not logged in).
    monkeypatch.setattr(github.shutil, "which", lambda _name: "/usr/bin/gh")

    class _Fail:
        returncode = 1

    monkeypatch.setattr(github.subprocess, "run", lambda *a, **k: _Fail())
    assert github.gh_status() == "unauthenticated"
    assert github.gh_available() is False

    # Installed and authenticated.
    class _Ok:
        returncode = 0

    monkeypatch.setattr(github.subprocess, "run", lambda *a, **k: _Ok())
    assert github.gh_status() == "ok"
    assert github.gh_available() is True


def test_gh_status_unauthenticated_when_check_errors(monkeypatch):
    from agitrack.metrics import github

    monkeypatch.setattr(github.shutil, "which", lambda _name: "/usr/bin/gh")

    def boom(*a, **k):
        raise OSError("nope")

    monkeypatch.setattr(github.subprocess, "run", boom)
    assert github.gh_status() == "unauthenticated"


def test_resolve_logins_parses_gh_tsv_and_caches(monkeypatch, tmp_path):
    from agitrack.metrics import github

    repo = GitRepo.init(tmp_path)  # before patching subprocess (git uses it too)
    github._reset_cache_for_tests()
    monkeypatch.setattr(github.shutil, "which", lambda _name: "/usr/bin/gh")
    calls = {"n": 0}

    class _Result:
        returncode = 0
        stdout = "sha1\toctocat\nsha2\thubber\n"

    def fake_run(*args, **kwargs):
        calls["n"] += 1
        return _Result()

    monkeypatch.setattr(github.subprocess, "run", fake_run)

    assert github.resolve_logins(repo) == {"sha1": "octocat", "sha2": "hubber"}
    github.resolve_logins(repo)  # cached: no second subprocess call
    assert calls["n"] == 1


def test_cached_logins_non_blocking_then_populates_in_background(monkeypatch, tmp_path):
    # The live dashboard's hot path must not block on the (paginated, networked) gh
    # crawl: a cold call returns {} at once and refreshes in the background; the
    # resolved logins are then served from the cache.
    import time

    from agitrack.metrics import github

    repo = GitRepo.init(tmp_path)  # before patching subprocess (git uses it too)
    github._reset_cache_for_tests()
    monkeypatch.setattr(github.shutil, "which", lambda _name: "/usr/bin/gh")
    ran = threading.Event()

    class _Result:
        returncode = 0
        stdout = "sha1\toctocat\n"

    def fake_run(*args, **kwargs):
        ran.set()
        return _Result()

    monkeypatch.setattr(github.subprocess, "run", fake_run)

    assert github.cached_logins(repo) == {}  # cold: returns immediately, no blocking crawl
    assert ran.wait(timeout=5)  # the crawl ran on a background thread
    deadline = time.monotonic() + 5
    while github.cached_logins(repo) == {} and time.monotonic() < deadline:
        time.sleep(0.01)
    assert github.cached_logins(repo) == {"sha1": "octocat"}  # served from the warmed cache


def test_cached_logins_serves_warm_cache_without_spawning(monkeypatch, tmp_path):
    import time

    from agitrack.metrics import github

    repo = GitRepo.init(tmp_path)
    github._reset_cache_for_tests()
    # Keyed by (repo, ref tip); the empty tip is the default branch's crawl.
    github._CACHE[(str(repo.repo), "")] = (time.monotonic(), {"sha1": "octocat"})  # fresh entry
    calls = {"n": 0}
    monkeypatch.setattr(github.shutil, "which", lambda _name: "/usr/bin/gh")
    monkeypatch.setattr(github.subprocess, "run", lambda *a, **k: calls.__setitem__("n", calls["n"] + 1))

    assert github.cached_logins(repo) == {"sha1": "octocat"}
    assert calls["n"] == 0  # warm cache: no background crawl spawned


# --- commit-log sort ----------------------------------------------------------


def test_log_page_sorts_by_lines_tokens_or_newest(tmp_path):
    from agitrack.metrics.web import log_page

    dash = build_dashboard(_demo_repo(tmp_path))

    # Default: newest first (descending commit timestamp).
    dates = [e["ts"] for e in log_page(dash)["entries"]]
    assert dates == sorted(dates, reverse=True)

    # By lines changed (insertions + deletions), most first.
    totals = [e["ins"] + e["del"] for e in log_page(dash, sort="lines")["entries"]]
    assert totals == sorted(totals, reverse=True)

    # By output tokens, most first.
    outputs = [e["tokens"].get("output", 0) for e in log_page(dash, sort="tokens")["entries"]]
    assert outputs == sorted(outputs, reverse=True)

    # Every sort returns the same commits, only reordered.
    assert {e["short"] for e in log_page(dash, sort="lines")["entries"]} == {
        e["short"] for e in log_page(dash)["entries"]
    }


def test_log_page_unknown_sort_falls_back_to_newest_first(tmp_path):
    from agitrack.metrics.web import log_page

    dash = build_dashboard(_demo_repo(tmp_path))
    bogus = [e["ts"] for e in log_page(dash, sort="whatever")["entries"]]
    assert bogus == [e["ts"] for e in log_page(dash, sort="date")["entries"]]


# --- HTML dashboard (filterable web view) --------------------------------------


def _embedded_data(html: str) -> dict:
    match = re.search(r'id="agitrack-data">(.*?)</script>', html, re.S)
    assert match is not None
    return json.loads(match.group(1))


def test_dashboard_data_serializes_every_commit_with_filters(tmp_path):
    data = dashboard_data(build_dashboard(_demo_repo(tmp_path)))

    assert len(data["commits"]) == 7
    assert data["branch"]
    assert data["head"]  # HEAD sha, so the live page can skip no-op re-renders
    # Filter option lists are derived from the (effective) commit fields.
    assert data["backends"] == ["claude"]
    assert data["models"] == ["claude-opus-4-8"]
    assert data["committers"]  # at least the one git author


def test_dashboard_data_covered_commit_inherits_effective_backend(tmp_path):
    data = dashboard_data(build_dashboard(_demo_repo(tmp_path)))

    covered = next(c for c in data["commits"] if c["kind"] == "covered")
    # The backend-made commit carries no metadata of its own, but inherits the
    # cover commit's backend/model so a per-backend filter buckets it correctly.
    assert covered["backend"] is None
    assert covered["eff_backend"] == "claude"
    assert covered["eff_model"] == "claude-opus-4-8"


def test_render_html_embeds_aggregates_and_first_log_page_only(tmp_path):
    html = render_html(_demo_repo(tmp_path))

    assert html.startswith("<!DOCTYPE html>")
    assert "aGiTrack - Dashboard" in html
    for control in ('id="f-author"', 'id="f-backend"', 'id="f-model"', 'id="f-period"', 'id="f-from"'):
        assert control in html
    # The page embeds server-computed aggregates plus only the FIRST page of the
    # commit log — never the whole history — so browser memory stays bounded no
    # matter how big the repo is. Further pages are fetched from the server.
    data = _embedded_data(html)
    assert "commits" not in data  # the full per-commit list is never embedded
    assert data["agg"]["total"] == 7
    # The first page is the timeline's, whose total counts rows: 7 commits and their 2 messages.
    assert data["log"]["commits"] == 7 and data["log"]["total"] == 9
    assert data["log"]["offset"] == 0
    assert len(data["log"]["entries"]) == 7  # one small repo fits on the first page
    entry = data["log"]["entries"][-1]
    assert entry["ts"] > 0 and entry["message"] and "tokens" in entry


def test_render_html_has_unreachable_banner_and_clear_kind_labels(tmp_path):
    html = render_html(_demo_repo(tmp_path))
    # An error banner exists and is wired to show only when the live backend
    # can't be reached (never for a static file:// snapshot).
    assert 'id="neterror"' in html and "Can't reach the aGiTrack dashboard server" in html
    assert "function setOffline" in html and "const LIVE" in html
    assert "if(LIVE) setOffline(true)" in html
    # The commit-kind counts are labelled so "agent 30" reads as a commit count.
    assert "commits by kind:" in html
    # Bar-row labels carry a hover title so any ellipsized cell reveals its full
    # text instead of dead-ending at "…".
    assert 'class="name" title=' in html
    # Markdown heading levels in the expanded commit message render distinctly so
    # the role/section/nested-heading relationship is visible, not flattened.
    for level in ("h3.md-h", "h4.md-h", "h5.md-h", "h6.md-h"):
        assert level in html


def test_web_dashboard_truncates_long_commit_subjects(tmp_path):
    # The commit log caps a displayed subject at 120 chars with an ellipsis; the full
    # subject stays available (hover title + expanded message). Client-side rendering, so
    # assert the JS source carries the cap and applies it in renderLog.
    html = render_html(_demo_repo(tmp_path))
    assert "SUBJECT_MAX = 120" in html
    assert "const truncSubject" in html and "SUBJECT_MAX-1" in html  # ellipsis counts toward the cap
    assert "shown = truncSubject(subj)" in html  # applied to each log row's subject
    assert 'title="' in html  # full subject preserved on hover when truncated


def test_web_dashboard_shows_loading_indicator_on_filter_change(tmp_path):
    # A "loading…" spinner appears while a filter change re-fetches the data and is
    # cleared once the panels render (even on a fetch failure, via finally).
    html = render_html(_demo_repo(tmp_path))
    assert 'id="loading"' in html and 'class="spin"' in html  # the badge + spinner
    assert "@keyframes spin" in html  # the animation
    assert "function showLoading" in html
    # applyFilters shows it before fetching and clears it in a finally.
    assert "showLoading(true)" in html and "} finally { showLoading(false); }" in html


def test_web_dashboard_embeds_token_hierarchy_and_cache_note(tmp_path):
    # The web token panel renders the hierarchy (indented "of which" subset rows) and
    # explains aGiTrack's input convention; the note is client-side gated on cache tokens.
    html = render_html(_demo_repo(tmp_path))
    assert "token_breakdown" in html  # the structured payload the panel renders from
    assert "function subBarRow" in html  # indented subset rows
    assert "of which " in html
    assert "input counts processed tokens (uncached&nbsp;input + cache&nbsp;write)" in html
    assert "(tok.cache_write||0)+(tok.subagent_cache_write||0)+(tok.cache_read||0) > 0" in html  # the gate
    # The summarizer uses the same parent + indented "of which" layout as the agent
    # categories (so it lines up), and the log-scale hint is prefixed with "Note:".
    assert 'barRow("summarizer", "aGiTrack\'s own calls"' in html
    assert "Note: bar widths are log-scaled" in html
    # Bars scale between the SMALLEST and largest value (not a fixed 0 baseline), so widths
    # spread across the full track — width maps [min, max] → [0, 100].
    assert "function barWidth(value, max, min)" in html
    assert "const minLog = logs.length ? Math.min(...logs) : 0" in html
    # Log-scaled token bars are visually distinguished from the linear bars: a striped fill
    # plus a "log" tag — on the indented "of which" bars as well as the parents.
    assert ".bar i.log{background-image:repeating-linear-gradient" in html
    assert '<div class="bar"><span class="logtag">log</span><i class="log"' in html  # subset bars tagged too
    # A separator delimits each whole token group (a main category + its sub-rows), drawn as
    # a top border before each main row rather than between a parent and its own children.
    assert "#tokens .row{border-bottom:none}" in html
    assert "#tokens .row:not(.sub){border-top:1px solid var(--line)}" in html
    # The notes apply to every bar, so a separator sets them off above the first note.
    assert "#tokens .row + .hint{border-top:1px solid var(--line)" in html


def test_filter_bar_keeps_one_row_by_shrinking_fields(tmp_path):
    html = render_html(_demo_repo(tmp_path))
    # The bar stays a single row on any desktop window: the FIELDS take equal shares of the
    # row and are shrinkable (flex 1 1 0, min-width:0, no fixed select width), so every
    # dropdown is the same width and a narrower window compresses them instead of dropping
    # the reset button to a second line or forcing a horizontal page scroll. Only the phone
    # layout wraps (test_dashboard_is_usable_at_phone_width).
    assert ".field{display:flex;flex-direction:column;gap:4px;flex:1 1 0;min-width:0}" in html
    assert "min-width:150px" not in html
    # The loading badge floats below the bar (absolute against it): showing and hiding
    # it must never move the reset button.
    assert ".loading{position:absolute;top:calc(100% + 8px)" in html
    # The redundant "scope" readout (it just echoed the committer filter) is gone.
    assert 'id="scope"' not in html
    # from/to are no longer standalone fields — they live in a custom-range popup
    # revealed by selecting "custom range…".
    assert 'id="daterange"' in html and 'id="dr-done"' in html
    assert 'id="f-from"' in html and 'id="f-to"' in html  # still present, inside the popup


def test_log_page_paginates_and_clamps(tmp_path):
    from agitrack.metrics.web import log_page

    dash = build_dashboard(_demo_repo(tmp_path))
    first = log_page(dash, offset=0, limit=3)
    assert first["total"] == 7 and len(first["entries"]) == 3 and first["offset"] == 0
    last = log_page(dash, offset=6, limit=3)
    assert len(last["entries"]) == 1  # only one commit left on the final page
    # Out-of-range / silly inputs are clamped, never raise.
    assert log_page(dash, offset=999, limit=3)["entries"] == []
    assert log_page(dash, offset=-5, limit=0)["offset"] == 0


def test_aggregates_payload_filters_server_side(tmp_path):
    from agitrack.metrics.web import aggregates_payload

    dash = build_dashboard(_demo_repo(tmp_path))
    full = aggregates_payload(dash)
    assert full["agg"]["total"] == 7
    assert "by_committer" in full["agg"] and "commits" not in full
    # A backend filter narrows the aggregates; options still list every backend.
    claude_only = aggregates_payload(dash, backend="claude")
    assert claude_only["agg"]["total"] <= full["agg"]["total"]
    assert full["options"]["backends"] == ["claude"]


def test_aggregates_payload_includes_per_period_timeseries(tmp_path):
    from agitrack.metrics.web import aggregates_payload

    dash = build_dashboard(_demo_repo(tmp_path))
    ts = aggregates_payload(dash)["timeseries"]
    # Every series is the same length as the bucket-start axis; default = per day.
    n = len(ts["t"])
    assert n >= 1 and ts["granularity"] == "day"
    for key in ("commits", "ai_lines", "output_tokens", "input_tokens"):
        assert len(ts[key]) == n
    # Per-bucket activity: the buckets SUM to the filtered totals (not cumulative).
    assert sum(ts["commits"]) == 7  # all seven demo commits
    # The two agent turns carry _TOKENS (1000 in / 50 out) each.
    assert sum(ts["output_tokens"]) == 100
    assert sum(ts["input_tokens"]) == 2000


def test_timeseries_granularity_buckets_by_calendar_period():
    from agitrack.metrics.web import _timeseries

    def stat(day, *, out=0):
        return CommitStat(
            sha=f"s{day}",
            author="a",
            email="e",
            subject="s",
            kind="agent",
            timestamp=int(__import__("calendar").timegm((2026, 1, day, 12, 0, 0))),
            tokens={"output": out},
        )

    # Three commits: Jan 1, Jan 2, Jan 2 again.
    stats = [stat(1, out=5), stat(2, out=3), stat(2, out=4)]
    day = _timeseries(stats, granularity="day")
    assert day["granularity"] == "day"
    # Two day buckets, contiguous; per-bucket commit counts are 1 then 2.
    assert day["commits"] == [1, 2]
    assert day["output_tokens"] == [5, 7]
    # Month granularity collapses all three into one January bucket.
    month = _timeseries(stats, granularity="month")
    assert month["commits"] == [3] and month["output_tokens"] == [12]
    # An unknown granularity falls back to the default (day).
    assert _timeseries(stats, granularity="bogus")["granularity"] == "day"


def test_timeseries_fills_empty_periods_with_zero():
    from agitrack.metrics.web import _timeseries

    cal = __import__("calendar")

    def stat(day):
        return CommitStat(
            sha=f"s{day}",
            author="a",
            email="e",
            subject="s",
            kind="user",
            timestamp=int(cal.timegm((2026, 1, day, 0, 0, 0))),
        )

    # Commits on Jan 1 and Jan 4 — the two quiet days between read as zeros.
    ts = _timeseries([stat(1), stat(4)], granularity="day")
    assert ts["commits"] == [1, 0, 0, 1]


def test_dashboard_shows_only_the_repo_name_not_its_path(tmp_path, monkeypatch):
    # The dashboard is kept open, screenshotted and shared, so it carries the repo NAME and
    # never a filesystem path. Abbreviating home to ``~`` was not enough: ``~/projects/demo``
    # still exposes the layout. Build the repo before patching HOME so git still finds the
    # real global identity for the seed commits.
    home = tmp_path / "home"
    # The containing directory is deliberately NOT an English word. The assertion below is "this
    # path component appears nowhere in the page", and with a name like "projects" it fired twice
    # on ordinary prose in a CSS comment rather than on a leaked path: a false alarm that teaches
    # the reader to distrust the test instead of the leak it exists to catch.
    repo_dir = home / "wkspc7f3" / "demo"
    repo_dir.parent.mkdir(parents=True)
    repo = _demo_repo(repo_dir)
    monkeypatch.setenv("HOME", str(home))
    # Windows uses USERPROFILE (not HOME) for Path.home().
    if sys.platform == "win32":
        monkeypatch.setenv("USERPROFILE", str(home))

    dash = build_dashboard(repo)
    assert dash.repo == "demo"
    html = render_html(repo)
    assert str(home) not in html
    assert "~/wkspc7f3/demo" not in html  # not even the home-abbreviated form
    assert "wkspc7f3" not in html  # the containing directory never appears


def test_dashboard_repo_outside_home_is_also_reduced_to_its_name(tmp_path, monkeypatch):
    # A repo OUTSIDE the home directory used to be rendered as a full absolute path; it too
    # is now shown by name only.
    repo = _demo_repo(tmp_path / "work")
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
    if sys.platform == "win32":
        monkeypatch.setenv("USERPROFILE", str(tmp_path / "elsewhere"))
    dash = build_dashboard(repo)
    assert dash.repo == "work"
    assert str(repo.repo) not in render_html(repo)


def test_aggregates_payload_reports_full_history_span(tmp_path):
    from agitrack.metrics.web import aggregates_payload

    dash = build_dashboard(_demo_repo(tmp_path))
    span = aggregates_payload(dash)["span"]
    times = [s.timestamp for s in dash.stats if s.timestamp]
    # The from/to date inputs use this to show the real date range, not a blank.
    assert span == {"from": min(times), "to": max(times)}
    # The span is the FULL history, so a committer filter does not shrink it.
    assert aggregates_payload(dash, backend="claude")["span"] == span


def test_dashboard_lists_shared_sessions(tmp_path):
    from agitrack.metrics.web import render_html, shared_sessions_for
    from agitrack.sessions import SharedSessionStore

    repo = _demo_repo(tmp_path)
    SharedSessionStore(repo).publish(
        github_id="alice",
        name="fix-parser",
        transcript="conversation",
        manifest={
            "github_id": "alice",
            "name": "fix-parser",
            "session_id": "s1",
            "model": "claude-opus-4-8",
            "backend": "claude",
            "updated": 123,
        },
    )
    listed = shared_sessions_for(repo)
    assert [f"{s['label']}/{s['name']}" for s in listed] == ["alice/fix-parser"]
    assert listed[0]["owner"] == "alice"
    assert listed[0]["model"] == "claude-opus-4-8"
    # The panel + render hook are wired, and the first paint embeds the list.
    html = render_html(repo)
    assert 'id="shared"' in html and "function renderShared" in html
    assert _embedded_data(html)["shared_sessions"][0]["name"] == "fix-parser"


def test_shared_sessions_for_is_safe_without_sharing(tmp_path):
    from agitrack.metrics.web import shared_sessions_for

    assert shared_sessions_for(_demo_repo(tmp_path)) == []  # nothing shared ⇒ empty, no error


def test_shared_sessions_survive_a_fetch_failure(tmp_path, monkeypatch):
    # A transient fetch error (e.g. racing a concurrent auto-share push) must NOT
    # blank the dashboard's list — fall back to the local ref. Regression for the
    # "shared session disappeared from the dashboard" report.
    from agitrack.metrics.web import shared_sessions_for
    from agitrack.sessions import SharedSessionStore

    repo = _demo_repo(tmp_path)
    SharedSessionStore(repo).publish(
        github_id="alice",
        name="s",
        transcript="t",
        manifest={"github_id": "alice", "name": "s", "session_id": "x", "updated": 1},
    )

    def boom(self):
        raise RuntimeError("network hiccup mid-push")

    monkeypatch.setattr(SharedSessionStore, "fetch_throttled", boom)
    assert [s["name"] for s in shared_sessions_for(repo)] == ["s"]  # still shown from the local ref


def test_timeseries_respects_filters(tmp_path):
    from agitrack.metrics.web import aggregates_payload

    dash = build_dashboard(_demo_repo(tmp_path))
    full = aggregates_payload(dash)["timeseries"]
    # A future-only window filters every commit out — an empty, still-valid series.
    empty = aggregates_payload(dash, frm=4102444800)["timeseries"]  # year 2100
    assert empty["t"] == [] and empty["commits"] == []
    assert sum(full["commits"]) == 7


def test_render_html_wires_the_activity_chart(tmp_path):
    html = render_html(_demo_repo(tmp_path))
    # The plot section, canvas, legend, granularity selector, and toggle/redraw
    # wiring are present, and the initial payload embeds the series so the first
    # paint needs no fetch.
    assert "activity over time" in html
    assert 'id="ts-canvas"' in html and 'id="ts-legend"' in html
    assert 'id="ts-gran"' in html and "function renderChart" in html and "const tsOn" in html
    # Mouse zoom/pan over the loaded buckets is kept (wheel zoom, drag pan,
    # dblclick reset), with a visible hint to scroll.
    assert "function onChartWheel" in html and 'addEventListener("wheel"' in html
    assert "function tsBounds" in html and 'addEventListener("dblclick"' in html
    assert "scroll to zoom" in html
    # The redundant per-plot SHOW range dropdown was removed — the filter's "range"
    # (period) is the single range selector.
    assert 'id="ts-look"' not in html and "function applyLookback" not in html
    data = _embedded_data(html)
    assert "timeseries" in data and sum(data["timeseries"]["commits"]) == 7


def test_dashboard_data_serializes_squash_constituents_for_expansion(tmp_path):
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "s.txt", 30)
    repo.commit(
        "Squashed PR (#12)\n\n"
        "* first turn\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: claude-opus-4-8\n"
        "tokens_since_last_commit_output: 200\n\n"
        "* second turn\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: opencode\nmodel: qwen\n"
        "tokens_since_last_commit_output: 50\n"
    )

    data = dashboard_data(build_dashboard(repo))
    squash = next(c for c in data["commits"] if c["subject"].startswith("Squashed"))
    # The original commits ride along so the log entry can expand into them — displayed
    # NEWEST-first (the "second turn" leads), matching the newest-first commit log, even
    # though the raw message lists them chronologically.
    assert len(squash["parts"]) == 2
    assert [p["model"] for p in squash["parts"]] == ["qwen", "claude-opus-4-8"]
    assert squash["parts"][0]["tokens"]["output"] == 50  # newest turn first
    assert squash["parts"][0]["message"]  # full text for the nested view


def test_dashboard_data_links_commits_to_github_when_remote_present(tmp_path):
    dash = build_dashboard(_demo_repo(tmp_path))
    dash.commit_base = "https://github.com/core-aix/agit/commit/"  # as a GitHub remote would yield
    data = dashboard_data(dash)
    assert all(c["url"].startswith("https://github.com/core-aix/agit/commit/") for c in data["commits"])


def test_dashboard_data_omits_links_without_github_remote(tmp_path):
    data = dashboard_data(build_dashboard(_demo_repo(tmp_path)))  # local repo, no remote
    assert all(c["url"] == "" for c in data["commits"])


# --- live localhost server -----------------------------------------------------


def _serve(repo: GitRepo):
    server = build_server(repo, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    return server, thread, base


def _get(url: str) -> str:
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.read().decode("utf-8")


def test_dashboard_server_serves_aggregates_and_paginated_log(tmp_path):
    repo = _demo_repo(tmp_path)
    server, thread, base = _serve(repo)
    try:
        html = _get(base + "/")
        assert "<!DOCTYPE html>" in html and 'id="f-author"' in html

        # /data returns aggregates only — never the full commit list.
        data = json.loads(_get(base + "/data"))
        assert "commits" not in data and data["agg"]["total"] == 7
        first_head = data["head"]

        # /log paginates the commit log without loading everything at once.
        page1 = json.loads(_get(base + "/log?limit=3&offset=0"))
        page2 = json.loads(_get(base + "/log?limit=3&offset=3"))
        assert page1["total"] == 7 and len(page1["entries"]) == 3
        assert page2["offset"] == 3
        assert {e["short"] for e in page1["entries"]}.isdisjoint(e["short"] for e in page2["entries"])

        # Both are recomputed each request, so a new commit shows up live.
        _write_lines(repo, "live.txt", 3)
        repo.commit(_agent_message("add a live change", tokens=_TOKENS))
        refreshed = json.loads(_get(base + "/data"))
        assert refreshed["head"] != first_head and refreshed["agg"]["total"] == 8

        # A filter narrows the aggregates server-side (committer names can carry
        # spaces, e.g. CI's "aGiTrack CI", so the query must be URL-encoded).
        query = urllib.parse.urlencode({"author": data["options"]["committers"][0]})
        only_me = json.loads(_get(base + "/data?" + query))
        assert only_me["agg"]["total"] <= refreshed["agg"]["total"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_commit_diff_returns_local_patch(tmp_path):
    # The dashboard's diff view is computed entirely from the local clone (no GitHub).
    from agitrack.metrics.web import commit_diff

    repo = _demo_repo(tmp_path)
    sha = repo.rev_parse("HEAD~2")  # the "add the feature" agent commit that added agent.txt
    out = commit_diff(repo, sha)
    assert out["sha"] == sha and out["truncated"] is False and "error" not in out
    assert "diff --git a/agent.txt b/agent.txt" in out["diff"]
    assert "+line 0" in out["diff"]  # the added content shows as additions


def test_commit_diff_rejects_non_hex_sha(tmp_path):
    # ?sha= is validated as a hex object id so it can never become a git option / injection.
    from agitrack.metrics.web import commit_diff

    repo = _demo_repo(tmp_path)
    for bad in ("--upload-pack=x", "; rm -rf /", "HEAD", "main", ""):
        out = commit_diff(repo, bad)
        assert out["error"] == "invalid commit id" and out["diff"] == ""


def test_commit_diff_of_cover_merge_uses_first_parent(tmp_path):
    # A cover/merge commit's default combined diff is near-empty; --first-parent surfaces the
    # real change (the AI work it accounts for), so the diff view is useful for merges too.
    from agitrack.metrics.web import commit_diff

    repo = _demo_repo(tmp_path)
    # HEAD is the agent-merge (empty); HEAD~1 is the cover commit over backend.txt.
    cover = repo.rev_parse("HEAD~1")
    out = commit_diff(repo, cover)
    assert "backend.txt" in out["diff"] and "+line 0" in out["diff"]


def test_log_entries_carry_full_sha_for_diff(tmp_path):
    from agitrack.metrics.web import log_page

    dash = build_dashboard(_demo_repo(tmp_path))
    entries = log_page(dash)["entries"]
    assert entries and all(len(e["sha"]) == 40 and e["sha"].startswith(e["short"]) for e in entries)


def test_diff_endpoint_serves_commit_diff(tmp_path):
    repo = _demo_repo(tmp_path)
    server, thread, base = _serve(repo)
    try:
        sha = json.loads(_get(base + "/log?limit=1"))["entries"][0]["sha"]
        diff = json.loads(_get(base + "/diff?sha=" + sha))
        assert diff["sha"] == sha and "diff" in diff
        # a bogus id is rejected, never interpolated into git
        bad = json.loads(_get(base + "/diff?sha=notahex"))
        assert bad["error"] == "invalid commit id"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _add_feature_branch(repo: GitRepo) -> str:
    """Branch off the current tip and add one extra agent commit on ``feature``,
    leaving the original branch checked out. Returns the original branch name."""
    main = repo.current_branch()
    repo.create_branch("feature", main)
    repo.switch("feature")
    _write_lines(repo, "feat.txt", 5)
    repo.commit(_agent_message("feature work", tokens=_TOKENS))
    repo.switch(main)
    return main


def test_build_dashboard_for_explicit_branch_reports_that_branch(tmp_path):
    repo = _demo_repo(tmp_path)  # 7 commits on the default branch
    main = _add_feature_branch(repo)

    dash = build_dashboard(repo, "feature")
    assert dash.branch == "feature"
    assert dash.total_commits == 8  # the default branch's 7 + the feature commit
    # The selector lists every branch, with the viewed one first.
    assert dash.branches[0] == "feature"
    assert main in dash.branches

    # The default (HEAD) view still reports the current branch and its history.
    head = build_dashboard(repo)
    assert head.branch == main and head.total_commits == 7
    assert set(head.branches) == {main, "feature"}


def test_dashboard_server_switches_branches_for_per_branch_views(tmp_path):
    repo = _demo_repo(tmp_path)
    main = _add_feature_branch(repo)
    server, thread, base = _serve(repo)
    try:
        # The default view is the checked-out branch; the picker offers every branch.
        data = json.loads(_get(base + "/data"))
        assert data["branch"] == main and data["agg"]["total"] == 7
        assert set(data["options"]["branches"]) == {main, "feature"}

        # ?branch=<name> re-scopes both the aggregates and the commit log to that ref.
        feat = json.loads(_get(base + "/data?branch=feature"))
        assert feat["branch"] == "feature" and feat["agg"]["total"] == 8
        flog = json.loads(_get(base + "/log?branch=feature"))
        assert any("feature work" in e["subject"] for e in flog["entries"])

        # An unknown or injected ref never reaches git — it falls back to HEAD.
        bogus = json.loads(_get(base + "/data?branch=" + urllib.parse.quote("main; rm -rf /")))
        assert bogus["branch"] == main and bogus["agg"]["total"] == 7
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_dashboard_server_index_embeds_shared_sessions(tmp_path):
    # Regression: the live index page must embed shared sessions on first paint,
    # not only fill them in on the first /data poll (the bug where the dashboard
    # showed no shared sessions until a refresh — and never for a file:// snapshot).
    from agitrack.sessions import SharedSessionStore

    repo = _demo_repo(tmp_path)
    SharedSessionStore(repo).publish(
        github_id="alice",
        name="s1",
        transcript="t",
        manifest={"github_id": "alice", "name": "s1", "session_id": "x", "updated": 1},
    )
    server, thread, base = _serve(repo)
    try:
        html = _get(base + "/")
        embedded = json.loads(re.search(r'id="agitrack-data">(.*?)</script>', html, re.S).group(1))
        assert [s["name"] for s in embedded["shared_sessions"]] == ["s1"]
        served = json.loads(_get(base + "/data"))
        assert [s["name"] for s in served["shared_sessions"]] == ["s1"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_dashboard_server_404s_unknown_paths(tmp_path):
    server, thread, base = _serve(_demo_repo(tmp_path))
    try:
        try:
            _get(base + "/nope")
            raise AssertionError("expected HTTP 404")
        except urllib.error.HTTPError as error:
            assert error.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_server_gzips_for_clients_that_accept_it(tmp_path):
    # The page and its JSON are several tens of KB of highly compressible text, and that
    # transfer IS the blank-screen wait when the dashboard is read over a remote or
    # SSH-forwarded connection. Compress it — and hand back byte-identical content.
    import gzip as gziplib

    repo = _demo_repo(tmp_path)
    server, thread, base = _serve(repo)
    try:
        request = urllib.request.Request(base + "/", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.headers.get("Content-Encoding") == "gzip"
            compressed = response.read()
        plain = _get(base + "/").encode("utf-8")
        assert gziplib.decompress(compressed) == plain  # same page, fewer bytes
        assert len(compressed) < len(plain) / 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_server_sends_plain_bytes_to_clients_that_do_not_accept_gzip(tmp_path):
    # curl, a script, an old browser: no Accept-Encoding: gzip means an uncompressed body,
    # never a gzip stream the client can't read.
    repo = _demo_repo(tmp_path)
    server, thread, base = _serve(repo)
    try:
        request = urllib.request.Request(base + "/", headers={"Accept-Encoding": "identity"})
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.headers.get("Content-Encoding") is None
            body = response.read()
        assert body.startswith(b"<!DOCTYPE html>")
        assert int(response.headers["Content-Length"]) == len(body)  # length matches what was sent
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_tiny_responses_are_not_compressed(tmp_path):
    # Below ~1 KB the gzip header costs more than it saves; don't burn CPU per poll.
    from agitrack.metrics.server import maybe_gzip

    assert maybe_gzip(b"{}", "gzip") == (b"{}", "")
    big = b'{"x":"' + b"a" * 4000 + b'"}'
    body, encoding = maybe_gzip(big, "gzip, deflate, br")
    assert encoding == "gzip" and len(body) < len(big)


def test_dashboard_server_is_threaded_and_swallows_client_disconnects(tmp_path, capsys):
    import http.server

    server = build_server(GitRepo.init(tmp_path), port=0)
    try:
        # Threaded so one slow request (e.g. the first gh lookup) never blocks
        # the live page's polling.
        assert isinstance(server, http.server.ThreadingHTTPServer)
        # A client vanishing mid-response (a superseded poll, a closed tab) must
        # not spew a BrokenPipeError traceback into aGiTrack's console.
        try:
            raise BrokenPipeError(32, "Broken pipe")
        except BrokenPipeError:
            server.handle_error(object(), ("127.0.0.1", 0))
        assert "Traceback" not in capsys.readouterr().err
    finally:
        server.server_close()


# --- CLI -----------------------------------------------------------------------


def _capture_hub(monkeypatch) -> dict:
    """Record what the CLI asks the dashboard hub to open, without starting one."""
    from agitrack.metrics import hub

    seen: dict = {}

    def fake_open(directory, *, view="", open_browser=True, quiet=False):
        seen["directory"] = directory
        seen["view"] = view
        return 0

    monkeypatch.setattr(hub, "open_dashboard", fake_open)
    return seen


def test_cli_dashboard_html_is_default_and_opens_this_repo_on_the_hub(tmp_path, monkeypatch):
    _demo_repo(tmp_path)
    seen = _capture_hub(monkeypatch)

    # Bare --dashboard means html, which opens this repo on the shared dashboard.
    assert cli.main(["--dashboard", "--repo", str(tmp_path)]) == 0
    assert seen["directory"] == GitRepo.discover(tmp_path).repo
    # No view is forced: which one opens is the repo's own state to decide (hub.preferred_view),
    # so a repo with nothing tracked yet lands on the backtrace rather than an empty page.
    assert seen["view"] == ""


def test_cli_dashboard_shorthand_d_opens_the_hub_like_dashboard(tmp_path, monkeypatch):
    _demo_repo(tmp_path)
    seen = _capture_hub(monkeypatch)

    # `-d` is shorthand for `--dashboard`; bare form defaults to html.
    assert cli.main(["-d", "--repo", str(tmp_path)]) == 0
    assert seen["directory"] == GitRepo.discover(tmp_path).repo


def test_cli_backtrace_opens_the_backtrace_view_on_the_same_hub(tmp_path, monkeypatch):
    _demo_repo(tmp_path)
    seen = _capture_hub(monkeypatch)
    # There is something to reconstruct; an empty one is reported in the terminal instead of
    # opening a browser onto a blank page (see test_hub.py).
    monkeypatch.setattr("agitrack.metrics.suggest.has_backtrace_history", lambda directory: True)

    # Asking for the reconstruction IS the flag, so unlike `-d` it names the view outright.
    assert cli.main(["--backtrace", "--repo", str(tmp_path)]) == 0
    assert seen["view"] == "backtrace"


def test_cli_dashboard_stop_stops_daemon(tmp_path, monkeypatch):
    _demo_repo(tmp_path)
    stopped: dict[str, GitRepo] = {}
    monkeypatch.setattr(
        metrics, "start_dashboard_daemon", lambda *a, **k: (_ for _ in ()).throw(AssertionError("stop must not start"))
    )
    monkeypatch.setattr(metrics, "stop_dashboard_daemon", lambda repo: stopped.__setitem__("repo", repo) or 0)

    assert cli.main(["-d", "stop", "--repo", str(tmp_path)]) == 0
    # A pre-hub per-repo daemon is still stopped, so an upgrade does not strand one...
    assert stopped["repo"].repo == GitRepo.discover(tmp_path).repo


def test_cli_dashboard_status_reports_the_hub(tmp_path, monkeypatch, capsys):
    _demo_repo(tmp_path)

    # One dashboard serves every repository, so its status is the hub's, not this repo's.
    assert cli.main(["-d", "status", "--repo", str(tmp_path)]) == 0
    assert "dashboard is not running" in capsys.readouterr().out


def test_cli_dashboard_shorthand_d_accepts_text(tmp_path, capsys, monkeypatch):
    _demo_repo(tmp_path)
    monkeypatch.setattr(
        metrics,
        "start_dashboard_daemon",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("text must not start a daemon")),
    )

    assert cli.main(["-d", "text", "--repo", str(tmp_path)]) == 0
    assert "aGiTrack Dashboard" in capsys.readouterr().out


def test_cli_dashboard_text_prints_report_and_exits(tmp_path, capsys, monkeypatch):
    _demo_repo(tmp_path)
    monkeypatch.setattr("builtins.input", lambda *a: (_ for _ in ()).throw(AssertionError("dashboard must not prompt")))
    # The text path must never start a daemon.
    monkeypatch.setattr(
        metrics,
        "start_dashboard_daemon",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("text must not start a daemon")),
    )

    rc = cli.main(["--dashboard", "text", "--repo", str(tmp_path)])

    assert rc == 0
    out = capsys.readouterr().out
    assert "aGiTrack Dashboard" in out
    assert "aGiTrack-tracked commits" in out


def test_cli_dashboard_outside_repo_fails_cleanly(tmp_path, capsys, monkeypatch):
    (tmp_path / "plain").mkdir()
    monkeypatch.setattr(
        metrics, "start_dashboard_daemon", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not start"))
    )

    rc = cli.main(["--dashboard", "--repo", str(tmp_path / "plain")])

    assert rc == 1
    out = capsys.readouterr().out
    # Clean, and ACTIONABLE: "Not a Git repository: ." was the whole answer, which tells someone
    # who has just asked to look at their own work neither what is wrong nor what to do.
    assert "is not a Git repository" in out
    assert "git init" in out


def test_cli_dashboard_missing_directory_fails_cleanly(tmp_path, monkeypatch):
    monkeypatch.setattr(
        metrics, "start_dashboard_daemon", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not start"))
    )
    assert cli.main(["--dashboard", "--repo", str(tmp_path / "nowhere")]) == 1


def test_dashboard_drops_pasted_content_markers_from_existing_commits():
    # Commits already written carry the harness's paste markers, including a closing tag a hard
    # wrap split across two lines; the dashboard shows them without it.
    from agitrack.metrics.collect import _parse_commit

    body = (
        '<aGiTrack> Once done, <pasted_content id="c563"> start four subagents\n\n'
        "# Interaction Trace\n\n## User\n\nOnce done,\n\n"
        '<pasted_content id="c563">\nstart four subagents. </pasted_content\n id="c563">\n\n'
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: m1\n"
    )
    stat = _parse_commit("abc1234", "A", "a@example.com", "1700000000", body)

    assert "pasted_content" not in stat.message
    assert stat.subject == "<aGiTrack> Once done, start four subagents"
    assert "start four subagents." in stat.message
    assert stat.kind == "agent"


def test_dashboard_masks_paths_in_historical_commit_messages(tmp_path):
    # History is never rewritten, so commits written BEFORE path masking existed still carry
    # raw paths in git. The dashboard masks at render time, so the old ones are covered too.
    from agitrack.metrics.collect import _parse_commit

    body = (
        "<aGiTrack> Check ~/Code/secret-client/app.py\n\n"
        "# Interaction Trace\n\n## User\n\nlook at /home/alice/.ssh/config and paper/main.tex\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: m1\n"
        "tokens_since_last_commit_input: 10\n"
    )
    stat = _parse_commit("abc1234", "A", "a@example.com", "1700000000", body)

    for leak in ("alice", "~/Code", "/home/", "secret-client"):
        assert leak not in stat.message, f"{leak!r} survived in the rendered message"
        assert leak not in stat.subject
    assert "paper/main.tex" in stat.message  # relative path kept
    # Masking must not disturb the metadata the dashboard parses out of the same body.
    assert stat.kind == "agent"
    assert stat.backend == "claude" and stat.model == "m1"
    assert stat.tokens.get("input") == 10


def test_parse_tokens_heals_legacy_raw_input_blocks():
    # Pre-issue-#14 commits recorded input as the RAW uncached count (input < cache_write,
    # impossible under the convention); the collector restores input = uncached +
    # cache_write at read time. Modern blocks (input >= cache_write) are untouched.
    from agitrack.metrics.collect import _parse_tokens

    legacy = _parse_tokens({"tokens_since_last_commit_input": "5", "tokens_since_last_commit_cache_write": "100"})
    assert legacy["input"] == 105 and legacy["cache_write"] == 100
    modern = _parse_tokens({"tokens_since_last_commit_input": "105", "tokens_since_last_commit_cache_write": "100"})
    assert modern["input"] == 105


def test_token_anomaly_commits_are_excluded_from_totals():
    # A lost watermark (pre-fix aGiTrack) re-exported an entire conversation into single
    # commits (3M+ tokens spanning weeks). Those are permanent history — and older
    # installs can still write new ones — so the collector excludes their tokens at read
    # time: a commit whose conversation STARTED >24h before its session's committed
    # frontier is flagged, its tokens dropped, lines kept. Honest overlap (a force-
    # captured turn finishing hours later) is untouched, and an anomalous span must not
    # drag the frontier forward and swallow later honest commits.
    from agitrack.metrics.collect import CommitStat, _flag_token_anomalies

    def stat(sha, started, ended, out, session="s1"):
        return CommitStat(
            sha=sha,
            author="a",
            email="e",
            subject="s",
            kind="agent",
            started_at=started,
            ended_at=ended,
            tokens={"output": out},
            metadata_block=f"backend_session_id: {session}",
        )

    honest1 = stat("c1", "2026-07-24T10:00:00Z", "2026-07-24T12:00:00Z", 100)
    giant = stat("c2", "2026-07-05T08:00:00Z", "2026-07-24T13:00:00Z", 3_000_000)  # weeks back
    reexport = stat("c3", "2026-07-24T11:30:00Z", "2026-07-24T14:00:00Z", 50)  # legit force-capture continuation
    other = stat("c4", "2026-07-01T00:00:00Z", "2026-07-01T01:00:00Z", 10, session="s2")
    honest2 = stat("c5", "2026-07-24T15:00:00Z", "2026-07-24T16:00:00Z", 70)

    stats = [honest1, giant, reexport, other, honest2]
    _flag_token_anomalies(stats)

    assert giant.token_anomaly and giant.tokens == {}
    assert not honest1.token_anomaly and honest1.tokens == {"output": 100}
    assert not reexport.token_anomaly and reexport.tokens == {"output": 50}
    assert not other.token_anomaly  # a different session has its own frontier
    assert not honest2.token_anomaly  # the giant's weeks-wide end never became the frontier


def test_token_anomaly_badge_reaches_the_log(tmp_path):
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    assert '"token_anomaly"' not in html  # payload key travels via /log JSON, not the shell
    assert "badge anomaly" in html and "tokens excluded" in html


def test_the_dashboard_is_not_rebuilt_while_nothing_moved(tmp_path, monkeypatch):
    """Reading the whole history is the expensive thing this server does, and it used to
    happen on EVERY request: each poll, each log page, and each return from the story or
    learn page. It only changes when a ref moves."""
    import agitrack.metrics.server as server_mod

    repo = _demo_repo(tmp_path)
    server = build_server(repo, port=0)
    handler = server.RequestHandlerClass
    builds = []
    real_build = server_mod.build_dashboard
    monkeypatch.setattr(server_mod, "build_dashboard", lambda *a, **k: (builds.append(1), real_build(*a, **k))[1])
    try:
        # The scope owns the repo and the caches, with no socket involved, so the question can
        # be asked directly instead of faking a request cycle.
        scope = handler.scope
        first = scope._dashboard()
        again = scope._dashboard()
        assert again is first and len(builds) == 1  # the second request reused it

        _write_lines(repo, "later.txt", 3)
        repo.commit("something new")
        after = scope._dashboard()
        assert after is not first and len(builds) == 2  # ...and a new commit rebuilds it
    finally:
        scope._dash_cache.clear()
        server.server_close()


def test_logins_or_branch_names_arriving_do_not_reread_the_history(tmp_path, monkeypatch):
    """Right after every start (an update restart included) the GitHub logins and the
    remote-pruned branch list fill in in the background. Both are part of the dashboard's cache
    key, and each used to re-read the whole history, so the page showed "reading commit history"
    two or three times with no new commit. Only the history read is expensive; it depends on
    the tips alone."""
    import agitrack.metrics.server as server_mod

    repo = _demo_repo(tmp_path)
    server = build_server(repo, port=0)
    reads = []
    real = server_mod.collect_dashboard_stats
    monkeypatch.setattr(server_mod, "collect_dashboard_stats", lambda *a, **k: (reads.append(1), real(*a, **k))[1])
    logins: dict[str, str] = {}
    monkeypatch.setattr(server_mod, "cached_logins", lambda *_a, **_k: dict(logins))
    try:
        scope = server.RequestHandlerClass.scope
        first = scope._dashboard()
        logins["deadbeef"] = "someone"  # identities resolved in the background
        second = scope._dashboard()
        assert second is not first and second.sha_logins == {"deadbeef": "someone"}
        repo._run(["git", "branch", "side"])  # the selector's branch list changed
        third = scope._dashboard()
        assert "side" in third.branches
        assert len(reads) == 1  # ...and the history was read once for all three

        _write_lines(repo, "later.txt", 3)
        repo.commit("something new")
        scope._dashboard()
        assert len(reads) == 2  # a moved tip still re-reads it
    finally:
        scope._dash_cache.clear()
        server.server_close()


def test_an_auto_fold_of_several_turns_gives_each_part_its_own_subject():
    """A fold of several turns leads with the NEWEST turn's subject, then every turn's body
    oldest first. That lead was read as the first part's subject, so the oldest part carried the
    newest subject (two parts with one subject) and the commit's own text was the oldest turn's
    summary."""
    from agitrack.commits import build_auto_fold_message
    from agitrack.metrics.collect import _parse_constituents
    from agitrack.metrics.web import _main_message

    def body(prompt: str) -> str:
        return build_agent_commit_message(
            latest_prompt=prompt,
            trace=[{"role": "user", "content": prompt}, {"role": "agent", "content": "did " + prompt}],
            backend="claude",
            backend_session_id="bs",
            agitrack_session_id="sid",
            model="opus",
            token_usage={"output": 3, "input": 5},
        )

    message = build_auto_fold_message([body("older question"), body("newest edit")])
    parts = _parse_constituents(message)
    assert [p.subject for p in parts] == ["<aGiTrack> older question", "<aGiTrack> newest edit"]
    stat = CommitStat(
        sha="x", author="", email="", subject=message.splitlines()[0], kind="agent", message=message, constituents=parts
    )
    assert _main_message(stat) == "<aGiTrack> newest edit"


def _rendered_dashboard() -> str:
    """The page as a browser sees it: the shared UI blocks (agitrack/metrics/ui.py) are
    substituted at render time, so asserting against the raw template would miss them."""
    from agitrack.metrics import ui
    from agitrack.metrics.web import _TEMPLATE

    return ui.render(_TEMPLATE)


def test_the_file_filter_is_hidden_outside_the_files_view():
    """It does nothing in the commits view. `hidden` alone was not enough: the box is a flex
    container, and any author `display` outranks the attribute's UA rule, so it stayed on
    screen until the page grew a [hidden] rule of its own."""
    html = _rendered_dashboard()

    assert '<div class="panehead logpart" id="head-files" hidden>' in html
    assert 'if(hf) hf.hidden = tab !== "files";' in html  # ...and follows the tab
    assert "[hidden]{display:none !important}" in html  # ...and hiding actually hides


def test_a_long_diff_line_wraps_instead_of_widening_the_page():
    html = _rendered_dashboard()

    assert "white-space:pre-wrap;overflow-wrap:anywhere" in html
    assert "max-height:460px" not in html  # no scroll box either


# --- one turn is billed once, however many times its commit reaches the branch -----------------


def _turn_message(prompt: str, *, anchor: str, output: int) -> str:
    return build_agent_commit_message(
        latest_prompt=prompt,
        trace=[{"role": "user", "content": prompt}, {"role": "agent", "content": "done"}],
        backend="claude",
        backend_session_id="ses-dup",
        agitrack_session_id="agit-dup",
        model="m",
        conversation_anchor=anchor,
        token_usage={**_TOKENS, "output": output},
    )


def _git(repo: GitRepo, *args: str) -> str:
    import subprocess

    return subprocess.run(["git", "-C", str(repo.repo), *args], capture_output=True, text=True).stdout


def _output_tokens(repo: GitRepo) -> int:
    return sum(stat.tokens.get("output", 0) for stat in build_dashboard(repo).stats)


def test_a_cherry_picked_turn_is_not_billed_twice_when_its_branch_is_also_merged(tmp_path):
    # THE double count. A cherry-pick copies the commit message byte for byte, so when the branch
    # it came from is ALSO merged, the identical aGiTrack metadata sits on the branch twice and the
    # same code change was billed twice. History here is LINEAR, so the merge-only inherited-block
    # rule never sees it. `git cherry-pick -x` also appends a "(cherry picked from …)" line, so the
    # match is made on the block's key/value lines rather than its raw text.
    repo = GitRepo.init(tmp_path)
    _git(repo, "checkout", "-qb", "feature")
    _write_lines(repo, "f.txt", 5)
    repo.commit(_turn_message("add the thing", anchor="msg-1", output=200))

    _git(repo, "checkout", "-q", repo.current_branch() and "main" if repo.branch_exists("main") else "master")
    _git(repo, "cherry-pick", "-x", "feature")
    assert _output_tokens(repo) == 200  # one copy on the branch: counted once

    _git(repo, "merge", "--no-ff", "-q", "-m", "Merge feature", "feature")
    assert _output_tokens(repo) == 200  # BOTH copies reachable, still ONE turn's tokens


def test_two_distinct_turns_on_merged_branches_are_both_counted(tmp_path):
    # The other side of the rule: merging two branches that did DIFFERENT work must still sum. The
    # suppression keys on a per-turn identity (`conversation_anchor`), so distinct turns never
    # collide however similar their commits look.
    repo = GitRepo.init(tmp_path)
    base = repo.current_branch()
    _git(repo, "checkout", "-qb", "featA")
    _write_lines(repo, "a.txt", 5)
    repo.commit(_turn_message("do A", anchor="msg-A", output=100))
    _git(repo, "checkout", "-q", base)
    _git(repo, "checkout", "-qb", "featB")
    _write_lines(repo, "b.txt", 5)
    repo.commit(_turn_message("do B", anchor="msg-B", output=250))

    _git(repo, "checkout", "-q", base)
    _git(repo, "merge", "--no-ff", "-q", "-m", "Merge featA", "featA")
    _git(repo, "merge", "--no-ff", "-q", "-m", "Merge featB", "featB")

    assert _output_tokens(repo) == 350


def test_a_block_without_a_conversation_anchor_is_never_suppressed(tmp_path):
    # Without a per-turn identity there is nothing safe to match on, so the old behaviour stands
    # rather than risk erasing an honest turn's tokens (a repeated prompt CAN produce near-identical
    # metadata on a linear history — that is a real repeated turn, not a copy).
    from agitrack.metrics.collect import CommitStat, _suppress_copied_turns

    block = "# aGiTrack Metadata\ncommit_type: agent\ntokens_since_last_commit_output: 10"
    stats = [
        CommitStat(
            sha=f"s{i}",
            author="a",
            email="e",
            subject="s",
            kind="agent",
            timestamp=i,
            tokens={"output": 10},
            metadata_block=block,
        )
        for i in range(2)
    ]
    _suppress_copied_turns(stats)
    assert [s.tokens for s in stats] == [{"output": 10}, {"output": 10}]


def test_dashboard_on_a_repo_with_no_commits(tmp_path, capsys):
    """A fresh `git init` is the very first state a new user can be in, and `-d text` answered it
    with a raw traceback and exit 1: `git rev-parse --abbrev-ref HEAD` fails outright on an unborn
    branch, and `current_branch()` ran it with check=True. `-d html` was worse — it reported
    success and served a page that spun forever while every /data request crashed server-side."""
    import subprocess

    from agitrack import cli

    repo = tmp_path / "unborn"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)

    assert cli.main(["-d", "text", "--repo", str(repo)]) == 0

    out = capsys.readouterr().out
    assert "Traceback" not in out
    assert "0 commits" in out
    # ...and the empty case explains itself rather than just printing zeroes, the way `-d html`
    # already did when it diverted to the backtrace view.
    assert "--backtrace" in out


def test_dashboard_names_the_unborn_branch(tmp_path):
    import subprocess

    from agitrack.git import GitRepo

    repo = tmp_path / "unborn"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "trunk"], cwd=repo, check=True)

    assert GitRepo.discover(repo).current_branch() == "trunk"


# --- the static demo's story chapters open ------------------------------------------------------


def test_the_static_export_lets_a_story_chapter_show_its_commits():
    """A snapshot cannot write a moment's prose, but it can show everything else it has.

    Every shipped moment arrives without ``detail`` (that is written per moment, on demand, by a
    live agent), and the page used to answer a click by asking the agent — so in the public demo
    every chapter opened onto an error about a feature the reader cannot use, hiding the commits
    that were sitting right there in the data."""
    from agitrack.metrics.story import _STORY_TEMPLATE

    # The gate that decides between "ask the agent" and "render what we have".
    assert "if (!c.detail && !window.AGITRACK_STATIC) { writeMoment(el, c, box); return; }" in _STORY_TEMPLATE
    # ...and the body below it is what renders the commits.
    assert "the commits themselves" in _STORY_TEMPLATE


def test_the_static_shim_announces_itself_to_the_pages():
    from agitrack.metrics.export import _shim

    shim = _shim(base="../demo/", files_index={}, page="story", site_root="../../")

    assert "window.AGITRACK_STATIC = true" in shim


def test_a_story_chapter_says_which_part_of_it_the_snapshot_is_missing():
    from agitrack.metrics.story import _STORY_TEMPLATE

    # A shorter body must not read as the whole story.
    assert "ships the moment" in _STORY_TEMPLATE
    assert "Its commits, below, are real." in _STORY_TEMPLATE


def test_the_export_bakes_every_diff_a_story_chapter_points_at(tmp_path):
    from agitrack.metrics.export import _story_shas

    state = {
        "story": {
            "moments": [
                {"commits": [{"sha": "a" * 40}, {"sha": "b" * 40}]},
                {"commits": [{"sha": "b" * 40}, {"sha": "c" * 40}]},
            ]
        }
    }

    # Deduped, and every one of them: a chapter whose commit has no baked diff opens onto an
    # error, which is the same failure in a different place.
    assert _story_shas(state) == ["a" * 40, "b" * 40, "c" * 40]


def test_a_squashed_part_carries_the_commits_it_names_for_their_diffs(tmp_path):
    """A squash keeps ONE combined diff, so a part's own change is recorded nowhere, except in
    the commits it names itself (`covered_commits`): those are real commits, and the log offers
    their diffs."""
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "s.txt", 30)
    repo.commit(
        "my commit\n\n"
        "# aGiTrack Metadata\ncommit_type: user\nagitrack_session_id: a\n\n"
        "<aGiTrack> first turn\n\n# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\n"
        "covered_commits: abc1234 def5678\ntokens_since_last_commit_output: 20\n"
    )
    data = dashboard_data(build_dashboard(repo))
    fold = next(c for c in data["commits"] if c["subject"] == "my commit")
    assert [p.get("commits") for p in fold["parts"] if p.get("commits")] == [["abc1234", "def5678"]]


def _render_detail(entry: dict, tmp_path, tz: str | None = None) -> str:
    """The detail the dashboard script draws when this log entry is opened."""
    import os
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node to evaluate the page script")
    from tests.test_story import _DOM_STUB

    page = render_html(_demo_repo(tmp_path / "r"))
    source = re.findall(r"<script>(.*?)</script>", page, re.S)[-1]
    stub = _DOM_STUB.split("try { new Function(SOURCE)")[0]
    script = tmp_path / "detail.js"
    script.write_text(
        "const SOURCE = "
        + json.dumps(source)
        + ";\n"
        + "const ENTRY = "
        + json.dumps(entry)
        + ";\n"
        + stub
        + "global.requestAnimationFrame = f => f();\n"
        + "const box = Object.assign(stubEl(), {hidden: true});\n"
        + "const base = document.getElementById;\n"
        + "document.getElementById = id => (id === 'detail-0' ? box : base(id));\n"
        + "global.ENTRY = ENTRY;\n"
        + "new Function(SOURCE + '\\n;LOG_ENTRIES = [ENTRY]; toggleDetail(0);')();\n"
        + "console.log(box.innerHTML);\n",
        encoding="utf-8",
    )
    env = {**os.environ, "TZ": tz} if tz else None
    result = subprocess.run([node, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=300, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_a_fold_does_not_list_the_commit_itself_among_its_parts(tmp_path):
    """A user's commit that folded agent turns opens with its own message and the user block
    attributing it. The parser reads that block as a first part, which listed the commit as
    a squashed "user" commit of itself, with the same subject and text shown just above."""
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "s.txt", 30)
    repo.commit(
        "my commit\n\nwhat I changed\n\n"
        "# aGiTrack Metadata\ncommit_type: user\nagitrack_session_id: a\n\n"
        "<aGiTrack> first turn\n\n# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\n"
        "tokens_since_last_commit_output: 20\n\n"
        "<aGiTrack> second turn\n\n# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\n"
        "tokens_since_last_commit_output: 30\n"
    )
    data = dashboard_data(build_dashboard(repo))
    fold = next(c for c in data["commits"] if c["subject"] == "my commit")
    assert [p["subject"] for p in fold["parts"]] == ["<aGiTrack> second turn", "<aGiTrack> first turn"]
    assert fold["message"].startswith("my commit")  # the commit's own text is still shown, once


def test_a_squashed_user_commit_that_is_not_the_lead_is_still_listed(tmp_path):
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "s.txt", 30)
    repo.commit(
        "Squash PR (#1)\n\n"
        "* someone's own commit\n\n# aGiTrack Metadata\ncommit_type: user\nagitrack_session_id: a\n\n"
        "* <aGiTrack> a turn\n\n# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\n"
        "tokens_since_last_commit_output: 20\n"
    )
    data = dashboard_data(build_dashboard(repo))
    squash = next(c for c in data["commits"] if c["subject"].startswith("Squash PR"))
    assert [p["subject"] for p in squash["parts"]] == ["<aGiTrack> a turn", "someone's own commit"]


def test_a_squashed_part_carries_when_its_turn_happened(tmp_path):
    """Each squashed part carries the moment its turn ended (else began) for the date on its
    row, and None when it recorded neither, so the row leaves the date out."""
    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "s.txt", 30)
    repo.commit(
        "my commit\n\n"
        "# aGiTrack Metadata\ncommit_type: user\nagitrack_session_id: a\n\n"
        "<aGiTrack> ended turn\n\n# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\n"
        "agent_started_at: 2026-10-08T10:00:00Z\nagent_ended_at: 2026-10-08T10:05:00Z\n\n"
        "<aGiTrack> started turn\n\n# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\n"
        "agent_started_at: 2026-10-08T11:00:00Z\n\n"
        "<aGiTrack> undated turn\n\n# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\n"
    )
    data = dashboard_data(build_dashboard(repo))
    fold = next(c for c in data["commits"] if c["subject"] == "my commit")
    when = {p["subject"]: p["ts"] for p in fold["parts"]}
    from datetime import datetime

    def epoch(iso):
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()

    assert when["<aGiTrack> ended turn"] == epoch("2026-10-08T10:05:00Z")  # the end
    assert when["<aGiTrack> started turn"] == epoch("2026-10-08T11:00:00Z")  # no end: the start
    assert when["<aGiTrack> undated turn"] is None


def test_a_squashed_part_shows_its_date_on_the_right_only_when_it_has_one(tmp_path):
    from datetime import datetime, timedelta, timezone

    ts = 1791453900
    entry = {
        "sha": "a" * 40,
        "subject": "my commit",
        "message": "my commit",
        "parts": [
            {"subject": "dated turn", "kind": "agent", "message": "x", "parts": [], "ts": ts, "model": "m1"},
            {"subject": "undated turn", "kind": "agent", "message": "y", "parts": [], "ts": None},
        ],
    }
    out = _render_detail(entry, tmp_path, tz="Asia/Tokyo")
    local = datetime.fromtimestamp(ts, timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")  # Tokyo has no DST
    dated, undated = out.split("undated turn", 1)
    # On the right, under the part's model and tokens.
    assert dated.index('class="psubj"') < dated.index('class="pmeta"') < dated.index('class="when"')
    assert f">{local}</span>" in dated
    assert 'class="when"' not in undated  # no recorded time: no date at all


def test_a_squash_commit_offers_its_combined_diff_and_a_part_its_own_commits(tmp_path):
    """There used to be no way to see what a squashed commit changed: the commit's own diff
    button was withheld from every squash, and its parts had none either."""
    entry = {
        "sha": "a" * 40,
        "subject": "my commit",
        "message": "my commit",
        "parts": [
            {"subject": "first turn", "kind": "agent", "message": "x", "parts": [], "commits": ["abc1234"]},
            {"subject": "second turn", "kind": "agent", "message": "y", "parts": [], "commits": []},
        ],
    }
    out = _render_detail(entry, tmp_path)
    assert 'data-diff="0"' in out  # the squash commit's own (combined) diff
    assert 'data-psha="abc1234"' in out  # the part that names a commit of its own
    assert out.count("data-psha=") == 1  # and only that one


def test_each_commit_in_the_log_shows_when_it_was_made(tmp_path):
    """The log listed sha, kind, subject, lines and tokens, but not WHEN a commit was made.
    Each row now carries its date and time in the reader's own time zone, with the full moment
    (zone and UTC) on hover. Rendered by the real page script under node, in a fixed zone."""
    import os
    import shutil
    import subprocess
    from datetime import datetime, timedelta, timezone

    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node to evaluate the page script")
    from tests.test_story import _DOM_STUB

    ts = 1791415320
    entry = {"sha": "b" * 40, "short": "bbbbbbbb", "subject": "my commit", "kind": "agent", "ts": ts, "tokens": {}}
    page = render_html(_demo_repo(tmp_path / "r"))
    source = re.findall(r"<script>(.*?)</script>", page, re.S)[-1]
    stub = _DOM_STUB.split("try { new Function(SOURCE)")[0]
    script = tmp_path / "log.js"
    script.write_text(
        "const SOURCE = "
        + json.dumps(source)
        + ";\n"
        + "const ENTRY = "
        + json.dumps(entry)
        + ";\n"
        + stub
        + "const box = stubEl();\n"
        + "const base = document.getElementById;\n"
        + "document.getElementById = id => (id === 'commitlog' ? box : base(id));\n"
        + "global.ENTRY = ENTRY;\n"
        + "new Function(SOURCE + '\\n;LOGPAGE = {entries:[ENTRY], total:1, offset:0, limit:50}; renderLog();')();\n"
        + "console.log(box.innerHTML);\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [node, str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        env={**os.environ, "TZ": "Asia/Tokyo"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    local = datetime.fromtimestamp(ts, timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")  # Tokyo has no DST
    utc = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M")
    row = result.stdout
    # On the right, UNDER the commit's other facts (lines, tokens, model), not before its subject.
    assert row.index('class="ksub"') < row.index('class="emeta"') < row.index('class="when"')
    assert f">{local}</span>" in result.stdout  # the reader's local time on the row
    assert f"({utc} UTC)" in result.stdout  # and the same moment in UTC on hover


def test_the_page_answers_clicks_before_its_first_fetch_returns():
    """A restored view is on screen at once, and the refresh behind it can take as long as a
    restarted daemon needs to re-read the history. The commit-log click handler (expanding a
    commit) was attached only AFTER that fetch, so the page looked ready and ignored clicks for
    up to a minute. Every control is wired before anything is awaited, and the refresh behind a
    restored view shows the loading spinner."""
    html = _rendered_dashboard()
    wire = html.index("function wireControls(){")
    init = html.index("async function init(){")
    body = html[init : html.index("\n}\n", init)]
    assert body.index("wireControls();") < body.index("loadAgg()")
    controls = html[wire:init]
    assert '$("commitlog").addEventListener("click"' in controls
    assert "showLoading(true);" in body and "if(restored) showLoading(false);" in body


def _boot_the_page(tmp_path, *, answers: dict, then: str = "") -> dict:
    """Boot the real dashboard script in shell mode (nothing embedded, as the server serves it),
    with each request's answer chosen by its path: a dict is the JSON body, None never answers.
    Returns the body's classes and the commit log's HTML once the answers have settled.

    ``then`` is code run inside the page script's own scope after it, so a test can call the
    page's functions; whatever it assigns to ``globalThis.out`` is returned as ``out``."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node to evaluate the page script")
    from agitrack.metrics.web import shell_html
    from tests.test_story import _DOM_STUB

    page = shell_html(_demo_repo(tmp_path / "r"))
    source = re.findall(r"<script>(.*?)</script>", page, re.S)[-1]
    stub = _DOM_STUB.split("try { new Function(SOURCE)")[0]
    script = tmp_path / "boot.js"
    script.write_text(
        "const SOURCE = "
        + json.dumps(source)
        + ";\nconst ANSWERS = "
        + json.dumps(answers)
        + ";\nconst THEN = "
        + json.dumps(then)
        + ";\n"
        + stub
        + """
const els = {};
const base = document.getElementById;
document.getElementById = id => id === "agitrack-data" ? base(id) : (els[id] = els[id] || stubEl());
const classes = new Set();
document.body.classList = {add: c => classes.add(c), remove: c => classes.delete(c),
                           toggle: noop, contains: c => classes.has(c)};
global.localStorage = {getItem: () => null, setItem: noop};
global.fetch = url => {
  const path = String(url).split("?")[0];
  const body = ANSWERS[path];
  if (body === undefined || body === null) return new Promise(() => {});
  return Promise.resolve({ok: true, json: async () => body});
};
new Function(SOURCE + "\\n;" + THEN)();
setImmediate(() => setImmediate(() => {
  console.log(JSON.stringify({classes: [...classes], log: els.commitlog ? els.commitlog.innerHTML : "",
                              out: globalThis.out === undefined ? null : globalThis.out}));
}));
""",
        encoding="utf-8",
    )
    result = subprocess.run([node, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_the_log_is_drawn_without_waiting_for_the_panels(tmp_path):
    # Reported on a real repository: after a refresh the log stayed blank for about five
    # seconds. The page fetched /data, waited for it, and only then fetched the log, drawing
    # nothing until both were in. The log needs 0.4 s there and /data took 5 s (the pending-work
    # probe runs the OpenCode CLI, the insights read the whole file history), none of which
    # the log depends on. With /data never answering at all, the log must still be on screen,
    # with the panels' placeholder standing in above it.
    from agitrack.metrics.web import log_page

    log = log_page(build_dashboard(_demo_repo(tmp_path / "data")), view="timeline")
    shown = _boot_the_page(tmp_path, answers={"log": log, "data": None})

    assert "add the feature" in shown["log"]
    assert "aggloading" in shown["classes"] and "booting" not in shown["classes"]


def test_the_file_browser_draws_a_folder_only_when_it_is_opened(tmp_path):
    # Reported as the dashboard staying blank for a while after a refresh. On a repository of
    # 148,896 files the file browser built every file into the page behind its collapsed folders:
    # a 61 MB string, 1.1 million elements and a four-second freeze after every load. Only the
    # top level may be drawn; a folder fills in when opened, and a folder's files come in pages.
    files = [
        {"path": f"data/part{i:05d}.json", "changes": 1, "ins": 1, "del": 0, "last_ts": i} for i in range(1000)
    ] + [{"path": "README.md", "changes": 2, "ins": 3, "del": 1, "last_ts": 5}]
    shown = _boot_the_page(
        tmp_path,
        answers={"log": None, "data": None},
        then="""
FILES = %s;
renderFiles();
const top = $("filebrowse").innerHTML;
const det = {open: true, dataset: {node: "0"}, querySelector: () => kids};
const kids = {childElementCount: 0, innerHTML: ""};
openTreeDir(det);
globalThis.out = {top, opened: kids.innerHTML};
"""
        % json.dumps(files),
    )

    top, opened = shown["out"]["top"], shown["out"]["opened"]
    assert "README.md" in top and "data/" in top and "1,000 files" in top
    assert "part" not in top  # nothing inside the closed folder is in the page
    assert opened.count('class="frow"') == 300  # one page of the folder's files
    assert "show 300 more of 700" in opened


def test_the_log_search_can_look_in_the_users_words_the_agents_words_or_the_whole_trace(tmp_path):
    """Beyond the subject and the whole message, the search can be narrowed to what the user
    said, what the agent said, or the interaction trace (the metadata is outside all three)."""
    import json as _json

    from agitrack.metrics.server import RepoScope

    repo = _demo_repo(tmp_path)
    _write_lines(repo, "y.txt", 2)
    repo.commit(
        "Tidy the parser\n\n"
        "# Interaction Trace\n\n## User\n\nplease rename the PINEAPPLE helper\n\n"
        "## Agent\n\nRenamed it; the KUMQUAT test still passes.\n\n"
        "```\n## User\nQUOTED inside a fence\n```\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: GUAVA-model\n"
    )
    scope = RepoScope(repo)

    def found(q, qin):
        body = scope.get("/log", {"q": [q], "qin": [qin]}).body
        return [entry["subject"] for entry in _json.loads(body)["entries"]]

    hit = ["Tidy the parser"]
    assert found("pineapple", "user") == hit and found("pineapple", "agent") == []
    assert found("kumquat", "agent") == hit and found("kumquat", "user") == []
    assert found("kumquat pineapple", "trace") == hit
    assert found("quoted", "agent") == hit  # a fenced "## User" is the agent's text, not a role
    assert found("guava", "trace") == [] and found("guava", "all") == hit  # metadata is not trace
    assert found("pineapple", "nonsense") == []  # an unknown scope falls back to the subject


def test_a_squash_says_which_of_its_parts_match_the_search_before_it_is_opened(tmp_path):
    """A search matching a squash marks the parts that hold the words, and counts them on the
    squash's own row, so the reader knows which squash (and which part) is worth opening."""
    from agitrack.commits import build_auto_fold_message
    from agitrack.metrics.collect import _parse_constituents
    from agitrack.metrics.web import _mark_matching_parts, _part_payload, _text_filtered

    def body(prompt: str) -> str:
        return build_agent_commit_message(
            latest_prompt=prompt,
            trace=[{"role": "user", "content": prompt}, {"role": "agent", "content": "did " + prompt}],
            backend="claude",
            backend_session_id="bs",
            agitrack_session_id="sid",
            model="opus",
            token_usage={"output": 3, "input": 5},
        )

    message = build_auto_fold_message([body("rename the PAPAYA helper"), body("fix the docs"), body("tidy up")])
    parts = _parse_constituents(message)
    stat = CommitStat(
        sha="x", author="", email="", subject="tidy up", kind="agent", message=message, constituents=parts
    )
    assert _text_filtered([stat], "papaya", "user") == [stat]

    payload = [_part_payload(part) for part in parts]
    assert _mark_matching_parts(payload, "papaya", "user") == 1
    assert [bool(p.get("match")) for p in payload] == [True, False, False]
    assert _mark_matching_parts(payload, "", "user") == 0  # no search, no marks


def test_the_log_search_finds_a_commit_by_subject_or_by_what_was_asked(tmp_path):
    """The log's search box narrows the log alone: every word, ignoring case, in the subject or
    (`qin=all`) anywhere in the message, which is where the trace records what was asked."""
    import json as _json

    from agitrack.metrics.server import RepoScope

    repo = _demo_repo(tmp_path)
    _write_lines(repo, "x.txt", 2)
    repo.commit("Tidy the parser\n\n# Interaction Trace\n\n## User\n\nplease rename the PINEAPPLE helper\n")
    scope = RepoScope(repo)

    def subjects(**query):
        body = scope.get("/log", {k: [v] for k, v in query.items()}).body
        return [entry["subject"] for entry in _json.loads(body)["entries"]]

    everything = subjects()
    assert subjects(q="tidy PARSER") == ["Tidy the parser"]
    assert subjects(q="pineapple") == []  # not in the subject...
    assert subjects(q="pineapple helper", qin="all") == ["Tidy the parser"]  # ...but it was asked
    assert subjects(q="tidy unrelated") == []  # every word must match
    assert subjects(q="   ") == everything
    data = _json.loads(scope.get("/data", {"q": ["tidy"]}).body)
    assert data["agg"]["total"] == len(everything)  # the panels above are untouched


def test_the_timeline_lists_each_turns_prompts_with_when_the_turn_began(tmp_path):
    """The log's timeline view lays the user's messages between the commits they went into. A
    log entry carries its turns oldest first: when each began, and every message sent in it (a
    queued follow-up shares its turn's time), in full. A fold has one turn per part, a heading
    quoted in a fence is not a message, and a commit with no trace has no turns."""
    from datetime import datetime

    from agitrack.metrics.web import _timeline_turns

    def epoch(iso):
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()

    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "s.txt", 30)
    repo.commit(
        "my commit\n\n"
        "# aGiTrack Metadata\ncommit_type: user\nagitrack_session_id: a\n\n"
        "<aGiTrack> first turn\n\n# Interaction Trace\n\n## User\n\nrename the helper\nand its test\n\n"
        "## Agent\n\ndone\n\n```\n## User\nquoted, not asked\n```\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nagent_started_at: 2026-10-08T10:00:00Z\n\n"
        "<aGiTrack> second turn\n\n# Interaction Trace\n\n## User\n\nfix the docs\n\n## User\n\nand the README\n\n"
        "## Agent\n\nok\n\n# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\n"
    )
    _write_lines(repo, "t.txt", 3)
    repo.commit("plain user commit")
    stats = {s.subject: s for s in build_dashboard(repo).stats}

    assert _timeline_turns(stats["my commit"]) == [
        # `path` is where the part is shown (the parts list runs newest first) and `sections`
        # which "## User" of its trace each message is, so the timeline's link can open that
        # part and mark that message.
        {
            "at": epoch("2026-10-08T10:00:00Z"),
            "prompts": ["rename the helper\nand its test"],
            "path": [1],
            "sections": [0],
            "backend": "claude",  # what each turn ran on, for a backend/model-filtered timeline
            "model": None,
        },
        {
            "at": None,
            "prompts": ["fix the docs", "and the README"],
            "path": [0],
            "sections": [0, 1],
            "backend": "claude",
            "model": None,
        },
    ]
    assert _timeline_turns(stats["plain user commit"]) == []


def test_a_timeline_message_in_a_plain_commit_points_at_its_own_section(tmp_path):
    # A commit that is not a squash shows its messages in its own message (an empty path), and
    # an empty "## User" section is still counted, because the page counts the headings it
    # renders, empty ones included.
    from agitrack.metrics.web import _timeline_turns

    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "s.txt", 3)
    repo.commit(
        "<aGiTrack> tidy\n\n# Interaction Trace\n\n## User\n\n## Agent\n\nhm?\n\n"
        "## User\n\nrename it\n\n## Agent\n\ndone\n\n# aGiTrack Metadata\ncommit_type: agent\n"
    )
    stat = next(s for s in build_dashboard(repo).stats if s.subject == "<aGiTrack> tidy")
    assert _timeline_turns(stat) == [
        {"at": None, "prompts": ["rename it"], "path": [], "sections": [1], "backend": None, "model": None}
    ]


def _render_log(entries: list[dict], tmp_path, setup: str = "", items: list | None = None) -> str:
    """What the dashboard script draws for this log page (``renderLog``), under node."""
    import os
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node to evaluate the page script")
    from tests.test_story import _DOM_STUB

    import tempfile

    work = Path(tempfile.mkdtemp(dir=tmp_path))
    page = render_html(_demo_repo(work / "r"))
    source = re.findall(r"<script>(.*?)</script>", page, re.S)[-1]
    stub = _DOM_STUB.split("try { new Function(SOURCE)")[0]
    script = work / "log.js"
    run = (
        setup
        + f"LOGPAGE = {{entries: {json.dumps(entries)}, total: {len(entries)}, offset: 0, limit: 50"
        + (f", items: {json.dumps(items)}" if items is not None else "")
        + "}; renderLog();"
    )
    script.write_text(
        "const SOURCE = "
        + json.dumps(source)
        + ";\n"
        + stub
        + "const box = stubEl();\n"
        + "const base = document.getElementById;\n"
        + "document.getElementById = id => (id === 'commitlog' ? box : base(id));\n"
        + "new Function(SOURCE + '\\n;' + "
        + json.dumps(run)
        + ")();\n"
        + "console.log(box.innerHTML);\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [node, str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        env={**os.environ, "TZ": "UTC"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_the_timeline_shows_each_message_with_the_commit_it_led_to(tmp_path):
    """Newest first: each commit, then the messages it holds, newest first, even when one was
    sent before an EARLIER commit than its own (a fold): placed at the moment it was sent, it read
    as the reason for that other commit. Each message still says when it was sent, and which
    commit it went into. The commits tab is unchanged."""
    newer = {
        "sha": "b" * 40,
        "short": "bbbbbbbb",
        "author": "alice-gh",
        "subject": "fold commit",
        "kind": "agent",
        "ts": 3000,
        "tokens": {},
        "turns": [
            {"at": 1000, "prompts": ["ORANGE asked first"]},
            {"at": 2500, "prompts": ["LEMON asked", "LIME follow-up"]},
        ],
    }
    older = {
        "sha": "a" * 40,
        "short": "aaaaaaaa",
        "author": "bob-gh",
        "subject": "middle commit",
        "kind": "user",
        "ts": 2000,
        "tokens": {},
        "turns": [{"at": None, "prompts": ["KIWI undated"]}],
    }
    out = _render_log([newer, older], tmp_path, setup='LOGTAB = "timeline"; ')
    order = [out.index(word) for word in ("fold commit", "LIME", "LEMON", "ORANGE", "middle commit", "KIWI")]
    assert order == sorted(order)
    # Each message says where to find more: the commit it went into, by id.
    assert out.count('more in <span class="tsha">bbbbbbbb</span> →') == 3
    assert out.count('more in <span class="tsha">aaaaaaaa</span> →') == 1
    assert "followed up" in out and "≈ " in out  # the follow-up is labelled; the undated one approximate
    # Labelled with the committer, never "you": the log holds several people's work.
    assert out.count("alice-gh</b> asked") == 2 and out.count("alice-gh</b> followed up") == 1
    assert out.count("bob-gh</b> asked") == 1 and "you asked" not in out

    # Oldest first, the same rows run forwards: each message before the commit it went into.
    rev = _render_log([older, newer], tmp_path, setup='LOGTAB = "timeline"; state.sort = "oldest"; ')
    order = [rev.index(word) for word in ("KIWI", "middle commit", "ORANGE", "LEMON", "LIME", "fold commit")]
    assert order == sorted(order)

    commits = _render_log([newer, older], tmp_path, setup='LOGTAB = "commits"; ')
    assert "ORANGE" not in commits and "fold commit" in commits
    # The timeline is what a reader sees first; the plain commit list is the next tab.
    assert "ORANGE" in _render_log([newer, older], tmp_path)


def test_a_timeline_message_shows_the_agents_answer_without_opening_the_commit(tmp_path):
    # Each timeline message carries a "show answer" button that opens the agent's reply under
    # it, read from the trace the page already holds (the commit's own message, or a squashed
    # part's), so the reader need not open a possibly squashed commit to see it. A message
    # queued while the agent worked has no reply of its own between it and the next message:
    # it borrows the next reply, and both messages warn that the reply may not match exactly.
    from agitrack.commits import build_auto_fold_message
    from agitrack.metrics.web import log_page

    def body(trace):
        return build_agent_commit_message(
            latest_prompt=trace[0]["content"],
            trace=trace,
            backend="claude",
            backend_session_id="bs",
            agitrack_session_id="sid",
            model="opus",
            token_usage={"output": 3},
        )

    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "a.txt", 1)
    repo.commit(
        body(
            [
                {"role": "user", "content": "PLAIN question"},
                {"role": "agent", "content": "PLAIN answer with ## User quoted\n\n```\n## Agent fake\n```"},
            ]
        )
    )
    _write_lines(repo, "a.txt", 2)
    repo.commit(
        build_auto_fold_message(
            [
                body([{"role": "user", "content": "FIRST ask"}, {"role": "agent", "content": "FIRST reply"}]),
                body(
                    [
                        {"role": "user", "content": "SECOND ask"},
                        {"role": "user", "content": "QUEUED follow-up", "starts_turn": False},
                        {"role": "agent", "content": "SECOND reply"},
                    ]
                ),
            ]
        )
    )
    entries = log_page(build_dashboard(repo), view="timeline")["entries"]
    probe = (
        "const _r = renderLog; renderLog = () => { _r(); const out = {};"
        " for(const c of LOGPAGE.entries) for(const t of (c.turns || [])) t.prompts.forEach((p, k) =>"
        " { out[p] = traceAnswer(messageAtPath(c, t.path), t.sections[k]); });"
        " $('commitlog').innerHTML += '@@' + JSON.stringify(out); };"
    )
    drawn = _render_log(entries, tmp_path, setup='LOGTAB = "timeline"; ' + probe)
    answers = json.loads(drawn.split("@@", 1)[1])
    assert answers["FIRST ask"] == {"text": "FIRST reply", "before": 0, "after": 0}
    # One reply answers both of two messages sent back to back: each says how many others share it.
    assert answers["SECOND ask"] == {"text": "SECOND reply", "before": 0, "after": 1}
    assert answers["QUEUED follow-up"] == {"text": "SECOND reply", "before": 1, "after": 0}
    plain = answers["PLAIN question"]
    assert plain["text"].startswith("PLAIN answer") and "## Agent fake" in plain["text"]  # a quoted heading is no role
    assert drawn.count('class="tans"') == 4  # one button per message


def test_the_commit_renderer_draws_tables_lists_and_quotes(tmp_path):
    # The renderer behind an opened commit and "show answer" draws GitHub-style tables (column
    # alignment from the delimiter row, an escaped "|" inside a cell), joins a row an older
    # aGiTrack hard-wrapped, numbers a list from where it starts, keeps a wrapped list item in
    # its item, and draws a blockquote (the trace's notes) as one passage.
    source = "\n".join(
        [
            "| Run | Correct | Notes |",
            "|---|---:|:-:|",
            "| qs1 | 0.319 | first build session, no checker",
            "freeze yet |",
            r"| a \| b | 0.5 | `x` |",
            "",
            "3. three",
            "4. four wraps",
            "onto a second line",
            "",
            "> a quoted",
            "> note",
        ]
    )
    probe = (
        "const _r = renderLog; renderLog = () => { _r(); $('commitlog').innerHTML += '@@' + commitMd("
        + json.dumps(source)
        + "); };"
    )
    html = _render_log([], tmp_path, setup=probe).split("@@", 1)[1]
    assert '<table class="md-table"><thead><tr><th>Run</th><th style="text-align:right">Correct</th>' in html
    assert "<td>first build session, no checker freeze yet</td>" in html.replace(' style="text-align:center"', "")
    assert "<td>a | b</td>" in html
    assert '<ol start="3"><li>three</li><li>four wraps onto a second line</li></ol>' in html
    assert '<blockquote class="md-q">a quoted note</blockquote>' in html


def test_a_cut_off_filter_value_scrolls_on_hover_with_no_browser_tooltip(tmp_path):
    # A filter dropdown whose value is cut off slides the value across while hovered (a native
    # select cannot scroll its own text); the browser's grey title tooltip is not used. Built on
    # hover from the value shown then, so a value set from code never leaves it out of step.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    controls = html.split('<div class="controls">', 1)[1].split('<div class="advpanel"', 1)[0]
    assert "title=" not in "".join(part.split(">", 1)[0] for part in controls.split("<select")[1:])
    assert 'document.querySelectorAll(".controls .field select").forEach(hoverScrollSelect);' in html
    assert ".field select.selscrolling{color:transparent}" in html


def test_the_filter_bar_stays_below_notices_that_appear_later_and_names_the_repo(tmp_path):
    # The sticky filter bar sits just below the frozen notice strip. The strip's contents change
    # after load (the "reloaded" notice, the live update banner, the offline notice), and with
    # the offset measured only once, a second notice covered the bar: it is re-measured whenever
    # the strip changes size. The bar also names the repository it filters (display only).
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    assert "new ResizeObserver(restackControls).observe(strip)" in html
    controls = html.split('<div class="controls">', 1)[1].split('<span class="prompt">', 1)[0]
    assert '<span class="ctlrepo">repo <b>' in controls and "__REPO__" not in controls


def test_the_shared_sessions_panel_says_how_to_share_from_the_command_line(tmp_path):
    # The panel explains, every time and not only when empty, how to share: `agitrack share` on
    # the command line, or Ctrl-G in an interactive session.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    script = html.split("function renderShared(){", 1)[1].split("function sharedAge", 1)[0]
    assert "run <code>agitrack share</code>" in script and "<code>--overwrite-shared</code>" in script
    assert "Ctrl-G → session → Share this session" in script
    assert script.count("+ how") == 2  # shown when the list is empty AND under a list


def test_a_table_row_wrapped_right_after_a_pipe_is_joined_back(tmp_path):
    # An older aGiTrack hard-wrapped long table rows, and the wrap often fell right AFTER a cell's
    # pipe ("| a | b |" then "c |"): the row above ends in "|", so joining only rows that do not
    # was not enough, and the header was cut off from its table (seen live, a results table with
    # an ε column header). A non-row line ending in "|" continues the row above.
    source = "\n".join(
        [
            "| Build and setup | ε | Automation | Incorrect | Correct automation |",
            "Incorrect on hidden tasks |",
            "|---|---|---|---|---|---|",
            "| fb1, Jev, layer | 0 | 0.350 ± 0.044 | 0.075 | 0.325 | 0.200 |",
            "| fb1 | airline | frozen builder 1 (template v9, safety layer) | Jev |",
            "yes, with Jev and with Qwen |",
        ]
    )
    probe = (
        "const _r = renderLog; renderLog = () => { _r(); $('commitlog').innerHTML += '@@' + commitMd("
        + json.dumps(source)
        + "); };"
    )
    html = _render_log([], tmp_path, setup=probe).split("@@", 1)[1]
    assert html.count("<th>") == 6 and "<th>Incorrect on hidden tasks</th>" in html and "<th>ε</th>" in html
    assert "<td>yes, with Jev and with Qwen</td>" in html
    assert "mdp" not in html  # nothing of the table is left as loose text

    # The two other shapes the old wrap produced, all from the same real commit: a header split
    # right BEFORE a pipe (the continuation starts " | ", so it looked like a row of its own),
    # and a row whose LAST cell was split (its first line already counts every cell). Rows are
    # re-assembled by counting cells against the delimiter row, and only close on a pipe.
    source = "\n".join(
        [
            "| Build | Routed at ε0 because the checker couldn't confirm the decision",
            " | Correct automation, ε0 → ε1 |",
            "|---|---|---|",
            "| fb1 | 21 | 0.325 → 0.333 |",
            "| fb1 | retail | partly, stopped at your",
            "request |",
            "| qs1 | 50 | 0.150 → 0.325 |",
        ]
    )
    probe = (
        "const _r = renderLog; renderLog = () => { _r(); $('commitlog').innerHTML += '@@' + commitMd("
        + json.dumps(source)
        + "); };"
    )
    html = _render_log([], tmp_path, setup=probe).split("@@", 1)[1]
    assert html.count("<th>") == 3 and "the decision</th><th>Correct automation, ε0 → ε1</th>" in html
    assert "<td>partly, stopped at your request</td>" in html
    assert html.count("<tr>") == 4 and "mdp" not in html  # header + three rows, nothing loose


def test_the_branch_picker_sits_in_the_sticky_filter_bar(tmp_path):
    # The branch being viewed stays on screen while the page scrolls: its picker is the first
    # field of the sticky filter bar, not a select on the line under the title.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    controls = html.split('<div class="controls">', 1)[1].split('<div class="advpanel"', 1)[0]
    assert '<div class="field" id="branchfield"><label for="f-branch">branch</label><select id="f-branch"' in controls
    assert controls.index('id="f-branch"') < controls.index('id="f-author"')
    meta = html.split('<div class="meta">', 1)[1].split("</div>", 1)[0]
    assert "f-branch" not in meta


def test_show_answer_finds_the_reply_a_later_commit_holds(tmp_path):
    # A commit made while a turn is still running carries the question and the agent's early
    # words, then the "still running" note; the reply lands in the NEXT record (opening with the
    # "continued from the previous commit" note). An older aGiTrack instead repeated the question
    # in the later record. Either way the message's answer is attached from the later commit,
    # and the note is never shown as part of the user's message.
    from agitrack.commits.message import TRACE_NOTE_ROLE
    from agitrack.metrics.web import log_page

    def commit(n, trace, session="s1"):
        _write_lines(repo, "a.txt", n)
        repo.commit(
            build_agent_commit_message(
                latest_prompt="x",
                trace=trace,
                backend="claude",
                backend_session_id=session,
                agitrack_session_id="sid",
                model="opus",
                token_usage={"output": 1},
            )
        )

    running = "This turn was still running when this commit was made. The rest of it is recorded in a later commit."
    repo = GitRepo.init(tmp_path)
    commit(
        1,
        [
            {"role": "user", "content": "FIX the figure"},
            {"role": "agent", "content": "I'll fix it now."},
            {"role": TRACE_NOTE_ROLE, "content": running},
        ],
    )
    commit(
        2,
        [{"role": "user", "content": "unrelated, other conversation"}, {"role": "agent", "content": "nope"}],
        session="s2",
    )
    commit(
        3,
        [
            {
                "role": TRACE_NOTE_ROLE,
                "content": "Continued from the interaction recorded in the previous commit, which the agent made while this turn was still running.",
            },
            {"role": "agent", "content": "FIXED: the figure now shows both paths."},
        ],
    )
    commit(4, [{"role": "user", "content": "OLD style question"}, {"role": TRACE_NOTE_ROLE, "content": running}])
    commit(5, [{"role": "user", "content": "OLD style question"}, {"role": "agent", "content": "OLD style answer"}])

    entries = log_page(build_dashboard(repo), view="timeline", limit=50)["entries"]
    turns = {t["prompts"][0]: (e, t) for e in entries for t in e.get("turns", [])}
    fix_entry, fix = turns["FIX the figure"]
    assert fix["later"]["0"]["text"] == "FIXED: the figure now shows both paths."
    assert fix["later"]["0"]["short"] == next(e["short"] for e in entries if "FIXED" in e["message"])
    assert "still running" not in fix["prompts"][0]  # the note is not the user's words
    old = [t for e in entries for t in e.get("turns", []) if t["prompts"] == ["OLD style question"]]
    assert any(t.get("later", {}).get("0", {}).get("text") == "OLD style answer" for t in old)
    other = turns["unrelated, other conversation"][1]
    assert "later" not in other  # a complete reply of its own needs no search


def test_show_answer_goes_on_into_the_turn_a_background_task_woke_the_agent_for(tmp_path):
    # Seen live: the agent committed mid-turn, ended the turn's rest with "I'll report once CI
    # finishes", and gave its real final reply in the turn the finished CI watch woke it for. That
    # turn is its own record, opened by a background event rather than a message, so the answer
    # shown stopped at the promise. It goes on into that record now, up to the next message.
    from agitrack.commits.message import TRACE_EVENT_ROLE, TRACE_NOTE_ROLE
    from agitrack.metrics.web import log_page

    def commit(n, trace):
        _write_lines(repo, "a.txt", n)
        repo.commit(
            build_agent_commit_message(
                latest_prompt="x",
                trace=trace,
                backend="claude",
                backend_session_id="s1",
                agitrack_session_id="sid",
                model="opus",
                token_usage={"output": 1},
            )
        )

    running = "This turn was still running when this commit was made. The rest of it is recorded in a later commit."
    continued = "Continued from the interaction recorded in the previous commit, which the agent made while this turn was still running."
    repo = GitRepo.init(tmp_path)
    commit(
        1,
        [
            {"role": "user", "content": "SHIP the fix"},
            {"role": "agent", "content": "Running the check."},
            {"role": TRACE_NOTE_ROLE, "content": running},
        ],
    )
    commit(
        2,
        [
            {"role": TRACE_NOTE_ROLE, "content": continued},
            {"role": "agent", "content": "I'll report once CI finishes."},
        ],
    )
    commit(
        3,
        [
            {"role": TRACE_EVENT_ROLE, "content": "(background task completed)"},
            {"role": "agent", "content": "DONE: CI is green."},
        ],
    )
    commit(4, [{"role": "user", "content": "QUICK question"}, {"role": "agent", "content": "Short answer."}])
    commit(
        5,
        [
            {"role": TRACE_EVENT_ROLE, "content": "(background task completed)"},
            {"role": "agent", "content": "ALSO: the deploy finished."},
        ],
    )
    commit(6, [{"role": "user", "content": "LAST one"}, {"role": "agent", "content": "Final."}])

    entries = log_page(build_dashboard(repo), view="timeline", limit=50)["entries"]
    turns = {t["prompts"][0]: t for e in entries for t in e.get("turns", [])}
    ship = turns["SHIP the fix"]
    assert ship["later"]["0"]["text"] == "I'll report once CI finishes."
    assert [ev["text"] for ev in ship["after_event"]["0"]] == ["DONE: CI is green."]
    # A complete reply is followed into an event turn too; the next message ends the search.
    assert [ev["text"] for ev in turns["QUICK question"]["after_event"]["0"]] == ["ALSO: the deploy finished."]
    assert "after_event" not in turns["LAST one"]

    probe = (
        "const _r = renderLog; renderLog = () => { _r(); const out = {};"
        " LOGPAGE.entries.forEach((c, i) => (c.turns || []).forEach(t => t.prompts.forEach((p, k) => {"
        "   let box = null; const el = {querySelector: s => s === '.tanswer' ? null : {after: b => { box = b; }}};"
        "   toggleAnswer({dataset: {ans: String(i), path: (t.path || []).join('.'), sec: String(t.sections[k])},"
        "     closest: () => el, setAttribute: () => {}, textContent: ''});"
        "   out[p] = box ? box.innerHTML : null; })));"
        " $('commitlog').innerHTML += '@@' + JSON.stringify(out); };"
    )
    drawn = _render_log(entries, tmp_path, setup='LOGTAB = "timeline"; ' + probe)
    answers = json.loads(drawn.split("@@", 1)[1])
    box = answers["SHIP the fix"]
    assert "the rest of the reply" in box and "report once CI finishes" in box
    assert "woken by a background task" in box and "DONE: CI is green." in box
    assert "not recorded yet" not in box


def test_an_opened_answer_grows_with_the_page_and_has_no_scroll_bar_of_its_own(tmp_path):
    # Like an expanded commit, an opened answer is laid out in full in the page: no height cap
    # and no inner scroll bar, so every opened answer reads in the one page scroll.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    rule = next(line for line in html.splitlines() if line.startswith(".tprompt .tanswer{"))
    rule += next(line for line in html.split(rule, 1)[1].splitlines() if line.strip())
    assert "max-height" not in rule and "overflow:auto" not in rule


def test_a_new_commit_redraws_the_log_without_closing_what_the_reader_opened(tmp_path):
    # When new commits land the log is redrawn, and the redraw used to close every expanded
    # commit and opened answer. What is open is remembered by commit id (a new commit shifts
    # every row) and reopened, with the parts open inside a squash, a file diff that was showing,
    # long messages expanded with "show all", and the scroll position on the row being read.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    refresh = html.split("async function refresh(){", 1)[1].split("\n}\n", 1)[0]
    assert "const kept = captureLogState();" in refresh
    assert refresh.index("captureLogState()") < refresh.index("renderLog()") < refresh.index("restoreLogState(kept)")
    # The refresh behind a restored view keeps it too.
    assert "{ const kept = captureLogState(); renderLog(); restoreLogState(kept); }" in html
    restore = html.split("function restoreLogState(st){", 1)[1].split("\nasync function refresh", 1)[0]
    for reopened in (
        "toggleDetail(i)",
        "parts[k].open = true",
        "toggleDiff(i)",
        "toggleAnswer(btn)",
        'classList.remove("clamp")',
        "window.scrollBy",
    ):
        assert reopened in restore


def test_the_timeline_has_one_button_to_show_every_answer_on_the_page(tmp_path):
    # "show all answers" opens every answer on the timeline page at once; while any answer is open
    # it reads "hide all answers"; it lives in the log's actions row, on the timeline tab only.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    bar = html.split('<div class="logactions logpart">', 1)[1].split('id="pane-commits"', 1)[0]
    assert '<button class="allans" id="allanswers" type="button" hidden>show all answers</button>' in bar
    assert '$("allanswers").onclick = toggleAllAnswers;' in html
    # "hide all answers" while ANY answer is open (closing them all), "show all answers" only when
    # none is.
    assert 'all.textContent = anyOpen ? "hide all answers" : "show all answers";' in html
    assert 'all.hidden = LOGTAB !== "timeline"' in html


def test_the_log_header_puts_search_and_sort_above_the_log_wide_actions(tmp_path):
    # Top to bottom: the tabs, then the commit search with the sort beside it, then the log-wide
    # actions (export, show all answers) on their own row just above the entries. The sort used
    # to share the tabs' row with the actions while the search sat alone below it.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    header = html.split('<div class="panebar logpart">', 1)[1].split('id="pane-commits"', 1)[0]
    tabs_row = header.split('<div class="panehead', 1)[0]
    search_row = header.split('id="head-commits">', 1)[1].split('<div class="panehead', 1)[0]
    actions_row = header.split('<div class="logactions logpart">', 1)[1]
    assert 'data-tab="timeline"' in tabs_row
    for control in ('id="f-text"', 'id="f-sort"'):
        assert control in search_row and control not in tabs_row + actions_row
    for action in ('id="exportlog"', 'id="allanswers"'):
        assert action in actions_row and action not in tabs_row + search_row
    assert header.index('id="f-sort"') < header.index('id="exportlog"')


def _two_people_merged(repo_dir) -> dict[str, str]:
    """Alice and Bob each drive an agent on their own branch at the same time; both branches
    are merged into main with merge commits. Bob's second commit folds two turns. Returns the
    commit ids, so a test can check every message points at the commit it went into."""
    import os
    import subprocess

    def git(*args, who=None, at=None):
        env = dict(os.environ)
        if who:
            env.update(
                GIT_AUTHOR_NAME=who,
                GIT_AUTHOR_EMAIL=f"{who}@example.com",
                GIT_COMMITTER_NAME=who,
                GIT_COMMITTER_EMAIL=f"{who}@example.com",
            )
        if at:
            env.update(GIT_AUTHOR_DATE=at, GIT_COMMITTER_DATE=at)
        return subprocess.run(
            ["git", "-C", str(repo_dir), *args], check=True, capture_output=True, text=True, env=env
        ).stdout.strip()

    def turn(subject, prompts, started):
        asked = "".join(f"## User\n\n{p}\n\n" for p in prompts)
        return (
            f"<aGiTrack> {subject}\n\n# Interaction Trace\n\n{asked}## Agent\n\ndone\n\n"
            f"# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nagent_started_at: {started}\n"
            "tokens_since_last_commit_output: 10\n"
        )

    def commit(who, at, path, message):
        with open(os.path.join(repo_dir, path), "a") as f:
            f.write(f"{who} {at}\n")
        git("add", path)
        git("commit", "-q", "--cleanup=whitespace", "-m", message, who=who, at=at)
        return git("rev-parse", "HEAD")

    subprocess.run(["git", "init", "-q", "-b", "main", str(repo_dir)], check=True)
    commit("carol", "2026-10-19T09:00:00Z", "README.md", "initial commit")
    ids = {}
    git("checkout", "-q", "-b", "alice-work")
    ids["A1"] = commit("alice", "2026-10-19T10:05:00Z", "a.txt", turn("alice one", ["ALICE-1"], "2026-10-19T10:00:00Z"))
    git("checkout", "-q", "main")
    git("checkout", "-q", "-b", "bob-work")
    ids["B1"] = commit("bob", "2026-10-19T10:12:00Z", "b.txt", turn("bob one", ["BOB-1"], "2026-10-19T10:10:00Z"))
    git("checkout", "-q", "alice-work")
    ids["A2"] = commit(
        "alice", "2026-10-19T10:25:00Z", "a.txt", turn("alice two", ["ALICE-2", "ALICE-2b"], "2026-10-19T10:20:00Z")
    )
    git("checkout", "-q", "bob-work")
    fold = (
        "bob fold\n\n# aGiTrack Metadata\ncommit_type: user\nagitrack_session_id: s\n\n"
        + turn("bob two", ["BOB-2"], "2026-10-19T10:15:00Z")
        + "\n"
        + turn("bob three", ["BOB-3"], "2026-10-19T10:30:00Z")
    )
    ids["B2"] = commit("bob", "2026-10-19T10:35:00Z", "b.txt", fold)
    git("checkout", "-q", "main")
    git("merge", "-q", "--no-ff", "-m", "Merge alice-work", "alice-work", who="carol", at="2026-10-19T10:40:00Z")
    git("merge", "-q", "--no-ff", "-m", "Merge bob-work", "bob-work", who="carol", at="2026-10-19T10:45:00Z")
    return ids


def test_the_timeline_of_two_people_working_at_once_on_merged_branches(tmp_path):
    # Two people talk to their own agents at the same time, commit separately on their own
    # branches, and both branches are merged. Every message is shown once, labelled with the
    # person whose commit it went into, listed with that commit (each message keeps the time it
    # was asked), pointing at that commit and, for a fold, at the right part. The merges carry
    # no messages of their own, so nothing appears twice. Also checked in headless Chrome on
    # the same repository: all six links opened the right commit or part and marked the
    # message, and filtering to one committer left only that person's messages.
    import json as _json

    from agitrack.metrics.server import RepoScope

    repo_dir = tmp_path / "team"
    ids = _two_people_merged(repo_dir)
    entries = _json.loads(RepoScope(GitRepo.discover(repo_dir)).get("/log", {}).body)["entries"]
    by_sha = {e["sha"]: e for e in entries}

    asked = {
        (e["sha"], e["author"], prompt, tuple(t["path"]), section)
        for e in entries
        for t in e.get("turns", [])
        for prompt, section in zip(t["prompts"], t["sections"])
    }
    assert asked == {
        (ids["A1"], "alice", "ALICE-1", (), 0),
        (ids["B1"], "bob", "BOB-1", (), 0),
        (ids["A2"], "alice", "ALICE-2", (), 0),
        (ids["A2"], "alice", "ALICE-2b", (), 1),
        (ids["B2"], "bob", "BOB-2", (1,), 0),  # the fold's older part is listed second
        (ids["B2"], "bob", "BOB-3", (0,), 0),
    }
    assert [e["subject"] for e in entries if e["subject"].startswith("Merge")] == ["Merge bob-work", "Merge alice-work"]
    assert all(not e.get("turns") for e in entries if e["subject"].startswith("Merge"))
    assert by_sha[ids["B2"]]["parts"][1]["subject"] == "<aGiTrack> bob two"

    out = _render_log(entries, tmp_path, setup='LOGTAB = "timeline"; ')
    # Newest first, each person's messages right under the commit they went into, never under
    # the other person's commit made in between.
    rows = re.findall(r'<div class="(?:entry[^"]*" data-i="(\d+)"|tprompt[^"]*" data-c="(\d+)")', out)
    under = None
    for commit, message in rows:
        if commit:
            under = commit
        else:
            assert message == under
    assert len([m for _c, m in rows if m]) == 6
    assert out.count("bob</b> asked") == 3 and out.count("alice</b> asked") == 2
    assert out.count("alice</b> followed up") == 1
    assert out.count(f'<span class="tsha">{by_sha[ids["B2"]]["short"]}</span>') == 2
    assert out.count(f'<span class="tsha">{by_sha[ids["A2"]]["short"]}</span>') == 2


def test_a_timeline_message_sits_on_the_rail_beside_the_commits_not_under_one(tmp_path):
    # Indented under the commit drawn above it, a message read as part of that commit, when it
    # belongs to whichever commit its link names (often a different one). It is an item on the
    # rail of its own: no indent, its own marker where a commit has a dot (also at phone width),
    # the same divider, and a link that never breaks between the arrow and the commit id.
    from agitrack.metrics.web import shell_html

    html = shell_html(_seeded(tmp_path))
    rule = next(line for line in html.splitlines() if line.startswith(".tprompt{"))
    assert "margin" not in rule and "border-left" not in rule
    assert "border-bottom:1px dashed var(--line)" in rule
    assert '.tprompt::before{content:"";position:absolute;left:-30px;' in html
    assert ".entry::before,.tprompt::before{left:-17.5px}" in html
    assert ".tprompt .tgo{margin-left:auto;white-space:nowrap;" in html


def test_the_timeline_and_commit_list_can_run_oldest_first(tmp_path):
    # `sort=oldest` runs the log forwards in time: the commit list oldest first, and the timeline
    # with each message BEFORE the commit it went into (asked, then committed), messages in the
    # order they were sent. Paging still counts rows.
    import json as _json

    from agitrack.metrics.server import RepoScope
    from agitrack.metrics.web import LOG_SORTS, shell_html

    repo = GitRepo.init(tmp_path)
    for i, asked in enumerate([0, 3, 1]):  # oldest first
        _write_lines(repo, "x.txt", i + 1)
        users = "".join(f"## User\n\nC{i}-{k}\n\n" for k in range(asked))
        repo.commit(
            f"<aGiTrack> c{i}\n\n# Interaction Trace\n\n{users}## Agent\n\nok\n\n# aGiTrack Metadata\ncommit_type: agent\n"
        )
    scope = RepoScope(repo)

    def log(**query):
        return _json.loads(scope.get("/log", {k: [str(v)] for k, v in query.items()}).body)

    def rows(page):
        return [
            page["entries"][i]["subject"].removeprefix("<aGiTrack> ")
            if seq == 0
            else page["entries"][i]["turns"][0]["prompts"][seq - 1]
            for i, seq in page["items"]
        ]

    first = log(view="timeline", sort="oldest", limit=5)
    assert first["total"] == 8
    assert rows(first)[1:] == ["c0", "C1-0", "C1-1", "C1-2"]  # after the seed commit GitRepo.init makes
    assert rows(log(view="timeline", sort="oldest", limit=5, offset=5)) == ["c1", "C2-0", "c2"]
    commits = log(sort="oldest", limit=10)["entries"]
    assert [e["subject"] for e in commits][1:] == ["<aGiTrack> c0", "<aGiTrack> c1", "<aGiTrack> c2"]
    assert "oldest" in LOG_SORTS  # the static export ships it like every other sort
    assert '<option value="oldest">oldest first</option>' in shell_html(_seeded(tmp_path / "s"))


def test_the_timeline_pages_by_rows_and_follows_a_rewrite(tmp_path):
    # A timeline page holds exactly `limit` rows, a commit and each message counting as one row
    # whichever it is, and a commit's messages run on to the next page when they do not fit.
    # Reported on a real repository: pages ended at a COMMIT boundary, so a first page whose second
    # commit carried many messages showed only a handful of rows. The payload lists the page's rows
    # in order (`items`) and every commit they belong to (`entries`, each saying where its own row
    # is); `total` counts rows. A rewritten commit has a new id, so the cached message times can
    # never answer for it: the same live scope re-pages after the rewrite by itself.
    import json as _json
    import subprocess

    from agitrack.metrics.server import RepoScope

    repo = GitRepo.init(tmp_path)
    for i, asked in enumerate([0, 3, 1, 0, 0, 0, 6, 1]):  # oldest first
        _write_lines(repo, "x.txt", i + 1)
        users = "".join(f"## User\n\nC{i}-{k}\n\n" for k in range(asked))
        repo.commit(
            f"<aGiTrack> c{i}\n\n# Interaction Trace\n\n{users}## Agent\n\nok\n\n# aGiTrack Metadata\ncommit_type: agent\n"
        )
    scope = RepoScope(repo)

    def log(**query):
        return _json.loads(scope.get("/log", {k: [str(v)] for k, v in query.items()}).body)

    def rows(page):
        out = []
        for i, seq in page["items"]:
            entry = page["entries"][i]
            out.append(
                entry["subject"].removeprefix("<aGiTrack> ") if seq == 0 else entry["turns"][0]["prompts"][seq - 1]
            )
        return out

    # Nine commits (the eight above and the seed GitRepo.init makes) and eleven messages, newest
    # first, each commit followed by its own messages newest first.
    first = log(view="timeline", limit=5)
    assert first["total"] == 20 and first["commits"] == 9
    assert rows(first) == ["c7", "C7-0", "c6", "C6-5", "C6-4"]
    second = log(view="timeline", limit=5, offset=7)  # an offset inside a page opens that page
    assert second["offset"] == 5
    assert rows(second) == ["C6-3", "C6-2", "C6-1", "C6-0", "c5"]
    # c6's row is on the first page and only its messages are here; it says where its row is.
    c6 = next(e for e in second["entries"] if e["subject"] == "<aGiTrack> c6")
    assert c6["row"] == 2 and c6["index"] == 1
    # The page holding a commit's own row, as switching from the commit list asks for it.
    assert rows(log(view="timeline", limit=5, at=5)) == ["c4", "c3", "c2", "C2-0", "c1"]
    last = log(view="timeline", limit=5, offset=15)
    assert len(last["items"]) == 5 and rows(last) == ["C1-2", "C1-1", "C1-0", "c0", last["entries"][-1]["subject"]]
    assert "items" not in log(limit=3) and len(log(limit=3)["entries"]) == 3  # commit list

    # Rewrite the newest commit so it carries four messages: the first page is that commit alone.
    message = subprocess.run(
        ["git", "-C", str(repo.repo), "log", "-1", "--format=%B"], check=True, capture_output=True, text=True
    ).stdout.replace("## Agent", "## User\n\nmore\n\n## User\n\nmore\n\n## User\n\nmore\n\n## Agent")
    subprocess.run(
        ["git", "-C", str(repo.repo), "commit", "-q", "--amend", "--cleanup=whitespace", "-m", message], check=True
    )
    rewritten = log(view="timeline", limit=5)
    assert rewritten["total"] == 23
    assert rows(rewritten) == ["c7", "more", "more", "more", "C7-0"]
    assert (
        rewritten["entries"][0]["sha"]
        == subprocess.run(
            ["git", "-C", str(repo.repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
    )


def test_a_timeline_link_names_the_part_and_the_message_it_opens(tmp_path):
    # "more in <sha> →" opens the commit at the message: the squashed part it is in (a path of display
    # indices, nested parts joined by ".") and which "## User" of that part's trace it is. The
    # page script follows them (showMessageInCommit / markUserSection); checked in headless
    # Chrome on this repository's own history: all 65 links on the first page, at 390px and
    # 1280px, opened the right part and marked exactly that message, and a nested squash too.
    entry = {
        "sha": "c" * 40,
        "short": "cccccccc",
        "author": "alice-gh",
        "subject": "a squash",
        "kind": "agent",
        "ts": 3000,
        "tokens": {},
        "turns": [
            {"at": 1000, "prompts": ["PEAR"], "path": [0, 1], "sections": [2]},
            {"at": 2000, "prompts": ["PLUM"], "path": [], "sections": [0]},
        ],
    }
    out = _render_log([entry], tmp_path, setup='LOGTAB = "timeline"; ')
    assert 'data-go="0" data-path="0.1" data-sec="2"' in out
    assert 'data-go="0" data-path="" data-sec="0"' in out


def test_a_failed_login_crawl_keeps_what_an_earlier_one_learned(monkeypatch, tmp_path):
    # A person is labelled "login (Name)" only while their login is known. A crawl that timed out
    # or ran offline used to replace a good map with an empty one, flipping everyone back to their
    # bare git name for the next five minutes.
    from agitrack.metrics import github

    repo = GitRepo.init(tmp_path)
    github._reset_cache_for_tests()
    monkeypatch.setattr(github.shutil, "which", lambda _name: "/usr/bin/gh")

    class _Ok:
        returncode = 0
        stdout = "sha1\toctocat\n"

    class _Failed:
        returncode = 1
        stdout = ""

    answers = [_Ok(), _Failed()]
    monkeypatch.setattr(github.subprocess, "run", lambda *a, **k: answers.pop(0))

    assert github.resolve_logins(repo) == {"sha1": "octocat"}
    assert github.resolve_logins(repo, refresh=True) == {"sha1": "octocat"}


def test_logins_learned_once_are_known_again_after_a_restart(monkeypatch, tmp_path):
    # Held in memory alone, the map was empty after every dashboard start until the crawl landed,
    # so the first view after a restart showed bare git names. It is kept on disk.
    from agitrack.metrics import github

    repo = GitRepo.init(tmp_path)
    github._reset_cache_for_tests()
    monkeypatch.setattr(github.shutil, "which", lambda _name: "/usr/bin/gh")

    class _Ok:
        returncode = 0
        stdout = "sha1\toctocat\n"

    monkeypatch.setattr(github.subprocess, "run", lambda *a, **k: _Ok())
    github.resolve_logins(repo)

    github._reset_cache_for_tests()  # a new process: nothing in memory
    monkeypatch.setattr(github.subprocess, "run", lambda *a, **k: None)  # the crawl has not landed
    monkeypatch.setattr(github.threading.Thread, "start", lambda self: None)
    assert github.cached_logins(repo) == {"sha1": "octocat"}


def test_a_login_known_only_by_id_is_labelled_like_the_tracked_log():
    # The backtrace knows a shared session's author only by GitHub id; it must name them the way
    # the tracked log does, "login (Name)", not by the bare id.
    from agitrack.metrics.collect import login_labels

    history = [
        CommitStat(sha="a", author="Mona Lisa", email="mona@example.com", subject="", kind="user"),
        CommitStat(sha="b", author="t", email="t@t", subject="", kind="user"),
    ]
    assert login_labels(history, {"a": "OctoCat"}) == {"octocat": "octocat (Mona)"}


def _people_taking_turns_on_main(repo_dir) -> None:
    """Alice, Bob and Carol talk to their agents at the same time and commit straight onto main,
    each asking BEFORE someone else's commit lands; Bob's fold carries a turn asked before every
    other commit here. Then two branches worked on at once are merged."""
    import os
    import subprocess

    def git(*args, who=None, at=None):
        env = dict(os.environ)
        if who:
            env.update(
                GIT_AUTHOR_NAME=who,
                GIT_AUTHOR_EMAIL=f"{who}@example.com",
                GIT_COMMITTER_NAME=who,
                GIT_COMMITTER_EMAIL=f"{who}@example.com",
            )
        if at:
            env.update(GIT_AUTHOR_DATE=at, GIT_COMMITTER_DATE=at)
        subprocess.run(["git", "-C", str(repo_dir), *args], check=True, capture_output=True, env=env)

    def turn(subject, prompts, started):
        asked = "".join(f"## User\n\n{p}\n\n" for p in prompts)
        return (
            f"<aGiTrack> {subject}\n\n# Interaction Trace\n\n{asked}## Agent\n\ndone\n\n"
            f"# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nagent_started_at: {started}\n"
            "tokens_since_last_commit_output: 10\n"
        )

    def commit(who, at, message):
        with open(os.path.join(repo_dir, f"{who}.txt"), "a") as f:
            f.write(at + "\n")
        git("add", "-A")
        git("commit", "-q", "--cleanup=whitespace", "-m", message, who=who, at=at)

    d = "2026-10-19T"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo_dir)], check=True)
    commit("carol", d + "09:00:00Z", "initial commit")
    commit("alice", d + "10:05:00Z", turn("alice a", ["ALICE-1"], d + "10:00:00Z"))
    commit("bob", d + "10:08:00Z", turn("bob b", ["BOB-1"], d + "10:02:00Z"))
    commit("carol", d + "10:12:00Z", turn("carol c", ["CAROL-1"], d + "10:06:00Z"))
    commit("alice", d + "10:15:00Z", turn("alice a2", ["ALICE-2", "ALICE-2 again"], d + "10:09:00Z"))
    fold = (
        "bob fold\n\n# aGiTrack Metadata\ncommit_type: user\nagitrack_session_id: s\n\n"
        + turn("bob two", ["BOB-2"], d + "10:01:00Z")
        + "\n"
        + turn("bob three", ["BOB-3"], d + "10:13:00Z")
    )
    commit("bob", d + "10:20:00Z", fold)
    commit("carol", d + "10:22:00Z", turn("carol c2", ["CAROL-2"], d + "10:16:00Z"))
    git("checkout", "-q", "-b", "alice-work")
    commit("alice", d + "10:35:00Z", turn("alice branch", ["ALICE-3"], d + "10:25:00Z"))
    git("checkout", "-q", "main")
    git("checkout", "-q", "-b", "bob-work")
    commit("bob", d + "10:30:00Z", turn("bob branch", ["BOB-4"], d + "10:27:00Z"))
    git("checkout", "-q", "main")
    git("merge", "-q", "--no-ff", "-m", "Merge alice-work", "alice-work", who="carol", at=d + "10:40:00Z")
    git("merge", "-q", "--no-ff", "-m", "Merge bob-work", "bob-work", who="carol", at=d + "10:45:00Z")


def test_a_timeline_message_sits_with_its_own_commit_when_others_commit_in_between(tmp_path):
    # With several people committing at once, someone else's commit is often made between a
    # message being sent and the commit it went into. Placed at the moment it was sent, the
    # message then read as the reason for that other commit. Every message sits with the commit
    # that included it (right below it, newest first), and pointing at it lights exactly that
    # commit and its other messages, as one block.
    import json as _json
    import subprocess

    from agitrack.metrics.server import RepoScope

    repo_dir = tmp_path / "team"
    _people_taking_turns_on_main(repo_dir)
    payload = _json.loads(RepoScope(GitRepo.discover(repo_dir)).get("/log", {"view": ["timeline"]}).body)
    entries = payload["entries"]
    html = _render_log(entries, tmp_path, setup="LOGTAB = 'timeline'; ", items=payload["items"])

    rail = re.findall(r'<div class="(entry[^"]*|tprompt[^"]*)" data-(i|c)="(\d+)"', html)
    assert rail, html[:500]
    messages = [m.group(1).strip() for m in re.finditer(r'<div class="tbody md">(.*?)</div>', html, re.S)]
    messages = [re.sub(r"<[^>]+>", "", m).strip() for m in messages]
    assert len(messages) == sum(1 for _cls, kind, _n in rail if kind == "c") == 10

    message_at = iter(messages)
    current = None
    for _cls, kind, n in rail:
        if kind == "i":
            current = n
            continue
        text = next(message_at)
        body = subprocess.run(
            ["git", "-C", str(repo_dir), "log", "-1", "--format=%B", entries[int(n)]["sha"]],
            capture_output=True,
            text=True,
        ).stdout
        assert f"## User\n\n{text}\n" in body, (text, entries[int(n)]["subject"])
        assert n == current, (text, "is not under its own commit")
        lit = [p for p, (_c, _k, m) in enumerate(rail) if m == n]
        assert all(b - a == 1 for a, b in zip(lit, lit[1:]))  # one block

    # The same order without the server's row list (the page's own fallback).
    assert re.findall(r'data-(?:i|c)="(\d+)"', _render_log(entries, tmp_path, setup="LOGTAB = 'timeline'; ")) == [
        n for _c, _k, n in rail
    ]

    # The page's hover handler keys on the commit a message is shown with.
    page = render_html(_demo_repo(tmp_path / "demo"))
    assert """'#commitlog .entry[data-i="'+i+'"], #commitlog .tprompt[data-own="'+i+'"]'""" in page


def _trace_commit(repo, n, trace, session="s1", backend="codex"):
    _write_lines(repo, "a.txt", n)
    repo.commit(
        build_agent_commit_message(
            latest_prompt="x",
            trace=trace,
            backend=backend,
            backend_session_id=session,
            agitrack_session_id="sid",
            model="m",
            token_usage={"output": 1},
        )
    )


_STILL_RUNNING = "This turn was still running when this commit was made. The rest of it is recorded in a later commit."
_CONTINUED = (
    "Continued from the interaction recorded in the previous commit, which the agent made while this turn"
    " was still running."
)


def test_a_followup_sent_while_the_agent_worked_is_shown_with_the_commit_that_answers_it(tmp_path):
    # The agent commits its own work mid-turn (here a price refresh) after the user has sent a
    # follow-up about something else; that commit carries every message sent so far. The
    # follow-up is answered in the record of the turn's rest, so the timeline lists it with that
    # commit: under the mid-turn commit it read as the reason for a commit about something else
    # (seen live). The turn's own prompt stays with the mid-turn commit, which is work on it.
    from agitrack.commits.message import TRACE_NOTE_ROLE
    from agitrack.metrics.web import log_page

    repo = GitRepo.init(tmp_path)
    _trace_commit(
        repo,
        1,
        [
            {"role": "user", "content": "UPDATE the price list"},
            {"role": "user", "content": "ALSO no separate scrolling", "starts_turn": False},
            {"role": "agent", "content": "I'll refresh the prices first."},
            {"role": TRACE_NOTE_ROLE, "content": _STILL_RUNNING},
        ],
    )
    _trace_commit(
        repo, 2, [{"role": "user", "content": "OTHER talk"}, {"role": "agent", "content": "ok"}], session="s2"
    )
    _trace_commit(
        repo,
        3,
        [
            {"role": TRACE_NOTE_ROLE, "content": _CONTINUED},
            {"role": "user", "content": "AND one more", "starts_turn": False},
            {"role": "agent", "content": "DONE: prices refreshed and answers grow with the page."},
        ],
    )
    page = log_page(build_dashboard(repo), view="timeline", limit=50)
    entries = page["entries"]
    first = next(e for e in entries if "UPDATE the price list" in e["message"])
    last = next(e for e in entries if "DONE:" in e["message"])
    turn = first["turns"][0]
    assert turn["prompts"] == ["UPDATE the price list", "ALSO no separate scrolling"]
    assert turn["owner"] == {"1": entries.index(last)}  # the follow-up, not the prompt
    # Both are answered from the record of the turn's rest.
    assert turn["later"]["0"]["text"].startswith("DONE:") and turn["later"]["1"]["text"].startswith("DONE:")

    # Rows: each commit, then the messages shown with it.
    def label(row):
        index, seq = row
        entry = entries[index]
        if seq == 0:
            return entry["short"]
        return [p for t in entry["turns"] for p in t["prompts"]][seq - 1].split()[0]

    shown = [label((i, seq)) for i, seq in page["items"]]
    middle = next(e for e in entries if "OTHER talk" in e["message"])
    assert shown[:-1] == [last["short"], "AND", "ALSO", middle["short"], "OTHER", first["short"], "UPDATE"]

    out = _render_log(entries, tmp_path, setup="LOGTAB = 'timeline'; ", items=page["items"])
    assert out.count(f'answered in <span class="tsha">{last["short"]}</span> →') == 1


def test_show_answer_says_when_the_rest_of_a_reply_is_not_recorded_yet(tmp_path):
    # A commit made mid-turn, with nothing recording the turn's rest yet: the reply it holds is
    # only what the agent had said by then, and the answer box says so.
    from agitrack.commits.message import TRACE_NOTE_ROLE
    from agitrack.metrics.web import log_page, shell_html

    repo = GitRepo.init(tmp_path)
    _trace_commit(
        repo,
        1,
        [
            {"role": "user", "content": "FIX it"},
            {"role": "user", "content": "QUICKLY", "starts_turn": False},
            {"role": "agent", "content": "I'll fix it now."},
            {"role": TRACE_NOTE_ROLE, "content": _STILL_RUNNING},
        ],
    )
    turn = log_page(build_dashboard(repo), view="timeline")["entries"][0]["turns"][0]
    assert turn["unfinished"] == [0, 1] and "later" not in turn and "owner" not in turn
    html = shell_html(_seeded(tmp_path / "s"))
    assert "the rest of its reply is not recorded yet" in html and "had said so far" in html


def test_show_answer_finds_the_rest_of_a_reply_an_older_version_cut_short(tmp_path):
    # An older aGiTrack wrote no "still running" note: a commit made mid-turn carries the agent's
    # early words ("I'll revise Figure 2") as if they were the reply, and the record of the rest
    # repeats the message with the real reply. The later reply is attached even though the
    # message's own record looks complete; a message answered once is left alone.
    from agitrack.metrics.web import log_page

    repo = GitRepo.init(tmp_path)
    _trace_commit(
        repo, 1, [{"role": "user", "content": "REVISE figure 2"}, {"role": "agent", "content": "I'll revise it."}]
    )
    _trace_commit(repo, 2, [{"role": "user", "content": "SEPARATE question"}, {"role": "agent", "content": "answer"}])
    _trace_commit(
        repo,
        3,
        [{"role": "user", "content": "REVISE figure 2"}, {"role": "agent", "content": "Figure 2 now shows both."}],
    )
    entries = log_page(build_dashboard(repo), view="timeline")["entries"]
    turns = {t["prompts"][0]: t for e in entries for t in e.get("turns", [])}
    assert turns["REVISE figure 2"]["later"]["0"]["text"] == "Figure 2 now shows both."
    assert "later" not in turns["SEPARATE question"] and "unfinished" not in turns["SEPARATE question"]


def test_a_commit_holding_two_backends_turns_names_which_agent_asked_and_answered(tmp_path, monkeypatch):
    # Claude and Codex worked alternately on one repository: Claude's own commit folded a Codex
    # turn whose edits were still uncommitted, so the commit row shows Claude's subject and model
    # above a Codex message (seen live). Each message now names its backend, and its answer says
    # which agent replied. The Codex turn ended on a usage limit before any final reply, which an
    # older aGiTrack did not record: its early words ("I'll revise Figure 2") read as the whole
    # reply. The local rollout says why it stopped, and the answer box says so.
    from agitrack.metrics.web import log_page
    from datetime import datetime

    from agitrack.transcripts import codex

    started = "2026-11-20T23:34:00Z"
    epoch = int(datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp())
    monkeypatch.setattr(
        codex, "turn_errors", lambda session: {epoch: "You have hit your usage limit."} if session == "cx" else {}
    )

    repo = GitRepo.init(tmp_path)
    _write_lines(repo, "a.txt", 3)
    repo.commit(
        "Claude's work\n\n"
        "* claude part\n\n# Interaction Trace\n\n## User\n\nCLAUDE question\n\n## Agent\n\nCLAUDE answer\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: claude\nmodel: opus\nbackend_session_id: cl\n"
        "agent_started_at: 2026-11-20T23:40:00Z\ntokens_since_last_commit_output: 10\n\n"
        "* codex part\n\n# Interaction Trace\n\n## User\n\nCODEX question\n\n## Agent\n\nI'll revise Figure 2.\n\n"
        "# aGiTrack Metadata\ncommit_type: agent\nbackend: codex\nmodel: gpt\nbackend_session_id: cx\n"
        f"agent_started_at: {started}\ntokens_since_last_commit_output: 5\n"
    )
    entries = log_page(build_dashboard(repo), view="timeline")["entries"]
    turns = {t["prompts"][0]: t for t in entries[0]["turns"]}
    assert turns["CODEX question"]["ended"] == {"0": "You have hit your usage limit."}
    assert "ended" not in turns["CLAUDE question"]

    probe = (
        "const _r = renderLog; renderLog = () => { _r(); const out = {};"
        " LOGPAGE.entries.forEach((c, i) => (c.turns || []).forEach(t => t.prompts.forEach((p, k) => {"
        "   let box = null; const el = {querySelector: s => s === '.tanswer' ? null : {after: b => { box = b; }}};"
        "   toggleAnswer({dataset: {ans: String(i), path: (t.path || []).join('.'), sec: String(t.sections[k])},"
        "     closest: () => el, setAttribute: () => {}, textContent: ''});"
        "   out[p] = box ? box.innerHTML : null; })));"
        " $('commitlog').innerHTML += '@@' + JSON.stringify(out); };"
    )
    drawn = _render_log(entries, tmp_path, setup='LOGTAB = "timeline"; ' + probe)
    page, answers = drawn.split("@@", 1)
    answers = json.loads(answers)
    assert ">codex · gpt</span>" in page and ">claude · opus</span>" in page
    assert "claude replied" in answers["CLAUDE question"] and "CLAUDE answer" in answers["CLAUDE question"]
    codex_box = answers["CODEX question"]
    assert "codex had said so far" in codex_box and "the turn ended without a final reply" in codex_box
    assert "codex reported: You have hit your usage limit." in codex_box


def test_codex_turn_errors_reads_a_turn_ended_before_any_final_reply(tmp_path, monkeypatch):
    from datetime import datetime

    from agitrack.transcripts import codex

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    session = "01a1f96b-eb01-7db3-a4d2-1e1c650959fd"
    folder = tmp_path / "sessions" / "2026" / "11" / "20"
    folder.mkdir(parents=True)
    rows = [
        {"timestamp": "2026-11-20T23:28:16.519Z", "type": "event_msg", "payload": {"type": "task_started"}},
        {
            "timestamp": "2026-11-20T23:32:18.657Z",
            "type": "event_msg",
            "payload": {"type": "task_complete", "last_agent_message": "Figure 2 now shows it."},
        },
        {"timestamp": "2026-11-20T23:34:00.327Z", "type": "event_msg", "payload": {"type": "task_started"}},
        {
            "timestamp": "2026-11-20T23:36:34.776Z",
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "last_agent_message": None,
                "error": {"message": "You have hit your usage limit.", "codex_error_info": "usage_limit_exceeded"},
            },
        },
    ]
    path = folder / f"rollout-2026-11-20T14-46-01-{session}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    at = int(datetime.fromisoformat("2026-11-20T23:34:00+00:00").timestamp())
    assert codex.turn_errors(session) == {at: "You have hit your usage limit."}
    assert codex.turn_errors("missing") == {}
