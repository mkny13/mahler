# Dependency and supply-chain audit (#2248)

**Date:** 2026-12-19  
**Audited source SHA:** `ff473335dcc9911585efdd49aceef2c42653f245`  
**Planning baseline:** `585b1b9d7116a60c32a2a31824709518e23f7f9a`  
**Prior audit:** [#1632](audit-1628-dependencies.md), SHA `48f30e7e534214c00017bc8a88660a13373713b3`, 2026-11-21.

This is a snapshot, not an assertion that any deployment or dependency is
vulnerability-free. Public requests below were unauthenticated; tests use synthetic
responses. This review did not inspect operator environments or external CLI
installations. The tests added with this report are not part of the audited SHA.

## Inventory and change since #1632

| Complete configuration surface | Current declarations and coverage |
|---|---|
| `sdk_runner/pyproject.toml` | Python `>=3.14`; runtime `claude-agent-sdk>=0.2.165`; build backend `setuptools.build_meta`, build requirement `setuptools>=68`. Both distributions are open lower-bounded ranges, not exact versions; the minimum is not a deployment resolution. |
| `sdk_runner/` lockfiles | No tracked lockfile at the audited SHA (`git ls-files sdk_runner`); no lockfile was found in the worktree either. Thus transitive and selected build/runtime versions are unknown. |
| `.github/workflows/ci.yml` | `actions/checkout@v7` and `actions/setup-python@v7`; both are mutable major tags, not commit pins. `ubuntu-latest`, Python `3.14`, and the Chrome supplied by the runner image are also not immutable deployment snapshots. |
| `.github/dependabot.yml` | Weekly `github-actions` updates at `/`, with minor and patch updates grouped. No configured pip update entry for `/sdk_runner`; this does not establish whether other monitoring exists outside this file. |

These declarations and Action refs are unchanged from #1632. CI now also runs
the SDK packaging gate and absolute-path unit discovery, and checks the runner's
Chrome version. Since the earlier audit the scanner gained, among other changes,
pnpm and Gradle wrapper handling, release-specific PyPI metadata and a
conditional three-day window for advisory-fixing upgrades; the ordinary age
window remains 14 days. The shipping integration moved to `mahler/vet_gate.py`
(re-exported by `ship.py`), with advisory blocks eligible for a fix run rather
than necessarily a wait. The prior Cargo false-clean gap remains.

### Core import boundary

AST parsing of **all 87** files matched by the two requested, non-recursive
globs `mahler/*.py` and `mahler/console/*.py` at the audited SHA found no
third-party import roots. Absolute non-relative roots classified against
`sys.stdlib_module_names` on Python 3.15.3 were:

`__future__`, `argparse`, `base64`, `binascii`, `bisect`, `calendar`,
`collections`, `contextlib`, `contextvars`, `copy`, `dataclasses`, `datetime`,
`decimal`, `email`, `errno`, `fcntl`, `glob`, `hashlib`, `html`, `http`,
`ipaddress`, `itertools`, `json`, `logging`, `math`, `os`, `pathlib`,
`plistlib`, `re`, `secrets`, `selectors`, `shlex`, `shutil`, `signal`,
`socket`, `sqlite3`, `stat`, `statistics`, `string`, `subprocess`, `sys`,
`tempfile`, `threading`, `time`, `tomllib`, `types`, `typing`, `urllib`,
`uuid`, `xml`, `zlib`, `zoneinfo`. `mahler` is internal; the only other
absolute root is `tests`, imported by the manual `mahler/console_walkthrough.py`
helper, not an external distribution. Relative imports are internal. Static
import parsing does not prove absence of dynamic imports or OS-level tools.

The finite file inventory is the two globs in the source tree at the SHA above,
not recursively discovered packages: 79 files directly under `mahler/` and eight
under `mahler/console/`. It can be reproduced without importing the project:

```sh
git ls-tree -r --name-only ff473335dcc9911585efdd49aceef2c42653f245 -- mahler |
  grep -E '^mahler/[^/]+\.py$|^mahler/console/[^/]+\.py$'
```

Core imports are distinct from the separately packaged SDK runner. Agent CLIs
such as Claude Code, `agy`, Cline, Copilot, Codex, Kilo and `gh`, as well as
host Git, are external executables invoked through repository adapters; their
installation, versions and supply chains are not inferred from Python imports
and were not audited.

## Public evidence, 2026-12-19

Each row names the exact request and snapshot. PyPI requests were GET; OSV
requests were POST JSON to `https://api.osv.dev/v1/query` with the indicated
`package` (`ecosystem: PyPI`, `name`) and `version`. The two GitHub advisory
queries list repository-published advisories, not every possible advisory source.

| Direct target | Exact queried snapshot and source | Observed outcome and limit |
|---|---|---|
| `claude-agent-sdk>=0.2.165` | [PyPI 0.2.165](https://pypi.org/pypi/claude-agent-sdk/0.2.165/json); [OSV query](https://api.osv.dev/v1/query), `claude-agent-sdk`, `0.2.165` | Both HTTP 200; PyPI reports version 0.2.165 and OSV returned no entries for this exact query. Range, later versions, deployment and transitive dependencies remain **unknown**. |
| `setuptools>=68` | [PyPI 68.0.0](https://pypi.org/pypi/setuptools/68.0.0/json); [OSV query](https://api.osv.dev/v1/query), `setuptools`, `68.0.0` | Both HTTP 200. OSV returned `GHSA-5rjg-fvgr-3xxf` (HIGH), `GHSA-cx63-2mw6-8hw5` (HIGH), `GHSA-h35f-9h28-mq5c` (MODERATE), `GHSA-xmj3-9gf7-h52w` (LOW), `PYSEC-2025-49`, `PYSEC-2026-1918`, `PYSEC-2026-3447`. This is a permitted minimum snapshot, not evidence that it is installed. Actual selection and transitive build requirements remain **unknown**. |
| `actions/checkout@v7` | [tag ref](https://api.github.com/repos/actions/checkout/git/ref/tags/v7), [repository advisories](https://api.github.com/repos/actions/checkout/security-advisories?per_page=100) | Both HTTP 200; ref resolved to commit `3d3c42e5aac5ba805825da76410c181273ba90b1`; repository advisory list empty. This is not a comprehensive vulnerability verdict; the tag can move, and runtime/transitive/deployed code remains **unknown**. |
| `actions/setup-python@v7` | [tag ref](https://api.github.com/repos/actions/setup-python/git/ref/tags/v7), [repository advisories](https://api.github.com/repos/actions/setup-python/security-advisories?per_page=100) | Both HTTP 200; ref resolved to commit `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0`; repository advisory list empty. This is not a comprehensive vulnerability verdict; the tag can move, and runtime/transitive/deployed code remains **unknown**. |

Empty responses only describe the sources and exact queries at this date. No
version is selected by these lookups; a later resolution or failed future lookup
cannot inherit a clean result.

## Gate boundaries and executable evidence

`mahler/gh.py:GH.dependency_files` chooses recognized paths from the diff;
`mahler/dependency_vetting.py:changed_dependencies` and `vet` resolve and
query changed dependencies; `mahler/vet_gate.py:_vet_gate` records evidence
and `_vet_pr_dependencies` holds or starts a fix. The latter is called from
`mahler/ship.py`. The tests below use in-memory state, temporary paths and
mocked network. Existing tests are in `tests.test_security_dependency_audit`
unless another module is named.

| Boundary | Source and exercised outcome | Assessment |
|---|---|---|
| Malformed registry or advisory response | `_request_json`, `_metadata`, `_advisories`; existing `test_malformed_registry_response_and_caller_refusal` exercises malformed registry JSON; new `test_malformed_advisory_response_holds_without_clean_record` exercises an invalid OSV schema through the caller. | Supported: gate refuses and no clean evidence is recorded. |
| Network timeout | `_registry_request`, `_request_json`; `test_network_timeout_and_caller_refusal` exercises persistent timeout and retry. | Supported: transient failure holds rather than passing. |
| Unresolved Python range | `_changed_project_dependencies`, `vet`; `test_sdk_runner_pyproject_unpinned_range_fails_closed_without_lockfile` and `test_unresolved_python_range_and_unsupported_lock_combination_fails_closed`. | Supported for a changed declaration with no exact resolution; existing unchanged ranges are not a fresh scan. |
| Blocking or unknown advisory severity | `_severity`, `_advisories`, `vet`, `is_fixable_block`; existing `test_advisory_block_and_caller_missing_evidence_refusal` covers CRITICAL; new `test_unknown_advisory_severity_never_passes_gate` exercises unknown severity through the caller. | Supported: both block; current advisory routing may start a fix rather than hold. |
| Recognized unsupported format | `_UNSUPPORTED_LOCKS`, `_changed_project_dependencies`; new `test_unsupported_manifest_holds_without_clean_record` supplies a changed `Pipfile`. | Supported: the caller holds with no clean record. |
| Unrecognized manifest/lock | `RELEVANT_FORMATS`, `GH.dependency_files`, `_vet_gate`; new `test_cargo_only_change_is_incorrectly_recorded_as_clean` uses the real path-filtering adapter with synthetic Git responses. | **Defect, not clean evidence**: the adapter discards Cargo-only changes and the gate actually records `clean: true`. This fails the desired boundary. |

Missing head/ref evidence separately fails closed: new
`test_missing_head_evidence_holds_without_clean_record` reaches the real
adapter's invalid-head validation and verifies the caller holds. Review's
missing/disputed evidence path is also exercised by the existing
`test_advisory_block_and_caller_missing_evidence_refusal`; this protection does
not recognize that a recorded clean result omitted Cargo.

### Reproduction, impact and bounded follow-up

The Cargo test simulates a diff containing only `Cargo.toml` and `Cargo.lock`.
The real `GH.dependency_files` filters both names out, returns empty snapshots,
and `_vet_gate` records an empty clean result; the caller permits progress.
No registry query covers the Cargo dependency changes. This is a safe synthetic
reproduction, not an assertion that a particular Cargo dependency is vulnerable.
Impact: unsupported ecosystems can be mistaken for no dependency change and
bypass dependency review evidence. Bounded remediation in separate work: recognize
Cargo manifests/locks and fail closed until supported, and define a maintained
policy for other unrecognized dependency formats. Merely adding Cargo alone
would not establish universal recognition.

Other gaps: unpinned SDK ranges and no lock prevent reproducibility; Dependabot's
configuration excludes SDK Python updates; mutable Action refs permit later
tag movement. Separate follow-up could resolve and vet a lock, add appropriately
scoped Python update automation, and pin Action commits while retaining update
automation. None of those upgrades or production gate changes is made here.

## Verification

Verification was run against this worktree with Python 3.15.3:

| Command | Outcome |
|---|---|
| `python3 -m unittest tests.test_security_dependency_audit_2244` | Pass, 5 tests. |
| `python3 -m mahler.repo_guard` | Pass. |
| `python3 -m unittest discover -s tests` | Pass, 5108 tests, 2 skipped. |
| `python3 -m unittest discover -s "$PWD/tests"` | Pass, 5108 tests, 2 skipped. |
| `python3 tests/run_random.py` | Pass, 5108 tests, 2 skipped; seed `538227923`. |
| `python3 -X dev tests/run_strict.py` | Pass, 5108 tests, 2 skipped; strict-runner checks also passed. |
| `/bin/sh scripts/verify_sdk_runner.sh` | Pass. |

## Supplementary verification for #2272

On 2026-12-20, using Python 3.15.3 and the current gate implementation:

| Command | Outcome |
|---|---|
| `python3 -m mahler.consolidation_gate --base 57db9f82~1 --head 57db9f82` | Pass (exit 0); checks the #2256 merge against its first parent. |
| `python3 -m unittest tests.test_security_dependency_audit_2244` | Pass, in a combined run of the three focused suites (13 tests). |

Additional current-branch checks on 2026-12-20 (baseline `6099a842`,
with only this supplementary documentation edited during the runs):

| Command | Outcome |
|---|---|
| `python3 -m mahler.consolidation_gate --base origin/main --head HEAD` | Pass at `88f4d2f`, repeated against the final committed report. |
| `python3 -m mahler.repo_guard` | Pass. |
| `python3 -m unittest discover -s tests` | Pass, 5,145 tests, 2 skipped. |
| `python3 -m unittest discover -s "$PWD/tests"` | Pass, 5,145 tests, 2 skipped. |
| `python3 tests/run_random.py` | Pass, 5,145 tests, 2 skipped; seed `20666104`. |
| `python3 -X dev tests/run_strict.py` | Pass, 5,145 tests, 2 skipped, plus 5 runner-gate tests. |
| `/bin/sh scripts/verify_sdk_runner.sh` | Pass. |
