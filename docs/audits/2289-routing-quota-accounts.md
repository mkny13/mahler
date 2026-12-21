# Routing, quota, accounts and host envelope audit (#2289 / #2292)

- Baseline: [#1673 audit](1670-routing-quota-accounts.md), source `a57157e3`.
- Audited tree: `471fd68c6ccd3681971bbb045dbe40d5c4fac44b`. The seven scoped
  production modules all changed since 2026-11-27; the earlier audit's
  unrelated decision rows were not repeated. The comparison used the local
  Git history, current decisions, source and hermetic tests, not live config,
  provider accounts or quota probes.
- `documentation drift` below records contradictory prose, not permission to
  change spending or account policy. Top-level documentation changes are out
  of scope. No production code or existing tests were changed in this audit.

## Decision-to-code matrix

| Decision | Disposition | Implementation and test evidence |
|---|---|---|
| D8: platform choice and quota | **documentation drift** | `config.DEFAULTS["routing"]`, `platforms` adapters, `usage.refresh_usage`, `router.candidates`, `_quota_usage_state` and `pick` enforce enabled/account/size/hold and fresh-meter gates. `tests.test_router.AccountBoundaryAndFailClosedTests.test_fail_closed_on_stale_quota_sample`, `tests.test_platforms`, and `tests.test_codex_quota` cover the paths. Stale D8 Codex row: **"Reset credit count and expiries are informational only; Mahler never consumes them"**. Correct: later D35 authorizes bounded consumption of *provably banked*, expiring free resets; `resets.spend_banked` and `tests.test_codex_quota.CodexResetSpendTests` implement and exercise it. Purchased or undated resets are not spent. |
| D23: Claude burst | **conformant** | `usage.compute_burst`, `router.burst_status`, `all_bursts`, `platform_burst` and `effective_lines` keep session/weekly lines, freshness and quota-group boundaries; credits ordering is applied separately by `spend_credits_first`. `tests.test_burst_lifetime.BurstLifetimeTests` checks login-specific presence and launch limits; `tests.test_router.CreditsFirstRoutingTests.test_credits_beat_subscriptions_everywhere` checks the later credit preference. Defaults are 5 hours weekly, 60 minutes session, 90/97 lines, not the previous audit's 6-hour weekly figure. |
| D25: account isolation | **conformant** | `config.validate_accounts`, `run_env`, `account_of`, `usage.refresh_usage` and `router.pick` preserve scoped credentials, quota and pins; `tests.test_accounts.ConfigTests.test_work_claude_account_requires_its_own_config_dir`, `tests.test_accounts.SlotAndUsageTests.test_work_claude_without_config_dir_is_never_probed`, and `tests.test_router.AccountBoundaryAndFailClosedTests.test_cross_account_pin_refused_with_reason` exercise negative boundaries. |
| D26: multi-account selection | **documentation drift** | `router.candidates_for_accounts`, `candidates_for_priority` and `pick_for_project` implement account merging and filtering; `tests.test_accounts.MultiAccountTests`, `tests.test_router.AccountBoundaryAndFailClosedTests.test_priority_mode_refuses_undeclared_account_platforms`, and `tests.test_router.PlanCheckRouteTests.test_priority_project_omitting_plan_check_gets_default` exercise them. Stale D26 text: **"Each role is independent: a role omitted from a priority project's routing table has no candidates."** Correct current behavior: fix and review use the build route, and an omitted plan-check uses the global plan-check route, still filtered to declared accounts. This explicit tested plan-check behavior supports the later D59 gate; it is not silently removed in an audit. |
| D33: measured routing and capacity | **conformant** | `scorecard.attempts`, `policy`, `ranked` and `router.measured_order` use item evidence, role bars and free-first ranking; `capacity.capacity_report` bounds and unions historical intervals. `tests.test_scorecard.AttemptTests.test_never_started_run_is_launch_failed_but_started_is_failure`, `test_consecutive_inbox_bounces_count_as_one_attempt`, `tests.test_measured_routing.MeasuredRoutingTests.test_unproven_free_precedes_proven_cheap_paid`, and `tests.test_capacity` exercise these. `ARCHITECTURE.md` Router and Scorecard/capacity rows describe these live components. |
| D41: Team API credits | **documentation drift** | `api_credits.current_grant`, `usage_state`, `Gateway`, and `router.spend_credits_first` implement the amended grant/allowance and pre-forward reservation policy. `tests.test_api_credits.SynthesizedGrantTests`, `AutomaticGrantLineTests.test_gateway_refuses_at_the_computed_ceiling`, `GatewayTests.test_denies_an_unrecognized_local_token` and `tests.test_router.CreditsFirstRoutingTests.test_personal_only_cannot_use_work_credits_even_pinned` cover grants and refusal. Stale module docstring in `mahler/api_credits.py`: **"Mahler may spend `allowance_usd` ($20) of it per cycle at will."** Correct: D41's amendment derives the allowance from the active hand-entered or synthesized grant unless explicitly configured, and caps it at the grant; a stale org reading still cannot enable burst. |
| D61: host concurrency and expiring override | **conformant** | `config.load`, `apply_burst_override`, `apply_host_envelope`, `validate_settings` and `set_project_max_parallel` clamp/warn at load and refuse invalid writes. `tests.test_config_envelope.HostEnvelopeTests.test_host_ceiling_and_invalid_caps` checks above-six → six and non-positive → four; `test_writers_refuse_violations_without_writing` checks refusal; `test_self_parallel_requires_explicit_unexpired_permission` checks expired permission → one. `tests.test_burst_override.BurstOverrideTests.test_active_expired_invalid_and_boundary` checks expiry and restoration, `test_host_cap_self_parallel_and_supported_overrides` checks the cap, and `test_expiry_notifies_once_per_until_and_failure_does_not_stop_tick` checks notification. |

## Defaults and maintenance pass readers

`DEFAULTS` is a nested configuration tree, not a list of independent executable
functions. Checked the top-level sections and leaf names against non-test
production readers, including `config.py` itself and indirect/dynamic lookups;
operator-supplied project/platform names and model-price keys are lookup data.
**Keys with no live non-test reader: none identified; no key removed.**

| Sections | Representative live readers |
|---|---|
| `host`, `concurrency`, `scheduling`, `tick` | `config.apply_host_envelope`, `host_pressure`, `tick` |
| `routing_mode`, `routing`, `platforms`, `accounts`, `projects`, `quota_groups`, `burst`, `claude_peak` | `router`, `usage`, `config.project_policy` |
| `measure`, `prices`, `capacity`, `estimates` | `scorecard.policy`, `run_usage`, `capacity.capacity_report`, `finalize` |
| `defaults`, `plan_check`, `warmup` | `config.project_policy`, `plan_check`, `warmup`; for example `defaults.smoke` is read by `post_merge` (the `config.py` comment calling it “schema only” is stale), and `defaults.size_target` by `config.size_target_of` used in `prompt` |
| `ntfy`, `serve`, `digest`, `atlas` | `notify`, `serve`, `digest`, `config.atlas_policy`/`cli` |
| `janitor`, `backup`, `storage` | `janitor`, `backup`, `config.apply_storage` called by `cli`; backup's `keep_daily`, `keep_weekly`, `keep_monthly` use `pol[f"keep_{k}"]` |
| `platform_audit`, `practices_audit` | `config.platform_audit_policy` and `practices_audit_policy`, called by their scheduler modules and `ship` |

`defaults.post_merge.deploy_command` and `live_command` are read dynamically
by `post_merge` as `policy["post_merge"][row["phase"] + "_command"]`.
`host.max_concurrent_runs` is consumed in `config.apply_host_envelope`, not
by a literal reader in another module. The `platforms` and `prices` mappings
are consumed by name, including disabled compatibility slots and historical
model prices; absence of a particular name from today's route does not make
the mapping or retained accounting data dead.

All twelve `MAINTENANCE_PASSES` (`security`, `health`, `drift`, `tests`,
`token-economy`, `guidance`, `backlog`, `bugs`, `docs`, `gate-coverage`,
`escapes`, `lessons`) are read through `config.maintenance_policy`,
`ledger` maintenance checkpoints and `tick.MAINTENANCE_TEXT` /
`queue_maintenance`. Comparing the pass tuple with that dispatch map produced
no missing or extra keys.

## Zombie and compatibility dispositions

| Candidate | Disposition and evidence |
|---|---|
| `config` disabled `cline-free` and `agy-argon` slots | Retain: existing configuration and history may name them; neither is enabled or routed by default. `tests.test_platforms.ClineProviderTests` and `tests.test_config` cover retirement and explicit model handling. Cline adapter still serves opt-in `jetstream`. |
| `config` personal `codex` alias | Retain: opt-in routes can still reference this inherited personal slot; `config.resolve_platforms` and `tests.test_codex_quota` exercise it. |
| `usage` legacy `codex:unsupported-shape:*` keys | Retain: migration reads persisted pre-upgrade state and clears old keys; `tests.test_codex_quota.CodexRefreshTests.test_unsupported_shape_gap_resets_and_legacy_keys_migrate`. |
| `scorecard` `legacy_fail_reviews` | Retain: historical reviews without trigger events still count; `tests.test_scorecard.AttemptTests.test_legacy_review_failure` and `test_false_verdict_cannot_suppress_legacy_fallback_for_another_review_run`. |
| `router.platform_burst` flat burst input | Retain: personal-only compatibility input is explicitly restricted from work accounts; current per-group form is used by `all_bursts`. |
| `api_credits.current_grant` legacy `pool_usd` | Retain: historical grants missing amounts still need their configured pool value; `tests.test_api_credits.SynthesizedGrantTests.test_historical_entry_without_amount_uses_legacy_pool`. |
| `platforms.which` fallback directories and `capacity` interval compaction | Retain: executable discovery and bounded, deduplicated historical observations remain live; `tests.test_platforms` and `tests.test_capacity` exercise their observable consumers. |

No confirmed zombie was removed. The documented stale statements above are
recorded rather than changing out-of-scope top-level documents or altering
policy on the basis of an old audit.
