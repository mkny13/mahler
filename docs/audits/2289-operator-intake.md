# Operator and intake architecture audit (#2293)

Audited 2026-12-21 at `171adda` plus this branch. Baseline:
`docs/audits/1670-operator-maintenance.md` (2026-11-22). The change window
starts 2026-11-27; the last earlier commit is `6077329`. All 14 listed source
modules changed since then. Of the baseline's rows, D10, D27, D43, Operator
surfaces and the console access/dispatcher traces depend on changed modules;
they were rechecked below. Maintenance, backup, lessons, releases and other
unchanged baseline rows were not re-audited. D40, D54, D57, D58 and the CLI
inventory are additional requested contracts. This is source and hermetic test
evidence, not a live board, installed daemon, GUI or network attestation.

## Decision-to-code matrix

Results describe the current branch; documentation fixes belong to the separate
top-level reconciliation, not this issue. Each documentation-drift row quotes
the stale text and gives the actual behavior.

| Contract | Result | Evidence |
|---|---|---|
| D10 | fixed | `state._uat`, `page` and `actions.uat_fail` expose history and optional failure reports, not a pass queue; `outbox.uat_fail` files follow-up work. `test_console`'s `test_delay_replace_undo_and_validation`, `test_failure_queues_with_no_delay_and_records_the_event` and `test_moved_on_and_failures_do_not_stop_next_action` cover the action path. `mcp.serve` lists the seven shipped tools (`test_mcp.test_tools_list`). The separate walkthrough is a test practice, not a shipment gate. Its fixture used the invalid state `needs-you`, hiding item 302 from Needs you; `console_walkthrough.run` now uses `needs_you`, exercised by `test_console_walkthrough.test_fixture_needs_you_renders_answer_controls`. |
| D27 | documentation drift | The text says writes reaching GitHub or an agent “are queued in the ledger and applied by the tick.” `board_events._apply` queues mapped-card answers and `trello_poll._poll` also drains **answer** actions during the standalone poll, without waiting for tick. The D43 worker is another explicitly documented exception. `test_trello_poll.test_only_answers_are_drained_and_no_scheduler_or_runner` and `test_cli.test_command_routes_and_drains_without_scheduler_or_runner` exercise this distinction. Otherwise `serve._Handler._refusal` guards writes, `actions.ACTIONS` is explicit, `outbox.drain` handles queued operations, and settings are local; `test_serve.test_guard`, `test_only_this_machine_and_the_tailnet_may_write`, and `test_console.test_delay_replace_undo_and_validation` cover these paths. `page.app` selects one layout/section; the previous audit's layout and Origin documentation drift is now reconciled in D27. Console server and renderer remain standard library. |
| D40 | conformant | `cli.main` sends `desktop` directly to `desktop.main` before ledger setup; `state._banners` surfaces a stray lock escalation. `test_desktop.test_advisory_reserves_nothing`, `test_denials_spawn_nothing`, `test_args_status_and_single_probe`, `test_second_wrapper_defers_while_first_runs`, `test_grandchild_daemon_does_not_hold_lock` and `test_stray_holder_escalates_after_threshold_with_one_line_fix` cover the gate. No GUI was driven by this audit. |
| D43 | conformant | `actions.chat_binding`/`chat`, `serve._Handler` and `mcp.serve_discussion` use project-bound supervised turns and the restricted `discuss_tools` allowlist, separate from privileged `mcp.serve`. `test_serve.test_guards_and_binding`, `test_tailnet_json_limits_and_changed_account`, `test_mcp.test_separate_entrypoint_allowlist_and_no_unrestricted_fallback` and `test_discuss_tools.test_denies_bypass_cross_project_and_bad_paths` exercise boundaries. |
| D54 | conformant | `docs/by-hand.md` tells chats not to reserve IDs; `cli.cmd_next_id` and privileged `mcp.serve` call the atomic ledger allocator for builders. Restricted discussion tools do not expose `next_id` (`test_discuss_tools.test_denies_bypass_cross_project_and_bad_paths`, `test_mcp.test_separate_entrypoint_allowlist_and_no_unrestricted_fallback`). The privileged operator MCP still exposes it intentionally; the chat rule is also workflow guidance, not a claim that every external chat is technically unable to call the CLI. |
| D57 | documentation drift | D57 says “a builder's manual step is required unless it starts with `(optional)`” and “an unreadable handoff counts as one required step.” Actual `handoff.classify_step` also treats untagged verification-only steps as optional (unless explicitly required or containing a keep-required marker), and `_classified` treats the unparseable-section placeholder as optional. Other untagged steps remain required. `test_handoff.test_verification_only_card_is_not_your_move`, `test_untagged_and_unreadable_steps_count_as_required`, `test_keep_required_markers_stay_required` and `test_explicit_tags_override_detector` cover this D10-aligned refinement. `handoff` reconciliation, `board.move`/`_force_done` and `trello.Client` retain mapped-card ownership, forward lifecycle, monthly clearing, and required checklist handling; `test_handoff.test_unmarked_foreign_card_never_adopted_or_edited`, `test_first_day_archives_all_done_once_including_external`, `test_partial_failure_retries_without_touching_other_lists`, `test_ticking_every_required_step_moves_card_to_done`, and `test_board.test_refuses_unfinished_issue_or_unticked_required_step` cover them. |
| D58 | documentation drift | D58 says the poller “shares the tick lock”; `docs/trello-handoff.md` similarly says “Polls and ticks share a lock, so a busy tick may delay a poll.” Since #2067 standalone polls instead use `trello-poll.lock` and run while the tick lock is held (`test_cli.test_poll_runs_while_tick_lock_held_and_serializes_polls`). This branch also fixes the fallback previously bypassing that poll lock: both callers now acquire it in `trello_poll.poll`, without serializing an entire tick; a busy fallback is deferred until a later eligible poll. `test_trello_poll.test_tick_fallback_does_not_poll_concurrently_with_standalone_poll` failed before and passes after. `trello_poll._poll` stages bounded pages, establishes a baseline and routes durable events; `board_events.route_pending` handles self-writes, backwards moves and answers. `test_full_tenth_page_does_not_insert_or_advance`, `test_baseline_then_chronological_routing_and_deduplication`, `test_board_events.test_backward_move_once_and_self_caused_silent` and `test_answer_original_text_immediate_and_deduplicated` cover those behaviors. |
| ARCHITECTURE Operator surfaces | documentation drift | The section says remote writes “are queued through the ledger and applied by the next tick”; Trello polling can drain queued answers independently, and D43 workers can make their restricted issue writes directly. The section already separately describes discussions and direct settings; the prior audit's omission was corrected. `test_trello_poll.test_only_answers_are_drained_and_no_scheduler_or_runner`, `test_mcp.test_separate_entrypoint_allowlist_and_no_unrestricted_fallback`, and `test_serve.test_settings_get_save_and_reload` demonstrate the distinctions. The source map's CLI row lists only “`mahler/cli.py`, `bin/mahler`”; the three additional supporting modules and callers are identified below. |
| ARCHITECTURE CLI command inventory | conformant | `build_parser().parse_args(["--help"])` was invoked without opening live state. Its 40 top-level names exactly match the inventory: `config`, `desktop`, `tick`, `trello-poll`, `status`, `events`, `scorecard`, `review-adjudicate`, `capacity`, `gateway`, `serve`, `hooks`, `warmup`, `usage`, `claim`, `heartbeat`, `ship`, `release`, `lease-check`, `ledger-remote-op`, `next-id`, `prioritize`, `atlas`, `pause`, `resume`, `unstick`, `unhold`, `add`, `notify`, `board`, `labels`, `backup`, `restore-ledger`, `backfill-usage`, `history`, `log`, `mcp`, `peak`, `version`, `console-walkthrough`. Each has parser help or is the documented internal transport; `test_cli`, `test_hooks`, `test_board` and `test_serve.test_serve_subcommand_passes_args` exercise representative dispatch. |

