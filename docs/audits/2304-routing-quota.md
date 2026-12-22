# Fresh-eyes audit: routing, quota and burst

## Summary

Seven defects are confirmed, six reproduced. The Codex/Claude banked-reset pass retries every tick after its first 30 minutes, contrary to D35, and says nothing when a rule fires but the spend cannot happen. The API-credits snapshot lets the $10 safety margin vanish when the org reading lags, and the shipped default planning model can never be priced. Quota probing re-reads one Claude login once per platform name, and the router's "preferred reviewer" check skips the `needs:gh-read` gate. Roughly a dozen symbols have no production caller. Nothing found lets a run reach the wrong account (D25) or spend past the gateway's per-request ceiling.

## Coverage

Prior-coverage sources read: `docs/audits/1670-routing-quota-accounts.md`, `2289-routing-quota-accounts.md`, `1698-*`, `1809-*`, `2304-execution-finalize.md`, `docs/security/`, `docs/rca/`, D15, and `git log` for the four files. Reproductions ran from `/tmp` with `Ledger(':memory:')`, a fake clock and mocked probes, never real `~/.mahler` state. They are not committed.

| Area | Result |
|---|---|
| `mahler/router.py` | read; routing-quota-6, routing-quota-7, routing-quota-9, routing-quota-11, routing-quota-12 |
| `mahler/usage.py` | read; routing-quota-5, routing-quota-7, routing-quota-11, routing-quota-12 |
| `mahler/resets.py` | read; routing-quota-1, routing-quota-2 |
| `mahler/api_credits.py` | read; routing-quota-3, routing-quota-4, routing-quota-8, routing-quota-10, routing-quota-12 |
| D8 | read; routing-quota-5, routing-quota-6, routing-quota-7, routing-quota-9 |
| D22 | read; no significant problem (`peak_state` honours DST via `ZoneInfo`; pins bypass as documented) |
| D23 | read; routing-quota-8, routing-quota-11; session/weekly burst lines, group scoping and launch-line retention: no significant problem |
| D25 | read; no significant problem. `candidates`, `candidates_for_priority` and `pick` filter by account, and work Claude probes need `CLAUDE_CONFIG_DIR` |
| D26 | read; no significant problem. Pin refusal and merge modes behave as documented |
| D33 | read; no significant problem (measured ordering, cost class and exploration gates behave as described) |
| D34 | read (`usage._recent_warmup_fire`, `note_human_rise` only; `warmup.py` is out of scope); no significant problem |
| D35 | read; routing-quota-1, routing-quota-2 |
| D36 | read (`note_human_rise` feed only); no significant problem |
| D41 | read; routing-quota-3, routing-quota-4, routing-quota-8, routing-quota-10 |

## Correctness

### routing-quota-1: the 30-minute spend back-off applies once, then every tick

**Reproduced.** `mahler/resets.py:142-165` (Codex). `reset:attempt:<account>` is written only when the credit id changes (`:157-160`), so `stored["at"]` never moves. `:147-149` suppresses a retry only while `now - at < 30m`. After the first 30 minutes a failing consume (`nothingToReset`, `noCredit`, a failed call) is retried on every tick while the rule still holds. D35 says "the same credit is not retried for 30 minutes". The Claude path (`:252-256`) rewrites `at` on every attempt and does not have this problem. The idempotency key is reused, so there is no double spend. The cost is one targeting read plus one consume RPC per tick, indefinitely.

Command and output (subclass of `tests.test_codex_quota.CodexResetSpendTests`, fake clock, 180 one-minute ticks, consume returning `nothingToReset`):

```
$ python3 -I /tmp/repro2308/repro_resets.py
consume RPCs in 180 one-minute ticks: 151
stored attempt: {"credit_id": "secret-credit-id", "key": "...", "at": "2026-09-16T00:00:00+00:00"}
```

Prior coverage: `1670` and `2289` list `reset:attempt:*` as conformant on reading the key names. Tests only cover the first attempt. D15 does not mention it.

### routing-quota-2: no "expiring unused" notice when a rule fires but the spend cannot happen

