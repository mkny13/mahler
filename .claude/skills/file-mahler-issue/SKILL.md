---
name: file-mahler-issue
description: File one correctly formed issue in a Mahler-managed project. Use when asked to file, log or open an issue or backlog item for a Mahler project, especially on a machine without the mahler CLI. Picks the repo, GitHub identity, labels and body format from Mahler's config.
---

# file-mahler-issue

Turn a request into exactly one issue, using `scripts/file_mahler_issue.py`
(Python 3.14+, standard library only). Never hand-run `gh issue create`.

## Steps

1. Identify the project name (a `[projects.<name>]` key in Mahler's `config.toml`).
   The script reads the config from `$MAHLER_CONFIG`, `--config`, `~/.mahler/config.toml`,
   or over SSH with `--ssh-host` / `$MAHLER_SSH_HOST`. When config is remote,
   the helper runs there using Python 3.14+, including access checks, filing and
   retry state. Credentials and account paths stay on that host; local state-file
   overrides do not apply. Do not guess repos or accounts.
2. Write the body to a temp file with these sections:

   ```
   ## Problem
   ...
   ## Done when
   - [ ] checkable outcome
   ## What is already known
   commits, files, related issues
   ```
   For an audit, name the deliverable (report file, one issue per finding).
3. Dry run: `python3 scripts/file_mahler_issue.py --project P --title "..." --body-file F --check-only`.
   It checks access with the project's identity, label existence, body format, and
   searches open and recently closed issues. Show any likely duplicates (exit 2) to the
   user and ask before using `--allow-duplicate`.
4. If the repo is public the script warns and blocks on credentials, private
   addresses/hosts, local paths, possible personal names, street addresses and
   contact details (exit 3). Remove them. The scan is conservative and cannot
   recognize every name or address: also review the entire text for identifying
   information before filing, including names outside Latin capitalization patterns.
   Use `--acknowledge-public` only after the user has reviewed the flagged text.
5. File: rerun without `--check-only`. It uses `mahler add` when the CLI is local (or
   reachable over SSH), else `gh issue create`, and prints the issue URL. Re-running
   after a partial failure returns the existing issue and creates no second one.

## Labels

- The project's scope label is added automatically when its config says
  `scope = "label"`: the script reads `scope` and `scope_label` from Mahler's
  config, so never add a project's scope label by hand.
- Every label is checked to exist on the repo first. `mahler:*` labels are refused.
- Leave size and type off, except `--label type:goal` (audits, multi-part or
  cross-platform work) and `--label size:m` (more than a one-file change).

## Failure

An unknown project, or an identity without access to the repo, stops with a clear
message and files nothing. Report it to the user rather than trying another account.
