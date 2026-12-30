# User-flow test matrix

The authoritative, auditable index of aGiTrack's user-interaction flows and the tests that cover
them. It exists so completeness is **verifiable** instead of assumed: every interactive sequence a
user can drive is listed here with the test(s) that exercise it, so a reviewer can confirm at a
glance that nothing is untested.

**Rule (enforced by AGENTS.md): any change that adds or alters a user flow MUST add/extend the
covering test AND update this matrix in the same change.** A new menu action, prompt, decision
branch, or exit/copy/commit/switch behavior is not "done" until it appears here with a test.

Conventions:
- **real-git** = the test runs against a real temporary git repo (catches real `git` failures, e.g.
  the Windows cp1252 commit-encoding bug). **mock** = the git layer is stubbed (faster, but cannot
  catch real-git bugs — prefer real-git for anything touching commit/merge/worktree).
- Tests live in `tests/`. Names are unique across the suite; grep for them.
- All rows run on **every OS** unless marked *(posix-only)* with a reason.

---

## 1. Startup & session restore
| Sequence | Test(s) | Kind |
|---|---|---|
| First run, no global backend → select/install backend | `test_select_default_backend_*` | mock |
| Resume last session by stored name (no prompt) | `test_startup_name_keeps_stored_name_without_prompting` | real-git |
| Unnamed session → prompt and record name | `test_startup_name_prompts_when_unnamed_and_records_it` | real-git |
| Default session name is a word, not `session-1` | `test_startup_default_name_is_a_word_not_session_1` | real-git |
| Recorded conversation is empty → drop it, start fresh | `test_baseline_drops_session_with_no_conversation` | mock |
| Resume stages transcript into the launch dir | `test_stage_backend_resume_retargets_cwd_to_launch_dir` | real-git |
| Dormant/stale worktree reconciliation | `test_reconcile_flags_conflicting_stale_worktree`, `test_recovery.py::*` | real-git |
| **A plain RESTART recovers what `--recover` does.** Startup only integrated work that was already COMMITTED, so after a SIGKILL the same crash left the finished turn committed+merged if the user ran `agitrack --recover` (what the editor extension does) and uncommitted behind "⚠ 1 stale session(s) need attention" if they simply relaunched. Startup now applies the same policy via `RecoveryService.recover_worktree` (it already holds the lock the standalone entry point would take); a turn still in flight is still never committed, only flagged | `test_a_plain_RESTART_recovers_what_agitrack_recover_would`, `test_a_restart_still_flags_a_turn_that_was_never_finished` | real-git |
| **…and it comes back as ITSELF.** Both records that answer "what do I resume?" die with a SIGKILL: the root resume pointer is written only by the graceful exit path, and the repo scan looks in the BASE project dir while a worktree session's conversation is keyed by the WORKTREE path. So a killed run relaunched as a brand-new randomly named session with a fresh conversation while the real one sat in `.agitrack/worktrees/<name>` — work intact, identity lost. Startup now falls back to `_newest_worktree_session()` (the same question `--no-worktree` already asks), which also restores the surviving `pending_session_name`; a recorded pointer still wins | `test_a_crashed_run_resumes_its_own_session_instead_of_starting_a_random_new_one`, `test_the_recorded_resume_pointer_still_wins_when_there_is_one` | real-git |
| `--no-worktree`: new session runs on the base tree | `test_new_session_no_worktree_runs_in_base_dir_not_a_worktree` | real-git |
| `--no-worktree`: blank session starts a fresh conversation | `test_new_session_no_worktree_blank_starts_fresh_conversation` | real-git |
| **A fresh session is never dragged onto a PREVIOUS run's conversation**: `--new-session` mints an id but no transcript until the first prompt, so every conversation in the directory looked newer than "ours" and the last run's was adopted as a native switch — status bar and state file naming the old conversation while the backend ran the new one, plus a second name prompt seconds after the startup one. A conversation not written since launch is history, not a switch; one written since launch is still adopted | `test_a_fresh_session_is_never_dragged_onto_a_conversation_from_a_PREVIOUS_run`, `test_an_unbound_session_still_adopts_a_conversation_WRITTEN_since_launch` | real-git |
| **The `--no-worktree` fold never sweeps in the USER's own untracked files**: Esc on the pre-agent untracked prompt neither stages nor declines, and the fold staged every non-declined untracked path — so a file the user never agreed to commit rode into an agent commit that does not mention it. Only files predating EVERY folded turn are the user's, so a file the agent wrote in an earlier turn of the same fold is still committed | `test_the_fold_never_sweeps_in_the_users_own_untracked_file`, `test_the_fold_still_commits_a_file_the_AGENT_created_in_an_earlier_turn` | real-git |

## 2. Prompt submission (pre-agent commit)
| Sequence | Test(s) | Kind |
|---|---|---|
| Clean tree → prompt forwarded, prompt traced | `test_finish_agent_parse_commits_once_turn_is_complete` | real-git |
| Dirty worktree → reconcile transcript, then user-commit | `test_pre_agent_commit_*` (test_proxy), `test_turn_copy_offer_defers_user_commit_prompt` | mock |
| Base-repo user edits committed + merged before the agent | `test_base_user_edit_declined_then_restaged_is_not_stranded`, `test_base_user_untracked_file_counts_as_pending` | real-git |
| Submit while agent active → prompt held as follow-up | `test_await_followup_appends_normalized`, `test_await_followup_skips_empty/slash_commands` | mock |
| Ctrl-Z suspends aGiTrack itself as a normal shell job (terminal handed back, SIGSTOP, then alt-screen/raw/mouse re-asserted and a repaint on `fg`) instead of being forwarded — Claude answered the raw byte by tearing its UI down into a blank, unrecoverable screen; Ctrl-\\ is swallowed (SIGQUIT would kill the backend mid-turn), and the backend's pty is spawned with ISIG/IXON off so NO forwarded byte can raise a signal on it or stall its output | `test_signal_control_bytes_never_reach_the_backend`, `test_backend_pty_cannot_be_wedged_by_forwarded_bytes` | mock |
| Typed TUI answers are editable in place: Left/Right (plus Home/End, Ctrl-A/E, Delete) move an insertion point and the caret renders at it, so a typo near the start no longer means retyping the line; the console user-commit prompt lists the files it is about to commit, as the TUI popup already did | `test_text_prompt_supports_cursor_editing`, `test_console_user_commit_prompt_lists_the_files` | mock / real-git |
| Option questions in the TUI are SELECTIONS, never typed text: the untracked-files prompt is up/down + Enter, so a stray keystroke or a misread question can no longer silently take a default (Esc still cancels) | `test_untracked_files_prompt_is_a_selection` | mock |
| A multi-line PASTE never answers aGiTrack's own UI: inside CSI 200~/201~ no byte acts as a key — a popup is not confirmed (its text is handed to the backend afterwards), a text prompt takes the paste as content without submitting, the palette types it without running a command, and a pasted \x03 starts no exit flow; state is seeded for a paste already in flight when the popup opened and survives markers split across reads | `test_pasted_newlines_never_answer_a_popup`, `test_bracketed_paste_state_survives_a_split_read`, `test_pasted_newlines_never_run_a_palette_command` | mock |
| State/marker/handshake saves survive CONCURRENT aGiTrack processes on one repo (unique tmp per write; the old fixed `<file>.tmp` crashed the interactive session mid-prompt when an export/daemon saved simultaneously) | `test_fileio.py::test_concurrent_writers_do_not_crash_or_corrupt`, `_creates_parents_and_replaces` | subprocess |