**Reproduced.** `mahler/resets.py:324-328`. `_ping_expiring` is the `elif` of `rule_a or rule_b`. When a rule fires, `_spend` / `_spend_claude` can still return without spending: no usable login (`:126-128`, `:212-214`), no credit with a known expiry (`:135-139`), an unusable Claude grant (`:227-229`), or a non-`reset` outcome (`:163-165`, `:257-259`). Only `ctx.say` is written, and nothing is sent. D35's stated purpose for the ping is "so Mike can still spend it in ChatGPT". That purpose fails in exactly the cases where Mahler could not spend it. Example: a credit expires in 24h, the week is at 70% (rule b), and the login is signed out.

```
$ python3 -I /tmp/repro2308/repro_resets.py
control (week 50%, rule b off) pings: 1
pings sent: 0 | reset_expiring events: 0      # week 70%, rule b on, codex_env -> None, 3 ticks
```

Prior coverage: D35 words the ping as "rule not fired", so the gap is in that wording and was not examined by `1670` or `2289`.

### routing-quota-3: the safety margin is lost when the org reading is fresh but lower than Mahler's own spend

**Reproduced.** `mahler/api_credits.py:602-612`. `pool_left = pool_usd - (org if org is not None else mahler) - margin`, then `remaining = min(allowance - mahler, pool_left)`. With the default automatic allowance (`allowance = pool_usd`), `allowance - mahler` has no margin. When `org < mahler`, `pool_left` is looser than `allowance - mahler`, so the margin never applies. The Cost API lags and is floored to whole UTC days, and `cost_stale_minutes` is 60, so "fresh but behind" is a normal state. The docstring promises "never plan to spend the pool's last dollars". The gateway ceiling is `exposure + remaining` (`:628`), so the gateway really will reserve into the last $10.

```
$ python3 -I /tmp/repro2308/repro_api.py     # pool 300, margin 10, reservation exposure 295
{'pool_usd': 300.0, 'safety_margin_usd': 10.0, 'mahler_spend_usd': 295.0, 'org_spend_usd': 0.0, 'remaining_usd': 5.0, 'state': 'ok'}
same spend, org unknown: {'org_spend_usd': None, 'remaining_usd': -5.0, 'state': 'hard'}
```

Bounded: the credits-only funding (D41) means the worst case is a failed request, not a charge. It is still a rule the code states and does not keep. Prior coverage: `2289` called D41 "documentation drift" about the allowance wording only. The margin arithmetic was not examined.

### routing-quota-4: the shipped default planning model can never be priced

**Reproduced.** `mahler/config.py:521` sets `plan_model = "claude-opus-5-5"`. `mahler/api_credits.py:113` allows it, but `MODEL_PRICING` (`:1005-1009`) has `claude-opus-5`, not `claude-opus-5-5`. `usage_state(role="plan")` therefore returns `hard` with "no complete pricing" (`:721-724`), so plan and design runs on a credits platform are refused until the owner adds `[api_credits.model_pricing]`. This fails closed, with no overspend. But `validate()` (`:275-344`) accepts the pair silently, and the first sign is a plan item that never routes to credits (D41 says credits go first for every role). The comment at `:999-1004` already says the Opus rate is an unverified estimate.

```
$ python3 -I /tmp/repro2308/repro_api.py
plan_model: claude-opus-5-5 | in allowed_models: True | priced: False
usage_state(role=plan): ('hard', 'claude-opus-5-5 has no complete pricing ... plan refused ...')
usage_state(role=build): ok
```

The live config may already override pricing, which is not visible from here. Prior coverage: `2289` checked pricing only through `test_api_credits`.

### routing-quota-5: one OAuth read per platform name instead of per login

**Reproduced.** `mahler/usage.py:120-123` and `:483-484`. `probe:oauth:<name>` is set only for the platform that triggered the read. `record_claude_usage` fans the sample to every quota peer (`:72-83`), but the peers' throttle keys stay unset. So `_usage_needs_refresh` is true for each claude platform name in `wanted`, each 5 minutes, and each does its own `oauth_usage` call. D33 variants (`claude/claude-sonnet-5-6/low` and so on) are separate names in routes and add more calls. The reads are zero-token, but they hit Anthropic's OAuth usage endpoint repeatedly for one login. Codex, Copilot and Kiro already throttle per login by writing `probe:<peer>` for every peer.