## Modules absent from the source map

| Module | Role, live callers, decision and test evidence |
|---|---|
| `hooks.py` | Merges and migrates Claude hook settings without overwriting other hooks. `cli.cmd_hooks`/`_hooks_migrate` and `janitor` call it. D10 and D6 cover session hooks and lease participation; `test_hooks.test_install_merges_and_is_idempotent`, `test_migrate_normalizes_existing_commands_and_preserves_custom_hooks` and `test_installed_hooks_execute_from_checkout_without_untracked_scripts` cover migration and use. |
| `version.py` | Reports local commit, known-good marker and local remote-tracking behind count; `_short_head` is also used by `serve._check_for_update` and `launch_health`. `cli.cmd_version` calls `version_info`/`format_version`. D17 covers pinned installation/known-good updates; `test_version.test_no_fetch_uses_local_remote_tracking_ref`, `test_known_good_matches` and `test_serve.test_head_change_triggers_shutdown` exercise it. |
| `console_walkthrough.py` | `cli.cmd_console_walkthrough` invokes a manually triggered fixture console and agent; D10 explicitly retains this as software testing, not shipment approval, and ROADMAP lists it as shipped. `test_console_walkthrough.test_fixture_backlog_renders`, `test_fixture_needs_you_renders_answer_controls` and `test_unknown_platform_fails_fast` exercise it with mocked agent execution and loopback only. |

