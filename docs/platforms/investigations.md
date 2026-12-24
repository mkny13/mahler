# Platform investigations

Dated evidence behind the platform choices in
[D8](../../DESIGN.md#d8--platforms-quota-sensing-and-routing). Each entry records what was found on
its date and is not a statement of current configuration. The routing rules are in D8; build order
and tiers are in settings ([`mahler/config.py`](../../mahler/config.py) and `~/.mahler/config.toml`).

## MiMo Code (mahler#721, 2026-10-07)

**Verdict: free MiMo Auto retired.**
No adapter or route is added. npm reports `@mimo-ai/cli` **0.1.15** as latest;
upstream tag `v0.1.15` resolves to `14dfe68a1c121f859544ba810b3c308e8501bfb2`.
Its [sunset definition](https://github.com/XiaomiMiMo/MiMo-Code/blob/14dfe68a1c121f859544ba810b3c308e8501bfb2/packages/opencode/src/util/free-api-sunset.ts)
ends the `mimo/mimo-auto` free channel at **2026-07-26 10:00 UTC**. The shared
[provider implementation](https://github.com/XiaomiMiMo/MiMo-Code/blob/14dfe68a1c121f859544ba810b3c308e8501bfb2/packages/opencode/src/provider/provider.ts#L1787-L1790)
rejects that model after the cutoff, before SDK resolution, with
`MiMo free API service has ended. Sign in or configure a third-party API.`
This applies beyond the interactive UI. The
[launch announcement](https://mimo.mi.com/docs/en-US/news/latest/mimocode), updated
June 15, still advertises limited-time anonymous access; it does not establish
current availability. #719 remained open when checked, so redundancy was not
the reason to reject this integration.

Verification was **source-derived**, not a live inference: Node 25.6.0 executed
the pinned sunset helper and the exact shared-provider rejection guard, checking
the instant before/at cutoff, the investigation date, and model identity; all
assertions passed. No CLI was installed and no account, consent, payment, or
project-code transmission was attempted. Daily/request limits and observed
quota remain unknown; headless success, approval/output flags, exit codes,
resume, and a live size:s code/test/commit trial were not verified because the
requested free channel has ended. Authenticated Xiaomi access or third-party
providers are not established zero-cost substitutes. The owner's approval
remains **public personal code only**; applicable overseas terms and training
consent remain unverified. Any future offer needs a new availability and terms
check before integration. This is the issue's free-offer-ended outcome.

## Hermes Agent + Nous Portal (mahler#1115, 2026-10-20)

**Verdict: free CLI builder ineligible.** Under D8's free-only rules and D25's credential
isolation, Hermes Agent is ineligible as an unattended free builder.
No adapter or route is added. Upstream tag `v0.22.2` (released 2026-10-15) resolves to commit
`d923a5eb487a17c0a68801bba9ef0f56c81040a8` at https://github.com/NousResearch/hermes-agent.
Investigation evaluated Hermes Agent CLI and Nous Portal against Mahler's unattended builder
contract across six core areas:

| Contract area | Upstream source / doc citation | Verified behavior | Unknown / unverified behavior |
|---|---|---|---|
| **Finite invocation, output & exit** | [`hermes_cli/_parser.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/_parser.py), [`hermes_cli/oneshot.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/oneshot.py), [`cli-commands.md`](https://hermes-agent.nousresearch.com/docs/reference/cli-commands) | Supports non-interactive runs via `hermes chat -q "<prompt>" --format stream-json --in <worktree>` (or `-z "<prompt>" --in <worktree>`). Streaming JSONL delivers events. Process exit status is mapped by `_oneshot_exit_code`: `0` on success, `1` on empty output, `2` on failure or partial output, `130` on interrupt/SIGINT. | Exact stream event payload format under network errors; unverified live in headless execution without valid credentials. |
| **Approvals & deny rules** | [`tools/approval_floors.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/tools/approval_floors.py), [`tools/approval_context.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/tools/approval_context.py) | `approvals.single_query_mode: approve` permits unattended execution. `approvals.deny` specifies unconditional fnmatch glob patterns evaluated in `_floor_block` via `_match_user_deny_rule` before any approval mode bypass; achieves full parity with Mahler's `DENY_STEMS` (e.g. `git push --force*`, `git push -f*`, `git reset --hard*`, `gh repo delete*`, `rm -rf /*`). | Whether complex shell syntax like command chaining (e.g. `foo && git push -f`) bypasses `_match_user_deny_rule` without bash AST inspection. |
| **Free models, rates, usage & quota errors** | [`hermes_cli/anon_auth.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/anon_auth.py), [`hermes_cli/models_catalog_static.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/models_catalog_static.py), [`tool-gateway.md`](https://hermes-agent.nousresearch.com/docs/user-guide/tool-gateway) | Anonymous free tier (`nous/welcome` on `welcome-api.nousresearch.com`) is strictly restricted to local desktop app surfaces (`client_surface() == "desktop" and is_local_desktop_backend()`); CLI surface (`client_surface() == "cli"`) has `free_inference_active() == False` and fails with `AuthError("Hermes is not logged into Nous Portal.", code="nous_auth_missing")`. Curated `nous` catalog explicitly filters out free models (`not mid.endswith(":free")`). Tool Gateway is paywalled to paid plans ($20–$200/mo). No zero-cost CLI usage probe exists; unmetered with 429 backoff matching `QUOTA_WORDS`. | Quota reset cadence and rate limits for an authenticated $0 account (unverified without live account creation). |
| **Login & state isolation (D25)** | [`hermes_constants.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_constants.py), [`agent/credential_sources.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/agent/credential_sources.py) | External credential borrowing is enabled by default (`auth.adopt_external_logins: true` reads `~/.codex/auth.json` and Claude Code state), but setting `auth.adopt_external_logins: false` in config fully prevents borrowing (`adopt_external_logins_enabled() == False`). Setting `HERMES_HOME=<path>` env var relocates all config, environment, database, and scratch paths away from `~/.hermes/`. | None; state and credential isolation behavior is completely verifiable from source. |
| **Background side effects** | [`hermes_cli/config.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/config.py), [`hermes_cli/subcommands/curator.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/subcommands/curator.py) | Background review fork is disabled via `auxiliary.background_review.enabled: false`; memory persistence is disabled via `memory.memory_enabled: false` and `memory.user_profile_enabled: false` (or `--ignore-rules`); curator background tasks disabled via `curator.enabled: false`; telemetry is off by default (`telemetry.shared_metrics.enabled: false`); fallback chains disabled via `fallback_providers: []`. | Long-running cache or session file retention inside isolated `HERMES_HOME`. |
| **D33 qualification** | [`ROADMAP.md`](https://github.com/mkny13/mahler/blob/main/ROADMAP.md), [`portal.nousresearch.com`](https://portal.nousresearch.com) | Disqualified as an unattended free builder. Hermes cannot run free inference from the CLI surface and Tool Gateway is paid-only. | Real-world coding benchmark pass rates against Kilo / GLM-5.3-flash on size:s items (untested due to lack of a functional free CLI tier). |

**Blocking contract facts:**
1. *Free anonymous inference is blocked on CLI:* In `hermes_cli/anon_auth.py:210-216`, `free_inference_active()` requires `client_surface() == "desktop" and is_local_desktop_backend()`. Any headless CLI invocation (`client_surface() == "cli"`) returns `False`, causing runs without Portal credentials to raise `AuthError("Hermes is not logged into Nous Portal.", code="nous_auth_missing")`.
2. *Curated Nous catalog excludes free models:* `_PROVIDER_MODELS["nous"]` in `hermes_cli/models_catalog_static.py:174` filters out models ending in `:free`.
3. *Tool Gateway is paid-tier only:* Web browsing, code search, and file tools provided by the Nous Tool Gateway require an active paid Portal plan ($20, $100, or $200/month; `tool-gateway.md`).
4. *Authenticated $0 tier is unestablished for unattended CLI:* Live testing an authenticated $0 account requires creating and authenticating a live Nous Portal account, which requires unprovisioned owner credentials and is out of scope. Free-tier contract facts cannot be assumed from marketing copy.

**Executable pinned-source verification:**
Verification is **source-derived**, reproducible directly from this repository: Python 3.12+ standard library executed against the pinned upstream source (commit `d923a5eb487a17c0a68801bba9ef0f56c81040a8`, NousResearch/hermes-agent tag `v0.22.2`), resolved via `--src PATH` or `HERMES_PINNED_SRC` (falling back to a shallow git fetch of the pinned tag into a temporary directory). The script verifies `HERMES_HOME` path isolation, CLI argument parser options (`-q`, `--format stream-json`, `--in`, `-z`), `_oneshot_exit_code` process exit code mappings, unconditional `approvals.deny` glob matching against Mahler `DENY_STEMS`, `auth.adopt_external_logins: false` disabling credential borrowing, and `free_inference_active()` refusing anonymous execution on CLI surfaces.
Command:
```bash
python3 tests/verify_hermes_contract.py
```
Exit status: `0`.
Sanitized output:
```text
PASS: HERMES_HOME environment redirection isolates paths.
PASS: CLI parser accepts -q, --format stream-json, --in, and -z.
PASS: Finite turn exit codes verified (0=ok, 1=empty, 2=failed, 130=SIGINT).
PASS: Unconditional approvals.deny rule matching against DENY_STEMS verified.
PASS: auth.adopt_external_logins: false prevents external login adoption.
PASS: Anonymous guest inference restricted to desktop backend (rejected on CLI).
ALL PINNED-SOURCE CONTRACT CHECKS PASSED (exit code 0).
```
No Nous Portal account was created or used, no paid tier or credits were enabled, no existing Claude or Codex credentials were read or adopted, and no global Hermes install or `~/.hermes` state modification occurred.

## Kimi Code CLI (mahler#722, 2026-10-07)

The 2026-10-07 Moonshot Kimi Code CLI investigation (mahler#722) found that official membership documentation (https://www.kimi.com/code/docs/en/kimi-code/membership.html) restricts Kimi Code to paid subscription plans (Plus $19/mo and higher); the free Go/Adagio tier provides 0 coding quota. Third-party reports of a 7-day recurring free starter quota were unsubstantiated rumors that conflated legacy paid plans with a free tier. Per D8 free-only rules (Mahler never spends money; no card on file, no pay-as-you-go, no auto top-up), Kimi Code is ineligible as a free builder; no platform adapter is added.

## Antigravity test results (2026-09-12)

- `agy` 1.1.23 was already installed at `~/.local/bin/agy` and signed in. dispatch only
  searched the app bundle, which is why NOTES.md says Antigravity has no CLI.
- Headless runs edit, run commands and commit unattended, and exit 0 with `status: SUCCESS`.
- **Trap:** without `--add-dir <path>`, agy ignores the directory it's started in and works in
  `~/.gemini/antigravity-cli/scratch`. Every Mahler invocation passes `--add-dir` and names
  the worktree in the prompt.
- The free account has **two independent quota pools**: Gemini models, and Claude
  Opus/Sonnet 4.6 + GPT-OSS. Each has a 5-hour and a weekly window. So Antigravity counts as
  two platforms for routing.
- Not yet observed: what quota exhaustion looks like mid-run. Mahler probes before starting,
  and treats any result `status` other than `SUCCESS` as a failed run.
- Manual clipboard handoff to the Antigravity IDE is no longer needed.

## Catalog log

Model-catalog checks for Antigravity and Cline, newest first.

- December 2026 recovery (mahler#1872): `agy-gemini` defaults to Hydrogen medium; Flash variants are removed and the separate Argon slot is disabled and removed from default routing.
- **2026-11-29 catalog update:** `agy models` (agy 1.5.20) lists Carbon medium/high and `gemini-pro-orchestrator` (Orchestrator (Carbon)); all three join `agy-gemini` as tier-3 D33 candidates, alongside the existing Neon and Neon Orchestrator. The Carbon orchestrator has no published list price. Antigravity's in-app notice says Argon and Carbon remain in the whole Gemini entitlement, so Argon stays in that shared pool; its post-promo price basis is unchanged.
- The 2026-11-23 Antigravity catalog check (mahler#1706, agy 1.5.15) found the Gemini 4 family and lost `gemini-3.1-pro-high`. `agy-gemini` then pinned `gemini-3.8-flash-high` with Gemini 4 Hydrogen (Google's Flash successor), Gemini 4 Neon and Orchestrator (Neon) as D33 candidate variants; Neon and the Orchestrator rank as tier 3. `agy-claude` gains Sonnet 5.5 medium as a candidate, which spends its token-cost-proportional pool more slowly than Opus. The `agy-argon` slot originally spent a separate Argon pool; agy 1.5.18 folded it into "Gemini Models", so it now shares both 5h and weekly limits and `quota_group: "agy-gemini"` (mahler#1789). Antigravity removes GPT-OSS-120B and the Claude 4.6 models on 2026-11-30; no slot uses them.
- The 2026-09-27 Cline check found no free Gemini 3.8 Flash slot; no `cline-gemini` platform was added. `cline-free` was retired on 2026-12-16 following [Cline's announcement](https://cline.bot/announcement) that credits and ClinePass end 2027-01-15. It remains disabled for compatibility; BYO Jetstream still uses the Cline CLI.
