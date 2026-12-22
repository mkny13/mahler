# Fresh-eyes audit: routing, quota and burst

## Summary

Six defects are confirmed, five reproduced. The Codex/Claude banked-reset pass retries every tick after its first 30 minutes, contrary to D35, and says nothing when a rule fires but the spend cannot happen. The API-credits snapshot lets the $10 safety margin vanish when the org reading lags, and the shipped default planning model can never be priced. Quota probing re-reads one Claude login once per platform name, and the router's "preferred reviewer" check skips the `needs:gh-read` gate. Roughly a dozen symbols have no production caller. Nothing found lets a run reach the wrong account (D25) or spend past the gateway's per-request ceiling.

## Coverage

Prior-coverage sources read: `docs/audits/1670-routing-quota-accounts.md`, `2289-routing-quota-accounts.md`, `1698-*`, `1809-*`, `2304-execution-finalize.md`, `docs/security/`, `docs/rca/`, D15, and `git log` for the four files. Reproductions ran from `/tmp` with `Ledger(':memory:')`, a fake clock and mocked probes, never real `~/.mahler` state. They are not committed.

| Area | Result |
|---|---|
| `mahler/router.py` | read; routing-quota-6, routing-quota-7, routing-quota-12, routing-quota-13 |
| `mahler/usage.py` | read; routing-quota-5, routing-quota-14 |
| `mahler/resets.py` | read; routing-quota-1, routing-quota-2 |
| `mahler/api_credits.py` | read; routing-quota-3, routing-quota-4, routing-quota-8, routing-quota-9 |
| D8 | read; routing-quota-5, routing-quota-7 |
| D22 | read; no significant problem (`peak_state` honours DST via `ZoneInfo`; pins bypass as documented) |
| D23 | read; routing-quota-8 (API-credits half), routing-quota-12; session/weekly burst lines, group scoping and launch-line retention: no significant problem |
| D25 | read; no significant problem. `candidates`, `candidates_for_priority` and `pick` filter by account, and work Claude probes need `CLAUDE_CONFIG_DIR` |
| D26 | read; no significant problem. Pin refusal and merge modes behave as documented |
| D33 | read; routing-quota-7 |
| D34 | read (`usage._recent_warmup_fire`, `note_human_rise` only; `warmup.py` is out of scope); routing-quota-14 |
| D35 | read; routing-quota-1, routing-quota-2 |
| D36 | read (`note_human_rise` feed only); no significant problem |
| D41 | read; routing-quota-3, routing-quota-4, routing-quota-8, routing-quota-9 |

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

**Reproduced.** `mahler/router.py:1201-1213`. `preferred_for_project` has no `item` argument, so `pick` never applies the `reads_github` gate (`:915-917`). The `pick` docstring says pins do not bypass this gate. Callers: `review_gate.py:600`, `waits.py:182`, `review_fix.py:194`.

```
$ python3 -I /tmp/repro2308/repro_router.py
pick_for_project(item gh-read): None
preferred_for_project(claude) with the same item context: claude
pick directly with item and candidate_order=[claude]: None
```

Consequence, reasoned from reading: for a risky-titled `needs:gh-read` item, `_review_preference` pins `claude` (`review_gate.py:600-602`). The later ordinary pick refuses it, because the item gate applies to pins. The preference check said "available", so the wait reasons and capacity accounting disagree with what `pick` will do. `capacity_recovery` and `stale_candidates` (`:1216-1327`) also take no `item`. A review can wait on a recovery time from a platform that can never serve it. Prior coverage: `1670` and `2289` list the gate as conformant by reading `pick` only. The `pick` call is the only place it is tested.

### routing-quota-7: `usage_state` rewrites other blockers to `soft` while a model block is active

**Reasoned from reading.** `mahler/router.py:483-486`. If `model_availability.blocked(...)` is true, the result is `"hard" if state == "hard" else "soft"`. That turns `blocked` (signed out or login expired) and `no_credit` into `soft`. Routing is unaffected because `pick` needs `ok`. `diagnose` (`:1050-1055`) does check `no_credit` and `blocked` first, but only on the unmasked state. The console and `reason_groups` (`:1343`) therefore group a signed-out login under "over quota". The fix is small: return the original state unless it is `ok` or `stale`. Low severity.