```
$ python3 -I /tmp/repro2308/repro_usage.py     # default config, one ready item
claude quota peers: ['claude-low', 'claude', 'claude-opus']
minute 0: oauth_usage calls this refresh = 2
minute 6: oauth_usage calls this refresh = 2     # one login, so 1 is enough
```

Prior coverage: `1670` and `2289` list probe throttles as conformant for Codex only. `test_routing.test_refresh_usage_mirrors_oauth_to_claude_and_opus` checks the mirror, not the call count.

### routing-quota-6: the "preferred reviewer" check skips the `needs:gh-read` gate

**Reproduced** (the gate gap; the downstream stall is reasoned from reading). `mahler/router.py:1201-1213`. `preferred_for_project` has no `item` argument, so `pick` never applies the `reads_github` gate (`:915-917`). The `pick` docstring says pins do not bypass this gate. Callers: `review_gate.py:600`, `waits.py:182`, `review_fix.py:194`.

```
$ python3 -I /tmp/repro2308/repro_router.py
pick_for_project(item gh-read): None
preferred_for_project(claude) with the same item context: claude
pick directly with item and candidate_order=[claude]: None
```

Consequence, reasoned from reading: for a risky-titled `needs:gh-read` item, `_review_preference` pins `claude` (`review_gate.py:600-602`). The later ordinary pick refuses it, because the item gate applies to pins. The preference check said "available", so the wait reasons and capacity accounting disagree with what `pick` will do. `capacity_recovery` and `stale_candidates` (`:1216-1327`) also take no `item`. A review can wait on a recovery time from a platform that can never serve it. Prior coverage: `1670` and `2289` list the gate as conformant by reading `pick` only. The `pick` call is the only place it is tested.

### routing-quota-7: `usage_state` rewrites other blockers to `soft` while a model block is active

**Reasoned from reading.** `mahler/router.py:483-486` (prior coverage: not in `1670`, `2289`). If `model_availability.blocked(...)` is true, the result is `"hard" if state == "hard" else "soft"`. That turns `blocked` (signed out or login expired) and `no_credit` into `soft`. Routing is unaffected because `pick` needs `ok`. `diagnose` (`:1050-1055`) does check `no_credit` and `blocked` first, but only on the unmasked state. The console and `reason_groups` (`:1343`) therefore group a signed-out login under "over quota". The fix is small: return the original state unless it is `ok` or `stale`. Low severity.

## Design

### routing-quota-8: the API-credits "burst" is vestigial, and an explicit allowance silently blocks it

`mahler/api_credits.py:1-8` (docstring), `:606-628`. The module docstring says that in the last `burst_lead_hours` "the line rises to whatever the whole organization has left". The code computes `burst = in_window and org is not None` and never uses it to raise anything: `remaining = min(allowance - mahler, pool_left)` is the same in or out of the window. Since the amendment in #1928, the default allowance is the whole grant, so there is nothing for a burst to raise. `burst` now changes only the console gauge (`:896`) and the `describe` text. With an explicit `allowance_usd` the code contradicts its own doc.

```
$ python3 -I /tmp/repro2308/repro_api.py        # allowance_usd = 20, 24h before cycle end, org fresh at $30
{'allowance_usd': 20.0, 'org_spend_usd': 30.0, 'burst_window': True, 'burst': True, 'remaining_usd': 1.0, 'state': 'soft'}
docstring promises the line rises to 260-30-10 = 220
```

**Simpler alternative:** drop the burst concept (`burst_lead_hours`, `burst_window`, `burst`, `bursting`, `promote`, the burst branch of `describe`, the gauge's `used` switch) and describe the pool as "allowance, capped by what the org has left". Cost: one config key becomes unknown (`validate` rejects unknown keys, so an operator's live `burst_lead_hours` line must be deleted first), a handful of `tests/test_api_credits.py` cases change, and D41/D23 text is amended. The alternative of making the burst real again would let spend rise above an owner-set allowance, which is a spending change. See Owner recommendations. Prior coverage: `2289` marked D41 "documentation drift" without naming this. It also listed `current_grant` legacy `pool_usd` as retained, not `burst`.

