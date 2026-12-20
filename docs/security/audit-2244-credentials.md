# Credential and private-state audit — #2246

Audited 2026-12-19 at `57db9f82cc191eda44e90b3d5027ec11bd9cc0a2`;
planning baseline `585b1b9d7116a60c32a2a31824709518e23f7f9a`.
This is a finite audit, not a clean bill of health. It uses synthetic data,
temporary directories and mocked network/process calls, not real accounts,
production files or databases. D12, D18, D25, D46 and D47 provide the intended
boundaries; no runtime remediation is included.

## Delta from #1630

The November report audited `d5161622d6732eee617f6f3520ad079fcde01aa0`.
Since then, #1647 (`94e150d2`) extended `backup._scrub` to remove encoded and
decoded URL usernames and passwords in returned dump/restore stderr, addressing
that report's standalone **stderr** example. It did not cover raised process
exceptions (finding A below). #2241 (`d651c0ea`) added read-only issue
permissions for build/fix/review App tokens; `runner.run_env` supplies those
permissions. Plan-check also gained a separate credential-stripping path.
`redact.register` gained a configurable minimum length in #1934 (`0df1d409`);
it remains shape- or registration-based, not a general secret detector.
`github_pat.py` is unchanged from the audited SHA; `config.py`, `runner.py`
and `gh.py` also acquired substantial unrelated changes. In particular,
`gh._safe_error` still removes the provided GH token and invokes the generic
redactor; `gh._git` now retries interrupted calls.

## Evidence

Selectors run as `python3 -m unittest <selector>` from the repository root.
`new` abbreviates `tests.test_security_credentials_audit_2244.CredentialBoundaryTests`;
`prior` abbreviates `tests.test_security_credentials_audit.CredentialAuditTests`.

| Case and classification | Source and executable evidence |
| --- | --- |
| Direct URL selection — **supported**, bounded grammar | `backup.load_env`, `backup.backup_postgres`; `prior.test_explicit_unpooled_selection_and_literal_env` checks competing keys, literal parsing and missing-key refusal. Selecting a configured unpooled URL is intentional, not itself a defect. Input-file trust, symlinks, permissions and full dotenv semantics are not enforced. |
| URL to PG environment, not argv — **supported / accepted limitation** | `backup.libpq_env`, `backup.backup_postgres`; `prior.test_explicit_unpooled_selection_and_literal_env` and `tests.test_backup.BackupTests.test_dump_verified_private_and_password_off_argv` observe decoded credentials in the dump environment and no password or URL in argv. Dump inherits the daemon environment in addition to PG variables; restore inherits the ordinary environment. Same-user process inspection, a malicious executable and inherited libpq settings are not isolated. |
| Dump/restore error redaction — **defect / supported stderr** | `backup._scrub`, `backup.backup_postgres`, `backup.run`; `tests.test_backup.BackupTests.test_standalone_credentials_are_not_disclosed_by_failed_dump` and `new.test_restore_stderr_redacts_encoded_and_decoded_url_credentials` cover returned stderr and removal of a partial dump. Raised process exceptions bypass this URL-aware scrubber; see finding A. `redact.redact` does not reliably mask arbitrary unregistered standalone values. |
| Non-personal ambient login stripping — **defect / supported for nonempty result** | `config.CREDENTIAL_VARS`, `config.run_env`, `runner.run_env`; `prior.test_work_env_strips_full_declared_login_set_without_mutation` checks the config helper, but misses its caller's falsey-dict fallback. See finding B. Even without that defect, the finite denylist, inherited HOME and same-user filesystem access are not a sandbox. |
| Repository/scope isolation and fail-closed issuance — **supported for tested provider paths / accepted limitations** | `github_app.Installation.token`, `github_app.permissions_for_role`, `github_pat.resolve`, `github_pat.agent_token`, `runner.run_env`; `new.test_read_scope_never_reuses_write_scope_after_exchange_failure`, `prior.test_scope_cache_tampering_cannot_fallback_when_exchange_fails`, `tests.test_github_pat.PatTests.test_wrong_repo_refused`, and `tests.test_github_pat.PatTests.test_failure_never_falls_back_to_ambient_or_app`. GitHub enforces requested App scope; response scope is not independently attested. PAT permissions are owner-provisioned and cannot be narrowed locally. Transitional identity remains possible unless explicitly prohibited; plan-check strips GH identity (`tests.test_plan_check_flow.PlanCheckFlowTests.test_plan_check_never_receives_write_credentials`). These are not live-account tests. |
| Private state 0700/0600, symlinks, replacement — **supported for tested leaves / coverage gaps** | `config.ensure_private_dir`, `config._write_private`, `github_app.Installation.token`, `github_pat.read_token`; `prior.test_private_write_replaces_leaf_symlink_without_overwriting_target`, `new.test_failed_private_replacement_preserves_old_file_and_cleans_temporary`, `tests.test_github_app.InstallationTests.test_symlink_cache_rejected`, and `tests.test_github_pat.PatTests.test_bad_token_files_fail_closed_secret_safe`. These check final modes and selected leaf behavior, not race-free access: ancestor symlinks, ACLs, stat/open races and chmod failures are not proven safe. `ensure_private_dir` suppresses chmod errors and PAT reads follow symlinks. |

