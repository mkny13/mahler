# File-blocking coverage across platform kinds

`BLOCKED_PATHS` in `mahler/platforms.py` is one gitignore-style list (`~/.mahler/**`,
`~/.mahler/github-app-tokens/**`, `~/.ssh/**`, `**/.env`, `**/.env.*` minus
`.env.example`/`.env.sample`/`.env.template`). Projects add entries with
`blocked_paths = [...]` in `.mahler/project.toml`; they cannot remove defaults.
`blocked_paths()` renders `~/.mahler/**` as explicit siblings that leave out the run's own
worktree (and, for the Agent SDK, its run dir). Claude and the Agent SDK receive the
`.env.*` rule followed by gitignore negations for the three template names. Files created
in `~/.mahler` after launch are not covered by its explicit sibling expansion.

These are accident-catching rules, not containment (DESIGN D12): a shell command, a symlink
or an unsupported CLI bypasses them. Checked 2026-12-16.

| Kind | Status | Flag / rule | Evidence |
|---|---|---|---|
| `claude` | enforced | `--disallowedTools Read(<glob>) Edit(<glob>)` (`~/` home, `//abs` absolute) | Claude Code permissions docs, https://code.claude.com/docs/en/permissions (Read/Edit rules) |
| `agent-sdk` | enforced | `--disallowed-tool Read(<glob>)` / `Edit(<glob>)`, same syntax as `claude` | Same rules passed through the SDK runner (D41) |
| `copilot` | partial | `--deny-tool 'write(<path>)'` for concrete paths and `.env`; reads and wildcard paths are not deniable (`--allow-all-paths` is required) | `copilot help permissions`, 2026-12-16 (1.0.106-2): `write(path?)` is exact/trailing-component matching and glob support is unavailable |
| `codex` | unavailable | none; only `--sandbox` modes, and runs need `--dangerously-bypass-approvals-and-sandbox` | `codex exec --help`, 2026-12-15 |
| `agy` | unavailable | none | `agy --help`, 2026-12-15: no deny/ignore option |
| `cline` | unavailable | none | `cline --help`, 2026-12-15 |
| `kilo` | unavailable | none | `kilo run --help`, 2026-12-15 |
| `kiro` | partial at best | allow-list `--trust-tools=read,write,glob,grep`; no path scoping | `kiro-cli chat --help`, 2026-12-15 |
| `vibe` | unavailable | none | `vibe --help`, 2026-12-15 |

Unsupported kinds have unchanged argv (pinned in `tests/test_blocked_paths.py`). Copilot
renders only rules its installed CLI can enforce: concrete entries produced by the state
expansion, exact project additions, and `.env` via trailing-name matching. Its native rule
cannot express `.env.*`, directory globs, template-name negation, or read denial, so those
remain documented partial gaps rather than ineffective wildcard-shaped argv.
