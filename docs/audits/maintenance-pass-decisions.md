# Maintenance pass decision records

Dated findings supporting [D20](../../DESIGN.md#d20--maintenance-passes-are-triggered-by-time-and-shipped-volume); they are not current configuration observations.

**Decision record (2026-09-25, mahler#469):** Keep every checked-in `tier`, `min_size`,
and `max_size` default unchanged. All `DESIGN.md` verification mentions were fresh at
11–13 days against the 90-day threshold, and no same-size comparison had at least 10
started runs on both sides with a done-rate gap of 15 points or more. Retired-name
outcomes support the current ladder where attribution is clear: `codex-work` (79.5% of
88 started runs) is consistent with its medium successor at tier 2, and `claude-work`
(86.4% of 22) with its medium successor at tier 3. The audit keeps those historical
names separate; ambiguous rename attribution must not become automatic aliasing. These
ledger outcomes do not advance any `verified <date>` annotation.

**Decision record (2026-09-27, mahler#517):** Retain every checked-in tier, size
gate, model pin, and routing default. The reported inversions reflect effective runtime
overrides and mixed account/project/task/model-era workloads: `agy-gemini` is already
tier 3 in `config.py`, although the report shows runtime tier 2, and
`work-codex-makastel-medium` is an account-specific derived slot. Aggregate done-rate
is an anomaly signal, not like-for-like evidence for changing escalation tiers. D33's
per-role/per-size first-attempt success and cost scorecard supplies routing evidence.
Kilo's observed models are dynamic choices behind `kilo/kilo-auto/free`; its missing
price remains an accepted unknown for that free aggregate route. Dominated rows cover
historical/base-slot observations or account-specific runtime variants, so they do not
justify a checked-in pin change. Measured routing ranks proven variants; pin changes
need attributable per-variant evidence.

The missing annotations on D33 synthetic variants were false positives. The audit now
follows their `slot` owner and then any D25 `from` chain to the root annotation, with
an entry's own annotation taking precedence. Unknown owners and cyclic provenance
remain missing evidence, without a misleading inheritance suffix. This corrects
attribution only: no live CLI/model verification was performed and no existing
verification date is advanced.

**Decision record (2026-09-28, mahler#559):** Keep every checked-in `tier`, `min_size`,
`max_size`, model pin, price, and routing default unchanged. All verification mentions
remain fresh (3–16 days old against the 90-day threshold), and this review did not
perform new live CLI, account, model, or quota verification, so no `DESIGN.md`
verification date is advanced. The two aggregate tier inversions repeat the runtime,
private-override, account, project, task, and model-era confounding already recorded in
mahler#517; they are not like-for-like repository evidence. Dominated rows likewise
describe historical base-slot or private account-variant observations, while D33's
per-role/per-size scorecard remains the routing authority.

The newly visible unpriced Cline pin, `z-ai/glm-5.3-flash`, remains explicitly unknown,
as does the dynamic `kilo/kilo-auto/free` aggregate. A free operator route is not
evidence of a zero API-equivalent list price; neither price is added or invented without
trustworthy list-price evidence. This is a documentation judgment only: no checked-in
tiers, size gates, model pins, prices, or routes change.