`runner.prepare` can link configured files into a worktree without inspecting
their contents. Linked `.env` confidentiality therefore depends on trusted
configuration and worktree access. No real linked files were examined.

## Finding A — raised process exceptions bypass URL-aware scrubbing

**Reproduction:** the following mocks both processes, creates only a temporary
synthetic URL and prints booleans, not credentials. It exercises dump and
restore separately.

```sh
python3 - <<'PY'
import os, subprocess, tempfile, uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import quote
from mahler import backup, redact

with tempfile.TemporaryDirectory() as root:
    secret = uuid.uuid4().hex + '@'
    envfile = Path(root) / 'env'
    envfile.write_text('DATABASE_URL=postgresql://test:' + quote(secret, safe='') + '@db.invalid/db\n')
    for stage in ('pg_dump', 'pg_restore'):
        ctx = SimpleNamespace(led=Mock(), say=Mock(), ping=Mock())
        def execute(argv, **kwargs):
            if argv[0] == stage:
                raise OSError('synthetic failure ' + secret)
            Path(argv[-1]).write_bytes(b'dump')
            return subprocess.CompletedProcess(argv, 0, '', '')
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(redact, '_REGISTERED', set()), \
             patch.object(backup, 'tool', side_effect=lambda n, s: n), \
             patch.object(backup.subprocess, 'run', side_effect=execute):
            backup.run(ctx, 'p', {'name': 'demo', 'env_file': str(envfile), 'root': root}, force=True)
        print(stage, all(secret in str(m.call_args) for m in (ctx.led.event, ctx.say, ctx.ping)))
PY
```

Observed: both stages print `True`. This injects an exception message; it does
not claim stock PostgreSQL tools normally emit passwords in exceptions. The
decoded value reaches the event, CLI and notification interfaces, where a
generic shape-based filter cannot be relied on to remove it. **Impact:** a
wrapper, OS error or other exception carrying such a value can disclose it.
**Bounded remediation:** catch/sanitize exceptions while the URL is in scope,
including decoded credentials, before propagating to every reporting sink;
cover both process stages and ensure partial files are handled. Avoid argv
secrets or changing the intentional direct connection.

## Finding B — empty sanitized work environment falls back to ambient

**Reproduction:** only `runner.run_env` is exercised, with an empty sanitized
work account environment; the external hooks and App lookup are mocked. No
real environment is read.

