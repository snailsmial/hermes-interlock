# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). There is no tagged
release yet; entries below describe the state on `dev` at `01eb5fc`.

## [Unreleased]

### Added

- `SECURITY.md` describing private vulnerability reporting through GitHub
  Security Advisories.
- CI coverage of Python 3.12 and 3.14 on Ubuntu, macOS `test` jobs that match
  the required-check names on `main`, repo-root tests in the Windows matrix,
  pinned CI tool versions in `.github/requirements-ci.txt`, a `manifest-lint`
  pull-request job, and a scheduled validation against the latest Hermes
  release.
- Module versions raised ahead of the first release: `role-guard` `0.5.0`,
  `worktree-gate` `0.3.1`, `batch-integrate` `0.4.1`, `kanban-ops` `0.6.0`.
- `role-guard` checks scripts passed to `sh -c`, `eval`, `cmd /c` and
  `powershell`/`pwsh` by the same rules as the outer command, and denies ones it
  cannot read with `NESTED_SHELL`.
- `hermes flow init` accepts Windows (`win32`), at the pilot stage.
- Validation against the latest Hermes release also runs on Windows and can be
  started by hand.

### Fixed

- `role-guard`: `TEMP` and `TMP` are scratch roots on Windows; a contract file
  that is a symlink stays protected under both names; unrecognised MCP tools get
  the contract checks; binary names match regardless of case.
- `worktree-gate`: `pre_verify` lets the newest receipt for the current manifest
  and tree decide, so an old pass no longer hides a newer failure.
- `role-guard`: commands started by `xargs` or `winpty`, direct `setx`, `xcopy`
  and `robocopy` calls, and MCP shell tools that take arguments as a list are
  checked.
- `worktree-gate`: reading the repository overlay in `pre_verify` has a timeout.
- `kanban-ops`: `hermes flow init --check` rejects a malformed `allowed_runners`.
- `batch-integrate`: `REF_UNRESOLVED` is listed in the error table.

### Changed

- README, `CONTRIBUTING.md`, `docs/STATUS.md`, `docs/ROADMAP.md` and
  `.planning/STATE.md` now describe `dev` at `01eb5fc`, the real install
  sequence, and the hosted Windows CI state without claiming native Windows
  support.
- Runtime dependency rule documented consistently in README, `CONTRIBUTING.md`
  and `docs/development/agent-contract.md`: stdlib-only except PyYAML, which
  `role-guard`, `worktree-gate` and `batch-integrate` declare for shared YAML
  config.
- `batch-integrate` is documented as never pushing a branch.
- Absolute home paths removed from `docs/research/001-role-policy-model.md`.
- `docs/STATUS.md` records the three bundled `kanban-ops` skills (previously
  two).

### Known issues at `01eb5fc`

These open high-severity issues are tracked in the current integration batch
and are listed here until their fixes merge:

- `role-guard`: #29, #30, #31, #32, #33, #34, #35, #36, #37.
- `worktree-gate`: #38, #39, #40.
- `batch-integrate`: #45, #46, #47.
- `kanban-ops`: #50, #54.

### Release prerequisites

- Enable private vulnerability reporting in the repository settings.
- Configure required checks on `dev` and `main` to cover `lint`,
  `manifest-lint`, `test-windows (*)`, `validate-windows (*)`, the Python
  versions claimed in the README, and the macOS `test` contexts required on
  `main`.
- Tag a release per module and add a catalog entry with a pinned 40-hex `sha`
  (GH #27).
