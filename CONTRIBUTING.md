# Contributing

## What this repo is

`hermes-interlock` packages one working Hermes orchestration setup into four
composable plugins. Two rules shape almost every review comment:

1. **Zero core edits** — no patching `hermes-agent`. Extend it only through
   plugin hooks (`pre_tool_call`, `pre_verify`), `ctx.register_cli_command()`,
   `ctx.register_skill()`, the `HERMES_*` environment the gateway exports, the
   `hermes kanban` CLI, and board SQLite opened read-only (`mode=ro`,
   `PRAGMA query_only=ON`).
2. **Zero personal hardcode** — no absolute home paths, no private project or
   board names, no private preset names in logic. Host-specific values belong in
   `orchestration.json` or `<hermes_root>/<module>.yaml`.

Modules are independent: `role-guard` must work without `worktree-gate`, and a
module may not import another module's internals.

## Local setup

```bash
git clone https://github.com/snailsmial/hermes-interlock.git
cd hermes-interlock
python3 -m pip install --requirement .github/requirements-ci.txt  # pytest, ruff, PyYAML (pinned)
make check                                                       # lint + format check + tests
```

Python 3.11+ is required. CI covers Python 3.11, 3.12, 3.13 and 3.14 on
Ubuntu, 3.11 and 3.13 on macOS, and 3.13 on Windows. Runtime code is
stdlib-only except PyYAML: `role-guard`, `worktree-gate` and `batch-integrate`
declare PyYAML for shared YAML config; tests use `pytest` and PyYAML; nothing
else is allowed.

## Every day commands

| Command | What it does |
| --- | --- |
| `make test` | `pytest` over all four modules |
| `make lint` | `ruff check .` |
| `make fmt` | `ruff format .` (write) |
| `make check` | `lint` + `format --check` + `test` — run before every commit |
| `make validate` | `hermes plugins validate ./<module>` for all four modules |

`make validate` needs a `hermes` CLI on `PATH`; CI pins `hermes-agent@v0.23.6`
(the newest validated Hermes release) so the validator matches the API
generation the manifests declare. A scheduled workflow job validates against
the latest Hermes release, and pull requests run `pr-check`'s manifest lint so
a changed module must bump its `plugin.yaml` version.

## Branches, commits, pull requests

- Never commit to `main`. Branch: `feat/<slug>`, `fix/<slug>`, `chore/<slug>`,
  `docs/<slug>`.
- Commit subject: imperative, no trailing period, <= 72 chars
  (`fix(role-guard): reject unmapped worker profiles`).
- One logical change per PR. If a change touches a module's public contract
  (CLI flags, manifest keys, hook output), say so in the PR body.
- PR body must list: what changed, how it was verified (actual commands), and
  the failure mode that the change closes.
- Do not report a stub as implemented.

## Changing a plugin manifest

`plugin.yaml` is validated against the installed Hermes version. After editing
any of them:

```bash
make validate
```

Declared `provides_hooks` / `provides_tools` must match what `register()` really
registers; `hermes plugins validate` fails the PR otherwise. A manifest change
that affects capabilities also needs a catalog entry update (`sha` pin) when the
module is published.

## Security expectations

- Any parse of a shell string, path, manifest, or overlay is a trust boundary.
  A fix for a bypass needs a test that reproduces the bypass.
- Receipts are HMAC-SHA256 over the recorded verification result, produced only
  by the verification process. Do not add any command that signs an arbitrary
  verdict.
- `role-guard` is defense-in-depth inside one OS UID, not a sandbox. Keep the
  README *Threat model* section honest rather than aspirational.

## Docs status

- [docs/STATUS.md](docs/STATUS.md) — what is implemented, what is a stub.
- [docs/ROADMAP.md](docs/ROADMAP.md) — milestones and acceptance criteria.
- [SECURITY.md](SECURITY.md) — how to report a vulnerability privately.
- [CHANGELOG.md](CHANGELOG.md) — release notes and known issues.
- Update them in the same PR that changes implementation status.

## License

MIT — contributions are accepted under the same license.