### routing-quota-9: four hand-copied lists of eligibility gates

`router.pick` (`:826-978`), `diagnose` (`:987-1061`), `capacity_recovery` (`:1216-1299`) and `stale_candidates` (`:1302-1327`) each re-implement approval, exclusion, tier, size, hold and (in `pick` only) `needs:gh-read`, `gh_writes`, base-slot and peak gates. They have already drifted (routing-quota-6). `capacity_recovery` applies size and tier only to `fix`, `review` and `plan-check`, while `pick` applies tier floors to six roles and size to build, fix and sort. `diagnose` has no `needs:gh-read` or recovery-base-slot check. `explore_for_project` reaches `pick` through a fifth path (`candidate_order=[name]`).

**Simpler alternative:** one `eligibility(cfg, led, pol, role, name, *, pin, size, min_tier, exclude, busy, item)` returning a list of blocker codes, which `pick` (first-OK), `diagnose` (all codes) and `capacity_recovery`/`stale_candidates` (codes minus transient ones) all call. Cost: medium. `tests/test_router.py` and `tests/test_routing.py` assert reason strings, so the message strings must stay byte-identical, and the order of `reasons` entries in `pick` must be preserved. This is the largest single simplification in the area, and the best fix for routing-quota-6.

### routing-quota-10: production code carries a path that only tests use

`mahler/api_credits.py:1619-1625`. `gateway_for_run` takes the in-process route only when `ctx.led.path == ":memory:"`, which can never be true in a real daemon. That route pulls in `ensure_gateway`, `_GATEWAYS`, `_GATEWAYS_LOCK`, `shutdown_gateways` (no production caller; its docstring says "daemon shutdown") and the `_GATEWAYS` branch of `revoke_run_token`. The tests therefore exercise a different launch path from production (`ensure_gateway_process`).

**Simpler alternative:** tests start `Gateway` directly (they already do for the handler tests) and production keeps only the detached process. Cost: rewrite about three tests that call `ensure_gateway` or `shutdown_gateways`, and remove about 40 lines. Search in What to delete.

### routing-quota-11: latent inconsistencies between helpers

Reasoned from reading; no failing input exists today.
- `mahler/router.py:218`, `:656`, `:918` treat a missing `enabled` as disabled, but `usage.py:319` (`refresh_agy`), `usage.py:545` (`discussion_capacity`), `resets.py:53` and `:190` treat it as enabled. `config.resolve_platforms` currently sets `enabled` on every platform (checked: no platform lacks it), so nothing differs yet. One shared `config.is_enabled(pc)` would close it.
- `router.burst_status` (`:229`) hard-codes a 15-minute freshness limit while `_quota_usage_state` uses the platform's `stale_minutes`. They agree today (all Claude platforms have 15).

## What to delete

"Search" is a search of every tracked non-`tests/` file excluding `docs/audits/`, run with word-boundary matching (`/tmp/callers.py`, which lists each hit; output summarised below).

### routing-quota-12: candidates with no production caller

| Symbol | Where | Search result | Note |
|---|---|---|---|
| `burst_build_order` | `router.py:574-583` | 0 hits outside its definition | Superseded by `candidates()` and `measured_order()`. Tests only |
| `bursting`, `promote` | `api_credits.py:727-737` | `promote(`: 0 production calls. `bursting(`: only from `promote` | Contradicted by the D41 amendment (credits go first whenever `ok`) |
| `DEFAULT_PRICING` | `api_credits.py:1010` | 0 hits | `_price_for` refuses stand-in prices on purpose |
| `shutdown_gateways` | `api_credits.py:1698-1705` | 0 hits | See routing-quota-10 |
| `signed_out_peers` | `usage.py:174-175` | 1 caller, in `note_auth` | One-line copy of `quota_peers` |
| `GRANT_SOURCE_TEXT` | `api_credits.py:663` | the identity map `{"synthesized": "synthesized", ...}`, read only by `grant_source_text` | `describe` (`:693-694`) re-implements `policy_text`, so call that instead |
| `_bounds` | `api_credits.py:245-249` | 1 caller (`_refresh_group`) | Inline `current_grant`'s start and end |

