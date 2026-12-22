# Changelog

**English** · [Español](CHANGELOG.es.md)

Versions follow [SemVer 2.0.0](https://semver.org/). While the version is `0.y.z`,
commands and configuration may change between minor versions.

## [0.1.1] - 2026-12-22

### Fixed

- Background mode could not be enabled from shells without session variables (`su`, some
  SSH logins). The user's systemd session is now found automatically.
- As root, background mode now uses a system service, which also works in containers and
  servers without a user session.
- If there is no session at all, the exact command to run is shown.

## [0.1.0] - 2026-12-22

First usable release.

### Added

- Continuous, one-way replica from GitHub to Forgejo. GitHub is only ever read.
- Native Forgejo PRs, also from forks, with diff, comments, labels and milestones.
- Setup wizard, status and settings from the `gitbridge` command (prompts in Spanish).
- Whole account or organization, including future repositories, or only selected ones.
- Different account and repository names on each side.
- Existing Forgejo repositories: skip, replicate under another name, or link.
- Background synchronization with systemd: daily by default, configurable.
- Three-way merge and conflict log: local work is never overwritten.
- Protected managed branches and tags, and snapshots before a rewrite.
- `doctor`, `plan`, `reconcile`, `export-report` and `backup-state`.
- Documentation in English and Spanish.

### Known limitations

- LFS, wikis, attachments and release binaries are not copied.
- PRs closed on GitHub stay open in Forgejo, labelled `github:state:closed`.
- Tested with Forgejo 17 and a personal GitHub account; organizations have only been
  tested against a simulated GitHub.
