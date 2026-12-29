# Post-merge validation

Mahler can validate a shipped merge against the exact commit that was merged.
This page records the GitHub detector policy and the bounded contract template
for `phish-in/couch-tour`; it does not activate or change any configuration.

## Contract and runner details

The governing rule is [D11](../DESIGN.md#d11--the-agents-feedback-loop).

- **Optional project smoke contract (mahler#617).** The operator config's
  `[projects.<name>] smoke` is a command string alongside `verify`, inheriting
  `[defaults]` through normal project-policy merging. The built-in default is
  `""` (disabled); a project can also set `""` to disable an inherited command.
  This is distinct from the repo's descriptive `.mahler/project.toml` contract.
  - **Timing and inputs:** after a release, target the latest preview/beta artifact
    for that release, not an unreleased worktree or production by default. Mahler
    must supply the project identity, released version/tag, commit SHA, and
    artifact/preview reference when known. The report must remain attributable to
    that release even if a newer beta appears.
  - **Minimum report:** following couch-tour#357, a report (for example,
    `smoke-reports/<tag>.md`) contains exactly one `Tag: <tag>` line matching the
    supplied release/tag and exactly one standalone `Smoke: PASS` or `Smoke: FAIL`
    line. Per-journey details and `Waived: <journey-id> - <reason>` lines may accompany
    it. Skipped journeys are not passes; any waiver must be explicit.
  - **Result:** success requires both exit status zero and a valid, matching PASS
    report. A nonzero exit, FAIL, missing/malformed report, duplicate verdict or
    mismatched tag is never evidence for done, even if some journeys passed.
  - **Evidence handoff:** the runner cites a successful report on the
    relevant shipped issue using D10's single evidence path (mahler#616), for
    example the complete comment `Smoke: PASS report=smoke-reports/v1.2-beta.md`.
    The report's bare verdict is not itself an evidence comment: the comment needs
    a reference and must satisfy D10's author, source and post-merge timestamp rules.
    Only covered shipments may receive that evidence; do not invent a second done
    transition or treat an unrun/disabled command as a pass.
  - **Privacy:** reports and posted references must not expose credentials,
    personal screenshots or personal fixture data. Keep sensitive captures local
    and out of Mahler and committed/public evidence; sanitize journey details.
- **Durable post-merge contract (mahler#744).** Operator configuration alone
  controls `[projects.<name>.post_merge]`, recursively overlaid on
  `[defaults.post_merge]`. Repository `project.toml` remains descriptive, never
  executable authority.
  - `enabled = false` is the default. An absent/disabled contract or disabled
    project creates no check row and runs no command; existing merge/release
    behavior is unchanged. Disabling a contract later leaves historical rows
    intact and stops future execution, including pending checks.
  - `deploy_strategy = "watch"` observes an externally triggered deployment;
    `deploy_command` must be empty. `"command"` requires a nonempty deploy
    command that starts deployment of the exact merge. `live_strategy =
    "command"` requires `live_command`
    when enabled; it observes readiness and deployed identity in either mode.
    These are command contracts, not provider adapters. Unknown fields/strategies,
    wrong types and incomplete enabled policies fail configuration loading with
    the project name and field. Disabled templates may leave commands empty.
  - `environment = "staging"` defaults to staging/preview, never implicitly
    production. An enabled contract requires a nonempty environment. Production
    must be explicitly named in operator policy. `timeout_seconds = 1800` is an
    integer in 1–86400, bounding the entire check from first durable creation;
    polls, phase changes, process restarts and policy reloads never reset its
    deadline. `auto_revert = false` is a strict boolean, opt-in policy only;
    setting true does not itself perform or authorize an unfenced rollback.
  - Reuse the existing project `smoke` command; there is no nested smoke field.
    Empty smoke means no smoke execution and no automatic PASS evidence. Live
    readiness alone must not complete an issue. The runner records a terminal
    FAIL with `failure_code = "smoke_disabled"` when it cannot run the smoke phase.
  - `post_merge_checks` has one immutable identity `(project, issue number,
    merge_sha)`, using the full lowercase merge commit SHA, never a PR head or
    moving branch. Several issues may reference the same merge; a newer merge
    gets its own row. Creation is idempotent and never replaces an existing row.
    The row carries phase (`deploy`, `live`, `smoke`), status (`pending`, `PASS`,
    `FAIL`), creation/update/phase-start/deadline/finish timestamps, frozen target
    environment and optional tag, artifact reference, observed live SHA, bounded
    sanitized summary, terminal evidence reference and failure code.
  - Phases move forward one at a time, with same-phase pending polls allowed.
    Writes compare the expected phase inside an immediate transaction; stale
    phases are ignored. FAIL ends the current phase and requires a failure code.
    PASS requires smoke phase, exact live SHA and a report reference. Both terminal
    states are immutable, including all metadata, on retries and later polls.
    Timeouts and command/provider/report errors become FAIL, never success.
  - **Identity fence:** deploy, live observation and smoke must all address the
    recorded merge SHA and its pinned artifact/tag. A tag is usable only after
    resolving it to that exact SHA; store that resolution as `live_sha`. A moving
    tag, mismatched SHA, unknown identity, or another release's report cannot
    advance to smoke or PASS. The runner must validate provider/report
    identity before invoking the ledger transition; an exit-zero HTTP response
    alone is insufficient. Smoke retains the matching-tag report grammar above.
  - **Tick integration contract:** execution polls each pending check once
    per tick with bounded calls, persists progress before returning, and isolates
    each project's errors. It never blocks a tick waiting for deployment. External
    start commands must be idempotent for the check identity so crash recovery does
    not deploy twice. Poll results may only apply to the phase and immutable merge
    identity that launched them. Deadline expiry terminates the current phase.
  - **Account and privacy boundary:** use the project's declared deployment login
    with D25 environment isolation, never fall back to personal credentials or
    another compute login. Commands obtain secrets from that login's external
    store; neither configuration commands nor database fields may contain secret
    values. No environment, command, credentials or raw output is copied into the
    check table. Metadata uses public/non-secret artifact and report references,
    without signed URLs or credential query strings. Ledger writes apply the
    existing redaction backstop and cap diagnostics at 2000 characters after
    redaction; this is not a detector for arbitrary secrets.
  - **One completion path:** terminal report metadata is a durable handoff for
    D10's existing accepted post-merge evidence path, not permission to call a
    second done transition. The runner validates the report and posts the
    attributed evidence reference; only D10 acceptance changes shipped to done.
    A deployment failure does not reopen or complete the source issue here.
- **Command runner enforcement (mahler#745).** The post-merge foundation above
  is now executed by `post_merge.advance`, after shipping on unpaused ticks.
  Enabled contracts register only confirmed merge SHAs (the fix for a `Post-merge ... fail:`
  bug is not checked again, to avoid loops); durable shipment rows in the historical `uat` table
  recover a registration interrupted after shipping. Each check takes at most
  one phase launch or poll per tick. Private, exclusive phase directories fence
  launches; workers atomically publish identity/token-bound results. A crash in
  the launch gap waits for the original deadline rather than deploying twice.
  Detached workers enforce the remaining deadline, bound stdout to 64 KiB and
  discard stderr; raw outputs and commands are never written to the ledger.
  Diagnostics are fixed codes, not exception or command output.
  - Commands run in the configured project path with its `gh_account` login via
    D25 `run_env`. They receive `MAHLER_PROJECT`, `MAHLER_ISSUE`,
    `MAHLER_MERGE_SHA`, `MAHLER_TAG`, `MAHLER_ARTIFACT_REF`,
    `MAHLER_ENVIRONMENT` and `MAHLER_POST_MERGE_PHASE` as environment data.
    Automatic registration uses the full merge SHA as its tag when no release
    tag is known. Commands must address these inputs, never moving checkout HEAD.
    GUI-driving commands must wrap their GUI work in the D40 desktop gate.
  - Command deploy requires exit zero; watch deploy advances to live observation.
    The live command waits for readiness and emits a JSON object with `sha` and
    `tag`, both exactly matching the supplied identity (resolve release tags to
    the full SHA). Smoke stdout supplies the #617 report. Nonzero exit, invalid
    identity/report, missing smoke, launch/result errors and timeout fail closed.
  - A validated PASS retains only a minimal matching report in private state.
    A later tick posts `Smoke: PASS report=<immutable-reference>`; retries look
    up that exact attributed comment before posting. D10's existing comment
    acceptance performs completion. The runner never changes an item to done.
- **Post-merge timing and smoke (mahler#1272).** The `mahler` live strategy has
  a 3600-second deadline floor, covering the launcher's 60-second cadence and
  waiting for green CI before self-update; larger configured timeouts are kept.
  Other strategies retain their configured timeout. **Mahler-only exception
  (mahler#2031):** the first launch after a merge has no finite bound (CI, the
  launcher poll, its local unit gate, then the next run's `launch_ok`), so a
  self-host `live`/`smoke` observation never fails on elapsed time. One rule,
  `launch_health.observe_self_update`: verified launch proof (`exact_live`'s
  launch_ok/installed-HEAD, ancestry, health and marker-stability fences,
  unchanged) advances live to smoke and re-observes before PASS; a *confirmed
  current blocker* fails with a stable code (`self_update_bad_sha`,
  `self_update_launch_breaker` for the global or this project's breaker,
  `self_update_gate_rejected` from the launcher's `tests_failed` /
  `tests_failed_restore_failed` decision for a candidate containing the merge,
  `self_update_ci_failed` for completed red CI on the merge SHA or a verified
  containing installed/fetched launcher candidate, queried by pinned full SHA);
  anything else is pending with a diagnostic summary (awaiting CI, awaiting daemon
  self-update, or observation unavailable when evidence is missing, malformed
  or a provider errors). Candidate selection never regresses from an installed
  descendant to an older fetched ref or attributes unrelated refs to the check.
  Blockers take precedence over stale proof; CI success or an installed
  checkout never substitutes for launch proof. The stored deadline is kept for
  schema compatibility but is not a self-host failure trigger; the one-time
  deferral and the 2×CANARY_INTERVAL smoke ceiling are gone, existing pending
  rows and old deferral markers follow the new rule unedited, and
  `mahler resume <project>` does not settle such rows for elapsed time. Late reopen
  of historical `timeout`/`awaiting_self_update` failures after real proof
  remains as migration compatibility; blocker failures are never reopened. `scripts/post_merge_smoke.py`
  fetches `MAHLER_ARTIFACT_REF` over HTTPS without credentials or insecure redirects,
  with a short timeout, emitting the #617 tag/PASS report only for HTTP 2xx.
  Configure `smoke = "python3 <mahler-checkout>/scripts/post_merge_smoke.py"`
  for Groundwork, replacing `<mahler-checkout>` with that machine's absolute path: workers run in the target project's directory, so the script
  path must point to Mahler's primary checkout. This URL smoke does not accept
  the Mahler detector's `mahler:<sha>` artifact; its runtime smoke needs a separate
  command. Activation and live proof remain tracked in #1038.
- **Exact built-in live detectors (mahler#746).** The #1287 policy was reaffirmed
  by the owner in #1604.
  The reconciled criterion is: Mahler and GitHub live detectors reject stale
  and ambiguous targets; GitHub accepts explicitly configured Production and
  rejects production-marked deployments for non-production targets.
  This does not change the Mahler detector's separately specified identity rules. `live_strategy = "mahler"`
  or `"github"` requires an empty `live_command`; command mode remains available.
  The Mahler detector requires `launch_ok` and the installed `$MAHLER_HOME/app`
  HEAD to agree on one full SHA that equals or contains the requested merge SHA
  (`git merge-base --is-ancestor <merge> <proven>` exits zero), then exit zero
  from that installation's `bin/mahler version`, with the marker unchanged
  afterwards. `known_good` alone proves nothing. It returns
  `mahler:<proven-sha>` as the artifact reference; `live_sha` remains the
  requested merge SHA. The smoke tick repeats this bounded observation and
  requires the same artifact before PASS, retrying only until the original
  deadline. The retained report names `Tag:`, `Merge:`, `Live:`,
  `Identity: exact|descendant` and `Smoke: PASS`, making descendant acceptance
  auditable; the PASS summary distinguishes exact from descendant identity.
  - GitHub uses the project's existing repository/account client and an exact
    configured environment. `prod`/`production` names (case-insensitive) do not
    constrain `production_environment`: Vercel reports false even for Production.
    Explicitly configured `prod`/`production` targets are valid;
    other environments require `production_environment = false`. Production
    proves only the exact merge SHA, never a PR-head Preview deployment. It reads
    up to 100 environment deployments without filtering away newer SHAs, requires
    exactly one record for the merge SHA and requires that record to be newest.
    It then reads up to 100 statuses, requiring one unambiguous newest status with
    success in the same environment. Failed,
    inactive, pending, malformed, stale and ambiguous observations cannot pass.
    The public HTTPS `environment_url` must exist and contain no credentials,
    query string or fragment; only that URL is passed to smoke, never payloads.
    Rejections retain a safe diagnostic in the check summary across ticks/restarts;
    timeouts include it in the failure event and bug/comment while keeping the
    stable `timeout` failure code for deduplication. Provider errors use a generic
    diagnostic without retaining exception messages or response payloads.
    The API contract is GitHub's [deployments API](https://docs.github.com/en/rest/deployments/deployments)
    and [deployment statuses API](https://docs.github.com/en/rest/deployments/statuses).
  - Each observation uses at most two calls, each capped at five seconds and
    half the remaining deadline. It does not wait for a deployment to finish.
    Lookup/auth/parse errors, unavailable identities and unhealthy version commands
    remain pending for the next tick until the original durable timeout. Other
    projects continue. Successful observations persist the exact live SHA and
    artifact reference before smoke; they are never completion evidence alone.
    Fixture examples are in `config.example.toml`; tests use temporary homes and
    synthetic provider records. Live activation/proof remains deferred.
- **Post-merge failure remediation and guarded auto-revert (mahler#747).**
  A terminal check FAIL creates one linked `type:bug`, `p1` issue naming the
  source issue, PR, merge SHA, phase and failure code, with a bounded sanitized
  log tail (up to 30 lines and 16 KiB, redacted). Retries recover an already-created
  bug via durable ledger KV records and exact GitHub issue markers. One ntfy
  notification is sent, keyed durably to the check and linking to the filed bug
  without secret-bearing output. If `auto_revert = true` is opted in, the shared
  conductor revert operation prepares a squash revert branch on the project's
  shipping base with PR, CI and merge safeguards preserved; `auto_revert = false`
  (the default) never creates a revert.

## Exact GitHub environment policy (#746, #1287, #1604)

Explicitly configured `prod`/`production` targets are valid;
other environments require `production_environment = false`.
Production names are recognized case-insensitively, but deployment and status
records must match the configured environment exactly. For configured Production,
the detector does not constrain `production_environment`: Vercel can report false
even for a Production deployment. Groundwork relies on this exact-Production support.

The owner reaffirmed #1287's policy in #1604, superseding #746's blanket rejection
of production-only targets. The reconciled criterion is: Mahler and GitHub live
detectors reject stale and ambiguous targets; GitHub accepts explicitly configured
Production and rejects production-marked deployments for non-production targets.
Mahler's own identity rules remain documented in DESIGN.md.

Every GitHub target still requires exactly one merge-SHA deployment, newest in
the configured environment, and one unambiguous newest successful status. Missing,
stale, duplicate, newer competing, malformed or unhealthy observations fail closed.
The HTTPS URL must have no credentials, query string or fragment. Production is
never a fallback for a missing Preview deployment. Tests in
`tests/test_gh.py` exercise these gates for Preview and Production and check that
both this document and DESIGN.md retain the explicit Production policy.

## phish-in/couch-tour contract

This project uses the GitHub exact-SHA preview strategy:

- Mahler asks GitHub for the successful deployment of the merge commit's full
  SHA in the exact environment named by `environment`.
- This Couch Tour template selects `Preview`, the non-production GitHub
  environment. It does not change Groundwork's configured Production target.
- After the preview is available, Mahler runs the project's `[projects.phish-in]
  smoke` command. The command must run the Couch Tour smoke machinery from
  [couch-tour#357](https://github.com/mkny13/couch-tour/issues/357) and produce
  the referenced report artifact, such as
  `smoke-reports/<tag>.md`. The report contains exactly one matching `Tag:`
  line and exactly one `Smoke: PASS` or `Smoke: FAIL` line; a bare or missing
  report is not evidence.
- The complete post-merge check is bounded by `timeout_seconds`; the allowed
  range is 1 through 86400 seconds. The template uses 1800 seconds (30
  minutes), including deployment lookup and smoke execution.

This follows the post-merge foundation from [#748](https://github.com/mkny13/mahler/issues/748).
It is not the live-proof project selected in [#1038](https://github.com/mkny13/mahler/issues/1038),
and it does not activate a live proof. The contract remains disabled until an
operator deliberately changes `enabled` after supplying the real repository
and GitHub account values.

## Operator template

Copy this TOML into the operator configuration and replace the two uppercase
placeholders. The project-level `smoke` command below is the command whose
report artifact is consumed by the post-merge check; adjust its path or
arguments to the checked-out Couch Tour command if needed.

```toml
# [projects.phish-in]
# repo = "OWNER/REPOSITORY"
# gh_account = "ACCOUNT_NAME"
# smoke = "./scripts/smoke/run-smoke.sh --report smoke-reports/${MAHLER_TAG}.md"
#
# [projects.phish-in.post_merge]
# enabled = false
# deploy_strategy = "watch"
# deploy_command = ""
# live_strategy = "github"
# live_command = ""
# environment = "Preview"
# timeout_seconds = 1800
# auto_revert = false
```

`enabled = false` is intentional. The exact-SHA lookup and smoke report are
only eligible to run after the operator enables the contract; no live-proof or
production activation is part of this document.

## Console status (mahler#748)

The "What changed" console shows each shipment's durable `post_merge_checks` row as
**Deploying** (phase, elapsed of timeout), **Live** (exact version live, smoke passed;
artifact link only when it is an http(s) URL) or **Deploy failed** (reason such as
"timed out" plus the single linked remediation bug). A deploy that never shows up before
the deadline is a failure, never a pass. There is no pass/UAT control; the optional Fail
button stays. Summaries, evidence paths and command output never reach the browser.
Tests: `tests/test_console_uat.py` (`PostMergeStatusTests`).

## Parent #740 evidence (#1605)

The #748 merge `c70a0d88fe4dbbc5e93f573d995244357009bc40` is recorded as
successful CI and after #741 audit commit `b6ae20e1fccaf91973c1b049552f4d74371deb51`
(the merge-base check passed).
The phone and desktop Deploying, Live and Deploy failed states are covered by
`tests/test_console_uat.py::PostMergeStatusTests`.

The recorded live journeys satisfy the parent requirement: Mahler: PASS at
`da2ab9edaf998cccc65c43b77ee5448d0a27cf76`, and Groundwork: PASS (target:
Production) at `83a70594bc246e76b698958d54fd1be050eda900`. Groundwork is the
exactly one of Groundwork/Couch Tour selected for this criterion; Couch Tour
Preview remains disabled and is not counted.

## Live proofs (recorded 2026-10-28)

| Date | Project | Issue/PR | Merge SHA | Evidence reference | Result |
|------|---------|----------|-----------|--------------------|--------|
| 2026-10-28 | mahler (`launch_ok` + version health) | mahler#1281 | `da2ab9edaf998cccc65c43b77ee5448d0a27cf76` | check tag `mahler:da2ab9ed…`, phase `smoke`, "Exact live identity PASS (mahler self-host)" | PASS |
| 2026-11-17 | groundwork (exact-SHA Production check + smoke, owner choice mahler#1038) | groundwork#438 | `83a70594bc246e76b698958d54fd1be050eda900` | check tag `83a70594…`, phase `smoke`, "Exact live identity and smoke PASS", local report under `post-merge/…/smoke/report.md` | PASS |

Both live proofs pass with real merge SHAs (groundwork also passed #437, #432, #428, #426 once #1272 landed), so D11 and the ROADMAP item are marked enforced.

## Seven managed projects

This table records the projects managed on 2026-10-28; the operator config is current.

| Project | Strategy | Disposition |
|---------|----------|-------------|
| `mahler` | `live_strategy = "mahler"` | Enabled; one passing live proof above |
| `groundwork` | GitHub exact-SHA + `smoke` | Enabled; passing live proof above |
| `phish-in` (couch-tour) | GitHub exact-SHA `Preview` + smoke report (couch-tour#357) | Feasible; not the proof project; own contract follow-up #1273 |
| `sit-stand-walk` | none | No automatic check: local script/app with no deployed artifact |
| `google-chat-nav` | none | No automatic check: browser extension shipped by hand, no deploy to observe |
| `movebreak` | none | No automatic check: macOS app, GUI-only smoke is screen-locked (D11, D40) |
| `hockey` | none | No automatic check: no deploy target configured in Mahler |