Not deleted, though they look suspicious: `platform_burst`'s flat form (retained by `2289`), `current_grant`'s legacy `pool_usd` (retained by `2289`), and `refresh_codex(force=...)`, which `cli.py:800` passes. `note_human_rise` emits one `human-use` event per quota peer per rise (3 events per rise for one Claude login, from `record_claude_usage`'s per-peer loop). `warmup.collect_days` takes the first event per day, so the duplicates are harmless and are not reported as a defect.

## Issue drafts

### Draft A: Codex banked-reset retry ignores the 30-minute back-off (routing-quota-1)
- **Type/size:** `type:bug`, `size:s`.
- **Body:** `mahler/resets.py:142-165` writes `reset:attempt:<account>` only when the credit id changes, so `at` is never refreshed and, after the first 30 minutes, a failing consume runs every tick. D35 says the same credit is not retried for 30 minutes. Evidence: 151 consume calls in 180 one-minute ticks (repro in `docs/audits/2304-routing-quota.md`). Fix: after a consume that does not return a success outcome, rewrite `stored` with `at = now` and the outcome (as `_spend_claude` does at `:252-256`), keeping the same idempotency key.
- **Acceptance:** a new test in `tests/test_codex_quota.py::CodexResetSpendTests` with consume returning `nothingToReset` over 90 simulated minutes of 1-minute ticks makes at most 3 consume calls, all with the same idempotency key.
- **Escape cause / catching check:** the test above, which also covers the failure path.
- **Prior-coverage check:** not in `1670`, `2289`, D15 or earlier commits for `resets.py`.

### Draft B: a banked reset that cannot be spent expires silently (routing-quota-2)
- **Type/size:** `type:bug`, `size:s`.
- **Body:** `resets.py:324-328`. When rule (a) or (b) fires and `_spend`/`_spend_claude` returns without spending (no usable login, no credit with an expiry, unusable grant, non-`reset` outcome), `_ping_expiring` is skipped. Fix: have the spend helpers return whether they spent, and when they did not and `expiry <= now + EXPIRY_WINDOW`, call `_ping_expiring`. The existing per-expiry flag keeps it to one ping. Amend D35's "rule not fired" wording in the same PR.
- **Acceptance:** extend `CodexResetSpendTests`: week 70%, credit expiring in 24h, `codex_env` returning `None`, 3 ticks give exactly one ping and one `reset_expiring` event. Add the same case for Claude.
- **Prior-coverage check:** D35 words the ping as "rule not fired". Not examined by earlier audits.

### Draft C: API-credits snapshot ignores the safety margin when the org reading lags (routing-quota-3)
- **Type/size:** `type:bug`, `size:s`. It spends money: add `size:m` if `type:goal` is not wanted.
- **Body:** `api_credits.py:610`: use `max(org, mahler)` for the pool-left term and apply the margin to the allowance term as well (`remaining = min(allowance, pool_usd - margin) - mahler` when `pool_left` is not tighter). Evidence: pool 300, margin 10, exposure 295, org reading 0 gives `remaining 5.0, state ok`, against `-5.0, hard` with no reading.
- **Acceptance:** a `SnapshotTests` case with those numbers expects `hard`, and the existing `GatewayTests.test_gateway_refuses_at_the_computed_ceiling` still passes.
- **Prior-coverage check:** not in `1670`, `2289`; D41 "never plan to spend the pool's last dollars" is the rule it restores.

### Draft D: default credits planning model is unpriced (routing-quota-4)
- **Type/size:** `type:bug`, `size:s`.
- **Body:** `config.py:521` `plan_model = "claude-opus-5-5"` is allowed (`api_credits.py:113`) but absent from `MODEL_PRICING`, so plan and design on credits are refused by default. Fix, and take the price from Anthropic's current published pricing page (not from memory): either add the exact model id to `MODEL_PRICING`, or change `plan_model` and `allowed_models` to a priced id. Also make `validate()` raise when an enabled credits platform's `model` or `plan_model` is allowed but unpriced, so it fails at load, not per plan item.
- **Acceptance:** `validate(cfg)` on defaults with `claude-api` enabled passes. A test builds a platform whose model has no price and expects `ValueError` at load. `usage_state(role="plan")` returns `ok` on a healthy pool with defaults.
- **Prior-coverage check:** not covered; `2289` checked pricing only by test names.

### Draft E: one Claude OAuth read per login, not per platform name (routing-quota-5)
- **Type/size:** `type:bug`, `size:s`.
- **Body:** `usage.py:120-123`, `:484`. Write `probe:oauth:<peer>` for every `quota_peers(cfg, name)` entry, as the Codex and Kiro paths do for `probe:<peer>`. Evidence: 2 `oauth_usage` calls per refresh with default config, where one login needs 1.
- **Acceptance:** extend `tests/test_routing.py::test_refresh_usage_mirrors_oauth_to_claude_and_opus` to assert `oauth_usage` is called once per login per 5-minute window.
- **Prior-coverage check:** not covered.

### Draft F: `needs:gh-read` gate is missing from the preferred-reviewer and recovery paths (routing-quota-6)
- **Type/size:** `type:bug`, `size:m` (touches four call sites).
- **Body:** `router.py:1201-1213`, `:1216-1327`. Add an `item` parameter to `preferred_for_project`, `capacity_recovery` and `stale_candidates`, pass it from `review_gate.py:600`, `waits.py:182`, `review_fix.py:194` and the `capacity_recovery` callers, and apply `_needs_github_read`. If routing-quota-9 is taken, this falls out of the shared gate function.
- **Acceptance:** a test with a `needs:gh-read` item expects `preferred_for_project(..., "claude")` to return `None` and `capacity_recovery` to list only `reads_github` platforms.
- **Prior-coverage check:** not covered.

### Draft G: the shared eligibility function (routing-quota-9)
- **Type/size:** `type:goal`, `size:l`. Draft only if the owner or planner wants the refactor. It supersedes Draft F.
- **Acceptance:** all existing router and routing tests pass without changing an assertion, and `diagnose` output equals `pick` reasons for a table of 12 representative cases.

### Draft H: trivial cleanup (routing-quota-10, -11, -12, and the `usage_state` masking in routing-quota-7)
- **Type/size:** `type:chore`, `size:m`. It is grouped, so no separate issues.
- **Body:** delete the routing-quota-12 table; drop the in-process gateway path (routing-quota-10) and move its tests to `Gateway` directly; add `config.is_enabled` and use it in the five sites listed; make `burst_status` use the platform's `stale_minutes`; and in `usage_state` keep the original state when it is `blocked`/`no_credit` instead of rewriting it to `soft`. Prior-coverage check: `2289`'s zombie table does not list any of these symbols.
- **Acceptance:** `git grep` for each deleted symbol (outside `docs/`) returns nothing, the full suite passes, and a test shows a signed-out login with a model block reports `blocked`.

## Owner recommendations

1. **API-credits "burst" does nothing today.** The only effect is on a console gauge. If you set a fixed `allowance_usd`, the end-of-cycle burst never lifts it, although the module header says it will. Gain from removing the burst: less to configure and no misleading text. Gain from making it real: the unused credits get spent before they expire, but Mahler could then spend past an allowance you set on purpose. Recommendation: remove it and keep the allowance as a hard cap. This reverses part of D41's wording, so it needs your say-so.
2. **Default credits planning model.** The planning model Mahler ships for the credits pool has no price on file, so planning is refused. A price must come from Anthropic's published pricing, and it affects how much headroom Mahler reserves per request. Check that your live config already has a price entry. If it does not, tell Mahler to take the current published price.
3. **Banked-reset notice.** After the Draft B fix, you get a "spend it by hand" ping whenever Mahler could not spend an expiring credit. Today you get no ping in those cases. Expected volume is one ping per credit.