## 3. Agent turn lifecycle (commit + attribution)
| Sequence | Test(s) | Kind |
|---|---|---|
| Complete turn with staged changes → real commit | `test_agent_turn_commit_lands_in_real_git_with_unicode_trace` | **real-git** |
| Commit message carries box-drawing/emoji trace (Windows cp1252 bug) | `test_agent_turn_commit_lands_in_real_git_with_unicode_trace`, `test_git_commit_encoding.py::*` | **real-git** |
| Nothing staged → no commit | `test_agent_commit_is_skipped_when_nothing_is_staged`, `test_commit_turns_returns_false_when_nothing_staged` | real-git / mock |
| Empty turn list → no commit | `test_commit_turns_returns_false_for_empty_turns` | mock |
| Subject joins multiple prompts with `/` | `test_commit_turns_subject_joins_multiple_prompts`, `test_agent_commit_subject_joins_all_prompts_with_slash` | mock |
| **The subject really IS the first sentence in `git log --oneline`**: git's subject is the whole first PARAGRAPH (newlines folded to spaces), so the continuation glued under the first sentence was still part of it — a 4-sentence summary rendered a 286-character one-line entry. A blank line now separates subject from body (agent, user and summary-led messages alike), and applying a summary replaces the whole lead, not just up to the first blank | `test_agent_commit_subject_splits_at_first_sentence`, `test_user_commit_subject_splits_at_first_sentence`, `test_long_summary_first_line_splits_at_first_sentence`, `test_applying_a_summary_replaces_the_WHOLE_prompt_led_lead` | mock |
| Trace records final reply only (default) / all messages (opt-in) | `test_commit_turns_records_only_final_agent_message_by_default`, `test_commit_turns_records_all_agent_messages_when_option_on` | mock |
| A prompt the user REWOUND (edited and re-sent before the agent acted) is not part of the trace: its row stays in the transcript as an abandoned branch — a sibling off the same `parentUuid` with nothing descending from it — and was showing the discarded draft beside the real prompt; genuine mid-turn follow-ups (attachment rows) and conversation starts (no parent) are untouched | `test_parse_rows_drops_a_prompt_the_user_rewound_and_rewrote`, `test_parse_rows_keeps_prompts_that_only_look_like_siblings`, `test_parse_rows_still_keeps_a_genuine_mid_turn_followup_after_a_rewind` | mock |
| **Queued follow-up messages (sent mid-turn) captured as DISTINCT `## User` headings, no duplication, tokens not doubled** | `test_claude_session.py::test_parse_rows_captures_queued_followup_messages_in_the_turn`, `_ignores_non_human_or_slash_queued_attachments`, `test_commit_engine.py::test_queued_followups_render_as_separate_user_headings_without_duplication` | mock |
| Failed attempt does not double-count tokens | `test_agent_commit_failed_attempt_does_not_double_count_tokens` | mock |
| Only work made HERE is covered: commits that arrived by merge/pull/PR (the branch reflog shows them under `merge`/`pull`, not `commit:`) are never listed in `covered_commits` — a release PR and a teammate's PR had been attributed to an agent turn; a commit made locally on ANOTHER branch and merged in is foreign too | `test_commits_merged_in_from_another_branch_are_never_covered` | real-git |
| Backend-made commits → cover commit (hashes preserved) | `test_clean_tree_covers_backend_commits_without_rewriting_them`, `test_cover_commit_*` | real-git |
| Token usage / reasoning effort / compactions recorded | `test_commit_turns_records_latest_reasoning_effort`, `test_commit_turns_surfaces_compactions_and_clears_origin_event` | mock |
| A force-captured turn re-committed after finishing counts its tokens EXACTLY ONCE (partial recorded, re-commit adds the delta; floors at zero) — restarts mid-turn no longer inflate recorded tokens | `test_partial_turn_recommit_adds_only_the_token_delta`, `test_partial_turn_delta_never_goes_negative` | mock |
| A LOST watermark (compaction reshaped turn boundaries; the id matches no boundary) never re-exports the whole session: fall back to the recorded mark TIMESTAMP, or (legacy, no timestamp) the newest turn only; every advance records the timestamp | `test_lost_watermark_never_reexports_the_whole_session`, `test_watermark_advance_records_the_mark_timestamp` | mock |
| Second engine guard: a turn that ENDED at or before the committed frontier adds NO tokens, whatever path re-exported it (only the partial-delta continuation reaches back) | `test_turns_ended_before_the_frontier_are_never_recounted` | mock |
| A conversation NEVER inherits another conversation's watermark: a brand-new conversation (backend_session_id already reassigned, nothing of its own committed) used to read the PREVIOUS conversation's global id, which matched no boundary and had no marked_at, so `turns_after` fell to "newest turn only" and silently DISCARDED every earlier turn — prompt, tokens and trace in no commit at all | `test_a_new_conversation_never_inherits_the_previous_conversations_watermark`, `test_switching_back_reads_the_conversations_own_mark_not_the_global` | mock |
| ...while an explicit `last_backend_message_id = None` reset still clears the tracked conversation, and a global predating the per-conversation map (upgrade) is still honoured | `test_current_conversation_watermark_still_uses_single_value`, `test_a_watermark_predating_the_per_conversation_map_is_still_honoured` | mock |
| ...and a mark that genuinely BELONGS to this conversation but stopped matching a boundary still survives, so the bounded time fallback is reached rather than the whole conversation re-exported | `test_a_conversations_own_lost_watermark_still_reaches_the_bounded_fallback` | mock |
| A MID-FLIGHT force capture anchors on the turn's USER id, never on the transient assistant id it carries at that instant (a backend mints a new message id per assistant response): anchoring on the transient id truncated the turn to the partial snapshot once it continued — its real final message and remaining tokens recorded nowhere | `test_a_midflight_capture_anchors_on_the_user_id_not_a_transient_assistant_id`, `test_finish_parse_exit_commits_dangling_no_text_turn` | mock |
| The dashboard DETECTS and EXCLUDES abnormal commits at read time: a commit whose conversation span starts >24h behind its session's committed frontier (a lost-watermark re-export, incl. ones still written by pre-fix installs) has its tokens dropped from every total, keeps its lines, and carries a red "tokens excluded" badge; honest force-capture overlap and other sessions untouched; the anomalous span never advances the frontier | `test_token_anomaly_commits_are_excluded_from_totals`, `test_token_anomaly_badge_reaches_the_log` | mock |
| A squashed merge shows EVERY pre-squash commit as its own item and keeps the merge's own message: constituents split on the squash bullet list when GitHub wrote one (blank line on BOTH sides — prose bullets do not qualify), else on the metadata blocks. A `# aGiTrack Metadata` line inside a FENCE is content, not a header, so a commit quoting one is neither mistaken for a squash nor read for its backend/model | `test_a_squash_shows_every_commit_as_its_own_item_and_keeps_its_own_message`, `test_a_summary_bullet_list_is_not_mistaken_for_a_squashed_commit`, `test_squash_parses_constituents_and_counts_their_tokens` | real-git |
| A squashed or folded commit offers its combined file diff; a squashed part offers the diff of each commit it names itself (`covered_commits`), and says the rest is in the combined diff | `test_a_squashed_part_carries_the_commits_it_names_for_their_diffs`, `test_a_squash_commit_offers_its_combined_diff_and_a_part_its_own_commits` | real-git + node |
| A committer whose commits carry no lines at all is dropped from the by-committer breakdown AND its filter (an empty row is not a person to filter by); one line anywhere keeps them, and co-authors are counted over every committer of a commit, not just its author | `test_a_committer_with_no_lines_is_dropped_from_the_breakdown_and_the_filter`, `test_a_committer_is_kept_when_any_of_their_commits_carries_lines` | mock |
| Input-includes-cache-write convention (issue #14) holds on EVERY surface: backtrace turn stats apply it, and the collector heals pre-#14 legacy blocks at read time (input can never show below cache_write) | `test_turn_tokens_apply_the_input_includes_cache_write_convention`, `test_parse_tokens_heals_legacy_raw_input_blocks` | mock |

## 4. Interruption & follow-ups (timing)
| Sequence | Test(s) | Kind |
|---|---|---|
| Interrupted (Esc) turn, no final response → cancellation handler, not a commit | `test_interrupted_turn_routes_to_cancellation_handler_not_a_commit`, `test_finish_agent_parse_interrupt_clears_awaited_followups` | real-git / mock |
| Interrupted turn that left a dangling response still commits | `test_finish_agent_parse_interrupted_dangling_turn_still_commits` | mock |
| Cancelled-turn handler "keep" does not advance watermark | `test_finish_parse_cancel_handler_keep_does_not_advance_watermark` | mock |
| **An interrupted turn's SUBJECT says so too** (`<aGiTrack> (interrupted) …`), applied by aGiTrack rather than left to the summarizer: given an accurate "the turn was interrupted" body, a live run still titled the commit "Session created placeholder text files r1.txt through r10.txt" over a two-file diff, and `git log --oneline` shows only that line. Survives the async summary amend (read back from the committed metadata) | `test_a_summarized_interrupted_commit_keeps_the_interrupted_mark_in_its_subject`, `test_an_uninterrupted_summarized_commit_has_no_such_mark` | mock |
| **An interrupted turn's commit SAYS it was interrupted** — a trace note plus `interrupted: true`, and the note also reaches the summarizer (the trace is its only input). Claude answers "I'll create the ten files now" *before* its first tool call, so the turn carries a final response and reads as complete: the commit then documented ten files over a two-file diff | `test_an_interrupted_turn_is_committed_as_interrupted_not_as_completed_work`, `test_the_summarizer_is_told_the_turn_was_interrupted`, `test_an_ordinary_turn_carries_no_interruption_note` | mock |
| **"Keep them (commit with your next turn)" is KEPT**: the kept changes stay the AGENT's until a commit claims them, so they are not re-offered as the user's own commit, not offered as copy-back leftovers ("intentionally unstaged or git-ignored"), and not excluded from the next turn's commit by the no-worktree "existed before this turn" rule. Committing or discarding them ends the ownership | `test_kept_cancelled_work_stays_the_agents_until_a_commit_claims_it`, `test_committing_the_kept_work_ends_the_agents_ownership`, `test_discarding_the_kept_work_also_ends_the_agents_ownership` | mock |
| Cancelled turn with no changes → no prompt | `test_handle_cancelled_turn_no_changes_does_not_prompt` | mock |
| Follow-up queued before its turn lands → commit deferred | `test_followup_queued_before_its_turn_lands_defers_the_commit`, `test_finish_agent_parse_defers_for_queued_followup_not_in_transcript` | real-git / mock |
| Follow-up landed → both prompts in one commit | `test_followup_that_landed_is_committed_with_its_turn`, `test_finish_agent_parse_commits_both_turns_once_followup_lands` | **real-git** / mock |
| Incomplete (mid-tool-call) latest turn → deferred | `test_incomplete_latest_turn_defers_until_it_finishes`, `test_finish_agent_parse_defers_commit_while_turn_in_progress` | real-git / mock |
| Cancelled follow-up does not block the commit forever | `test_finish_agent_parse_does_not_block_on_cancelled_followup` | mock |
| In-progress turn force-committed on exit | `test_finish_agent_parse_forces_in_progress_commit_on_exit` | mock |

## 5. Copy-back (worktree leftovers → base directory)
| Sequence | Test(s) | Kind |
|---|---|---|
| Untracked + git-ignored copied; hidden/scaffolding skipped | `test_copies_untracked_and_ignored_skips_hidden_and_scaffolding`, `test_offer_copy_includes_git_ignored_files` | real-git |
| Decline → files left, set muted until it changes | `test_offer_copy_unstaged_declined_leaves_files_and_notifies`, `test_offer_copy_decline_notice_warns_worktree_is_removed` | mock |
| New file re-opens the muted set (turn + exit) | `test_offer_copy_decline_mutes_same_set_reasks_on_new_file`, `test_offer_copy_on_exit_respects_mute_unless_new_file` | mock |
| Esc on the exit copy offer aborts the exit (stays running) | `test_offer_copy_on_exit_esc_aborts_exit`, `test_popup_exit_flow_aborted_by_esc_on_copy_offer_stays_running` | mock |
| Overwrite conflict: all / each / decline-keep-base | `test_offer_copy_unstaged_overwrite_all_prompts_once`, `_confirm_each_one`, `_declined_keeps_base`, `test_overwrite_is_confirmed_before_replacing_base_files` | real-git / mock |
| Offer user-commit for edits before copy (switch/exit only) | `test_copy_offer_offers_user_commit_for_edits_on_switch`, `test_copy_offer_skips_user_commit_when_no_edits` | mock |
| Per-turn offer defers the user-commit prompt to the worker | `test_turn_copy_offer_defers_user_commit_prompt` | mock |
| aGiTrack's own copy does NOT trigger "Agent edited base repo" | `test_rebaseline_base_edits_absorbs_agitracks_own_copy` | mock |
| Agent edits the base repo directly (un-sandboxed) → warns once, then rebaselines | `test_warn_if_base_edited_fires_then_rebaselines_and_noop_when_off` | mock |

## 6. User commit (worktree / base edits)
| Sequence | Test(s) | Kind |
|---|---|---|
| Empty message re-prompts until non-empty | `test_create_user_commit_terminal_retries_until_non_empty`, `test_create_user_commit_ui_empty_then_valid` | mock |
| Esc / cancel → no commit | `test_create_user_commit_ui_cancel_returns_false` | mock |
| Nothing staged → silent no-op | `test_create_user_commit_no_staged_silent` | mock |
| **Commit failure (hook/config) → surfaced, no crash, changes kept** | `test_user_commit_popup_surfaces_failure_without_crashing` (mock) + `test_commit_raises_catchable_giterror_on_failing_pre_commit_hook` (**real-git**, real pre-commit hook) | mock + real-git |
| **No AI turns → zero aGiTrack footprint** (empty trailer; hook appends nothing; commit stays plain/untracked) | `test_manual_trailer_with_no_pending_turns_is_empty_no_footprint`, `test_hook_leaves_commit_untouched_when_no_pending_turns`, `test_runner_git_commit_with_no_pending_turns_is_plain_user_commit` | real-git |

## 6a. Commit accounting when the AGENT commits itself
The agent running `git commit` mid-turn is ordinary, not exotic. Its commit is stamped with an
IN-FLIGHT block — attribution only, no trace, no tokens — whose text promises they land in a
later commit. These rows are that promise being kept, across every mode.

| Sequence | Test(s) | Kind |
|---|---|---|
| **Manual mode: a turn whose only action was the agent's own mid-turn commit is still RECORDED** — gate and record must agree, or the gate's widening is vetoed one step later and the tokens vanish | `test_manual_mode_records_a_turn_whose_only_action_was_its_own_midturn_commit`, `test_manual_daemon_records_a_turn_whose_only_action_was_its_own_midturn_commit` | real-git |
| Every turn is recorded as a message (one `commit-tree` on the parent's tree + a ref update), edit or not, and recording never reads the working tree; the interactive copy records the same way | `test_recording_a_turn_never_reads_the_working_tree`, `test_a_turn_that_changed_nothing_is_recorded_too`, `test_the_proxys_own_copy_records_a_message_the_same_way`, `test_manual_tracker_gate_and_record` | real-git |
| A custom `core.hooksPath` is DETECTED from real git config (not a hand-set flag), the fold hooks are skipped, and poll+cover takes over | `test_setup_falls_back_to_poll_cover_under_a_real_core_hookspath`, `test_hooks_are_installed_when_no_custom_hookspath_is_set`, `test_core_hooks_path_is_detected_from_real_git_config`, `test_a_custom_hookspath_really_does_stop_our_hook_from_running` | real-git |
| Manual-mode start the user typed (`-b -m`, `-i -m`) with turns an earlier run left pending: asks keep (default) or discard; discard drops every session's latent turns AND moves the tracking floor to now; no prompt without a terminal, with nothing pending, or for turns a commit already holds (#296) | `tests/test_leftover_manual_traces.py` | real-git |
| `-b` autostart after a pre-commit sync resumes the mode the user last chose — auto as well as manual | `test_precommit_sync_autostart_resumes_auto_mode`, `test_precommit_sync_autostart_spawns_daemon` | real-git |

## 6b. Base-commit guard: keeping the agent out of the base repo (`tests/test_base_commit_guard.py`)
Worktree mode only. The agent works in a linked worktree and aGiTrack commits and merges for it;
an agent that commits into the BASE repo instead puts an untracked commit on the user's branch —
there is no fold hook there, and `_uncovered_backend_commits` only scans the session's managed
turn branch, so that commit is invisible to aGiTrack forever.

TWO hooks, because one of them is bypassable. `git commit --no-verify` skips `pre-commit` (git's
documented behaviour; no hook can change it), so that guard alone is advisory.
`reference-transaction` is NOT skipped and aborts the ref update itself, so the commit cannot
land. `pre-commit` is kept as the friendly first line: it fails earlier, with a better message,
and exists on git < 2.28. All real-git — a guard that only works in theory is worse than none,
because it is trusted.

| Sequence | Test(s) | Kind |
|---|---|---|
| The agent cannot commit into the base repo | `test_the_agent_cannot_commit_into_the_base_repo` | real-git |
| **…and `--no-verify` cannot get one past it either** (the reason the second hook exists) | `test_no_verify_cannot_get_a_commit_past_the_guard` | real-git |
| The USER is never blocked (the marker is on the agent's process only) | `test_the_user_is_never_blocked` | real-git |
| The agent commits freely inside its own worktree, with or without the bypass flag | `test_the_agent_commits_freely_inside_its_worktree`, `test_the_agent_commits_freely_in_its_worktree_even_with_no_verify` | real-git |
| **aGiTrack's own integration is never blocked** — it merges into the base branch from its own process, the exact transaction the guard aborts | `test_agitracks_own_integration_is_never_blocked`, `test_the_marker_is_only_ever_set_on_the_agent_child` | real-git |
| The ref hook fires on EVERY update, so: checkout, branch creation, tag, fetch and reads all still work under the guard | `test_checkout_still_works_under_the_guard`, `test_creating_a_branch_still_works_under_the_guard`, `test_tagging_still_works_under_the_guard`, `test_fetching_still_works_under_the_guard`, `test_reading_history_is_never_affected` | real-git |
| Both hooks install and remove together; a project's own hook is chained, receives its stdin, can still veto, and survives removal | `test_both_hooks_are_installed_and_removed_together`, `test_an_existing_project_reference_transaction_hook_is_chained_not_destroyed`, `test_a_chained_project_hook_still_runs_and_receives_its_stdin`, `test_a_chained_hook_can_still_veto`, `test_installing_twice_does_not_clobber_the_backup`, `test_removal_leaves_a_foreign_hook_untouched` | real-git |
| Neither hook names git's bypass flag (the refusal is only ever shown to the agent) | `test_the_guard_never_names_gits_bypass_flag` | mock |

## 6c. Repos that TRACK the agent scaffolding dirs (`.claude/`, `.codex/`, `.opencode/`, `.agitrack/`)
Committing `.claude/settings.json` or a `.claude/commands/` dir is ordinary practice — a team
shares its agent setup like an editorconfig. But every "has the working tree changed?" question
in manual / no-worktree / background mode is a comparison between `snapshot_worktree_tree()` and
some commit's tree, and the snapshot deliberately STRIPS those dirs while a raw `^{tree}` keeps
them. The two could therefore never be equal, so all of those questions answered "dirty" forever
and each mode broke in a different direction. `GitRepo.comparable_tree` strips the same paths
from the commit side; a raw `^{tree}` reads as obviously correct, so these rows exist to stop it
being reintroduced. **Verified live** as well as in tests: pre-fix, a `-b` run in such a repo left
the agent's own commit carrying only an in-flight block with no cover ever arriving.

| Sequence | Test(s) | Kind |
|---|---|---|
| `comparable_tree` strips tracked scaffolding, is a no-op when none is tracked, and is idempotent on an already-stripped (latent) tree | `test_comparable_tree_strips_tracked_scaffolding_so_a_clean_tree_reads_as_clean`, `test_comparable_tree_is_a_no_op_when_no_scaffolding_is_tracked`, `test_comparable_tree_is_idempotent_on_an_already_stripped_tree` | real-git |
| **`-b`: the daemon still covers the agent's own commit** — `_agent_committed_own_work` bails on a dirty tree, so it covered NOTHING in such a repo: the exact loss the persistent watermark exists to prevent | `test_daemon_covers_an_agent_self_commit_in_a_repo_that_tracks_claude_config` | real-git |
| …and still records latently while the agent's edits ARE uncommitted; a pure-Q&A turn is recorded as a message but commits nothing, and the tracked scaffolding never reads as a change | `test_daemon_still_records_latently_while_the_agents_edits_are_uncommitted`, `test_a_pure_qa_turn_in_a_scaffolded_repo_is_recorded_but_commits_nothing` | real-git |
| `-m`: a real edit is recorded in a scaffolded repo | `test_a_real_edit_is_still_recorded_in_a_scaffolded_repo` | real-git |
| A recorded turn is kept until a commit holds it, whatever became of its edits (own chain, abandoned chain, after a restart); only a chain HEAD already contains is reset | `test_a_turn_whose_edits_were_discarded_is_still_kept`, `test_a_chain_a_commit_already_holds_is_reset`, `test_an_abandoned_sessions_uncommitted_work_is_kept` | real-git |
| `git reset --hard HEAD~1` after a fold: the abandoned commit, and turns recorded on top of it, never fold into the next commit; a turn recorded after the reset still does; an amend/rebase keeps the turns (issue #303) | `test_a_commit_dropped_by_a_hard_reset_is_not_folded_into_the_next_one`, `test_turns_said_about_a_commit_the_user_reset_away_are_dropped_with_it`, `test_turns_on_a_commit_that_was_rewritten_not_reset_are_kept` | real-git |
| A repository deleted and recreated at the same path while its tracker runs: the old tracker stands down and leaves the new repo's hooks/handshake alone; `git clean -fdx` (only `.agitrack/` deleted): the tracker takes its lock again, or stands down if another took it | `test_a_tracker_stands_down_when_its_repository_is_recreated_at_the_same_path`, `test_a_tracker_standing_down_leaves_the_new_repositorys_files_alone`, `test_a_tracker_takes_its_lock_again_when_only_agitrack_state_was_deleted`, `test_a_tracker_stands_down_when_another_took_the_recreated_lock_first` | real-git |
| aGiTrack's own fold marks EVERY session's records folded, so a fold made without the post-commit hook never folds the same turns again; the "did the tree change?" check matches the snapshot comparison it replaced in every index state | `test_a_fold_without_the_post_commit_hook_never_folds_the_same_turns_twice`, `tests/test_git_repo.py::test_the_status_check_answers_what_the_snapshot_comparison_did` | real-git |
| Commit from a console (output not captured) in a latent mode: the fold hooks still see the metadata header, so the turns are marked folded and never fold into the next commit again (Windows, git 2.56.1.windows.2) | `test_manual_commits.py::test_the_hooks_work_when_git_runs_in_a_console`, `::test_no_hook_asks_grep_to_be_quiet_with_its_own_flag` | real-git |
| A purely human commit made DURING an agent turn still gets no in-flight footprint | `test_a_human_commit_during_an_agent_turn_gets_no_footprint_in_a_scaffolded_repo` | real-git |

### 6c-i. Guards that were exempt rather than defensive
| Sequence | Test(s) | Kind |
|---|---|---|
| …but never after a re-anchor past a `git gc --prune`d tip, where HEAD is a fallback parent rather than evidence nothing happened | `test_a_pruned_latent_object_does_not_kill_all_future_tracking` | real-git |
| The proxy's `_manual_record` survives a pruned latent object too — the re-anchor lived ONLY in the tracker, so the daemon coped and interactive `-m` raised on every turn for the rest of the session | `test_the_proxys_own_manual_copy_also_survives_a_pruned_latent_object` | real-git |
| The agent commits its own work mid-turn and then replies: the rest of the turn (reply + remaining tokens, delta only) is recorded, survives a tracker restart, and folds into the next user commit; a turn polled again before it moved on is not recorded twice | `test_the_rest_of_a_turn_captured_mid_flight_is_recorded_when_it_ends`, `test_a_record_owed_on_a_clean_tree_survives_a_restart`, `test_a_turn_polled_again_before_it_moved_on_owes_nothing` | real-git |
| A recorded turn leaves no pending-trace entries behind (they leaked into the next conversation's commit as stray `## User` blocks) | `test_a_recorded_turn_leaves_no_prompts_behind` | real-git; verified live |
| Ctrl-G `git-commit` in manual mode: no turn can be recorded between the fold and the ref reset (the worker is locked out, the pre-commit hook does not ask for a flush), and a turn finished while the message dialog was open is folded | `test_git_commit_menu_holds_the_pipeline_until_the_ref_is_reset`, `test_precommit_sync_does_not_ask_for_a_flush_on_a_commit_already_folded` | real-git |
| A commit waits for a tracker that has started its flush instead of folding a stale trailer after 5 s | `tests/test_background.py::test_a_commit_waits_for_a_tracker_that_has_started_its_flush` | real files |
| Background AND interactive no-worktree (manual or auto): a commit, the agent's own mid-turn one included, carries every turn said before it, including ones that changed nothing since the last record (a question after the last edit, the prompt sent just before committing), and may end on an unanswered user message; a commit with nothing new said folds nothing | `tests/test_background.py::test_a_manual_commit_carries_the_turns_that_changed_nothing_since_the_last_record`, `::test_a_second_commit_with_nothing_new_said_records_nothing`, `tests/test_manual_commits.py::test_an_interactive_commit_carries_the_turns_that_changed_nothing_since_the_last_record`, `::test_an_interactive_commit_with_nothing_new_said_records_nothing` | real-git |
| One prompt is never split into a run of commits: a restarted tracker ignores the previous commit's flush request, the tracker's own commits do not ask it to flush, a turn that has not moved on owes no second record, and the auto-fold waits while a turn runs (here, in a conversation from another folder, or in an interactive no-worktree session); replacing a tracker mid-turn leaves the running turn to its successor | `test_a_restarted_tracker_does_not_answer_the_previous_commits_flush_request`, `test_the_trackers_own_fold_commit_does_not_ask_the_tracker_to_flush`, `test_a_turn_polled_again_before_it_moved_on_owes_nothing`, `test_the_auto_fold_waits_while_a_turn_is_still_running`, `test_the_auto_fold_waits_for_a_turn_from_another_folder_editing_this_tree`, `test_a_running_turn_is_forgotten_once_it_ends_even_if_nothing_of_it_stays_here`, `test_a_tracker_being_replaced_leaves_a_running_turn_to_its_successor`, `test_replacing_a_tracker_tells_it_so_and_cleans_up`, `test_noworktree_auto_fold_waits_while_the_next_turn_is_running`, `test_a_turn_from_elsewhere_still_running_in_this_repository_is_reported` | real-git |
| An idle background tracker asks cheap questions first: no tree snapshot while the watch reports nothing, no `rev-parse` while no ref file moved, an incremental transcript-store scan, the driven-backend check on a slower clock | `test_an_idle_poll_does_not_snapshot_the_tree_while_the_watch_reports_nothing`, `test_the_tracker_starts_and_stops_a_watch_on_its_tree`, `test_an_idle_poll_asks_git_nothing_while_no_ref_has_moved`, `test_the_driven_backend_is_asked_about_every_few_seconds_not_every_poll`, `test_the_store_scan_checks_cheaply_before_reading_anything` | real-git |
| aGiTrack's own `opencode` commands never fire the OpenCode auto-start plugin (no wasted Python spawn per export, no second tracker during a replacement) | `test_the_opencode_plugin_ignores_agitracks_own_opencode_commands`, `test_every_opencode_command_agitrack_runs_carries_the_internal_mark` | node + real plugin |
| An auto-started tracker (agent session opening, turn end, commit) brings the dashboard hub back too when none is running (a reboot kills both); never a browser tab, never when no tracker was auto-started, off with `open_dashboard_on_start` | `tests/test_agent_session_hooks.py::test_an_agent_restarted_after_a_reboot_brings_the_dashboard_back_too`, `::test_a_running_dashboard_is_not_started_twice`, `::test_no_dashboard_starts_when_no_tracker_was_auto_started`, `::test_the_dashboard_auto_start_honours_open_dashboard_on_start`, `::test_the_turn_end_auto_start_brings_the_dashboard_back_too` | real-git |
| Live (Claude TUI in a pty, `-b -m`): agent commits mid-turn, tracker restarts, user commits; the two commits' tokens equal the transcript's totals exactly | verified live; not automated (needs a real backend) | live |
| OpenCode: a poll between two steps of a turn (`finish: "tool-calls"`) does not read the turn as finished | `tests/test_opencode_session.py::test_a_turn_between_two_steps_is_not_finished` | parser |

## 6d. Removing a recorded conversation (`agitrack redact`, `tests/test_redact.py`)
| Flow | Test | Kind |
| --- | --- | --- |
| `--commit` removes that commit's traces; trees, the working tree and the descendants' content are unchanged; the aGiTrack subject/summary goes with the trace; metadata stays | `test_a_commit_is_redacted_and_everything_but_its_messages_is_left_as_it_was` | real git |
| `--since/--until` removes only the turns inside the window, even within one folded manual-mode commit, and never the user's own subject | `test_a_window_redacts_only_the_turns_inside_it_even_within_one_folded_commit` | real git |
| Every local branch holding the commit is rewritten; a redacted commit's summary note is dropped and other notes follow the new ids | `test_every_local_branch_holding_the_commit_is_rewritten_and_a_summary_note_is_dropped` | real git |
| Pending latent turns (`refs/agitrack/manual/*`) are rewritten too | `test_pending_latent_turns_are_rewritten_too` | real git |
| A window is remembered: a turn from it committed later is counted but never written | `test_a_window_is_remembered_for_turns_that_are_not_committed_yet`, `test_a_turn_from_a_redacted_window_is_counted_but_never_written` | real git / mock |
| Idempotent, `--dry-run` changes nothing, no selection is refused, a quoted metadata block is not a turn | `test_running_it_twice_changes_nothing_the_second_time`, `test_a_dry_run_changes_nothing`, `test_nothing_is_rewritten_without_a_selection`, `test_a_metadata_block_quoted_inside_a_trace_is_not_mistaken_for_a_turn` | real git |
| A commit no branch contains is reported and not claimed as removed (exit 1); a detached HEAD is rewritten like a branch | `test_a_commit_no_branch_contains_is_reported_not_claimed_as_removed`, `test_a_commit_on_a_detached_head_is_rewritten` | real git |
| A running background tracker is stopped, history rewritten, and the tracker restarted in the same mode; the next turn commits normally | verified live (two real trackers, real OpenCode turns); not yet automated | live |

## 6e. Repositories nested inside a tracked one (`tests/test_nested_repos.py`)
| Flow | Test | Kind |
| --- | --- | --- |
| A nested repo (submodule or independent subfolder repo) is never offered for staging in the parent | `test_a_nested_repo_is_never_offered_for_staging_in_the_parent` | real git |
| Edits inside a nested repo are not a change of the parent (`has_changes`, `has_tracked_changes`) | `test_work_inside_a_nested_repo_is_not_a_change_to_the_parent` | real git |
| The parent's snapshot and its "did the tree change?" check ignore nested repos, even after they commit | `test_the_parents_snapshot_ignores_nested_repos_even_after_they_commit`, `test_nested_work_does_not_make_the_parent_look_changed` | real git |
| Each nested repo resolves to its own root, lock and hooks dir | `test_each_repository_resolves_to_its_own_root_and_hooks` | real git |
| A nested repo with no commit yet does not break the parent's snapshot; aGiTrack's own session worktrees are not "nested repos" | `test_a_nested_repo_with_no_commit_yet_does_not_break_the_snapshot`, `test_a_session_worktree_is_the_repository_not_a_nested_one` | real git |
| A nested repo's agent sessions are not listed as the parent's (backtrace / bulk share) | `test_a_session_run_in_a_nested_repo_is_not_the_parents`, `test_claude_backtrace_listing_leaves_the_nested_repos_sessions_to_it` | real git |
| Two trackers (parent + nested) each commit only their own turn and files | verified live with real OpenCode turns; not yet automated | live |

## 6f. One conversation editing several repositories (`tests/test_routing.py`)
| Flow | Test | Kind |
| --- | --- | --- |
| A file belongs to the NEAREST repository (a nested repo, not its parent); a path outside any repo is no destination | `test_a_file_belongs_to_the_nearest_repository` | real git |
| Home keeps its own edits, talk, scratch edits and turns for untracked destinations; drops a turn that edited only tracked repositories elsewhere; a running turn is not placed yet | `test_home_keeps_its_own_work_talk_and_anything_it_cannot_hand_over`, `test_a_running_turn_is_not_placed_until_it_finishes` | real git |
| A repository takes exactly the turns from elsewhere that edited it, never history from before routing began, relative paths resolved against the conversation's folder | `test_a_repository_takes_exactly_the_turns_that_edited_it_from_elsewhere` | real git |
| One Claude conversation started in a parent, editing the parent and a nested repo: each tracker records only its share, under its own watermark, and the nested repo does not start tracking that conversation as its own | `test_one_conversation_is_split_between_the_parent_and_the_nested_repo` | real git + real transcript |
| A sibling checkout finds a conversation started elsewhere that names its path | `test_a_sibling_repository_takes_the_turns_that_edited_it` | real git + real transcript |
| An armed (not running) destination is not "tracked", so the turn stays home; a commit re-reads a conversation that looks unchanged | `test_an_armed_hook_is_not_a_tracker`, `test_a_commit_rereads_a_conversation_that_looks_unchanged` | real git + real transcript |
| Two agents running in one repository at once: the one the tracker follows and every other conversation in its folder are recorded, each once, under its own watermark; the followed one is never read twice, a quiet one is not re-read, one that predates recording them is not claimed whole; without a followed conversation named, only other folders are routed | `test_two_conversations_running_in_one_repository_are_both_recorded`, `test_another_conversation_here_is_recorded_on_its_own_watermark_and_read_only_when_it_changes`, `test_a_conversation_here_that_predates_recording_them_is_not_claimed_whole`, `test_without_a_followed_conversation_named_only_other_folders_are_routed` | real git + real transcript |
| Live: OpenCode and Antigravity editing one repository at the same time, and a Codex turn run entirely inside a long OpenCode turn, under a `-b -m` tracker: every turn recorded and folded once into the next user commit | verified live; not automated (needs real backends) | live |
| Live: parent + nested repo, a tracker each, one turn writing a file in each: both commits carry the turn and only their own file, on Claude, Codex and OpenCode | verified live; not automated (needs real backends) | live |

## 7. Switching sessions
| Sequence | Test(s) | Kind |
|---|---|---|
| Swap session state (pointer + per-session fields) | `test_switch_active_swaps_session_state` | mock |
| Join parse worker before swapping | `test_switch_active_joins_worker_before_swapping` | mock |
| **Resume in place — never interrupt the target backend** | `test_switch_active_resumes_in_place_without_interrupting_target` | mock |
| Reconcile transcript (bg parse) before the switch copy/commit offer | `test_deferred_switch_offer_reconciles_transcript_before_offering` | mock |
| Select current session → integrate / "already here" | `test_session_switch_prompt_keeps_or_switches_active_session`, `test_session_menu_explicit_integrate_choice_integrates` | mock |
| Typed `sessions <n>` jumps to a session; `sessions new` prompts; bare opens the menu | `test_handle_session_command_numeric_switches_new_prompts_blank_opens_menu` | mock |
| **…and the palette actually DELIVERS the typed argument.** It filtered on the whole string, so a space matched nothing, the filter fell back to the full command list, and Enter ran its first entry: `sessions 2` merely opened the picker, and with unmerged work present (which PREPENDS `merge`) it ran **merge**. `sessions <n>`, `sessions new` and `agent-backend <name>` were unreachable from the UI. Names containing a space (`exit aGiTrack`) are not mistaken for name+argument | `test_the_palette_keeps_a_typed_ARGUMENT_instead_of_running_another_command`, `test_the_palette_still_resolves_plain_commands_and_names_containing_a_space` | mock |
| **A new session inherits the RUN's backend** (not just the global default, which `agitrack --backend X` never recorded on a fresh repo — the flag only persisted when it DIFFERED from what the state already resolved to, and the state had just been seeded from that same flag). Without it `make_proxy_agent(self.state.backend)` raised "No coding agent backend is configured for this session" and crashed the `/clear` relocation MID-WAY: new worktree created, outgoing identity not yet restored, both worktrees left recording one conversation | `test_a_new_session_inherits_the_runs_backend_when_none_is_configured`, `test_a_new_worktree_session_inherits_the_runs_backend_too` | mock |
| Stop a session (menu pick / Esc-back / can't-stop-the-only-one) | `test_stop_session_drops_it_keeps_others_and_refuses_the_last`, `test_stop_session_menu_routes_choice_and_esc_backs_out` | mock |

## 8. Backend switch
| Sequence | Test(s) | Kind |
|---|---|---|
| Switch to a live session of that backend (no respawn) | `test_switch_backend_switches_to_live_session_without_teardown` | mock |
| No live session → create per-backend session (prompt name) | `test_switch_backend_creates_per_backend_session_when_none_live` | mock |
| Resume that backend's stored conversation | `test_switch_backend_resumes_stored_session` | mock |
| Same backend → no-op | `test_switch_backend_noop_when_same_backend` | mock |
| Choice is repo-scoped, not global | `test_switch_backend_records_choice_repo_scoped_not_global` | mock |
| aGiTrack system note passed to Claude, not OpenCode (by design) | `test_claude_proxy_agent_spawn_command_*`, `test_opencode_proxy_agent_spawn_command_has_no_system_prompt_append` | mock |
| `agent-backend` already-set / unknown-backend; unknown Ctrl-G command | `test_run_command_agent_backend_already_set_and_unknown_command` | mock |

## 9. Background sessions
| Sequence | Test(s) | Kind |
|---|---|---|
| Idle background session auto-integrates | `test_service_background_integrates_idle_session_cleanly`, `_even_when_not_in_flight` | real-git |
| Background conflict → switch to foreground + resolve prompt | `test_service_background_conflict_switches_and_prompts` | real-git |
| Integration deferred while its summary is pending | `test_background_integration_defers_while_its_summary_is_pending` | mock |
| **Background backend exits → relaunch+resume; crash-loop → drop** | `test_background_session_relaunches_on_unexpected_exit_then_stops_after_crashloop` | mock |
| Skip background git while an active merge is in progress | `test_service_background_skips_while_active_merge_in_progress` | mock |

## 9a2. Background monitor ticks (deferred commits)
| Sequence | Test(s) | Kind |
|---|---|---|
| Monitor `<event>` notification opens a turn labeled `(background monitor update)`; terminal/unknown notifications keep `(background task completed)` | `test_parse_rows_monitor_event_notification_gets_the_update_label`, `test_parse_rows_background_task_work_opens_its_own_turn` | mock |
| TRIVIAL monitor-update-only completed turns (short ack, little output) are DEFERRED (no commit, watermark untouched) while the live loop runs | `test_finish_parse_defers_monitor_update_only_turns` | mock |
| A substantive turn commits the deferred ticks in the SAME commit; a monitor turn with a normal final message or heavy output commits immediately; exit finalize flushes tick-only sessions | `test_finish_parse_commits_monitor_updates_with_a_substantive_turn`, `test_finish_parse_commits_substantive_monitor_turn_immediately`, `test_finish_parse_commits_monitor_turn_with_heavy_output_despite_short_reply`, `test_finish_parse_exit_finalize_commits_monitor_update_only_turns` | mock |
| A commit's trace is bounded by AGE (`trace_max_age_hours`, 24h from the newest turn), not by a count of turns: any number of turns since the last commit are kept, older ones are dropped WHOLE (a turn is an exchange, so back-to-back messages and queued follow-ups go with it) and counted in a note; undated entries are kept | `test_the_trace_is_bounded_by_age_not_by_a_count_of_turns`, `test_turns_older_than_the_window_are_dropped_whole_and_counted`, `test_a_turn_is_kept_or_dropped_whole_with_its_queued_follow_ups`, `test_an_entry_with_no_time_is_never_dropped` | mock |
| A commit made by the user OR the agent (background flush, Ctrl-G git-commit, plain `git commit` beside an interactive no-worktree session) records every conversation up to that moment: turns held back for live sub-agents, monitor ticks, and the turn still running | `test_a_commit_carries_every_conversation_while_a_sub_agent_is_still_running`, `test_a_commit_records_every_conversation_even_while_sub_agents_run`, `test_a_commit_made_mid_turn_records_the_running_turn_too`, `test_an_interactive_session_answers_the_commit_flush_request`, `test_the_commit_hook_only_asks_a_session_that_says_it_answers` | real git |
| The user writes DIRECTLY to a sub-agent (Claude and Codex: in its thread; Antigravity: `@name`; OpenCode: `opencode run -s <child>`), while it works or after it finished: message and reply are recorded once, with a note naming the sub-agent, under that thread's own watermark; its tokens and edits are split from the delegated work; the main agent's own messages to it are never the user's | `test_claude_messages_typed_into_a_subagent_are_turns_of_their_own`, `test_codex_messages_typed_into_a_subagent_are_turns_of_their_own`, `test_opencode_messages_sent_to_a_subagents_session_are_turns_of_their_own`, `test_agy_messages_addressed_to_a_subagent_are_turns_of_their_own`, `test_a_direct_message_and_its_reply_are_recorded_once_and_say_who_they_were_with` | real-git + fixture transcripts, verified live on all four backends |
| A commit made while a sub-agent is still answering the user holds what was said so far, and the rest goes to the next commit with only its new tokens; nothing said to one while tracking was off is recorded; an update never claims older talk | `test_a_commit_made_while_a_subagent_answers_the_user_holds_what_was_said_so_far`, `test_words_said_to_a_subagent_while_tracking_was_off_reach_no_commit`, `test_talk_that_predates_recording_it_is_not_claimed_after_an_update` | real-git |
| The main agent gives an EXISTING sub-agent more work in a later turn: its tokens and edits go to the turn that asked, which waits for it, not to the launching turn a commit already holds | `test_claude_a_follow_up_from_the_main_agent_is_its_own_later_turns_work`, `test_codex_a_follow_up_from_the_main_agent_is_its_own_later_turns_work`, `test_opencode_messages_sent_to_a_subagents_session_are_turns_of_their_own`, `test_agy_messages_addressed_to_a_subagent_are_turns_of_their_own` | fixture transcripts, verified live on all four backends |
| Every Markdown heading inside a trace message is pushed down exactly two levels (`#` → `###`, `##` → `####`) — a uniform shift, not a re-basing onto a floor, so the author's own hierarchy survives; capped at level 6; fenced code left verbatim | `test_trace_message_headings_are_pushed_down_two_levels`, `test_a_deeply_nested_message_heading_is_capped_at_six`, `test_trace_heading_nesting_skips_fenced_code_comments` | mock |
| A background wake-up is an EVENT in the trace, never a `## User` block the user never wrote: it renders as a note, is excluded from the commit subject (an all-background commit falls back to `<backend> changes`), and still counts as a turn START for the trace limit | `test_a_background_event_is_never_rendered_as_a_user_message`, `test_a_background_event_starts_a_turn_for_the_trace_limit`, `test_a_background_wake_up_is_not_attributed_to_the_user`, `test_a_real_prompt_alongside_a_background_wake_up_still_owns_the_subject` | mock |
| Summarizer refusals ("I don't have any coding session turns...") are unusable, falling back to the prompt-led subject | `test_summarizer_raises_on_refusal_text`, `test_summary_first_person_content_is_still_usable` | mock |
| A turn force-committed before the agent replied (crash/restart) re-exports when it CONTINUES, so its real final message and edits are committed rather than hidden behind the user-id watermark | `test_turns_after_re_exports_a_turn_that_continued_past_its_force_commit` | mock |
| "No response requested." (Claude's crash filler) never counts as a final message; the restarted process's real reply becomes the turn's final | `test_no_response_requested_filler_is_not_a_final_message` | mock |
| A dangling turn whose only reply is the crash filler stays in-flight (not complete-but-answerless) | `test_filler_only_turn_stays_incomplete` | mock |
| A prompt-only dangling turn (no assistant row yet) is in-flight; the live loop defers it instead of committing a user-message-only trace | `test_prompt_only_dangling_turn_is_in_flight`, `test_prompt_only_turn_defers_until_the_agent_answers` | mock |
| A bare "/compact" user row (recorded without the command-name artifact) opens no turn | `test_bare_compact_command_row_does_not_open_a_turn` | mock |
| A commit's trace never ends with an unanswered user message: force commits trim trailing final-less turns (watermark stays before them), but a SOLE in-flight turn still force-commits on exit | `test_force_commit_trims_trailing_unanswered_turn`, `test_sole_unanswered_turn_still_force_commits_on_exit`, `test_finish_parse_forces_in_progress_commit_on_exit` | mock |

## 9a3. Live background tasks vs the user-commit dialog
| Sequence | Test(s) | Kind |
|---|---|---|
| Liveness from the notification stream: a recent monitor `<event>` with no terminal notification after it = live; terminal ends it; events beyond the horizon age out (launch-counting overcounts: mid-turn completions never notify) | `test_parse_rows_tracks_live_background_tasks_from_the_notification_stream` | mock |
| While a background task is live, the automatic user-commit dialog is REPLACED by a warning (changes could be the user's or the task's; they'll be committed after the next agent turn); the dialog returns once no task is live | `test_live_background_task_replaces_user_commit_dialog_with_warning`, `test_user_commit_dialog_returns_once_background_tasks_end` | mock |

## 9b. Headless background tracker (`-b`, issue #143)
| Sequence | Test(s) | Kind |
|---|---|---|
| `-b` launcher spawns a DETACHED daemon and returns to the shell | `test_start_background_daemon_spawns_and_reports` | mock |
| `-b` RESTARTS a daemon already running (rerun picks up updated code, like `-d`/`--backtrace`); failure to stop the old one refuses to spawn | `test_start_background_daemon_restarts_running`, `test_start_background_daemon_fails_when_old_tracker_will_not_stop` | mock |
| `-b` over the repo lock: a lock-holding BACKGROUND tracker is stopped and replaced; any other holder (interactive session) still refuses | `test_background_rerun_replaces_a_running_background_tracker`, `test_replace_running_tracker_only_replaces_a_background_tracker`, `test_background_refused_when_another_instance_holds_the_repo` | mock |
| `-b` reports failure when the daemon child dies at startup | `test_start_background_daemon_reports_failure_when_child_dies` | mock |
| `-b stop` / `-b status` target the daemon via its handshake | `test_background_status_*`, `test_background_stop_cleans_stale_handshake`, `test_background_run_writes_and_removes_handshake` | mock |
| `-b` refused when another instance holds the repo lock | `test_background_refused_when_another_instance_holds_the_repo` | mock |
| Daemon / proxy write a user event log (`--log-file` / `log_file`): daemon-start, ai-change-detected, commit | `test_background_writes_event_log`, `tests/test_events.py::*` | real-git + unit |
| `agitrack --status` / `-s` reports the running mode (background / interactive / not running; auto/manual; worktree/no-worktree) | `test_repo_status_reports_each_mode`, `test_proxy_status_write_and_clear` | real-git |
| Commit guidance in `-b`: the daemon installs a Claude Code SessionStart hook into `.claude/settings.local.json` (the note proxy mode passes with `--append-system-prompt`, which has no spawn to attach to here) and removes it on stop; `--no-commit-guidance` installs nothing; a non-Claude backend is left alone; every part of the hook command is quoted so a Windows path survives the shell Claude runs hooks through; the hook stays silent when no tracker is running | `test_the_daemon_installs_and_removes_the_commit_guidance_hook`, `test_no_commit_guidance_installs_nothing`, `test_a_non_claude_backend_is_left_alone`, `tests/test_claude_settings.py::*` | real-git + unit |
| Auto-start on new CODE (no commit needed): a finished agent turn that left the tree changed starts the tracker; a turn that changed nothing does not; the opt-out and a lock held by any other aGiTrack both prevent it | `test_a_finished_turn_that_changed_code_starts_the_tracker`, `_a_turn_that_changed_nothing_starts_nothing`, `_auto_start_respects_the_opt_out`, `_auto_start_never_creates_a_second_writer` | real-git |
| `-b stop` disarms every restart path (git pre-commit hook, Claude Stop hook, session note) but leaves the user's standing `autotrack_hook` preference alone | `test_stop_disarms_every_way_tracking_could_restart`, `_stop_does_not_revoke_the_users_standing_auto_start_choice` | real-git |
| One git-editing aGiTrack per repo: `--backtrace commit` refuses while another holds the lock, and gives the lock back when it is done | `tests/test_backtrace_commit.py::test_backtrace_commit_refuses_while_another_agitrack_holds_the_repo`, `_takes_the_lock_and_gives_it_back` | real-git |
| The user's own `.claude/settings.local.json` survives install and removal: other hooks and settings kept, unparsable JSON never rewritten, no empty file or directory left behind | `test_install_keeps_every_other_setting_and_hook`, `_a_settings_file_that_is_not_json_is_never_touched`, `_remove_leaves_no_litter_in_a_repo_that_had_no_claude_dir` | unit |
| A tracker REMEMBERS its repo for the dashboard switcher itself, so a headless start (autotrack hook, script, no TTY, `open_dashboard_on_start` off) is listed even though it opens no dashboard; a registry that raises never takes the tracker down | `test_a_tracker_remembers_its_repo_for_the_dashboard_switcher`, `test_remembering_the_repo_never_breaks_the_tracker` | real-git |
| The switcher lists every repo with a LIVE daemon even if nothing remembered it, and remembers it as it adds it (so it outlives the tracker); a stopped repo is not resurrected by a surviving daemon; a vanished directory is not offered; an unreadable daemon registry still draws the remembered repos | `test_a_repo_with_a_live_tracker_is_offered_even_if_nothing_remembered_it`, `test_a_stopped_repo_is_not_resurrected_by_a_surviving_daemon`, `test_a_live_daemon_for_a_vanished_directory_is_not_offered`, `test_the_switcher_still_draws_when_the_daemon_registry_cannot_be_read` | real-git |
| A tracker whose repository is DELETED stops itself on the next poll (nothing else can reach it: stop works through files that went with the directory); removing `.git` alone does not, and a failed check never does | `test_a_tracker_stops_itself_once_its_repository_is_deleted`, `test_a_tracker_keeps_running_when_only_git_was_removed`, `test_a_tracker_never_stops_because_the_check_itself_failed` | real-git |
| The switcher orders repos MOST RECENTLY UPDATED first, from each repo's reflog mtime; a repo with no reflog falls back to `last_seen`; a tracker restart (which re-stamps `last_seen`) does not reshuffle the list | `test_repos_are_ordered_by_when_they_were_last_updated`, `test_a_repo_with_no_commits_is_ordered_by_when_it_was_last_worked_on`, `test_a_tracker_restart_does_not_reshuffle_the_switcher` | real-git |
| `running_repos` answers "which repos have a live daemon" from the daemon REGISTRY only — never a `ps` scan, since the switcher polls it — and excludes the hub, which belongs to no repo | `test_running_repos_reports_tracked_repos_without_a_process_scan`, `test_running_repos_excludes_the_hub_which_belongs_to_no_repo` | unit |

## 9c. Persistent auto-track pre-commit hook (remind / auto-start on commit)
| Sequence | Test(s) | Kind |
|---|---|---|
| Hook installs (frozen-aware invocation + PATH fallback baked in), chains a project hook, restores on removal | `test_autotrack_precommit_hook_install_remove_and_chain`, `test_autotrack_hook_is_frozen_aware_and_has_path_fallback` | real-git |
| Hook is a no-op inside a linked worktree | `test_autotrack_hook_is_a_noop_inside_a_worktree` | unit |
| `--precommit-sync` records pending AI turns + folds the trace into the triggering commit | `test_precommit_sync_folds_ai_work_into_the_commit` | real-git |
| No AI work since last commit → no footprint (no trailer, no nag) | `test_precommit_sync_no_ai_work_is_a_noop` | real-git |
| Defers to a live tracker (never double-tracks) | `test_precommit_sync_defers_to_a_running_tracker` | real-git |
| Sync auto-starts the daemon in the LAST run's commit mode (persisted); `off` folds but never spawns | `test_precommit_sync_autostart_spawns_daemon`, `test_precommit_sync_off_does_not_spawn_daemon`, `test_background_mode_persist_roundtrip` | real-git |
| **`-b --backend X` RECORDS X** (state file + global default) instead of only resolving it: the state was seeded with the same value, so the "differs?" test never fired and nothing was written. Downstream, the auto-track hook then asked `state.backend`, which RAISES with none recorded, straight into a blanket `except: return 0` — a silent no-op that lost the commit's AI work while `-s` still reported auto-start on; and the daemon the hook spawns is now told `--backend` explicitly (it resolves only the flag or the GLOBAL default, so it died on startup) | `test_a_background_run_records_the_backend_it_was_given`, `test_the_commit_hook_installs_as_soon_as_the_repo_state_names_a_backend`, `test_the_hook_names_the_backend_when_it_auto_starts_the_daemon` | real-git |
| `agitrack -b` explains the auto-start hook + asks enable/off (default on; shows how to remove); re-asks whenever off (incl. after `--remove-hooks`), skips once enabled | `test_background_hook_prompt_enable_off_and_reask_when_off`, `test_background_hook_prompt_skipped_when_scripted` | mock |
| Daemon honors `autotrack_hook`: installs by default, REMOVES the hook when off | `test_daemon_installs_autotrack_hook_by_default_and_skips_when_off` | real-git |
| AUTO fold writes a CLEAN agent commit (prompt/summary subject, one metadata block — not the squash-into-user format) | `test_background_auto_folds_pending_into_a_commit_itself`, `test_noworktree_auto_folds_latent_turn_into_commit` | real-git |
| Daemon AUTO fold waits for the LLM summary, then uses it as the subject | `test_background_auto_fold_waits_for_summary_then_uses_it_as_subject` | real-git |
| AUTO fold bails early (doesn't hang) when the summary worker finished without a note | `test_fold_summary_ready_bails_when_worker_finished_without_note` | real-git |
| Global `summarization_enabled: false` wins in background mode (not shadowed by state default) | `test_global_summarization_disabled_is_not_shadowed_by_state_default` | mock |
| **An OpenCode summarizer uses the SESSION's model, not OpenCode's global default.** The summarizer runs outside the repo by design, so the project's `opencode.json` pin cannot apply; with no `--model` OpenCode fell back to its global default and EVERY summary failed silently (exit 1, provider 403), leaving raw prompts as commit subjects while Claude sessions got real summaries. Claude deliberately still lets its CLI choose (a recorded model can carry a variant suffix `--model` rejects); a configured `summarization_model` still wins | `test_an_opencode_summarizer_uses_the_SESSION_model_not_opencodes_global_default`, `test_a_claude_summarizer_still_lets_the_cli_pick_its_own_default`, `test_a_configured_summarization_model_still_wins` | real-git |
| **…in the DAEMON too.** The proxy and the background tracker each build their own summarizer; fixing only the proxy left every `-b` OpenCode commit with a raw-prompt subject and `summarizer backend exited with 1` in `background.log` | `test_the_DAEMONS_summarizer_also_uses_the_session_model_on_opencode`, `test_the_DAEMONS_summarizer_still_lets_claude_choose` | real-git |
| `agitrack --remove-hooks` removes all aGiTrack hooks, restores chained originals | `test_remove_all_installed_hooks_removes_everything_and_restores_chains`, `_noop_when_none` | real-git |
| **…including the `reference-transaction` half of the base-commit guard.** The guard installs as TWO hooks but the opt-out removed only `pre-commit`, so an explicit "remove everything" left an aGiTrack hook running on every ref update (commit, branch, fetch, checkout, reset) and the user's own hook shadowed in `.agitrack-orig` — under a printed "Any chained project hooks were restored." | `test_remove_all_installed_hooks_also_removes_the_REFERENCE_TRANSACTION_guard` | real-git |
| `.agitrack/` git-ignored before the daemon/hook write state (no `git add -A` leak) | `test_precommit_sync_git_ignores_agitrack_dir` | real-git |
| **Session discovery is strictly repo-scoped — no cross-repo trace/token contamination** | `test_claude_session.py::test_session_discovery_is_strictly_repo_scoped`, `test_opencode_session.py::test_session_belongs_to_repo` / `_no_matching_directory_returns_no_sessions` | real-git + mock |

## 10. Integration / merge / conflict
| Sequence | Test(s) | Kind |
|---|---|---|
| Committed-but-unmerged work integrates into base | `test_committed_but_unmerged_work_is_integrated` | real-git |
| Conflict → abort + resolve-options prompt | `test_integrate_conflict_aborts_and_prompts_resolve_options`, `test_integrate_conflict_prompts_then_starts_agent_merge` | real-git |
| Conflict "leave for later" keeps work unintegrated | `test_integrate_conflict_leave_for_later_keeps_work_unintegrated` | real-git |
| **…and is REMEMBERED**: the box is raised from a background poll, so an unrecorded answer meant the same question returned every couple of seconds (measured live at 1s, 3s, 4s after dismissal). The answer is keyed to the (base tip, session tip) pair, so a new turn or an advanced base still asks — and the menu's own "integrate this session" forces the question rather than being met with silence | `test_leave_for_later_is_remembered_so_the_conflict_box_stops_coming_back` | real-git |
| Conflict on exit → left for next startup | `test_integrate_conflict_on_exit_leaves_for_startup` | real-git |
| `--delay-merge`: defer until explicit menu choice | `test_delay_merge_defers_integration_and_names_working_dir`, `test_delay_merge_menu_choice_integrates`, `test_delay_merge_off_integrates_immediately` | real-git / mock |
| Resolve-conflict dispatch (auto / manual / leave) | `test_prompt_resolve_conflict_dispatches_auto/manual`, `_leave_does_not_merge` | mock |
| Idle worktrees re-sync onto advanced base | `test_switch_all_idle_sessions_skips_running_ones`, `test_align_session_to_base_skips_conflicting_base` | real-git |
| "Integrate this session" refused mid-turn / no-worktree guard | `test_integrate_active_session_refuses_mid_turn_and_without_worktree` | mock |

## 11. Exit flow
| Sequence | Test(s) | Kind |
|---|---|---|
| Always confirm, even with nothing pending | `test_exit_always_confirms_even_when_nothing_pending` | mock |
| Confirm declined → keep running | `test_exit_confirm_declined_keeps_running` | mock |
| Background sessions running → second confirm names them | `test_confirm_terminate_background_sessions_prompts_and_names_them`, `_no_prompt_when_all_idle` | mock |
| **Esc on ANY finalize popup (user-commit/copy/merge) → abort whole exit** | `test_esc_on_a_popup_during_exit_finalize_aborts_the_whole_exit` | mock |
| Double-Ctrl-C → force exit but still finalize | `test_double_ctrl_c_finalizes_before_exiting` | mock |
| Ctrl-C inside a popup routes through the exit flow | `test_select_popup_ctrl_c_routes_through_exit_flow` | mock |
| Finalize commits the latest turn non-interactively | `test_finalize_pending_work_commits_non_interactively` | mock |
| Exit asks keep-or-delete worktrees (default keep); delete only fully-merged | `test_exit_keeps_fully_merged_worktree`, `test_exit_worktree_prompt_lists_paths_and_caches_decision`, `test_finalize_worktree_on_exit_deletes_merged_when_user_chooses`, `test_finalize_worktree_on_exit_delete_choice_keeps_unintegrated` | real-git |
| The keep/delete question covers EVERY session worktree, idle ones included (relocated-away, stopped, or left by a previous run) | `test_the_exit_question_names_the_worktrees_no_session_has_open`, `test_choosing_delete_on_exit_removes_the_idle_worktrees_too`, `test_choosing_delete_on_exit_keeps_an_idle_worktree_that_still_holds_work` | real-git |
| Exit/no-worktree cleanup announces "Deleting worktree…" before the (slow) removal | `test_finalize_worktree_on_exit_announces_deletion`, `test_present_pending_noworktree_cleanup_deletes_on_confirm` | real-git |
| Persist resume pointer (last active, even if not primary / worktree kept) | `test_exit_persists_resume_pointer_*` | mock |
| `exit`/`quit` command routes through the unified flow | `test_exit_command_routes_through_unified_exit_flow`, `_cancelled_does_not_request_exit` | mock |
| Signal teardown (terminal closed) keeps a worktree with leftover files | `test_handle_exit_signal_*` *(posix-only: SIGHUP/SIGTERM delivery)* | mock |

## 11b. Startup & reactor composition (`tests/test_startup_composition.py`)
The whole of `ProxyRunner.run()` and `_loop` driven end to end against a real git repo, with only
the three platform boundaries faked (`tests/harness.py`). Every other row in this matrix tests a
METHOD; these test the SEQUENCE, which is where a bug survives a green suite — each method is
correct and only the order or the wiring is wrong. The recorded precedent is a fix applied to
`_new_session`'s resume path but not to the `run()` → `_spawn()` startup path.

| Sequence | Test(s) | Kind |
|---|---|---|
| Launch reaches the reactor having spawned exactly one backend child in the repo | `test_startup_runs_to_the_reactor_and_spawns_the_backend` | real-git |
| **Startup stages the backend resume BEFORE spawning** (else `_should_continue_session` reads the stale recorded dir, calls our own session a stranger, and silently starts a fresh one) | `test_startup_stages_the_backend_resume_before_spawning` | real-git |
| `--new-session` skips resume staging | `test_startup_skips_resume_staging_for_a_forced_new_session` | real-git |
| Startup ORDER is pinned: screen → spawn → watcher → git worker → reconcile → hooks → first paint → reactor | `test_startup_sequence_order_is_stable` | real-git |
| Terminal enters raw mode and is restored (incl. after a reactor crash, which still writes a crash report) | `test_startup_puts_the_terminal_in_raw_mode_and_restores_it`, `test_startup_restores_the_terminal_even_when_the_reactor_crashes` | real-git |
| Management lock released, so a second launch succeeds | `test_startup_releases_the_lock_so_a_second_launch_succeeds` | real-git |
| Proxy status written while live, cleared on exit | `test_startup_records_the_proxy_status_and_clears_it_on_exit` | real-git |
| Worktree vs `--no-worktree`: the child's cwd is the worktree / the base checkout | `test_worktree_startup_runs_the_agent_inside_the_worktree`, `test_no_worktree_startup_runs_the_agent_in_the_base_repo` | real-git |
| Commit guidance reaches the real spawn argv and names this session's worktree; `--no-commit-guidance` omits it | `test_commit_guidance_reaches_the_real_spawn_command`, `test_no_commit_guidance_omits_the_note` | real-git |
| Reactor drains real backend output through all five phases onto the screen | `test_reactor_drains_real_backend_output_through_all_five_phases` | real-git |
| Reactor forwards keystrokes to the backend | `test_reactor_forwards_keystrokes_to_the_backend` | real-git |
| Backend exits on its own → relaunch + resume; keeps dying → crash-loop guard stops with a notice | `test_reactor_relaunches_a_backend_that_exits_on_its_own`, `test_reactor_gives_up_on_a_backend_stuck_in_a_crash_loop` | real-git |
| The harness's fakes still satisfy the platform Protocols | `test_fakes_satisfy_the_platform_protocols` | mock |

## 11c. Backend parity (`tests/test_backend_parity.py`, `tests/test_turn_end_detection.py`)
Structural checks that every registered backend implements the same contract, so "works on Claude"
can no longer silently mean "does nothing on Codex or OpenCode". The runner reaches most backend methods via
`getattr(..., None)`, which turns a missing one into a SILENT degradation. Parameterized over
`available_backends()`, so a new backend is covered the moment it is registered — which is exactly how
Codex arrived with no edit to this file's parity rows.

| Sequence | Test(s) | Kind |
|---|---|---|
| Every backend implements the whole `ProxyAgent` contract, with matching signatures | `test_every_backend_implements_the_whole_proxy_agent_contract`, `test_every_backend_matches_the_contract_signatures` | mock |
| `retarget_working_dir` is part of the DECLARED contract (it was called on every backend while declared nowhere) | `test_retarget_working_dir_is_part_of_the_declared_contract` | mock |
| Every backend offers a turn-end liveness signal (transcript path OR direct activity mtime) | `test_every_backend_offers_a_turn_end_liveness_signal` | mock |
| Liveness lookups answer None (never raise) for an empty/unknown session — they are polled from the reactor | `test_liveness_signals_are_safe_on_an_unknown_session` | mock |
| Unknown backend name raises rather than substituting one | `test_unknown_backend_raises_rather_than_substituting_one` | mock |
| Spawn command starts with the backend binary and honours a launch wrapper | `test_spawn_command_starts_with_the_backend_binary`, `test_spawn_command_honours_a_launch_wrapper` | mock |
| **Turn end: a quiet sub-agent must not read as the turn ending** (else a half-finished turn is committed) — every backend | `test_a_quiet_subagent_does_not_read_as_the_turn_ending` | mock |
| **Turn end: a chattering idle heartbeat must not prevent it** (else NOTHING is ever committed) — every backend | `test_a_chattering_idle_heartbeat_does_not_prevent_the_turn_from_ending` | mock |
| OpenCode's signal is session-scoped, read-only, and degrades to None on any store problem | `test_opencode_reports_activity_from_its_session_store`, `test_opencode_activity_is_none_when_the_store_is_unusable`, `test_opencode_never_writes_to_the_users_database` | mock |
| OpenCode's model comes from its session store (its event stream names none) | `test_opencode_resolves_the_model_from_its_session_store`, `test_opencode_model_lookup_tolerates_an_unexpected_store_shape` | mock |
| Codex: the interactive TUI's record shape (role messages, not the `exec` events) yields the prompt, reply and edits | `test_a_tui_turn_recovers_the_prompt_from_role_messages`, `test_the_tui_records_file_edits_as_item_completed_filechange` | mock |
| Codex: harness context blocks injected as `role: user` are not the user's prompt | `test_concatenated_context_blocks_are_not_the_users_prompt`, `test_prose_that_merely_contains_a_tag_is_still_a_prompt` | mock |
| Codex: cached input and reasoning are split out of the totals they are nested inside | `test_usage_splits_cached_input_and_reasoning_out_of_their_totals`, `test_a_turn_sums_its_token_counts_and_keeps_the_last_context` | mock |
| Codex: a spawned sub-agent's own thread is counted but never listed as a resumable session | `test_a_spawned_subagent_is_recorded_and_its_tokens_folded_in`, `test_a_subagent_thread_is_never_listed_as_a_resumable_session` | mock |
| Codex: worktree trust is propagated only from an already-trusted base repo | `test_trust_is_only_propagated_from_an_already_trusted_base_repo` | mock |

## 11d. Live backend smoke (`tests/test_live_backends.py`, `-m live`)
The only tests that call the REAL backend CLIs, and therefore the only ones that can catch a CLI
changing its output format under us — mocks assert the shape we believed was true when we wrote
them. Excluded from the default run and from CI (they need the backend installed and
authenticated and cost real tokens); each skips itself when its binary is absent. Run `pytest -m
live`. They found OpenCode reporting no model on the very first run, and cover Claude, Codex and
OpenCode (each pinned to its cheapest model tier so a smoke test never bills a frontier model).

| Sequence | Test(s) | Kind |
|---|---|---|
| A bare run returns usable text and exits cleanly | `test_a_bare_run_returns_usable_text` | live |
| A bare run reports its model and non-zero token counts (the fields every commit records) | `test_a_bare_run_reports_its_model_and_token_usage` | live |
| The backend's self-update command names the real binary | `test_the_update_command_names_the_real_binary` | live |

## 12. Session sharing
| Sequence | Test(s) | Kind |
|---|---|---|
| Share / list / read back | `test_share_lists_and_reads_back`, `test_share_runs_in_background_without_blocking` | real-git |
| Resume shared (fetch / already-live / name prompt / errors) | `test_shared_resume_*` | real-git |
| Share-behind → overwrite + reshare / cancel | `test_share_behind_offers_overwrite_and_reshares`, `_cancel_leaves_shared_copy_untouched` | real-git |
| Unshare (confirm, retries, fallbacks, lineage) | `test_unshare_*` | real-git |
| Share every session from the command line: `agitrack share` (= `--share-sessions`, takes `--overwrite-shared` / `--yes`, also after `--repo`); the dashboard's shared-sessions panel explains it | `test_agitrack_share_is_the_command_form_of_share_sessions`, `test_the_shared_sessions_panel_says_how_to_share_from_the_command_line` | unit (stubbed share) + page markup |

## 12b. Learning page (dashboard `/learn`, `tests/test_learn.py`)
The dashboard's learning coach: the user opens `/learn`, taps how much time they have (5/15/30 min)
and how they feel (fresh/okay/tired), optionally picks whose traces to learn from (their own,
a teammate's, or the whole team) and a period, and presses one button. The backend agent reads a
digest of those interaction traces, assesses the learner, identifies knowledge gaps, and proposes
3-4 sized lesson suggestions; tapping one (behind a full-screen processing overlay) generates a step-by-step lesson
(3-7 small steps walked one at a time; links, quiz and an in-page exercise unlock at the end,
with the exercise answered in the page and reviewed by the aGiTrack coach). Progress
(opened, completed, time on page, quiz score, exercise attempts) is tracked automatically per
GitHub user in `.agitrack/learning.json`, and optionally synced to git
(`refs/agitrack/learning-progress`) like shared sessions. The coach engine (backend + model) is
selectable on the page and persisted as `learning_backend` / `learning_model` in the repo config.
The page is served by BOTH dashboards: the live server and the backtrace reconstruction (where a
directory that is not a git repo still gets the full page, with progress sync reported unavailable).

| Sequence | Test(s) | Kind |
|---|---|---|
| The page fits a phone exactly (no horizontal scrollbar): progress rows wrap and their titles shrink, and the stat tooltip anchors to the stats ROW capped at its width — an absolutely positioned bubble adds scrollable overflow even while invisible | `test_learn_page_fits_a_phone_width_exactly` | real-git |
| Engine resolution: config keys > latest session backend/model; cross-backend model dropped; none → clear error | `test_resolve_prefers_config_over_latest_session`, `_falls_back_to_latest_session`, `_config_model_wins`, `_without_any_backend_raises` | real-git |
| Engine resolution when nothing is configured and no session ever ran here (backtrace mode): the single installed agent CLI is used; two installed are not guessed between and the payload routes the page to its picker; none installed says install one | `test_the_only_installed_backend_is_used_when_nothing_is_configured`, `_two_installed_backends_are_not_guessed_between`, `_an_unresolvable_backend_offers_the_picker_instead_of_a_dead_end`, `_no_backend_installed_at_all_says_install_one` | real-git |
| Engine picker persists to / clears from the config; global by default so the choice covers the next repo too, per-repo when asked or when the repo already pins it; a global save clears a shadowing repo pin; unknown backend or scope refused | `test_set_learning_config_roundtrip`, `_the_engine_choice_defaults_to_every_repo`, `_a_repo_that_already_pins_the_engine_keeps_its_own`, `_saving_globally_clears_a_repo_pin_that_would_shadow_it`, `_the_panel_is_told_which_file_holds_the_pin`, `_rejects_unknown_backend` | real-git |
| Check-in → suggestions: digest covers prompts/insights/files/README/progress; capped; persisted per GitHub user; agent failure and empty window surface as in-page errors; one agent call at a time | `test_digest_*`, `test_suggest_persists_profile_per_user`, `_reports_agent_failure_as_error`, `_with_no_turns_explains_instead_of_calling_agent`, `test_agent_lock_reports_busy` | real-git |
| Suggestion → lesson: normalized (bad links dropped, quiz validated, exercise attached), stored under the learner | `test_lesson_generation_normalizes_and_persists`, `test_unknown_suggestion_is_an_error` | real-git |
| Automatic progress: time accumulates, quiz results stored, completion closes the linked gap | `test_progress_tracks_time_quiz_completion_and_closes_gap` | real-git |
| Exercise: aGiTrack coach review logs the attempt and a pass marks it done; skip via progress | `test_exercise_check_logs_attempt_and_marks_done`, `test_exercise_skip_via_progress` | real-git |
| Follow-up chat appends bounded history | `test_lesson_chat_appends_bounded_history` | real-git |
| Progress sync: opt-in toggle writes the orphan ref and pushes to origin; works offline; two users coexist; disable stops pushing | `test_sync_progress_writes_ref_and_pushes_to_origin`, `test_sync_without_remote_still_records_locally`, `test_two_users_coexist_on_the_sync_ref` | real-git |
| New machine / fresh clone: empty local profile is restored from the synced ref on first page load, sync re-enabled; never overwrites local progress; reported once | `test_progress_restores_on_a_new_machine` | real-git |
| "Start over" clears stale suggestions (new commits / changed filters) but keeps lessons, gaps, assessment | `test_reset_suggestions_clears_picks_but_keeps_progress` | real-git |
| Delete a lesson from the progress history (two-step confirm in the UI); closed gaps stay closed; unknown id → in-page error | `test_delete_lesson_removes_it_but_keeps_gaps` | real-git |
| Branch selector: the trace slice (and check-in context) is per git ref, validated server-side and passed through the shared dispatcher | `test_handle_learn_post_dispatches_and_404s`, `test_suggest_persists_profile_per_user` (context) | real-git |
| (Almost) no captured trace → no agent call; notice explains --backtrace / running sessions through aGiTrack; starter topics offered and flow into the normal lesson pipeline; a later real-trace suggest clears the notice | `test_suggest_with_little_trace_offers_starter_topics_without_agent_call` | real-git |
| No duplicate picks: digest lists completed AND in-progress lessons as no-repeat; near-duplicate suggestions are dropped server-side (kept only if the model duplicated everything) | `test_suggest_drops_picks_duplicating_recent_lessons`, `test_digest_lists_in_progress_lessons_as_no_repeat` | real-git |
| Identity: GitHub login with git user.name fallback | `test_learner_id_falls_back_to_git_user_name` | real-git |
| Page + routes served over HTTP (GET /learn, /learn/state; POSTs return in-page errors, never 500) | `test_learn_html_contains_the_page`, `test_dashboard_serves_learn_routes` | real-git |
| Unavailable-feature / error notices show as a fixed toast, visible from anywhere on the page (click dismisses) | `test_flash_notices_are_a_fixed_toast` | real-git |
| Backtrace mode: learn works without a git repo (repo=None; sync reported unavailable), shared POST dispatcher routes and 404s | `test_learn_works_without_a_git_repo`, `test_handle_learn_post_dispatches_and_404s` | real-git + plain-dir |
| Backtrace server end-to-end: /data efficiency insights over reconstructed turns; /learn carries the frozen "based on backtracing" warning strip; state (no branches, sync unavailable); suggestions personalized from the reconstruction | `test_backtrace_server_serves_learn_with_banner_and_insights` | plain-dir + HTTP |
| Re-running `--backtrace` restarts a running daemon on the same port (like `-d`); a cold start pins no port | `test_backtrace_start_restarts_a_running_daemon_on_the_same_port`, `test_backtrace_cold_start_does_not_request_a_port` | mock |
| The reconstruction lists AGENT turns only: a prompt the agent never answered (an interrupted message, then a re-ask) is joined to the turn that DID answer instead of appearing as its own user-only entry, and a trailing unanswered prompt (the turn in flight) waits rather than showing empty; an interrupted turn that spent tokens or changed files is real history and keeps its own entry | `test_a_prompt_the_agent_never_answered_joins_the_turn_that_did`, `test_an_unanswered_prompt_with_nothing_after_it_is_not_listed_yet`, `test_an_interrupted_turn_that_did_work_is_still_its_own_entry` | mock |
| The backtrace daemon keeps up with new sessions without burning CPU: a stat-only signature polls the transcripts (files = a session gained turns, dirs = one may have appeared, only the latter re-discovers), rebuilds are floored at a minute and re-read ONLY the sessions whose transcript moved (in-process memo keyed by stat identity, so no result outlives the code that made it), and the handler renders whatever view was last built | `test_watch_signature_separates_files_from_directories`, `test_rebuild_reprocesses_only_the_sessions_that_changed`, `test_served_view_follows_the_rebuilt_one` | mock |
| Backtrace log opens with an explainer of what its entries are (reconstructed turns, unhidden only under the BACKTRACE flag); log subject lines truncate at word ends with an ellipsis, never bare mid-word — both the client-side cap AND the reconstruction's server-side subject builder | `test_backtrace_log_explains_what_the_entries_are`, `test_subject_truncation_cuts_at_word_ends`, `test_backtrace.py::test_subject_truncates_at_word_ends_with_ellipsis` | real-git |
| Asking for a turn's file diff in BACKTRACE when none was recovered explains why (the reconstruction reads only the agent's file-editing tool calls, so shell commands, formatters and generated files leave nothing to recover) and points at running the agent through aGiTrack — the live dashboard's plain "no changes to show" is unchanged | `test_backtrace_explains_an_empty_diff_instead_of_claiming_no_changes` | real-git |
| Backtrace tracked-lines card admits it can undercount (reconstruction sees only edit tool calls, not shell/formatter changes) with the full reason as a tooltip; the non-tracked card and bar row — structurally always zero in backtrace — are dropped, not rendered as dead zeros | `test_backtrace_lines_card_admits_undercount_and_drops_nontracked` | real-git |
| Dashboard first paint never waits on the network (no shared-ref fetch in the "/" response; polls fetch instead), so the loading screen, not a blank tab, covers slow starts | `test_first_paint_never_fetches_the_shared_ref` | real-git |
| An expanded commit is plain page content: no frame, no scroll region of its own (it scrolled separately from the page and read as a nested pane), and no second vertical rule beside the log's timeline rail — and ONE rule now covers both the commit log and the files view, which rendered the same element, matched none of it and showed messages in the page's large body font. The `#trace` deep link therefore parks the Interaction Trace heading itself under the sticky chrome, since there is no inner box left to scroll. Footer is just aGiTrack + website + GitHub | `test_expanded_commit_message_has_no_box_and_reads_the_same_everywhere`, `test_footer_is_just_the_name_and_the_two_links`, `test_export.py::test_export_disables_filters_and_cans_learn_actions` | real-git |
| Commit-message paragraphs reflow to the column: consecutive source lines are ONE paragraph whose hard breaks are dropped when the layout wraps them further (and kept verbatim when they fit); blank-line paragraph breaks and the aGiTrack metadata block always keep their breaks; re-decided on resize | `test_commit_message_paragraphs_reflow_when_the_column_is_narrower` | real-git |
| Phone layout gives content the full screen (6px gutters, narrowed log rail with concentric dots) and no page ever scrolls sideways — a space-less subject breaks instead of widening the row | `test_phone_layout_uses_the_full_width` | real-git |
| The shell-mode boot loader stays visible through the /data crunch: its rules are id-scoped so the body's own "booting" state class can never match them and hide the whole page | `test_boot_loader_is_not_hidden_by_the_body_state_class` | real-git |
| Log pager pages by number: windowed page buttons with … gaps, first/last jumps, and a go-to-page box; every jump lands on a (page−1)×PAGE_SIZE offset so the static demo's pre-baked log pages resolve; while the page fetch is in flight a floating "loading…" badge (filter-badge look) hangs below the page selector | `test_log_pager_has_numbered_pages_first_last_and_a_goto_box` | real-git |
| `--backtrace commit` counts every turn ONCE in a repo that used aGiTrack for part of its life: turns already committed by aGiTrack (matched via backend_session_id + conversation_anchor, and by turn id across forks) are not re-attributed, and a forked/resumed conversation that replays earlier turns contributes each turn once — so no trace is printed twice and no tokens are summed twice; only commits matched to NON-tracked agent turns are annotated | `test_turns_already_committed_by_agitrack_are_not_counted_again`, `test_a_forked_conversation_contributes_each_turn_once` | real-git |

## 12c. Static demo export (`agitrack -d export`, `tests/test_export.py`)
A server-free copy of the dashboard + learn page for static hosts (powers the public demo at
agitrack.core-aix.org/dashboard/, rebuilt by `.github/workflows/pages.yml` on each push to main). That
workflow re-asserts the "GitHub Actions" Pages source on every run and refuses to deploy a site without
`dashboard/index.html`: the legacy `main:/docs` branch build publishes docs/ alone, so if the source drifts
back to it the public demo 404s.
| Sequence | Test(s) | Kind |
|---|---|---|
| Export is complete: every /data granularity, every /log page for every sort, every in-scope commit's /diff, the whole file browser (filelog + per-change filediff) baked as files | `test_export_writes_a_complete_static_site` | real-git |
| The demo ships the last 30 days (anchored to the newest commit, never empty), not all time: log pages, embedded first paint, and baked diffs are scoped; the banner and the disabled range dropdown say "last 30 days" | `test_export_scopes_the_demo_to_the_last_30_days` | real-git |
| The fetch shim is installed before any page script runs | `test_export_shim_installs_before_the_page_script` | real-git |
| Honest degradation: demo banner + install hint on both pages, filter controls disabled, agent-driven learn POSTs answered with the install hint; tapping a disabled filter or the reset button flashes the same demo note as a fixed toast (learn-page style, click to dismiss) | `test_export_writes_a_complete_static_site`, `test_export_disables_filters_and_cans_learn_actions` | real-git |
| The `#trace` deep link maximizes the expanded commit: the window parks the ENTRY under the chrome that is ACTUALLY stuck (the filter bar is sticky on desktop but scrolls away on a phone) and the message box scrolls internally to its Interaction Trace; corrections scroll instantly, so the view never overshoots and creeps back | `test_export_disables_filters_and_cans_learn_actions` | real-git |
| Learn profile fallback: the store's single non-empty profile ships when the exporting identity has none (how CI exports the checked-in fixture) | `test_export_learn_state_falls_back_to_the_single_store_profile` | real-git |
| CLI: `-d export --export-dir` writes the site and reports the path | `test_cli_export_writes_the_site` | real-git |

## 12d. Non-interactive modes: JSON loop and the UI bridge (`tests/test_bridge_protocol.py`)
`--json`, `--prompt` and `--ui-bridge` all drive `shell/runner.py`, and the bridge is the transport
the **VSCode extension** uses for every session it opens. A regression breaks every extension user
at once and does it silently — the editor just never receives the event it is waiting for. In
bridge mode stdout IS the protocol channel, so nothing may be printed as free text.

| Sequence | Test(s) | Kind |
|---|---|---|
| `:exit` / `:quit` end the session | `test_exit_commands_end_the_session` | real-git |
| `:status` / `:unstaged` answer as notices, never as stray stdout | `test_status_reports_a_clean_tree_as_a_notice`, `test_unstaged_reports_when_there_is_nothing_intentionally_unstaged`, `test_unstaged_lists_the_declined_files` | real-git |
| `:new-session` mints an id and announces it in a `ready` frame (the editor keys its view on it) | `test_new_session_mints_an_id_and_announces_it` | real-git |
| Unknown command warns instead of failing; a command with args dispatches on the verb alone | `test_an_unknown_command_warns_instead_of_failing`, `test_a_command_with_arguments_dispatches_on_the_verb_alone` | real-git |
| Backend switch: unknown / not-installed warn and change nothing; a real switch stashes the outgoing conversation and announces the new backend | `test_switching_to_an_unknown_backend_warns_and_changes_nothing`, `test_switching_to_an_uninstalled_backend_warns_with_an_install_hint`, `test_switching_backend_remembers_the_outgoing_conversation`, `test_switching_backend_announces_the_new_backend_to_the_editor` | real-git |
| `:summarizer on/off` is case-insensitive and persists globally; an unknown argument changes nothing | `test_summarizer_toggle_is_case_insensitive_and_persists_globally`, `test_an_unknown_summarizer_argument_does_not_change_the_setting` | real-git |
| Transport survives a partial/malformed frame and ignores unknown frame types; closed stdin becomes an exit so the loop always unblocks | `test_the_reader_survives_a_partial_or_malformed_frame`, `test_a_frame_of_an_unknown_type_is_ignored_not_queued`, `test_closed_stdin_becomes_an_exit_so_the_loop_always_unblocks` | mock |

## 12e. Trace fidelity and silent-failure edge cases (`tests/test_slash_directives.py`, `tests/test_session_switch_summary.py`, `tests/test_edge_cases.py`)
Cases that fail without printing anything — the user only finds out later, from a history that is
missing a turn or attributes it to the wrong model.

| Sequence | Test(s) | Kind |
|---|---|---|
| A slash command whose ARGS are prose (`/goal …`, `/loop …`, a skill) is recorded with its full instruction — decided from the arguments, not a list of command names | `test_a_command_with_args_followed_by_work_is_recorded_with_its_instruction`, `test_the_rule_is_not_a_list_of_known_command_names`, `test_multiline_arguments_are_preserved` | mock |
| **Recorded even with no reply yet** — typed mid-tool-call, or as the last row of the transcript. Requiring a reply dropped exactly the ordinary uses (steering work in progress) | `test_an_instruction_is_recorded_even_when_no_reply_has_arrived_yet`, `test_an_instruction_typed_mid_turn_is_recorded` | mock |
| …and the exclusions: no args at all, or a single bare token (`/model sonnet`, `/goal clear`) — a parameter or control word, not a request, and an unanswered turn defers commits; `/compact` is still never a turn | `test_a_command_with_no_arguments_is_not_a_prompt`, `test_single_token_arguments_are_configuration_not_an_instruction`, `test_a_control_word_argument_is_not_an_instruction`, `test_compact_is_still_never_a_turn` | mock |
| A directive opens the first turn of a conversation, or its own turn mid-conversation; a following prompt gets its own turn; `/init`-style expansion is unchanged | `test_a_directive_can_open_the_very_first_turn_of_a_conversation`, `test_a_directive_mid_conversation_opens_its_own_turn`, `test_a_following_prompt_gets_its_own_turn`, `test_an_expanding_command_keeps_its_expansion_behaviour` | mock |
| A directive turn is a REAL turn: billed and attributed like any other, and an `/init`-style expansion with args still prefers the instruction text | `test_directive_turns_carry_their_tokens_and_model`, `test_an_expanding_command_with_args_prefers_the_instruction` | mock |
| **Agent-native session switch (`/clear`, `/resume`, OpenCode's picker) discards the OLD conversation's pending summary and rolling summary** — else its result is applied and reported against the new conversation, and the stale rolling summary poisons every later summary | `test_a_native_switch_discards_the_old_conversations_pending_summary`, `test_a_native_switch_clears_the_rolling_session_summary` | real-git |
| …and the guard is narrow: staying on the same conversation, or a stale sibling, keeps the state | `test_staying_on_the_same_conversation_keeps_the_summary_state`, `test_a_stale_sibling_conversation_does_not_trigger_a_switch` | real-git |
| A transcript read mid-append (torn trailing line, corrupt middle line, undecodable byte) keeps every completed turn | `test_a_half_written_trailing_line_does_not_lose_the_completed_turns`, `test_a_corrupt_line_in_the_middle_does_not_discard_what_follows`, `test_a_prompt_containing_a_lone_surrogate_does_not_crash_the_parser` | mock |
| Empty / blank-only / missing transcripts are not errors | `test_an_empty_transcript_is_not_an_error`, `test_a_transcript_of_only_blank_lines_yields_no_turns`, `test_a_missing_transcript_returns_nothing_rather_than_raising` | mock |
| Token accounting: every field sums, `context` is a level (not summed), a message's usage is counted once, `<synthetic>` never becomes the turn's model | `test_token_usage_sums_every_field_when_added`, `test_adding_usage_takes_the_latest_context_rather_than_summing_it`, `test_a_turns_tokens_are_counted_once_per_message`, `test_a_synthetic_model_marker_never_becomes_the_turns_model` | mock |
| Commit messages survive emoji / multi-script / control characters / very long subjects | `test_a_commit_message_survives_awkward_text` | real-git |
| Bracketed paste split across reads is still recognised; pasted content reaches the backend byte-for-byte and a pasted newline/Ctrl-C is never interpreted | `test_bracketed_paste_markers_are_recognised_when_split_across_reads`, `test_pasted_content_reaches_the_backend_byte_for_byte`, `test_a_paste_split_mid_stream_still_forwards_everything` | mock |
| Signal control bytes never reach the backend; ordinary bytes pass through untouched | `test_signal_control_bytes_are_never_forwarded_to_the_backend`, `test_ordinary_bytes_pass_through_untouched_when_not_capturing` | mock |

## 12f. Headless recovery (`agitrack --recover`, `tests/test_recovery.py`, `tests/test_recovery_report.py`)
Eager, standalone recovery of work left by a session that exited abruptly — the editor window
closed mid-turn, or the process SIGKILLed. The agent's work survives on disk (uncommitted changes
in the session worktree, plus the backend transcript) but is neither committed nor merged; the
normal recovery is lazy (the next launch reconciles it), and this makes it immediate so the
editor extension can run it the moment a session closes.

The policy hinges on one distinction: a FINISHED turn is committed and merged, an ABORTED or
still-in-flight turn is left strictly alone. Getting that backwards commits half a turn.

| Sequence | Test(s) | Kind |
|---|---|---|
| Latest turn finished → commit its changes, then merge (skipping the merge on conflict) | `test_finished_turn_is_committed_and_merged` | real-git |
| Latest turn finished and summarization on → the commit is summarized | `test_finished_turn_is_summarized_when_enabled` | real-git |
| **Latest turn aborted / still in flight → changes left untouched and the session flagged** — never commit a half-finished turn | `test_aborted_turn_is_left_untouched` | real-git |
| Work already committed but unmerged → merged, as startup reconciliation does | `test_committed_but_unmerged_work_is_integrated` | real-git |
| A live aGiTrack holds the repo lock → recovery no-ops (it must never commit under a running agent) | `test_recovery_skips_when_a_live_session_holds_the_lock`, `test_recover_returns_skipped_busy_when_lock_not_acquired`, `test_recovery_does_not_run_while_a_live_session_holds_the_lock` | real-git |
| A SIGKILLed session's `flock` is released by the kernel, so recovery can take the repo (the premise the whole feature rests on) | `test_a_sigkilled_session_frees_the_repo_lock_for_recovery` | real-git |
| No worktrees / nothing pending → clean no-op | `test_nothing_to_recover_with_no_worktrees`, `test_summary_nothing_to_recover` | real-git |
| A worktree mid-merge, or one that raises, is FLAGGED for attention rather than silently skipped | `test_recover_one_flags_mid_merge_worktree`, `test_recover_one_exception_adds_to_flagged_once`, `test_recover_locked_handles_worktree_list_exception` | real-git |
| The report says what happened (recovered / integrated / flagged / skipped-busy) | `test_recovery_report.py::test_summary_*`, `test_did_work_*` | mock |
| Scope: `--no-worktree` sessions are deliberately NOT auto-committed (agent edits are intermixed with the user's own) | documented in `recovery.py`; enforced by the worktree-only scan in `test_nothing_to_recover_with_no_worktrees` | real-git |

## 12g. Backtrace daemon lifecycle (`agitrack --backtrace`, `tests/test_backtrace_daemon.py`)
The daemon's handshake file is its whole notion of "am I running": a JSON record naming a pid and
a URL. Every row here is about that record staying honest — a stale one makes every later
`--backtrace` believe a daemon is already running, permanently, since nothing else removes it.

| Sequence | Test(s) | Kind |
|---|---|---|
| `status` with no daemon / with a live one (names its URL and pid) | `test_status_reports_nothing_when_no_daemon_has_run`, `test_status_names_the_url_and_pid_of_a_live_daemon` | real-proc |
| `status` does not report a daemon whose process is gone | `test_status_does_not_report_a_daemon_whose_process_is_gone` | real-proc |
| **A stale record is cleared, so a new daemon can start** (otherwise the feature is bricked for good) | `test_a_stale_handshake_is_cleared_so_a_new_daemon_can_start` | real-proc |
| A corrupt / non-object / pid-less handshake reads as "no daemon" rather than raising | `test_a_corrupt_handshake_is_treated_as_no_daemon`, `test_a_handshake_that_is_not_an_object_is_rejected`, `test_a_handshake_without_a_pid_is_not_treated_as_live` | mock |
| `stop` with nothing running says so; with a stale record it clears rather than claiming a stop | `test_stop_reports_plainly_when_nothing_is_running`, `test_stop_clears_a_stale_record_rather_than_claiming_to_stop_it` | real-proc |
| `stop` really terminates a live process and clears its record | `test_stop_terminates_a_real_process_and_clears_its_record` | real-proc |
| The preferred port being held by something else scans forward instead of failing | `test_the_daemon_binds_past_a_port_something_else_already_holds` | real-net |
| Two directories track their daemons (and logs) independently | `test_the_daemon_log_path_is_scoped_to_the_directory`, `test_two_directories_track_their_daemons_independently` | mock |

| `agitrack -d` in a folder that HOLDS repositories (one directory too high) names them and asks `[y/N]` before reconstructing everything under it as one backtrace; Enter or no terminal starts nothing | `tests/test_cli.py::test_the_dashboard_asks_before_reconstructing_a_whole_folder_of_projects` | mock |
| `agitrack -d stop` outside a repository stops the dashboard instead of opening the folder's backtrace; `agitrack stop` there takes the folder off the dashboard instead of refusing | `tests/test_cli.py::test_dashboard_stop_in_a_folder_that_is_not_a_repository_stops_it`, `::test_stop_in_a_folder_the_dashboard_serves_stops_serving_it` | mock |
| A folder taken off the served list (`agitrack stop`, from another process) has its hub backtrace dropped and its transcript watcher ended | `tests/test_hub.py::test_a_folder_taken_off_the_served_list_stops_being_watched` | mock |

## 13. Self-update
| Sequence | Test(s) | Kind |
|---|---|---|
| Self-updating is ON by default for users; the global `self_update` setting turns it off, and aGiTrack then only REPORTS the newer version (dashboards still say what to install). Internally the daemon watcher takes it as an explicit argument and no test can reach the real updater (autouse conftest guard), because a source update FETCHES and MERGES the checkout — defaulting that on let a watcher test fast-forward CI's own checkout mid-run and fail the version test | `test_self_update_is_on_by_default_but_can_be_turned_off`, `test_daemon_watcher_also_installs_updates` | mock |
| aGiTrack SELF-UPDATES without asking: the TUI and every daemon install a newer version on their own; only ONE instance may do it at a time (OS file lock in the global config dir, kernel-released if the holder dies) | `test_only_one_instance_may_self_update_at_a_time` | mock |
| Install modes are never mixed: source and POSIX pip/pipx self-update; MSI (needs elevation), Homebrew (not ours) and Windows pip (locked exe) are recorded as "needs you" and never half-attempted | `test_only_install_modes_that_can_finish_unattended_are_attempted`, `test_windows_package_installs_are_left_to_the_post_exit_helper`, `test_a_mode_that_cannot_self_update_is_recorded_without_attempting` | mock |
| A failed or impossible self-update is recorded globally and clears itself on success | `test_a_failed_self_update_is_recorded_for_the_dashboards`, `test_a_successful_self_update_clears_the_reminder` | mock |
| Dashboards show the two notices SEPARATELY: "install it yourself" (global, on every dashboard incl. backtrace) vs "restart your session" (this repo only, from the fingerprint the session recorded in its repo lock) — the session is never restarted from under the user | `test_dashboards_show_the_two_notices_separately`, `test_a_session_running_older_code_is_detectable` | mock |
| One version string everywhere a person reads one (`versioning.version_line`): `agitrack --version`, the dashboard `/state` poll, the page and a crash report all print the release version plus the commit on a source checkout; machine-read fields (commit trailer, daemon registry, hook stamp) keep the bare version | `test_every_version_indicator_says_the_same_thing`, `test_version_flag_names_the_commit_on_a_source_checkout`, `test_the_running_check_also_carries_the_version_serving_it` | unit |
| A virtualenv with no pip is never upgraded through another interpreter's pip (it would install elsewhere and the diagnosis would name the wrong Python); the venv's own tool is named instead | `test_a_venv_with_no_pip_is_never_upgraded_through_another_interpreters_pip` | unit |
| The recorded verdict is a CACHE, re-checked against the aGiTrack running now: a record naming a version already installed, or one written by another instance of a different version, is not an action item — and SHAs are never compared as versions (`e4f5a6b` parses to `(0,)`, which suppressed every source checkout's notice) | `test_the_reminder_is_re_checked_against_the_agitrack_running_now`, `test_the_install_notice_speaks_versions_for_a_package_and_commits_for_a_source_checkout` | mock |
| On a repo dashboard the "install it yourself" notice speaks for THAT repo's instance (the install fingerprint in its repo lock), so a source-tracked repo never carries a wheel install's complaint; a repo with no instance still shows the global record | `test_a_repo_dashboard_only_shows_the_install_notice_of_its_own_instance` | mock |
| A page open in a browser reloads ITSELF when the daemon it polls comes back on a new version, and says why (the version rides the /state poll the running indicator already makes; the reason survives the reload in sessionStorage) | `test_a_page_left_open_reloads_itself_when_the_daemon_updates_under_it`, `test_the_running_check_also_carries_the_version_serving_it` | mock |
| A lone dashboard or backtrace daemon still keeps the install current: the same watcher thread that restarts it also drives the self-update | `test_daemon_watcher_also_installs_updates` | mock |
| Source: detect/apply (clean / diverged / conflict / offline) | `test_source_check_*`, `test_source_apply_*` | real-git |
| Startup prompt (apply / default-enter / explicit-no / pending reminder) | `test_startup_prompt_*`, `test_startup_reminds_without_reprompting_when_pending` | mock |
| Apply failure records pending and keeps running | `test_startup_apply_failure_records_pending_and_keeps_running` | mock |
| Windows MSI: detect (frozen+registry) / check GitHub release / download / no-asset / api-error | `test_updater.py::test_install_method_msi_*`, `test_check_msi_*`, `test_apply_msi_*` | unit |
| Windows MSI: manual-instructions route (releases URL + SmartScreen) | `test_updater.py::test_manual_instructions_msi_route` | unit |
| Restart command shape (frozen exe vs `python -m agitrack`) — self-update **and** settings "restart now" | `test_updater.py::test_restart_command_*` | unit |
| Background daemon records an available update to the shared marker (never auto-installs); clears when current | `test_daemon_update_check_writes_marker_and_clears` | real-git |
| Update surfaced on every surface: `-b status`, commit-time (pre-commit hook), dashboard banner | `test_background_status_shows_available_update`, `test_precommit_sync_reminds_about_update_on_every_commit`, `test_update_marker.py::*` | real-git + unit |
| Daemons RESTART themselves once aGiTrack's update has fully COMPLETED (never installs; source install → NEW COMMIT landed and index.lock gone, wheel → new dist version readable; debounced to two consecutive sightings) | `test_update_restart.py::test_updated_fingerprint_only_reports_a_settled_change`, `test_source_fingerprint_is_the_head_commit_and_waits_for_index_lock`, `test_wheel_fingerprint_is_the_installed_version`, `_requires_two_consecutive_sightings` | real-git + unit |
| Dashboard/backtrace restart pins the bound port (open URLs survive); cleanup runs before the exec | `test_dashboard_daemon_restarts_itself_after_an_update`, `test_restart_command_appends_the_port_flag_only_when_missing` | mock |
| The TEST SUITE can never see or signal the developer's real daemons: the registry follows AGITRACK_CONFIG_DIR (isolated by conftest) and the OS process-table scan is stubbed suite-wide (scan tests restore it explicitly) — before this, update-restart tests SIGTERM'd live dashboards on every full run | `test_registry_dir_honors_config_dir_isolation`, `tests/conftest.py::_never_touch_real_daemons`, `test_list_running_finds_unregistered_daemon_via_ps` | unit |
| A FAILED restart never strands a dead daemon: dashboard/backtrace SPAWN the replacement and exit only after verifying its handshake (a crashing replacement is reaped and the old daemon serves on); the tracker resumes tracking on exec failure — all retry until success or an explicit stop, which always wins | `test_dashboard_daemon_retries_after_a_failed_restart`, `test_dashboard_explicit_stop_wins_over_retry`, `test_background_retries_and_restores_tracking_after_a_failed_restart` | mock |
| Background tracker restart leaves an in-flight turn for the replacement (no force-capture at the swap); a real stop still captures it | `test_background_restart_leaves_in_flight_turns_for_the_replacement`, `test_background_run_execs_replacement_after_update` | mock |
| Ctrl-G dashboard is a free-standing daemon like `-d`: it keeps serving after aGiTrack quits AND after the terminal closes, until `-d stop` (popup says so); exit never kills it | `test_proxy_dashboard.py::test_dashboard_command_spawns_process_and_opens_browser`, `test_dashboard_is_never_stopped_by_agitrack_exit` | mock |

## 13b. Terminal appearance: the background behind the agent (`tests/test_agent_theme.py`)
The terminal's own colours are the default and the fallback; only an explicit
`agent_background` of `dark`/`light` overrides them, and then for the whole session. aGiTrack
used to INFER the agent's scheme from the colours on screen, which made the background follow
the screen's content and flip every few seconds — most of this section is the absence of that.
| Sequence | Test(s) | Kind |
|---|---|---|
| Every terminal profile keeps its own colours, whatever the agent paints (white, cream, 50% grey, black, blue, green x dark/light/plain agent) | `test_the_terminals_own_colours_are_kept_whatever_the_agent_paints`, `test_an_unknown_terminal_background_changes_nothing_either`, `test_the_frame_is_emitted_exactly_as_it_would_be_without_the_feature` | unit |
| A turn's changing content (prose → code block → prose) never moves the background — the oscillation bug | `test_a_turns_worth_of_changing_content_never_moves_the_background`, `test_a_forced_background_is_just_as_immovable`, `test_painting_a_frame_cannot_touch_the_canvas` | unit |
| Nothing samples the screen on a timer, and a frame builds it exactly once (the per-tick, screen-sized cost on the stdin thread) | `test_nothing_samples_the_screen_on_a_timer_any_more`, `test_a_frame_builds_the_visible_screen_exactly_once` | unit |
| A forced `dark`/`light` fills the unpainted cells and aGiTrack's own chrome, from before the first frame | `test_a_forced_background_fills_the_cells_the_agent_left_alone`, `test_agitracks_own_chrome_sits_on_a_forced_canvas`, `test_a_forced_background_is_in_place_before_the_first_frame`, `test_a_forced_background_needs_no_answer_from_the_terminal`, `test_the_runner_fills_the_cleared_screen_for_a_forced_background`, `test_the_default_setting_writes_nothing_to_the_screen` | unit |
| The backend is told the terminal's REAL background (so a self-theming agent agrees with it), or the forced one | `test_the_terminals_real_colour_is_what_the_backend_is_told`, `test_a_forced_background_is_reported_in_place_of_the_terminals`, `test_what_the_runner_answers_the_backend_with`, `test_the_backend_is_answered_before_the_reactor_starts` | mock + real-proc |
| `agent_background` setting: default, choices, and old configs holding the removed `auto` | `test_the_default_is_the_terminals_own_colours`, `test_a_config_still_holding_the_old_auto_reads_as_terminal`, `test_setting_it_to_something_unknown_falls_back_to_terminal`, `test_an_unrecognised_setting_falls_back_to_the_terminals_colours`, `test_agent_background_defaults_to_the_terminals_own_colours`, `test_agent_background_is_offered_in_the_settings_menu` | unit |
| Every renderer hook the frame needs is re-exported by the runner (else the screen freezes); a broken config never blocks startup | `test_the_runner_exposes_every_canvas_hook_the_renderer_calls`, `test_a_missing_or_broken_config_never_blocks_startup` | unit |
| Startup hands stdin to the capability round trip at once (no poll-cycle wait) | `test_handing_stdin_over_does_not_wait_out_the_pumps_poll_cycle`, `test_the_pause_pipe_never_swallows_a_keystroke` | real-proc |

## 14. Windows-specific (#118)
| Sequence | Test(s) | Kind |
|---|---|---|
| Commit message UTF-8 (not cp1252) | `test_git_commit_encoding.py::*`, `test_agent_turn_commit_lands_in_real_git_with_unicode_trace` | **real-git** |
| Child subprocesses isolated from host console | `test_proc.py::test_console_isolation_kwargs_*` | unit |
| ConPTY spawn/read/exit | `test_windows_conpty.py::*` *(nt-only; strict stdout check skipped on constrained console hosts)* | real-proc |
| Color/host terminal modes | `test_backend_child_env_forces_color_on_windows_only`, `test_sync_terminal_modes_*` | mock |
| Diagnostic logs (DEBUG_PROXY/DEBUG_RAW) cross-platform | `test_debug_and_raw_logs_write_to_base_repo_when_enabled` | mock |

## 15. System prerequisites & installation (git, gh, identity, backend)
Flows that run on an interactive launch when a required tool, config, or login is missing.
| Sequence | Test(s) | Kind |
|---|---|---|
| Missing **git** (required) → offer install, gate launch if declined | `test_maybe_install_tool_accepts_and_installs`, `test_maybe_install_tool_declined_returns_false` | mock |
| Missing **gh** (optional) → offer install, continue if declined | `test_gh_check_missing_does_not_offer_login`, `test_maybe_install_tool_*` | mock |
| **gh unauthenticated** → sign in by DEFAULT (Enter), skip with `s`, or quit | `test_gh_check_unauthenticated_defaults_to_login`, `test_gh_check_unauthenticated_skip_continues_without_login`, `test_gh_check_login_runs_gh_auth_login`, `test_gh_check_quit_aborts_startup` | mock |
| gh already authed / no GitHub remote → silent | `test_gh_check_silent_when_authenticated`, `test_gh_check_silent_without_a_github_remote` | mock |
| Missing **git identity** (`user.name`/`user.email`) → prompt and set both | `test_ensure_git_identity_prompts_and_sets_both`, `test_ensure_git_identity_noop_when_already_set` | mock |
| Missing **backend CLI** → install / switch to installed / manual hint / gate | `test_ensure_installed_backend_returns_installed_backend`, `_switches_to_installed_alternative`, `_quit_raises`, `_is_a_gate_not_an_installer` | mock |
| Backend auto-install path (script / npm / winget bootstrap) | `test_install_backend_posix_prefers_official_script`, `_uses_npm_when_no_script_tools`, `_no_installer_available_returns_false` | mock |
| First-run backend selection (status shown, install one/all/skip) | `test_select_default_backend_*` | mock |
| Platform package manager chosen correctly (winget/brew/distro) | `test_can_install_tool_windows_uses_winget`, `_macos_uses_brew`, `_linux_uses_distro_manager` | mock |
| System-tool install runs the right command per OS | `test_install_system_tool_windows_runs_winget`, `_linux_uses_sudo_apt`, `_no_manager_returns_false`, `_nonzero_returncode_returns_false` | mock |
| Manual install hints cover all platforms | `test_git_install_hint_covers_all_platforms`, `test_gh_install_hint_covers_all_platforms`, `test_install_hint_claude_mentions_*`, `test_install_hint_opencode_mentions_*` | mock |
| Scripted / non-TTY run → never prompts | `test_maybe_install_tool_non_tty_returns_false`, `test_gh_check_non_interactive_does_not_prompt`, `test_ensure_installed_backend_non_interactive_raises` | mock |
| Custom launch command bypasses the install gate | `test_custom_launch_command_bypasses_install_gate` | mock |
| Installed backend not on the user's PATH → offer to persist it, write the profile entry | `test_install_backend_offers_the_path_entry_after_a_successful_install`, `test_accepting_the_offer_writes_the_entry`, `test_persist_appends_a_marked_line_and_creates_a_missing_profile` | mock |
| PATH offer declined → profile untouched, manual instructions shown | `test_declining_leaves_the_profile_alone_but_says_how_to_do_it` | mock |
| PATH write FAILS → reason shown and the user must acknowledge | `test_a_failed_write_is_reported_and_must_be_acknowledged` | mock |
| PATH already usable (inherited, or written by an earlier run) → nothing asked | `test_nothing_is_asked_when_the_users_shells_already_find_it`, `test_an_entry_written_by_an_earlier_run_is_not_duplicated` | mock |
| PATH offer on a non-TTY run → instructions only, no prompt, no write | `test_a_piped_run_prints_instructions_instead_of_prompting`, `test_without_a_terminal_the_instructions_are_printed_and_nothing_is_asked` | mock |
| Every install question drains keys pressed during the previous step | `test_maybe_install_tool_drains_input_before_asking`, `test_first_run_prompts_drain_stale_keypresses_by_default`, `test_ask_drains_before_reading` | mock |
| Long install announces itself and separates its output from the next question | `test_install_backend_announces_a_slow_step_and_closes_the_installers_output`, `test_install_system_tool_announces_a_slow_step_and_closes_its_output`, `test_maybe_install_tool_question_starts_its_own_block` | mock |

---

## Known gaps / TODO
Track anything not yet covered here so it's explicit rather than silently missing. Add a row, then
remove it once a test lands.

Closed by the 2026-08-03 coverage audit (see `tests/TEST_PLAN.md` for the measurements):
- ~~the composition layer — `run()` and `_loop` were reachable only through their callees~~ → §11b
- ~~backend parity was unenforced; `test_proxy.py` ran entirely on Claude~~ → §11c
- ~~nothing ever called a real backend CLI~~ → §11d (`-m live`)
- ~~JSON mode / the UI bridge / `--recover` had no matrix section~~ → §12d, §12f
- ~~the backtrace daemon lifecycle was untested~~ → §12g

Still open from that audit:
- `shell/runner.py` is at 56% (was 43%): `_handle_agent_prompt` and `_handle_pre_compaction` are
  covered only indirectly. The command surface is now pinned (§12d); the TURN path is not.
- The Windows job now runs the platform-agnostic core, but not the proxy/reactor suites — those
  are POSIX-terminal-specific and would need ConPTY equivalents of `tests/harness.py`.

## Candidate findings from the 2026-08-03/04 subagent audits — NOT yet verified or fixed

Each was reported with a file:line and a grep showing it uncovered, but none has been confirmed
against the real code path, so treat them as leads rather than known bugs. Recorded here so they
outlive the conversation they were found in.

**Backend parity** (the recurring shape: a guard Claude has and OpenCode does not — the same
class as the turn-end signal, `SessionTurn.complete`, and the context calculation, all of which
turned out to be real):
- `transcripts/opencode.py:118` — `list_sessions` never filters headless `opencode run`
  transcripts. Claude's parser drops SDK-driven ones via `ref.programmatic`; OpenCode never sets
  it, so a headless run in the repo dir can be silently adopted as the tracked conversation.
- `transcripts/opencode.py:131` — `latest_session_id` lacks the empty-session guard Claude has
  *and is tested for*; a fresh empty OpenCode session can be persisted as "last session" and
  resumed blank.

**Session / sharing:**
- `config/settings.py:590` — the GitHub identity for sharing is cached globally and never
  re-validated, so every share after `gh auth switch` uses the stale identity.
- `runner.py` `_service_native_session_switch` — never calls `_note_backend_session_change` /
  `_record_shared_alias_on_drift`, so a native `/resume` drops auto-share lineage. Adjacent to
  the summary bug fixed in that same function, and missed because only summary state was reviewed.
- `config/state.py:294` — `pending_session_name` is a repo-root scalar, not per-session, so a
  second session finishing first wipes the crash-recovery name of a still-unlinked first one.

**Commit workflow:**
- ~~`git/repo.py:258` — `snapshot_worktree_tree` strips `.claude/`, `.opencode/` and `.agitrack/`
  unconditionally, including already-TRACKED files the agent edited.~~ **CONFIRMED and fixed —
  see §6c.** The lead was right about the cause and understated the effect: the damage was not a
  turn confined to those paths, it was that the snapshot could never equal any raw `^{tree}`, so
  every "is the working tree clean?" test in three modes answered "dirty" forever.
- `commit_engine.py:173` — `_prompt_covered_by` is a bag-of-words heuristic that can drop a
  NEGATED user prompt ("don't do X" matching "do X") from the trace.
- `git/repo.py:574` — `arrived_from_elsewhere` has an untested fallback that can misattribute
  foreign commits.
- `background.py` — the trivial-monitor-tick deferral is never driven through `_process_once`;
  all its tests call `CommitEngine.finish_parse_if_ready` directly.


Remaining from the 2026-06-27 self-audit — lower-risk message/guard branches, to be filled:
- `runner.py:_change_session_merge_branch_menu` — the "'X' is running a turn — change its merge branch when idle" refusal for an in-flight session (happy-path retarget IS tested).
- `runner.py:_rename_session` — the move-failure recovery ("Could not rename session…") and the "Name unchanged" no-op (collision path IS tested).
- `runner.py:_prompt_new_session` — the runtime fork-failure fallback ("Couldn't fork…; starting a blank one instead") (the capability-gate path IS tested).
- `runner.py:_run_command("git-commit")` — the "Committed your changes…" / "No changes to commit in the base repo." messaging wrapper (the underlying `_create_user_commit_popup` IS tested).
- mock-only → upgrade to real-git when convenient: `_present_copy_offer` per-file "confirm each" combined with a real `shutil.copy2` OSError branch; `_finalize_pending_work` multi-session loop where one background session's real commit/merge fails.

## How to extend (the rule, restated)
When you touch a user flow:
1. Add/extend the test (prefer **real-git** for commit/merge/worktree/copy paths).
2. Add or update the matching row above with the test name and kind.
3. If you couldn't cover something, add it to **Known gaps / TODO** rather than leaving it implicit.
