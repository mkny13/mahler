# Polytoken as a D33 platform slot

Research date: 2026-12-11. **Recommendation: don't add a slot now.**
This is a public-documentation evaluation, not a live qualification: Polytoken
was not installed or run, no terms were accepted, and no credentials, provider
requests, or project code were sent to it. Its [license and privacy acceptance
flag](https://docs.polytoken.dev/reference/cli/#polytoken-exec) must not be
used by a Mahler run. A conservative no-slot decision can be made without a
hands-on check; the unknowns below would have to be resolved before revisiting
that decision.

## 1. Models, quota pools and cost eligibility

Polytoken is a harness, not a free inference pool. Its
[provider configuration](https://docs.polytoken.dev/reference/configuration/#providers)
supports catalog providers, custom OpenAI- and Anthropic-compatible endpoints,
static keys, Codex and Kimi Code device auth, and Copilot CLI login. Endpoint
compatibility does **not** establish free inference, a subscription entitlement,
or permission to use a particular account. The following comparison is against
Mahler's shipped definitions and documented slots, not an assertion about
unseen live configurations.

| Candidate | Increment beyond Mahler | Evidence and limits |
| --- | --- | --- |
| Copilot, including `copilot/auto` | No new pool: the same Copilot login and its AI-credit quota; potentially a different harness/variant, not extra headroom. | [Polytoken auth](https://docs.polytoken.dev/reference/configuration/#providers) requires Copilot CLI login; [sessions](https://docs.polytoken.dev/using-polytoken/sessions/#the-context-gauge) describe `copilot/auto`. Mahler already has Copilot and Copilot-high ([D8](../../DESIGN.md#d8--platforms-quota-sensing-and-routing)). |
| Codex / ChatGPT subscription | No new pool: the same account's subscription quota. | Polytoken documents `codex_device` and ChatGPT-subscription auth in its [configuration](https://docs.polytoken.dev/reference/configuration/#providers); Mahler already has personal and work Codex slots ([D8](../../DESIGN.md#d8--platforms-quota-sensing-and-routing)). |
| Kimi Code membership | **Potentially new account/quota**, not a proven available pool on this machine. Polytoken documents Kimi device auth, but the effective models and the actual account entitlement are unverified. | [Kimi's own documentation](https://www.kimi.com/code/docs/) lists subscription-backed `k3.1-pro`, `k3.1-pro-highspeed`, `k3`, `k3-256k`, `kimi-for-coding` and `kimi-for-coding-highspeed`, with tier restrictions and `k3`/`k3-256k` retiring 2026-12-18. It documents compatible endpoints for third-party tools and a separate pay-per-use platform. It does not prove that Polytoken's device flow works with a particular membership or that Mike has one. Kimi also documents use through other tools, so this is not shown to be exclusive to Polytoken. |
| Anthropic, OpenAI, z.ai/GLM, DeepSeek and other compatible endpoints | No demonstrated additional **free or already-authorized subscription** pool. | Static API-key compatibility is not evidence that Claude subscription OAuth works here, or that API billing is free. Cline already has a pinned free GLM route and an opt-in OpenAI-compatible provider ([D8](../../DESIGN.md#d8--platforms-quota-sensing-and-routing), [config](../../mahler/config.py)); Agent SDK has the separately governed work credit pool. Do not equate z.ai's API with Cline's free pool. |
| Antigravity Claude/GPT and Gemini, Cline free, Kilo free, Kiro, Vibe | No documented access to these specific quota pools through Polytoken. | They remain Mahler slots, with their own account, model and quota constraints ([D8](../../DESIGN.md#d8--platforms-quota-sensing-and-routing)); generic endpoint compatibility is not proof of access. |

Thus **no new eligible, configured quota pool is established**. Kimi membership
is a candidate, not an assertion of a free offer or an instruction to buy one.
D8's no-extra-real-money rule and [D33](../../DESIGN.md#d33--the-cheapest-variant-that-does-the-job-measured-on-our-own-work)
still apply: exclude pay-as-you-go, overage and unapproved purchases. Model
groups can fail over after a rate limit
([sessions](https://docs.polytoken.dev/using-polytoken/sessions/#model-groups-and-failover));
a future integration must pin an eligible model/provider and prevent fallback
to paid or differently owned accounts. The default cache warming can make
extra inference requests; set `daemon.cache_warming: never` if evaluating
otherwise eligible runs ([sessions](https://docs.polytoken.dev/using-polytoken/sessions/#cache-warming)).

For the audit, [`polytoken models --format json`](https://docs.polytoken.dev/reference/cli/#polytoken-models)
lists configured models and reasoning variants; the newer `polytoken print
models --format json` reports the effective catalog. Neither establishes
entitlement, zero cost, or successful inference. Mahler's
[`model_list_cli` probe](../../mahler/platform_audit.py) is currently specific
to `agy models`, personal-account scoped, bounded, and treats failures as
unknown; Polytoken would need a separate bounded parser, account isolation,
and explicit consent-safe probing. No model-list command was run here.

## 2. Runner contract

| Contract | Public evidence and integration consequence |
| --- | --- |
| Invocation and worktree | [`exec`](https://docs.polytoken.dev/reference/cli/#polytoken-exec) accepts a prompt, `--model`, `--facet` and `--max-tool-turns`; root `--working-dir` selects the working directory. Mahler's [`runner.spawn`](../../mahler/runner.py) already sets subprocess cwd to the prepared worktree and redirects both streams into one log. Use that worktree as Polytoken's project root, not its parent; external worktrees otherwise need filesystem approvals ([worktree recipe](https://docs.polytoken.dev/using-polytoken/permissions/#worktree-recipe)). Git's linked-worktree metadata, hooks and fenced credentials still need live validation. Facets may pin or switch models ([facets](https://docs.polytoken.dev/harness-engineering/facets/)); preserve D33's exact variant. |
| Exit codes | The CLI reference does not specify a complete `exec` exit-code table. The [configuration reference](https://docs.polytoken.dev/reference/configuration/) says budget exhaustion prints an error and exits with a failure code, but does not give its number. Success, quota, schema failure, signal and cancellation mappings remain unverified. Mahler captures the numeric exit separately; it must not infer DONE from an exit code alone. |
| Usage and quota | `--print-session-logs` mirrors session ID, JSONL events and trace to stderr ([CLI](https://docs.polytoken.dev/reference/cli/#polytoken-exec), [troubleshooting](https://docs.polytoken.dev/using-polytoken/troubleshooting/)). The docs do not establish a complete, stable per-run token schema including cache, reasoning, subagents, retries and actual model, or a zero-token quota probe. Mahler's [`read_log`](../../mahler/platforms.py) and [`run_usage`](../../mahler/run_usage.py) have no Polytoken handler; missing counts must remain unknown, not zero. Without complete attributed usage and prices, D33's API-equivalent cost cannot be trusted. Combined stdout/stderr also requires careful framing. |
| Resume | `exec` documents no resume option. [`continue` and daemon `--resume`](https://docs.polytoken.dev/reference/cli/) describe session resumption, but not a non-interactive `exec` continuation with a new prompt and the same output contract. [`supports_resume`](../../mahler/platforms.py) should therefore remain false for any hypothetical slot. Mahler's [`resume_session`](../../mahler/runner.py) requires an explicit ID, same project/item/account and accessible isolated storage; a session ID alone is insufficient. Fresh-run handoff is possible only as a separate implementation. |
| STATUS | The [CLI](https://docs.polytoken.dev/reference/cli/#polytoken-exec) says `--output-schema` requires completion through a schema-conforming tool; without it the default `{\"output\": string}` is printed as raw text. A schema could carry a status enum and summary, but JSON fields are not a line beginning `STATUS:`. [`status_line`](../../mahler/platforms.py) reads the last such line from terminal text, so a future adapter must validate and translate the schema payload, preserving all applicable STATUS verbs and their arguments, or deliberately use the default raw string and validate its final line. Malformed, missing, truncated or contradictory outputs must fail closed; exact custom-schema stdout framing remains unverified. |

The [D25 account boundary](../../DESIGN.md#d25--accounts-work-logins-on-the-same-machine-never-crossed)
is also unresolved: root `--config-dir` is documented, while sessions and
authentication have their own storage ([CLI](https://docs.polytoken.dev/reference/cli/),
[sessions](https://docs.polytoken.dev/using-polytoken/sessions/)). Copilot
login is borrowed from the OS user. Per-account config, data, auth and Copilot
home isolation must be proven, including no fallback to personal credentials.

## 3. Command denies and blocked paths

Mahler's [`DENY_STEMS`](../../mahler/platforms.py) are prefix speed bumps, not
a security boundary. Polytoken's [v2 permissions](https://docs.polytoken.dev/reference/permissions-config/)
combine global and project YAML rules, with deny overriding ask and allow.
For example, the following is a **partial illustration**, not a full or
validated translation:

```yaml
version: 2
deny:
  - tool: shell_exec
    args:
      executable: git
      subcommand: push
      flags_present: ["--force"]
  - tool: shell_exec
    args:
      command_tokens: ["gh", "repo", "delete", "*"]
```

Translate every stem explicitly, including alternate flags and API forms, and
test positives and benign negatives. `subcommand` matches ordered non-flag
tokens with exact cardinality, while `command_tokens` has its own tokenization
and prefix rules ([shell rules](https://docs.polytoken.dev/using-polytoken/permission-rules/#writing-shell-command-rules)).
Consequently even the illustrative `push` rule must not be assumed to cover
extra remote/ref arguments. Paths, globs, flag order, quoted commands and
`gh api` forms need separate tests; naive string-to-YAML conversion is not
equivalent. Nested interpreters, substitutions and redirects introduce further
gaps; never treat these checks as a sandbox.

For a future blocked-path list, generate root or nested
[`.agentblock`](https://docs.polytoken.dev/using-polytoken/blocked-files/)
patterns with gitignore semantics and separately consider absolute external
paths via `filesystem.deny` for read/write/chdir. Mahler currently has
`DENY_STEMS`, not a general blocked-path list to translate. `.agentblock`
blocks file tools and filters glob/grep even in bypass modes, but its shell
check only covers direct calls to specified executables: wrappers, pipelines
and redirects can evade it. Avoid unintended negation or project rules
weakening policy; use least-privilege run credentials and other existing
fences, not this file alone.

Permission mode matters: plain **Bypass skips explicit denies**; **Bypass+**
retains them but skips built-in secret protections. Standard and Autonomous
may ask for approval, including opaque commands; an autonomous classifier can
also make extra model calls ([permission modes](https://docs.polytoken.dev/using-polytoken/permission-rules/#permission-monitors)).
The actual unattended `exec` mode and handling of pending approvals are not
established by these pages. Before enabling any slot, verify deny enforcement,
all non-interactive approval outcomes, path/symlink behavior, and whether
project configuration can alter the effective policy. Deny precedence and
`.agentblock` are not substitutes for the run's scoped credentials.

## 4. Decision

**Don't add a slot.** Existing Copilot and Codex quotas would be shared, while
the only identified potentially distinct subscription pool is not established
as provisioned or exclusive. Critical integration properties—attributable
usage/cost, unattended permissions, account isolation and exit/schema
handling—are not established by the public docs. A different harness might
eventually improve D33 results, but this evidence does not justify admitting it
to routing. No builder sketch or adapter follow-up issue is needed for a
no-slot recommendation.

Reconsider only if an eligible free or already-authorized subscription pool
and its account/terms are established, and the above contracts can be
qualified. Any live Polytoken trial first requires Mike's own license and
privacy decision; this report neither accepts the terms nor asks the conductor
to run it automatically.
