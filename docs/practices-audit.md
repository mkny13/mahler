# Cross-project practices audit reference

The cadence and proposal-only boundary are in [D39](../DESIGN.md#d39--cross-project-practices-audit-evidence-and-proposals-only).

**Finite scope and checklist.** The runtime inventory is exactly
`config.enabled_projects(cfg)`, using each project's configured repository and
path. The discovery snapshot in #743 is not an allowlist; report snapshot
repositories outside that inventory as skipped. Do not discover or enable
additional repositories. `config.PRACTICES_AUDIT_CHECKS` fixes these seven stable
identifiers; they are not configurable or entries in `maintenance.passes`:

| Check ID | Mechanical question and evidence |
|---|---|
| `ci-tests` | Does PR CI run tests, beyond a build? Cite workflow triggers, jobs and test commands or referenced scripts; a workflow name alone proves nothing. |
| `agent-instructions` | Is AGENTS.md the instruction source of truth, with CLAUDE.md a pointer or identical copy? Missing AGENTS.md, divergent content, or effective AGENTS.md exceeding 150 lines is a gap; cite the resolved source and line count. A one-line pointer is valid, but its effective target must meet the <= 150-line budget. Keep detailed protocols in linked docs. |
| `mahler-guidance` | Is the canonical Mahler participation guidance below present and current in the effective agent instructions? Cite missing or stale markers. |
| `verify-command` | Is a verify command documented in agent docs or `.mahler/project.toml`, consistent with the effective configured `verify`, and run by PR CI? Cite commands and paths; a configured command absent from both docs and CI is a gap. |
| `tracked-secrets` | Do tracked files contain suspected credentials or private data contrary to D4? Report candidates for review, never assert that heuristics prove absence of all secrets. History scanning is outside this initial check. |
| `branch-protection` | Are default-branch protection and required checks consistent with D18's squash merge and test gate? Cite GitHub settings and check names; unavailable or unsupported settings are unknown, not a pass. |
| `quality-gates` | Does PR CI invoke complexity or duplication analysis (radon cc, xenon, lizard, jscpd, flake8 with --max-complexity, or pylint explicitly enabling duplicate-code/R0801)? Cite workflow lines and tool commands, including resolved package/shell scripts. Recognized invocations pass; absent analysis is a gap; unresolved execution is unknown. This proves tool invocation, not baseline comparison semantics. Proposals recommend regression comparison against the base branch, starting report-only, then blocking new regressions rather than absolute legacy thresholds. |

Canonical guidance for `mahler-guidance` is the following contract, with the
project name substituted: interactive sessions use `mahler claim <project>#N`
before work, `mahler heartbeat <project>#N` while working, `mahler ship
<project>#N` after pushing, and `mahler release <project>#N` when stopping
unfinished. Work uses branch `mahler/<N>-short-slug` and PR body `Fixes #N`.
Autonomous build runs verify and commit locally, then end with a STATUS line;
the conductor snapshots, pushes, opens, reviews and merges their PR (D18).
A pointer to canonical instructions is followed before checking these markers, rather than flagged
as missing text in the pointer file itself.

Each project produces one result per check: pass, gap, or unknown, with cited
file/line, command or API evidence and a reason. Ambiguous workflow semantics,
unavailable metadata and suspected secret matches remain explicit review
candidates, never clean compliance claims. Secret evidence contains only path,
line, detector ID and redacted context, never candidate values in reports,
issues, logs or errors. Checks are cheap, deterministic and standard-library;
model judgments about test quality or spreading practices are deferred.

`mahler.practices_audit.scan` reads that configured inventory;
`scan_project` provides the seven-result mechanical check for one policy and
GitHub client. Literal PR workflow commands and referenced package/shell
scripts supply CI evidence. Conditional, dynamic, reusable or otherwise
unresolved execution is unknown; arbitrary Python runner control flow is not
inferred. The tracked-text scan excludes recognized binary assets; unrecognized binary,
unreadable and over-2-MB files produce explicit unknown evidence. An optional,
versioned (`version: 1`), tracked
`.mahler/secret-reviews.json` manifest allows recording explicit reviews of
proven non-secret candidates (runtime expressions, prose/examples, synthetic test
fixtures). Each entry binds an exact repository-relative path, complete-file
SHA-256 byte digest, line number, detector ID (`credential-assignment`,
`credential-shape`, or `private-key`), and a nonempty safe rationale. Candidate
values are never stored in the manifest, and the manifest is scanned like any
tracked file. Reviews apply strictly to exact matching candidates in unchanged
files; changed files, moved lines, and new candidates remain findings. Malformed
schemas, unsafe paths, invalid detector IDs, and duplicate entries are rejected
with a redacted unknown diagnostic. Stale reviews (unmatched against current
candidates) remain visible as diagnostics and prevent a clean pass. The check
preserves `gap > unknown > pass` precedence: unreviewed candidates yield `gap`,
while unrecognized binary or oversized files and review metadata diagnostics yield
`unknown`, exposing the count of reviewed candidates without asserting that the
repository is credential-free or proving absence of secrets. Instruction pointers
are local, cycle-bounded and cannot escape the configured repository.

Documented architectural decisions/exemptions in `.mahler/project.toml`,
`docs/DECISIONS.md`, `DECISIONS.md`, or effective agent instructions can resolve a
non-pass check to a cited pass. The scanner records that rationale explicitly; it
is not proof that an exempted mechanism exists. Recognized binary assets alone do
not prevent a clean tracked-text result.

**Report, proposals and deduplication.** Create the anchor audit report first,
labelled `pass:practices-audit`, then create or reuse one proposal in the
*affected repository* per project/check gap or unresolved evidence question.
The report lists the inventory, results, skips, errors and proposal links.
Each proposal links back to that report and includes evidence, a recommended
change and an executable acceptance check. Proposals carry `type:chore`,
`size:m` and `p2`; they are ordinary remediation issues, not additional
`pass:*` audits. For both reports and proposals, consult the destination's
`config.project_policy`: when `scope == "label"`, include its `scope_label`.
Thus groundwork/phish-in receive `mahler` under their label policies (#605),
and custom labels work without any hard-coded repository names.

The durable deduplication identity is `(configured project name, check ID)`,
encoded in an issue-body marker, scoped to the affected repository. Look for
that marker in open **and closed** issues before creating anything; titles and
an in-memory cache are insufficient. Reuse an existing matching issue even
when closed, link it from the current report and attach the current audit link
and evidence without automatically reopening it. A repeated or recurring gap
must not create another issue. Multiple evidence locations for one check stay
in that single proposal. Failed/incomplete issue lookup must not be interpreted
as absence. GitHub markers preserve reuse across restarts and partial retries.

`file_audit` creates the anchor report before proposals and returns its URL,
proposal links and filing errors. A caller resuming partial filing supplies
`report_url`; it must persist that identity and retry errors as part of the
#755 scheduling work. Closed proposals receive current evidence as a comment
without reopening. When a check becomes pass, an existing open proposal is closed
with resolution evidence; this changes issue metadata, not repository contents.
Failed marker lookup never creates a replacement issue.

Reset the D20 checkpoint only after the anchor report is successfully filed;
failed report creation and dry runs leave it unchanged. Persist the report
identity and incomplete filing work so retries resume that audit and reuse
markers without requiring a new cadence trigger or another report. Complete
projects proceed even if another project's read or filing fails; failures stay
visible as errors/unknowns, never empty successful scans. Dry run reports
intended work without GitHub or ledger writes. A no-gap run still records an
anchor report and advances its checkpoint, avoiding a due-on-every-tick loop.

