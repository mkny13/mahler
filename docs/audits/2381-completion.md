# Design-record consolidation: completion evidence for #2381

## Conclusion and limits

The five children were merged and each has a pre-merge, conductor-posted
no-blocking-issues verdict from a named reviewer platform. The comments are not
GitHub review objects: the public PR reviews endpoints returned empty arrays.
They do **not** identify the reviewed SHA or say that the reviewer compared the
rule map with the text. Thus they do not establish the parent criterion that
each merge followed an independent rule-map/text review. The comparison below
is a later audit, not proof of what those earlier reviewers did.

The comparison uses the [design simplification rows 1–17](2304-summary.md#design-simplification),
each squash-merge diff and its rule map, and the resulting [design record](../../DESIGN.md)
and linked references. The commits change documentation and documentation tests,
not runtime code or settings. No new operative-rule drift was established in
the comparisons below; this does not prove that the documentation matches the
implementation. Known exceptions are identified rather than counted as passes.

`mahler history` was not run: its CLI calls `history.refresh`, which writes
the live ledger. This run must not modify live state. The public PR comments,
commit lists and timelines were read without ambient GitHub credentials. A
review transcript or other durable head-bound evidence would be needed to
resolve the remaining pre-merge-review question.

## Merge and review evidence

Times are UTC. Reviewer names are the platform/account labels in the
conductor's comments, not independently verified GitHub login names. The
candidate revisions are branch commits visible in the PR timeline before the
comments; they are not asserted to be the revisions actually reviewed.

| Child / PR | Squash merge SHA and timestamp | Pre-merge verdict and time | Candidate branch revision |
|---|---|---|---|
| #2388 / [#2436](https://github.com/mkny13/mahler/pull/2436) | `7d01f78baa802b0ba95851d08b6b4843d958813b`, 2026-12-25 14:52:45Z | [agy-gemini](https://github.com/mkny13/mahler/pull/2436#issuecomment-8044385102), 2026-12-24 19:43:04Z; [work-claude-api](https://github.com/mkny13/mahler/pull/2436#issuecomment-8051301762), 2026-12-25 00:48:37Z; [kilo](https://github.com/mkny13/mahler/pull/2436#issuecomment-8069061434), 2026-12-25 14:46:20Z | Respectively `65663b715a6cc4d579e2933788179573c6e0b660`, `0b51d68d681baa203abd224797d20525d630650f`, `7c4f047522e7ce1ab750f654b87f6bf146b2a14c` by timeline order |
| #2389 / [#2516](https://github.com/mkny13/mahler/pull/2516) | `af69eb0c2379ba808bf4faaa404ea0f0b0cf76cb`, 2026-12-28 00:37:53Z | [work-codex-makastel-low](https://github.com/mkny13/mahler/pull/2516#issuecomment-8134460190), 2026-12-28 00:34:24Z | `0cf918c2f0883b92af8f542fdbbdb0a867f8d385` |
| #2390 / [#2517](https://github.com/mkny13/mahler/pull/2517) | `35a4ce87674192d70c62e1941f3b9528dbd4f663`, 2026-12-28 01:40:01Z | [work-codex-gpt1-low](https://github.com/mkny13/mahler/pull/2517#issuecomment-8135760129), 2026-12-28 01:39:02Z | `07cf0dce7c2e1146998382bde3388d847d73c3ae` |
| #2391 / [#2521](https://github.com/mkny13/mahler/pull/2521) | `e4fa0417b2bc167b2e7c3e8cca8f5a5f954c4b22`, 2026-12-28 04:05:47Z | [work-codex-makastel-low](https://github.com/mkny13/mahler/pull/2521#issuecomment-8138585365), 2026-12-28 04:02:46Z | `3fcfe0d54223611221e1ca0a2c68791a13269bcf` |
| #2392 / [#2522](https://github.com/mkny13/mahler/pull/2522) | `e748fb2f5e384aa3a065e405c35f0d16433de049`, 2026-12-28 05:34:14Z | [work-codex-gpt1-low](https://github.com/mkny13/mahler/pull/2522#issuecomment-8140349126), 2026-12-28 05:31:53Z | `55589f3b7e01703cac55342adc99ab1f014997ed` |

Each linked comment states that its named reviewer found no blocking issues;
all were posted by `mahler-conductor[bot]`. The author of the #2388 change was
Claude Code and the other four were authored by Copilot. Commit attribution
and reviewer labels alone do not prove which builder platform ran each change
or establish platform independence; nor do they establish review content
beyond the comments.

For #2436, a further merge commit `b479b38f9da909d0289a35023eeded6d7d508c9b`
followed kilo's comment and preceded the squash merge. Its changes relative to
the candidate kilo revision did not touch `DESIGN.md` or the platform
investigations, but did change other files; the comment does not establish a
review of that final head. The four later PRs' candidate heads and merge trees
have no differences in their affected design/reference files. That comparison
does not convert the candidate heads into proven reviewed revisions.

The work-claude-api comment also identified an unfinished Copilot routing clause;
the conductor recorded it as nonblocking and linked [#2460](https://github.com/mkny13/mahler/issues/2460).

## Rule-map comparison

The row numbers below are from the **Design simplification** table, not the
separate ranked findings table. Each row names the child that applied it.

### #2388: routing and investigations

1. **Row 1 — credits:** D23, D26 and D33 replace repeated credits-first text with
   links to D41; D41 retains eligible credits before Claude subscriptions,
   while the surrounding burst, account-order and ranking qualifiers remain.
   The later #2390 consolidation moves D26's account qualifier into D25.
2. **Row 4 — routing:** D8 removes the written build order and tier list in
   favour of settings; free-first, size gates, Claude thresholds and the
   explicit platform override remain. D21 retains planning-quality rules and
   D33 retains measured cheapest-adequate routing. The unfinished clause noted
   above was separately tracked; it is not evidence of a routing rule change.
3. **Row 6 — investigations:** D8 retains rejected-platform verdicts, free-only
   constraints and Antigravity execution rules; the dated evidence and
   deduplicated Hermes investigation moved to
   [platform investigations](../platforms/investigations.md).

### #2389: shipping and review

4. **Row 2 — post-merge:** D11 retains the enabled validation and failure
   rule; smoke identity, detector, report, privacy and remediation details move
   to [post-merge validation](../post-merge-validation.md). Obsolete
   schema-only claims are removed in favour of the implemented runner.
5. **Row 3 — review endings:** D11 collects the realistic-blocker bar,
   classification, round-N convergence, exact demotion evidence, protected
   blockers and one design/rebuild path. D18 links to D11; Decision 2132 keeps
   its depth cap. Demotion is not reduced to file overlap.
6. **Row 8 — owner stops:** D52 states the owner-decision categories, bounded
   external waits and review-rebuild exhaustion; D13 and D18 point there.
   Ordinary attempt exhaustion remains `failed`, not an unconditional owner stop.
7. **Row 10 — handoff:** D9 retains the note format; checkpoint cadence is in
   D12, and yield, snapshots, recovery and successor handoff are in D18.
8. **Row 11 — merge completion:** D19 retains GitHub-confirmed merge,
   queue/request, polling, lease, CI and base-safety rules; D28 is a linked
   stub. A request alone does not count as a confirmed merge.

### #2390: capacity, accounts, quota and goals

9. **Row 5 — capacity:** D61 combines host, total, project, group and tier
   limits; project claims are atomic, sorts use no project slot, and verifying
   builds still count for the separate in-flight gate. D6, D8, D19 and D24
   point to it; D6 retains its documented default. The commit notes the
   existing D6 default of 2 versus the configuration default of 1; this is
   pre-existing documentation-versus-code drift, not a change to runtime.
10. **Row 13 — identities:** D25 retains declared compute-account boundaries,
    order/equal/priority modes, pins and fail-closed account membership; D47
    holds conductor and interactive GitHub identity and D26 links to both.
    D14 retains the changed identity history without presenting it as current.
11. **Row 14 — expiry:** D23 contains the window burst, warm-up and banked
    reset cases, including eligibility, backoff and expiring-credit alerts.
    D34 and D35 remain linked headings.
12. **Row 15 — goal closure:** D21's “When a goal closes” retains confirmed
    child merges, checked criteria, relationship and verification-item
    safeguards, and the human-only 14-day rule. D6 and D10 point to D21;
    shipment evidence remains in D10.

### #2391: studies, gate and reference formats

13. **Row 7 — maintenance records:** D20 retains cadence, triggers, cooldown
    and the configured in-flight limit. The dated #469, #517 and #559
    decisions moved to [maintenance records](maintenance-pass-decisions.md).
    The diff aligns conflicting one-pass descriptions with the existing
    configurable limit rather than changing settings.
14. **Row 9 — manual UAT:** D10 is the canonical end of manual shipment UAT;
    D14 and D27 retain status lines pointing to it. The historical verdict
    information remains history, not a new owner-approval gate.
15. **Row 12 — desktop gate:** D40 contains idle, session, lock, fail-closed
    wake, denial, parking and unparking rules; D50 links to D40 and the
    [options study](desktop-gate-options-1172.md). The owner-approved posture
    and prohibition on agents changing security settings remain explicit.
16. **Row 16 — detail:** D27/D29 retain console decisions and link the
    [console reference](../console/design.md); D31 links the
    [release feed contract](../release-feed.md); D39 retains cadence and the
    proposal-only boundary and links the [practices audit](../practices-audit.md).
    The console reference preserves the original desktop Backlog graph rule
    and explicitly distinguishes the implementation's Overview placement
    on both layouts; that pre-existing mismatch is not presented as resolved.

### #2392: early history

17. **Row 17 — history:** The starting-point table and gap, D2 retirement
    account and D3 comparison moved to [early design history](../design-history.md).
    D1 keeps scope; D2 keeps sole dispatch authority and the planned sensor;
    D3 keeps borrow/build; D5 links [persistent state](../../ARCHITECTURE.md#persistent-state).
    The final commit also repairs references to D25, D23 and D40 while retaining
    the old decision headings. Its own rule map flags inherited D5 claims
    about unmount pauses and one-minute updates that are not established
    universally by the implementation; moving them does not establish them.

The changed decisions retain their headings, including the D26, D28, D34,
D35 and D50 stubs. The design-record and architecture documentation guards
check heading and reference resolution; their result is not proof of reviewer
identity, reviewed revision, or the absence of semantic drift.
