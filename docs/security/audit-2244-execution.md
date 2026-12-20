# Execution and permission boundary audit (#2247, part of #2244)

Audited source: **9ff528875a0b113b8406e6d9e570cf7ab15cbcf5**, 2026-12-19.
This is a finite source and mocked-boundary audit, not a vulnerability-free or
sandbox claim. No live agent CLI, desktop, external account, real credential,
or persistent Mahler state was used. Line references refer to that source SHA.
`config.PLATFORM_KINDS` (`mahler/config.py:45`) is the authoritative set;
`platforms.argv_for` handles all nine, while resume support differs below.

## Delta from #1631

The earlier audit examined SHA `48f30e7e534214c00017bc8a88660a13373713b3`.
Since then, notable execution changes include role-scoped GitHub permissions
(#2241), true-session resume validation (#2228), new file-path denial rendering
(#2205), Kilo login probing, clone preflight, and process ownership/cleanup.
The branch deletion delimiter gap and unverified CLI option semantics remain.
The new tests exercise dependency-vetting head rejection, build setup separation,
blank resume refusal, and console marker refusal rather than duplicating the
earlier audit's probes. Tests and this report do not change production behavior.

## Six boundaries

| Boundary | Classification | Evidence and limits |
| --- | --- | --- |
| Git/gh operands vs leading options | **coverage gap** | `runner.git:220`, `gh._gh:105`, `gh._git:155` are generic argv wrappers, not validators. Generated branches use `mahler/<number>-<slug>` (`runner.py:353,491`); refs are commonly prefixed and `GH.dependency_files:1384` and `base_in_head:1355` require 40 hex head characters. The new dependency test refuses `--upload-pack=probe` before any Git call. `remove_worktree:1860` passes a stored branch after `branch -D` without `--`; Git-origin/generated branch constraints reduce exposure, but arbitrary wrapper operands and downstream CLI parsing are not generally proved safe. Add command-specific validation or terminators in a separately scoped fix. List argv only avoids shell parsing. |
| Prompt, session and worktree metacharacters | **coverage gap** | `spawn:561-616` uses `shlex.join`, quotes redirects, and passes cwd separately; the earlier audit lexes all nine adapters' mocked shell strings. New test checks rendered issue text stays in prompt data, not setup code. `resume_session:992-1030` binds source project/item/role/account and accepts only explicit alphanumeric/underscore/hyphen IDs; `resume_argv_for:849` refuses blank Claude/Codex IDs. Direct adapter calls can still place leading-option prompts or IDs in positional/flag-value slots; installed parser behavior is unverified. Do not equate shell quoting with option safety. |
| Trusted setup/verify vs admitted issue text | **accepted limitation** | `launch:1057-1106` inserts configured `pol['setup']` as intentional shell code only for builds; prompt is separately written and supplied to an adapter. `finalize.py:2170-2186` selects configured verify; `runner.py:1891-1948` deliberately executes it with a shell. Repository configuration and worktree code must be trusted for execution; neither shell invocation sanitizes arbitrary issue text nor isolates inherited environment/identity. New launch test uses a metacharacter payload and mocked spawn. |
| Lease and pre-push fencing | **accepted limitation** | `fence_hooks:403-424` writes a quoted pre-push lease check before chaining original executable hooks; `run_env:873,970-978` supplies the hook path and epoch. Earlier mocked hook test and `tests/test_hooks.py` cover cooperative refusal. Local hooks/environment can be bypassed (`--no-verify` or altered config); conductor catch-up/push deliberately does so. Scoped credentials and remote branch protection are separate defenses; deployed remote enforcement was not probed. |
| Console write and discussion authorization | **accepted limitation** | `serve.py:339-414,473-481` gates peer IP, marker, content type, optional Origin netloc and body length before action dispatch; the new test proves a missing marker refuses before body read or action. `discuss_tools.py:59-100,138-165` rechecks worker/session and project, tool names/types and admission; previous tests cover cross-project and unauthorized tool calls. Loopback/Tailnet peers can supply the marker and omit Origin; this is a network/local trust boundary, not per-user authentication. Origin comparison is netloc-only. Proxy topology and remote clients were not tested. |
| Deny/permission rendering across nine kinds | **coverage gap** | `platforms.py:205-240,310-398,608-880` emits command-prefix and path rules only where adapters implement them; see matrix. Prefixes and CLI flags catch selected accidents, not arbitrary shell syntax, alternate tools, symlinks or containment. Runtime CLI enforcement and precedence were not requalified; D12 explicitly accepts prefix gaps. |

No newly confirmed exploitable defect is asserted. The option positions above
are evidence of a gap, not proof that a particular installed parser accepts
them as options or that an untrusted issue controls a reachable dangerous value.

Two important accepted risks deserve explicit follow-up, not a claim that the
current policy provides confinement:

1. The unrestricted-approval adapters listed below may execute agent-selected
   commands with the run's identity and filesystem access. A mocked
   `platforms.argv_for` call for each kind exposes the relevant flags without
   launching a CLI; this establishes emitted configuration, not actual CLI
   enforcement or a demonstrated exploit. Malicious worktree instructions can
   therefore have broad effects if followed. A separate policy decision could
   introduce a real OS-level sandbox or enforceable execution gate; neither a
   prefix deny nor the local hook alone is equivalent.
2. The new mocked `test_verify_executes_configured_shell_with_inherited_environment`
   captures `shell=True`, the worktree cwd and the absence of an environment
   override; the generated supervisor also inherits its parent's environment.
   Agent-authored tests can access whatever the verifier's identity can access,
   potentially including conductor credentials. A bounded follow-up is to
   evaluate a dedicated unprivileged verifier identity, minimal environment and
   filesystem/network isolation while retaining explicitly trusted shell setup.

## Nine configured platform kinds

Verdicts describe Mahler's emitted arguments, not proven installed-CLI
enforcement. All fresh builders support the configured kind; unsupported
resume dispatch raises `ValueError`. Path-rule details are also documented in
`docs/security/file-blocking-coverage.md`.

| Kind | Launch and resume | Deny / permission mechanism | Classification |
| --- | --- | --- | --- |
| agent-sdk | Prompt file; resume unsupported | Claude-style Bash and Read/Edit `--disallowed-tool` rules | **coverage gap**: SDK consumption and CLI enforcement not exercised |
| agy | `-p`; resume unsupported | skip permissions, no emitted deny | **accepted limitation** |
| claude | `-p`; explicit `--resume` ID | bypass permissions plus Bash and Read/Edit `--disallowedTools` | **coverage gap**: rule enforcement not exercised |
| cline | positional prompt; resume builder falls back to fresh run, not continuation | auto-approve, no emitted deny | **accepted limitation** |
| codex | `exec`; `exec resume` explicit ID | bypass approvals and sandbox; no emitted deny | **accepted limitation**; external execpolicy effect unknown |
| copilot | `-p`; resume unsupported | allow all tools/paths/URLs plus shell prefix and partial concrete write `--deny-tool` rules; no read/wildcard deny | **coverage gap**: enforcement/precedence not exercised |
| kilo | `run`; resume adapter supports `--session`, but `runner.resume_session` rejects Kilo because state is disposable | auto mode, no emitted deny | **accepted limitation** |
| kiro | `chat` positional prompt; resume unsupported | trust-tools read/write/glob/grep allowlist, no path-scoped deny | **coverage gap**: CLI enforcement and indirect effects unknown |
| vibe | `--prompt`; `--resume` if ID present, otherwise fresh fallback | trust and auto-approve; no command/path deny; max-price is spend policy | **accepted limitation** |

`supports_resume:844` names Claude, Codex, Kilo and Vibe; the actual runner
adds source and storage checks, including explicit Kilo refusal. Cline's
adapter-level fallback is not true continuation. Direct adapter behavior is
not proof that an arbitrary resumed session is authorized.

## Complete direct subprocess and intentional-shell inventory

Locations below are all direct call sites in the five named modules, including
the call embedded in generated Python. List wrappers are expanded by command
family and operand provenance below; calls outside the five modules are not
claimed as inventoried.

| Site | Operation and operand provenance |
| --- | --- |
| `runner.py:82` `clone_preflight.command` | `git config --file` on configured primary clone metadata; fixed get/unset keys, sanitized discovery environment. |
| `runner.py:236` `git` | Generic `git -C <configured repo/worktree> *args`; no generic option validation. Families include prepare/worktree add with generated or recorded branch and configured base, fetch and catch-up, snapshot/status, worktree cleanup, and Git-produced object IDs. `slug:353` constrains new title-derived branch suffixes. |
| `runner.py:359,371` `remote_has`, `start_ref` | `rev-parse` with `refs/remotes/origin/` prefix and ancestry with `origin/` prefixes; refs from recorded run/item state. |
| `runner.py:616` `spawn` | `/bin/sh -c` intentional wrapper; shell-quoted adapter argv, redirection paths; prefix may include trusted setup and fixed tracker gate. |
| `runner.py:635` `spawn` tracker | Python `-c` constant source, numeric run ID/PID and ownership/ready paths as separate args; no issue text interpolated into source. |
| `runner.py:1313` `_marker_holders` | `/usr/sbin/lsof -Fpn --` plus batched managed marker paths, bounded timeout. |
| `runner.py:1429,1527` `_ps_process_listing`, `_darwin_exe_listing` | Fixed `ps` arguments, optional fixed `-E`, minimal environment; process metadata can be sensitive. |
| `runner.py:1897` `verify_in_worktree` | `shell=True` on trusted configured verify string, in worktree, inherited identity/environment. |
| `runner.py:1930` generated supervisor | `subprocess.call(command, shell=True, timeout=...)`; command arrives separately in supervisor argv and is intentionally interpreted as shell code. |
| `runner.py:1945` `start_verify_in_worktree` | Python `-c` constant supervisor, verify string, timeout and status path as argv; output and cwd separately passed. |
| `platforms.py:414,437,453,500` | Cline, Kilo, Copilot login and Cline model probes: fixed benign prompt, configured model/provider as flag values, temporary cwd where applicable, supplied environment. |
| `platforms.py:910,933` | Claude OAuth/status keychain calls: `security find-generic-password -s <configured service> -w`; these were not executed. |
| `platforms.py:1240` | Codex `app-server` fixed argv; requests sent over stdin as JSON. |
| `platforms.py:1430,1523,1573,1597,1671` | Claude, agy, GitHub login/billing and Kiro probes: fixed commands/prompts, API login embedded after `/users/`, supplied environment; no probes run here. |
| `gh.py:107,162` `_gh`, `_git` | Generic `gh *args` and `git -C path *args` wrappers with timeouts and error redaction. Issue/PR identifiers and labels come from caller/server state; repo and identity from config; titles use option values and bodies frequently stdin. Other families include API endpoints, releases, PRs and workflow reads/writes. No generic option validation. |
| `gh.py:183` `_git_blob_bytes` | `git cat-file blob <revision:path>` for dependency snapshots; revision is validated head or Git-produced target, name from `ls-tree`. |
| `gh.py:970` `push_branch` | `ls-remote origin refs/heads/<branch>` with qualified recorded branch, conductor identity; related force push is through `_git`. |
| `gh.py:1374` `base_in_head` | `merge-base --is-ancestor <Git-produced tip> <validated 40-hex head>`, explicit success/error classification. |
| `discuss_tools.py:171` `_git` | Fixed tracked-tree `ls-tree` and blob-OID `cat-file` families only; caller-supplied filename is resolved via Git output, never passed as a Git option. |
| `serve.py` | No direct subprocess or intentional shell sink. Actions downstream are outside this inventory. |

Additional shell-producing paths: `runner.fence_hooks:403-424` writes shell hook
programs, quoting configured executable/hook paths and forwarding `\"$@\"`;
`fetch_origin:269-293` configures the fixed Git-executed
`!gh auth git-credential` helper on a specific SSH fallback. `launch:1101-1106`
constructs the trusted setup shell prefix. These are intentional, not evidence
that issue content is safe to interpolate into a shell.

## Evidence

`tests/test_security_execution_audit_2244.py` adds five mocked observable probes.
For failing-first sensitivity, the dependency test was run with an in-memory
replacement of `GH.dependency_files` that forwards the option-like head to its
mocked Git wrapper without validation: it failed; restored production behavior
passed. No shell, Git, CLI or destructive command was executed by these probes.
The earlier `tests/test_security_execution_audit.py` remains unchanged.

Verification on 2026-12-19, at report/test commit
`5492e8d0621872c3ae4b86dcc7c49c10c6480fc1` (Python 3.15.3):

| Command | Outcome |
| --- | --- |
| `python3 -m unittest tests.test_security_execution_audit_2244` | Pass: 5 tests |
| `python3 -m mahler.repo_guard` | Pass |
| `python3 -m unittest discover -s tests` | Pass: 5116 tests, 2 skipped |
| `python3 -m unittest discover -s "$PWD/tests"` | Pass: 5116 tests, 2 skipped |
| `python3 tests/run_random.py` | Pass: 5116 tests, 2 skipped; random order seed: 1040272420 |
| `python3 -X dev tests/run_strict.py` | Pass: 5116 tests, 2 skipped; 5 additional tests passed |
| `/bin/sh scripts/verify_sdk_runner.sh` | Pass: SDK runner packaging verified |

## Supplementary verification for #2272

On 2026-12-20, using Python 3.15.3 and the current gate implementation:

| Command | Outcome |
| --- | --- |
| `python3 -m mahler.consolidation_gate --base 1f892300~1 --head 1f892300` | Pass (exit 0); checks the #2258 merge against its first parent. |
| `python3 -m unittest tests.test_security_execution_audit_2244` | Pass, in a combined run of the three focused suites (13 tests). |

Additional current-branch checks on 2026-12-20 (baseline `6099a842`,
with only this supplementary documentation edited during the runs):

| Command | Outcome |
| --- | --- |
| `python3 -m mahler.consolidation_gate --base origin/main --head HEAD` | Pass at `88f4d2f`, repeated against the final committed report. |
| `python3 -m mahler.repo_guard` | Pass. |
| `python3 -m unittest discover -s tests` | Pass, 5,145 tests, 2 skipped. |
| `python3 -m unittest discover -s "$PWD/tests"` | Pass, 5,145 tests, 2 skipped. |
| `python3 tests/run_random.py` | Pass, 5,145 tests, 2 skipped; seed `20666104`. |
| `python3 -X dev tests/run_strict.py` | Pass, 5,145 tests, 2 skipped, plus 5 runner-gate tests. |
| `/bin/sh scripts/verify_sdk_runner.sh` | Pass. |