The source map omission is documentation drift: the quoted CLI row above does
not name these support modules. Their omission is not evidence that they lack
callers or a governing decision.

## Zombie disposition

Checked the explicit `actions.ACTIONS`, `outbox.HANDLERS`, `cli.build_parser`,
the named modules and their references in `page.py`, `console.js`, `state.py`,
`serve.py`, README and `docs/commands.md`. No user-visible endpoint or CLI
subcommand met the issue's removal rule; no endpoint or subcommand was removed.

| Candidate | Disposition and live evidence |
|---|---|
| Actions not literally named in page markup: `end_session`, `clear_backoff`, `resume_post_merge` | Kept: `state._banners`/idle reasons supply dynamic `act` values, `page._banners`/reason rendering turns them into controls, and `console.js.payloadFor` supplies data (including its generic fallback). `test_serve.test_end_session_records_override`, `test_console_state.test_banner_shows_start_time_and_resume_action` and `test_console.test_actionable_reasons_keep_payloads_and_precede_recorded_holds` cover producers/rendering. |
| `chat`, `digest_seen`, `client_log`, `save_settings`, `attach` | Kept: browser script calls chat, marks digest seen, reports client errors and uploads attachments; `/api/settings` is explicitly remapped to `save_settings` by `serve.do_POST`. `docs/console/design.md` documents settings; `test_serve.test_two_turn_journeys_and_duplicate_send`, `test_client_log` cases, `test_upload` and `test_settings_get_save_and_reload` exercise the endpoints. |
| Other registered actions and undo actions | Kept: rendered controls or browser handlers reference them, including `answer`, `attention`, `stop_run`, `capture`, `revert`, `uat_fail`, releases, atlas, project pause, queue and priority boost. `test_console` covers undo and queues; `test_console_state.test_stuck_actions_queue_with_undo_stale_and_idempotent_event` covers attention. |
| Outbox handlers, including legacy-named `uat_fail` | Kept: every `HANDLERS` kind has a `queue_action` producer in `actions.py` or `board_events.py`; historical shipment identifiers and pending rows must remain consumable. `test_console.test_failure_queues_with_no_delay_and_records_the_event` and `test_board_events.test_queued_answer_uses_existing_unmarked_human_path` cover both producers. No pass/skip handler exists. |
| `gateway`, `ledger-remote-op` | Kept: internal transport entrypoints, explicitly named as such in ARCHITECTURE's inventory, not abandoned operator commands. |
| `hooks`, `version`, `console-walkthrough`, `trello-poll`, `board`, `next-id` | Kept: live CLI registrations and callers/decisions above; `board` and `next-id` are documented in `docs/commands.md` or `docs/by-hand.md`; the walkthrough is in ROADMAP and D10. Other CLI names have parser purposes and are inventoried by ARCHITECTURE. |
| `board_events`, `trello`, `trello_poll`, `mcp`, `serve`, console state/page | Kept: `scheduler` or CLI calls polling and event routing; `board`, handoff and poll use the Trello client; CLI and discussion supervisor call the two MCP entrypoints; `serve` routes console requests to state, page and action tables. The cited tests exercise these call paths. |

## Regression and coverage notes

- The polling regression was first run against the old code and failed because
  the tick fallback fetched actions while the dedicated poll lock was held.
  `python3 -m unittest tests.test_trello_poll tests.test_cli` passes with the fix.
- The walkthrough regression was first run against the old fixture and failed
  because item 302 was absent from Needs you. `PYTHONPATH=tests python3 -m
  unittest test_console_walkthrough` passes with the corrected state.
- No remote Trello, GitHub, model, live console, live credentials or GUI was used.
  Browser behavior is supported by existing hermetic tests, not a live-phone claim.
