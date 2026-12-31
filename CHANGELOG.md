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
- Module versions raised ahead of the first release: `role-guard` `0.4.0`,
  `worktree-gate` `0.3.0`, `batch-integrate` `0.4.0`.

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