```sh
python3 - <<'PY'
import os, tempfile, uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch
from mahler import config, runner

with tempfile.TemporaryDirectory() as root:
    secret = uuid.uuid4().hex
    cfg = {'platforms': {'codex': {'kind': 'codex', 'account': 'work'}},
           'accounts': {'work': {'env': {}}}}
    pol = {'path': root, 'repo': 'example/project', 'account': 'work'}
    ctx = SimpleNamespace(cfg=cfg, policy=lambda p: pol, say=Mock())
    with patch.dict(os.environ, {'OPENAI_API_KEY': secret}, clear=True), \
         patch.object(config, 'RUNS_DIR', root), \
         patch.object(runner, 'fence_hooks', return_value='/synthetic/hooks'), \
         patch.object(config, 'project_github_app', return_value=None):
        env = runner.run_env(ctx, 'project', 1, 'codex', 2, 1, role='build')
    print(env.get('OPENAI_API_KEY') == secret)
PY
```

Observed: `True`. `config.run_env` correctly returns `{}` after stripping the
only inherited variable, but `runner.run_env` uses `or os.environ` and restores
the original. **Impact:** if a non-personal account's sanitized environment is
empty, a personal login variable can reach the run; ordinary retained variables
such as `PATH` or explicit account overrides prevent this exact trigger.
This is a caller-level reproduction, not evidence that a specific deployed
configuration meets the preconditions. **Bounded remediation:** distinguish
`None` (personal inheritance) from an empty dict, and add an end-to-end negative
test with an empty sanitized environment. Do not encode the leak as a passing
test.

## Method and verification

Three new behavior tests cover restore stderr, narrower-role cache refusal after
an exchange failure, and failed atomic replacement under umask 000. Test
fixtures restore mocks and umask and never access real state. The audit-only
write set forbids a production behavior change, so a conventional failing-first
runtime fix cycle is inapplicable. As a sensitivity check, substituting the
prior scrub and removing the read-only role selection made the corresponding
new tests fail; the actual current implementation passes. Defects are
reproduced separately, not blessed as passing behavior.

Verification:

- `python3 -m unittest tests.test_security_credentials_audit_2244`: passed, 3 tests.
- `python3 -m mahler.repo_guard`: passed.
- `python3 -m unittest discover -s tests`: passed, 5,111 tests, 2 skipped.
- `python3 -m unittest discover -s "$PWD/tests"`: passed, 5,111 tests, 2 skipped.
- `python3 tests/run_random.py`: passed, 5,111 tests, 2 skipped;
  seed `1476592904`.
- `python3 -X dev tests/run_strict.py`: passed, 5,111 tests, 2 skipped,
  plus 5 runner-gate tests.
- `/bin/sh scripts/verify_sdk_runner.sh`: passed.

## Supplementary verification for #2272

On 2026-12-20, using Python 3.15.3 and the current gate implementation:

- `python3 -m mahler.consolidation_gate --base 9ff52887~1 --head 9ff52887`:
  passed (exit 0); checks the #2257 merge against its first parent.
- `python3 -m unittest tests.test_security_credentials_audit_2244`: passed
  as part of a combined run of the three focused suites (13 tests).

Additional current-branch checks on 2026-12-20 (baseline `6099a842`,
with only this supplementary documentation edited during the runs):

- `python3 -m mahler.consolidation_gate --base origin/main --head HEAD`:
  passed at `88f4d2f` and repeated against the final committed report.
- `python3 -m mahler.repo_guard`: passed.
- `python3 -m unittest discover -s tests`: passed, 5,145 tests, 2 skipped.
- `python3 -m unittest discover -s "$PWD/tests"`: passed, 5,145 tests, 2 skipped.
- `python3 tests/run_random.py`: passed, 5,145 tests, 2 skipped;
  seed `20666104`.
- `python3 -X dev tests/run_strict.py`: passed, 5,145 tests, 2 skipped,
  plus 5 runner-gate tests.
- `/bin/sh scripts/verify_sdk_runner.sh`: passed.
