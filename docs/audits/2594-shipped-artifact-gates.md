# Shipped-artifact gate coverage — #2594

Audited source commit: `f3b66bfa8d3bb053e4496f39e8471f58fd9cdc75`.
Audit date: 2027-01-01. Scope: [#2594](https://github.com/mkny13/mahler/issues/2594).
This is a source-backed audit, not evidence that the live installation is current.
Only this report changes. No install, release, publish, `launchctl`, live smoke,
paid SDK query, or desktop journey was run.

## Verify and release contract

**Effective operator `verify`: unknown.** The admitted run did not supply an
effective operator command. No operator configuration was read. The
repository contract is separate:

- [.mahler/project.toml](../../.mahler/project.toml): `fast =
  "python3 -m unittest discover -s tests"`; `full = "python3 -m unittest
  discover -s tests -v && /bin/sh scripts/verify_sdk_runner.sh"`.
- [AGENTS.md](../../AGENTS.md) lists seven repository checks:
  `python3 -m mahler.repo_guard`;
  `python3 -m mahler.consolidation_gate --base <base> --head <head>`;
  `python3 -m unittest discover -s tests`;
  `python3 -m unittest discover -s "$PWD/tests"`;
  `python3 tests/run_random.py`;
  `python3 -X dev tests/run_strict.py`;
  `/bin/sh scripts/verify_sdk_runner.sh`.
  The consolidation gate compares committed trees; its refs are selected for
  the actual run.

**PR CI** is [.github/workflows/ci.yml](../../.github/workflows/ci.yml). It
triggers on `pull_request`, `merge_group`, and `push` to `main`; it has no path
filters, PR branch filters, release/tag trigger, matrix, or reusable workflow.
The `checks`, `unittest`, `self-update-gate`, `random`, `strict`, and aggregate
`test` jobs all use `ubuntu-latest`. There are no job/step conditions except
`test`'s `if: always()`, which fails unless each preceding job succeeded.
The commands are `python -m mahler.repo_guard`,
`python -m mahler.consolidation_gate --base "$BASE_SHA" --head "$HEAD_SHA"`,
`/bin/sh scripts/verify_sdk_runner.sh`, `google-chrome --version`,
`python -m unittest discover -s tests -v`,
`python3 -m unittest discover -s "$PWD/tests"`,
`python tests/run_random.py`, and `python -X dev tests/run_strict.py`.
The workflow's consolidation step substitutes the empty-tree hash when its
event base is all zeroes. The tests are the artifact checks; the repository
guard and consolidation gate do not compile or install shipped executables.

**Release** is `merge to main` in [.mahler/project.toml](../../.mahler/project.toml);
there is no separate release workflow. The self-updater
[launcher/mahler-launcher](../../launcher/mahler-launcher) checks CI, checks out
`origin/main`, and runs `python3 -m unittest discover -s "$APP/tests"` before
accepting the candidate. A successful candidate is first ticked with
`"$APP/bin/mahler" tick`. This is post-merge deployment validation, not a PR
check. On the Mac mini its unittest run includes the Darwin-only launcher tests
(when `clang` and `codesign` are available), which compile and sign into
temporary directories after merge; it does not rebuild the installed binaries.
Initial/manual installation runs [launcher/install.sh](../../launcher/install.sh);
it is distinct from the self-update gate. No install or release command was run
for this audit.

**PR CI platform evidence.** The issue's sorting notes record that in PR CI run
53166278378 the `SpawnLauncherTests` cases skipped and
`tests/test_launcher_wrapper.py` passed; this audit could not read the run log
itself. GitHub's
[Ubuntu 24.04 image manifest](https://github.com/actions/runner-images/blob/main/images/ubuntu/Ubuntu2404-Readme.md)
lists Clang, Node 22 and Google Chrome, so statements below that a tool-gated
test runs on `ubuntu-latest` rest on that manifest, not on a run log.

## Inventory and exclusions

The finite inventory uses tracked files in `bin/`, `launcher/`, `scripts/`,
`sdk_runner/`, `examples/`, `.claude/skills/`, `.github/`, `.mahler/`,
`config.example.toml`, and the install/release text in `README.md`,
`ARCHITECTURE.md`, `docs/by-hand.md`, and DESIGN D11, D17, D20 and D41.
Each independent shipped or operator-invocable target is one table row below.
The launcher service binaries are listed separately from their shared C source.

- `bin/mahler` is the installed source-tree CLI. Its `serve` command serves the
  standard-library console assets in `mahler/console/`; there is no separate
  frontend build or bundle. The installed `~/.local/bin/mahler` symlink points
  at this same entry point.
- `launcher/mahler-launcher`, `launcher/install.sh`, the five compiled launcher
  binaries and the three launchd templates are separate targets because they
  have distinct execution, compile, install, or scheduling behavior.
- `sdk_runner/pyproject.toml` and `sdk_runner/mahler_sdk_run.py` form one
  `mahler-sdk-runner` distribution and generated `mahler-sdk-run` command.
  `scripts/verify_sdk_runner.sh` is its build/install check, not another
  shipped runtime target.
- Both README-installed skills are targets; each row distinguishes its
  implementation from its documented `curl | tar` installation command.
- `scripts/bench_console.py` is included as a separately invocable benchmark.
  The console journey and Groundwork screenshot example are included as
  runnable examples.

Excluded tracked sources and reasons:

- `.github/dependabot.yml` schedules dependency update PRs; it does not build,
  install, or release an artifact.
- `.mahler/project.toml` is the verify/release contract and
  `.mahler/secret-reviews.json` is review bookkeeping; neither is an installed
  executable or artifact.
- `.claude/skills/verify/SKILL.md` is an internal agent procedure. README has
  no install instruction for it, and it is not a user-installed skill target.
- `sdk_runner/README.md` is package description text consumed by the package
  build and is covered as metadata in the SDK row, not a separate target.
  `sdk_runner/FINDINGS.md`, `sdk_runner/bootstrap/918-task.md`,
  `sdk_runner/bootstrap/run-918.sh`, and `sdk_runner/bootstrap/trial-918.py`
  are historical paid-trial material, not selected by the package manifest or
  current install instructions. `sdk_runner/wire_capture_server.py` is a
  local experiment helper documented only in the historical findings, not
  installed or deployed.
- `README.md`, `ARCHITECTURE.md`, `docs/by-hand.md`, and DESIGN D11/D17/D20/D41
  are inventory/evidence sources, not independently installed executables.
  External CLIs and launchd are prerequisites/services, not artifacts Mahler
  builds.

## Artifacts × gates

`Effective verify` is unknown for every target. The `verify` cells report only
the repository checks and distinguish the local Mac test behavior from
`ubuntu-latest` PR CI. An **uncovered** sub-boundary has a gap ID and draft in
the remediation register. `not applicable` means no distinct release job or
runtime install step exists for that target; it is not a claim that the
behavior was run.

| Artifact/target | verify | PR CI | release-only |
| --- | --- | --- | --- |
| `bin/mahler` and console assets served from `mahler/console/` | Effective operator command unknown. Repository `python3 -m unittest discover -s tests` exercises the real wrapper from another cwd in [tests/test_cli_entrypoint.py](../../tests/test_cli_entrypoint.py), console/serve behavior and assets in [tests/test_console.py](../../tests/test_console.py) and [tests/test_serve.py](../../tests/test_serve.py), and the generated hook scripts in [tests/test_hooks.py](../../tests/test_hooks.py). | `.github/workflows/ci.yml`: `python -m unittest discover -s tests -v`, plus the random and strict runners, discover those same tests on `ubuntu-latest`. Node-backed cases in `test_console.py` and `test_serve.py` skip without `node`, and POSIX-gated cases skip off POSIX; both conditions are met, so they run on `ubuntu-latest`. Chrome startup cases also run there but can skip after two failed starts, which leaves a green job without that browser coverage. No separately built app target exists. | Post-merge `python3 -m unittest discover -s "$APP/tests"` and then `"$APP/bin/mahler" tick` in `launcher/mahler-launcher`; the initial CLI symlink is made by `launcher/install.sh`. Deployment/runtime, not a separate release test. |
| `launcher/mahler-launcher` | Repository `python3 -m unittest discover -s tests` discovers [tests/test_launcher.py](../../tests/test_launcher.py), which executes `/bin/sh launcher/mahler-launcher` against temporary Git repos and stub commands. | `.github/workflows/ci.yml`: `python -m unittest discover -s tests -v` (also self-update, random and strict jobs) on Ubuntu exercises that same shell fixture test. | `cp "$SRC/launcher/mahler-launcher" "$M/bin/mahler-launcher"` and `chmod +x` in `launcher/install.sh`; the installed `local.mahler.plist` invokes `/bin/sh __HOME__/.mahler/bin/mahler-launcher`. Real manual installation is not a PR gate. |
| `launcher/install.sh` | Repository `python3 -m unittest discover -s tests` runs `/bin/sh launcher/install.sh` against a local origin and temporary HOME in [tests/test_launcher_install.py](../../tests/test_launcher_install.py). Its wrapper/service compile-and-sign cases skip unless Darwin, `clang`, and `codesign` are present; on this Mac they are selected by the same suite. | `.github/workflows/ci.yml`: `python -m unittest discover -s tests -v` runs the fixture install cases on Ubuntu. **Uncovered G1:** the build/sign cases in `test_launcher_install.py` do not run on `ubuntu-latest` because it is not Darwin. | README's `launcher/install.sh` is the first real install and is not a separate release job. The script builds binaries on Darwin and renders all three plists, but does not start them. |
| Compiled `mahler-launch` (`launcher/mahler-launch.c`) | Repository `python3 -m unittest discover -s tests` compiles and runs it with `clang` in [tests/test_launcher_wrapper.py](../../tests/test_launcher_wrapper.py); the installer build/sign assertion is in [tests/test_launcher_install.py](../../tests/test_launcher_install.py) and is Darwin/clang/codesign-gated. | `.github/workflows/ci.yml`: `python -m unittest discover -s tests -v` compiles and runs the wrapper; `tests/test_launcher_wrapper.py` has `skipUnless(clang)` and does run on `ubuntu-latest` (passed in run 53166278378). **Uncovered G1:** the Darwin-gated signing test does not run on `ubuntu-latest`. | `clang -O2 -Wall -Werror ... launcher/mahler-launch.c` and `codesign --force --sign - --identifier local.mahler.launch` in `launcher/install.sh` are the first install-time signed build. No separate release compile. |
| Compiled `mahler-run`, `mahler-serve`, `mahler-poll`, `mahler-gateway` (`launcher/mahler-spawn.c`, four `SERVICE_ID`s) | Repository `python3 -m unittest discover -s tests` on this Mac runs the Darwin-only `SpawnLauncherTests` in [tests/test_launcher_responsibility.py](../../tests/test_launcher_responsibility.py), which builds `mahler-run`, and Darwin-only `test_service_launchers_built_signed_and_rebuilt_only_on_change` in `tests/test_launcher_install.py`, which builds/signs all four. | **Uncovered G1.** `SpawnLauncherTests` has `skipUnless(sys.platform == "darwin" and clang)`; the installer build/sign test has the same Darwin requirement plus `codesign`. Both skip on this workflow's `ubuntu-latest`, so PR CI compiles none of these four binaries. | **First built after merge:** `python3 -m unittest discover -s "$APP/tests"` in `launcher/mahler-launcher` builds them in temporary fixtures on the Mac mini. The installed binaries are built only by the four `clang ... -DSERVICE_ID=... launcher/mahler-spawn.c` commands and ad-hoc `codesign` in a manual `launcher/install.sh` run. |
| `launcher/local.mahler.plist` | Repository `python3 -m unittest discover -s tests` runs the template render/parse/contract checks in [tests/test_launchd_templates.py](../../tests/test_launchd_templates.py) and install rendering in `tests/test_launcher_install.py`. | `.github/workflows/ci.yml`: unittest discovery runs both tests on Ubuntu; plist parsing does not require launchd. | `launcher/install.sh` substitutes `__HOME__`; README documents `launchctl bootstrap ... local.mahler.plist`. Neither the installer nor CI loads the job with launchd. |
| `launcher/local.mahler.serve.plist` | Repository `python3 -m unittest discover -s tests` renders/parses/asserts the `serve --port 8787` contract in `tests/test_launchd_templates.py`; install output is checked by `tests/test_launcher_install.py`. | `.github/workflows/ci.yml`: unittest discovery runs both platform-independent tests on Ubuntu. | `launcher/install.sh` renders it and README documents the manual `launchctl bootstrap`; the installer deliberately does not start it. No automated launchd load. |
| `launcher/local.mahler.trello-poll.plist` | Repository `python3 -m unittest discover -s tests` renders/parses/asserts `mahler-poll -- ... trello-poll` and the 15-second interval in `tests/test_launchd_templates.py`; `tests/test_launcher_install.py` checks installed output. | `.github/workflows/ci.yml`: unittest discovery executes both tests on Ubuntu; no macOS skip applies to the plist contract. | `launcher/install.sh` renders it and README documents poll bootstrap. No launchd load or polling command is run by CI or the installer. |
| `mahler-sdk-runner` distribution and `mahler-sdk-run` | Repository full contract runs `/bin/sh scripts/verify_sdk_runner.sh` after unittest discovery. The script wheels `sdk_runner/`, installs the wheel with `pip install --no-deps`, checks metadata and installed entry point, imports it and runs `mahler-sdk-run --help`. Source adapter tests use a fake SDK in [tests/test_discuss_credits.py](../../tests/test_discuss_credits.py). **Uncovered G2:** the declared `claude-agent-sdk>=0.2.165` dependency is not installed/imported by the packaging check or exercised by a real SDK query (none was run). | `.github/workflows/ci.yml`: `/bin/sh scripts/verify_sdk_runner.sh` in `checks` exercises wheel/entry-point packaging on Ubuntu; unittest tests fake the SDK. The wheel install explicitly uses `--no-deps`, so the runtime SDK dependency is uncovered (**G2**). | README documents separate optional SDK installation; DESIGN D41 records `uv tool install ./sdk_runner`. No recurring release workflow installs it. The real SDK/query path was not run. |
| `bin/purge-calendar-profile-history` | Repository `python3 -m unittest discover -s tests` executes the real tool against synthetic repositories in [tests/test_purge_calendar_profile_history.py](../../tests/test_purge_calendar_profile_history.py); the git-filter-repo dependency is shimmed. | `.github/workflows/ci.yml`: unittest discovery runs the same synthetic subprocess coverage on Ubuntu. | **Not applicable:** an incident-only operator utility, not a release job; `--push` requires explicit confirmation. No destructive run was performed. |
| `scripts/post_merge_smoke.py` | Repository `python3 -m unittest discover -s tests` runs the script via `runpy` with mocked HTTPS in [tests/test_post_merge_smoke.py](../../tests/test_post_merge_smoke.py); no live URL is contacted. | `.github/workflows/ci.yml`: unittest discovery exercises the same mocked contract on Ubuntu. No workflow calls the live smoke command. | **Not applicable to a Mahler release gate:** the script requires an externally supplied HTTPS artifact URL, but the inspected install/release documentation and `.mahler/project.toml` define no artifact URL or release invocation; no separate release workflow exists and no live smoke was run. |
| `scripts/bench_console.py` | **Uncovered G4.** None of the seven repository checks invokes this standalone CLI or tests its synthetic benchmark output. | **Uncovered G4.** `.github/workflows/ci.yml` has no `python3 scripts/bench_console.py --synthetic` step and no test references the script. | **Not applicable:** no release or install step invokes this developer/operator benchmark. |
| `examples/console_journey/` | Repository `python3 -m unittest discover -s tests` runs isolated seed/server fixtures in [tests/test_console_journey.py](../../tests/test_console_journey.py). The Node syntax test runs only if Node is present. The real-browser test is opt-in via `MAHLER_CONSOLE_JOURNEY_CHROME`; that variable is not set by the repository verify contract. **Uncovered G5:** end-to-end journey is not run by default. | `.github/workflows/ci.yml` unittest discovery runs seed tests on Ubuntu, and `checks` runs `google-chrome --version`, but does not set `MAHLER_CONSOLE_JOURNEY_CHROME`. `JourneyBrowserTests` therefore skips on `ubuntu-latest`; actual browser journey is **uncovered G5**. The Node syntax test (`skipUnless(node)`) does run there. | **Not applicable:** example/manual smoke, not a release workflow. `examples/console_journey/run.sh` documents the desktop-gated manual invocation; it was not run. |
| `examples/screenshots/groundwork.cjs` | Repository `python3 -m unittest discover -s tests` runs the script under Node with a fake project-local Playwright adapter in [tests/test_screenshot_example.py](../../tests/test_screenshot_example.py). The separate real-browser test skips unless `MAHLER_SCREENSHOT_SMOKE_CWD` is set; no Groundwork checkout is part of this repo verify contract. | `.github/workflows/ci.yml` unittest discovery runs the fake-adapter tests on Ubuntu; the real browser smoke skips because `MAHLER_SCREENSHOT_SMOKE_CWD` is not set. The fake-adapter tests have no Node skip, so they run on `ubuntu-latest` (a missing `node` would fail them). | **Not applicable:** this is a Groundwork-oriented example requiring that separate project as cwd, not a Mahler release artifact. No real-browser capture was run. |
| `config.example.toml` | Repository `python3 -m unittest discover -s tests` parses/validates it in [tests/test_config.py](../../tests/test_config.py) and `tests/test_onboarding_docs.py`; `tests/test_launcher_install.py` verifies the install copies it to isolated state. | `.github/workflows/ci.yml`: unittest discovery runs those tests on Ubuntu. | `launcher/install.sh` copies it only if no config exists; the copy is covered by the installer fixture. The live operator config was not read. No release-only check. |
| `file-mahler-issue` skill: `.claude/skills/file-mahler-issue/SKILL.md`, `.claude/skills/file-mahler-issue/scripts/file_mahler_issue.py`, README tar install | Repository `python3 -m unittest discover -s tests` loads the script and calls its `main` with stubs in [tests/test_file_mahler_issue.py](../../tests/test_file_mahler_issue.py). **Uncovered G3:** no test exercises the README `curl ... \| tar -xz -C ~/.claude/skills --strip-components=3 .../file-mahler-issue` installation command or verifies the installed skill directory. | `.github/workflows/ci.yml` unittest discovery exercises the script logic on Ubuntu. **Uncovered G3:** it does not execute the documented archive selection/extraction command. | **Not applicable:** README's documented command installs a skill on another machine; no release workflow installs it. |
| `mini-status` skill: `.claude/skills/mini-status/SKILL.md`, `mini-status.sh`, README tar install | Repository `python3 -m unittest discover -s tests` exercises summary formatting in [tests/test_cli_status.py](../../tests/test_cli_status.py), where `StatusSummaryTests` also runs `/bin/sh mini-status.sh` for the missing-host and unreachable-host (fake `ssh`) failures. The successful-`ssh` path is not run. **Uncovered G3:** the README tar install command is not run. | `.github/workflows/ci.yml` unittest discovery runs the same formatting and two script failure tests on `ubuntu-latest` (no skip conditions). **Uncovered G3:** the documented archive installation command is not executed. | **Not applicable:** README's tar pipeline installs this skill on another machine; no release workflow does so. |

The skill install commands differ only by the requested skill directory in
README's “Filing issues from a machine without the CLI” and “Operate Mahler”
sections; both use the same `--strip-components=3` archive layout. They need
separate target coverage despite sharing a proposed test harness.

## First compiled or exercised at install or release

Merging to `main` is the release, so these first happen after merge:

- **Compile:** `mahler-run`, `mahler-serve`, `mahler-poll`, `mahler-gateway`
  (self-update test gate on the Mac mini, then `launcher/install.sh`) (G1).
- **Code signing:** all five launcher binaries, on the same two paths (G1).
- **README archive installs:** `file-mahler-issue` and `mini-status` are first
  exercised when a user runs the command; no gate runs it (G3).
- **launchd load:** none of the three plists is loaded by any gate; loading is
  the manual `launchctl bootstrap` step. Their content is checked before merge.
- **SDK runtime dependency:** `claude-agent-sdk` is first resolved at a manual
  SDK install (G2).

## Earlier audit gaps

The five gaps from [the #1793 audit](1793-shipped-artifact-gates.md) are
covered by current source evidence:

- **#1794, real `bin/mahler` entry point:** `tests/test_cli_entrypoint.py`
  invokes the actual wrapper from an unrelated cwd and checks help, version,
  broken import, and executable permission.
- **#1795, installer:** `tests/test_launcher_install.py` runs the installer
  against an isolated local origin and temporary HOME.
- **#1796, daemon plist:** `tests/test_launchd_templates.py` renders/parses and
  checks the daemon template.
- **#1797, console plist:** the same test module checks the console command and
  template; the installer fixture checks its installed rendering.
- **#1798, SDK packaging:** `scripts/verify_sdk_runner.sh` builds and installs a
  disposable wheel and checks the generated command; it is in both the full
  repository verify contract and PR CI. The newly identified dependency-import
  gap is narrower and is tracked separately as G2.

The prior audit records #1795, #1796 and #1797 as fixed in commits
`6e4cd49`, `ed6410b` and `6249a92` respectively; the current test evidence
above confirms the behavior still exists. This audit did not query raw issue
comments.

## Deduplicated remediation register

Existing-issue lookup was attempted with `gh issue list` for launcher binary,
skill archive-install, and browser-journey terms; the run had no GitHub
authentication. The issue's sorting notes say earlier searches of open and
closed issues found no match for the spawn-binary or skill-install gaps, and
that #2317/#2089 and #2206/#2207 are closed implementation issues, not these
missing gates. The conductor filed one issue per gap from this run's drafts.

- **G1 — [#2598](https://github.com/mkny13/mahler/issues/2598): compile/sign launchers in macOS PR CI.** Artifacts:
  `mahler-run`, `mahler-serve`, `mahler-poll`, `mahler-gateway` (and the
  install-signed `mahler-launch`). Missing gate: PR CI has no macOS runner;
  `SpawnLauncherTests` and the build/sign installer tests skip on
  `ubuntu-latest`, so the service binaries are first compiled/signed after
  merge (self-update test gate, then manual install). Recommended change: add a macOS job
  to `.github/workflows/ci.yml` running
  `python3 -m unittest discover -s tests -p 'test_launcher*.py'`. Acceptance:
  PR CI reports the macOS launcher compile, behavior and signing tests as
  executed (not skipped) and verifies all five binaries; retain the Ubuntu
  suite. Evidence/report: `tests/test_launcher_responsibility.py`,
  `tests/test_launcher_install.py`, `tests/test_launcher_wrapper.py`,
  `launcher/install.sh`, and `docs/audits/2594-shipped-artifact-gates.md`.
- **G2 — [#2599](https://github.com/mkny13/mahler/issues/2599): exercise SDK runtime dependency.** Artifact:
  `mahler-sdk-runner` and its declared `claude-agent-sdk>=0.2.165`
  dependency. Missing gate: `scripts/verify_sdk_runner.sh` installs the wheel
  with `--no-deps`; unit tests fake the SDK. Recommended change: in the
  disposable packaging check, install the wheel with its declared dependency
  and run a non-paid `import claude_agent_sdk` check; do not issue a model
  query. Acceptance: repository full verify and PR CI fail if dependency
  resolution or import fails, while still making no inference/authenticated
  request. Evidence/report: `sdk_runner/pyproject.toml`,
  `scripts/verify_sdk_runner.sh`, `tests/test_discuss_credits.py`, and
  `docs/audits/2594-shipped-artifact-gates.md`.
- **G3 — [#2600](https://github.com/mkny13/mahler/issues/2600): test installed skills.** Artifacts: both README-installed
  skills. Missing gate: no test executes either README tar selection/extraction;
  `mini-status.sh` runs only its two failure paths, from the source tree.
  Recommended change: extend `tests/test_file_mahler_issue.py` and
  `tests/test_cli_status.py` to exercise the two archive paths and
  `--strip-components=3` against a local fixture archive; launch the installed
  file-issue script with a safe help/fixture invocation and run mini-status
  against a fake `ssh`. Acceptance: both documented skill paths produce the
  expected installed files and the installed scripts execute without network
  access or real credentials. Evidence/report: `README.md`,
  `.claude/skills/file-mahler-issue/SKILL.md`,
  `.claude/skills/mini-status/SKILL.md`, `tests/test_file_mahler_issue.py`,
  `tests/test_cli_status.py`, and `docs/audits/2594-shipped-artifact-gates.md`.
- **G4 — [#2601](https://github.com/mkny13/mahler/issues/2601): gate the console benchmark CLI.** Artifact:
  `scripts/bench_console.py`. Missing gate: none of the repository verify
  commands or PR workflow invokes it. Recommended change: add
  `python3 scripts/bench_console.py --synthetic` to the full verify contract
  and `.github/workflows/ci.yml`. Acceptance: both commands execute the
  synthetic benchmark and fail on a nonzero result. Evidence/report:
  `scripts/bench_console.py`, `.mahler/project.toml`,
  `.github/workflows/ci.yml`, and
  `docs/audits/2594-shipped-artifact-gates.md`.
- **G5 — [#2602](https://github.com/mkny13/mahler/issues/2602): run the seeded browser journey in PR CI.** Artifact:
  `examples/console_journey/`. Missing gate: CI checks Chrome availability but
  leaves `MAHLER_CONSOLE_JOURNEY_CHROME` unset, so the test that runs
  `examples/console_journey/run.sh` skips. Recommended change: add a CI step
  on `ubuntu-latest` with that opt-in set and run
  `python3 -m unittest tests.test_console_journey.JourneyBrowserTests`.
  Acceptance: the actual headless journey passes on PR CI, including its
  seeded fixture and browser completion; no desktop-driving or production
  state is used. Evidence/report: `.github/workflows/ci.yml`,
  `tests/test_console_journey.py`, `examples/console_journey/run.sh`, and
  `docs/audits/2594-shipped-artifact-gates.md`.

## Operator verify proposal (owner decision; not applied)

No exact replacement is proposed because the effective operator command was
not supplied. Changing the operator's `verify` remains an owner decision. The
repository full contract already adds the SDK package gate; the gaps above
should be resolved through their repository issues, not by silently changing
operator configuration.

## Validation record

The report was checked for one row per listed target, four non-empty cells per
row, existing repository paths, a gap ID on every `uncovered` cell, and an issue
link for every gap ID. Repository verification results are reported with the
run. No tracked tests or production behavior were changed.
