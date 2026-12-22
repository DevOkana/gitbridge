# GitBridge manual

**English** · [Español](../es/MANUAL.md)

How GitBridge works, what each command does and how to configure it. For server
deployment and recovery, see [Operations](OPERATIONS.md).

## 1. What it is

GitBridge keeps a continuous, editable replica of a GitHub account or organization
in a private Forgejo instance:

- **GitHub is read, never written.** No command pushes to GitHub.
- **Forgejo is where you work.** Destination repositories are normal (not mirrors),
  private and editable.
- **PRs are imported as native PRs**, not as disguised issues.
- **Local activity wins.** Comments, reviews, branches, commits, tags and state
  changes made in Forgejo are never deleted or overwritten.

## 2. Overview

```
                (GET/HEAD and git fetch only)
 GitHub ───────────────────────────────────┐
   │ REST: repos, issues, PRs, comments,   │ Git: branches, tags,
   │       labels, milestones              │      refs/pull/N/head
   ▼                                       ▼
 SQLite (mapping, checkpoints, conflicts)  Local Git cache
   │                                       │
   │ REST (write)                          │ push to upstream/* (with lease)
   ▼                                       ▼
 Forgejo (normal, private repository) <────┘
```

For each repository, a run goes through:

1. **refs** (Git): branches, tags and PR heads.
2. **issues**.
3. **pulls**: native PRs.
4. **comments**: conversation comments on issues and PRs.
5. **releases** (optional).
6. **reconcile** (once a day): full, non-destructive pass.

Each block has its own checkpoint and error isolation: a failure in one repository
or stream does not stop the others.

## 3. Security

- The GitHub client only allows `GET`/`HEAD`; anything else is rejected **before**
  the connection is opened.
- Redirects only go to allowed hosts and drop `Authorization` when the host changes.
- TLS is always verified (system CA or `forgejo.ca_file`). Plain HTTP is only
  accepted on loopback, for testing.
- Git runs without a shell, in a controlled environment, with restricted protocols
  and with hooks and submodules disabled.
- Tokens are read from `0600` files; broader permissions are rejected. They do not
  appear in arguments, URLs, logs or the database.
- `safety.allow_remote_writes = true` is rejected when the configuration is loaded.

## 4. Installation and files

For a single user, `python3 -m gitbridge` is enough (see the [README](../../README.md)).
For a server:

```bash
deploy/install.sh                 # dry run: only prints what it would do
sudo deploy/install.sh --apply
```

| User installation | Server | Contents |
|---|---|---|
| `~/.local/share/gitbridge/app` | `/opt/gitbridge` | Installed code |
| `~/.local/bin/gitbridge` | `/usr/local/bin/gitbridge` | Command |
| `~/.config/gitbridge/config.toml` | `/etc/gitbridge/config.toml` | Configuration |
| `~/.config/gitbridge/secrets/` | `/etc/gitbridge/secrets/` | `0600` tokens |
| `~/.local/share/gitbridge/` | `/var/lib/gitbridge/` | SQLite state, Git cache and JSON archive |

The server installer does not start or enable services, and never overwrites an
existing configuration.

## 5. Configuration

`config.example.toml` is the template. All available keys:

### `[github]`

| Key | Default | Meaning |
|---|---|---|
| `organization` | — (required) | User or organization to replicate |
| `api_url` | `https://api.github.com` | REST API base |
| `git_host` | `github.com` | Source Git host |
| `token_file` | — | `0600` file with the read-only token |
| `include_private` | `true` | Include private repositories |

### `[forgejo]`

| Key | Default | Meaning |
|---|---|---|
| `url` | — (required) | Instance URL, e.g. `https://forgejo.example.lan` |
| `organization` | — (required) | Destination: an organization, or the user who owns the token |
| `token_file` | — | `0600` file with the token |
| `ca_file` | `""` | Private CA, if it is not in the system store |
| `private_by_default` | `true` | Created repositories are private |

### `[storage]`

`state_db`, `git_cache`, `archive_dir`: database, Git cache and archive.
Directories are created with `0700` and the database with `0600`.

### `[safety]`

| Key | Default | Effect |
|---|---|---|
| `allow_all` | `false` | Authorizes every repository, ignoring the allowlist |
| `auto_create_new_repos` | `false` | `sync --selected/--all` creates authorized repositories that are missing |
| `allow_pr_rewrite` | `false` | Allows updating rebased PRs (see "Conflicts") |
| `allow_adoption` | `false` | Allows linking existing repositories |
| `adopt_repos` | `[]` | Existing Forgejo repositories that `sync --selected/--all` may link (with `allow_adoption`) |
| `repo_allowlist` | `[]` | Authorized repositories |
| `require_private_destination` | `true` | Blocks public destination repositories |
| `allow_remote_writes` | `false` | **Must be false**; true is rejected |
| `allow_workflow_execution` | `false` | Must be false; true is rejected |
| `allow_deletes` | `false` | Deletions: not supported |

### `[sync]`

| Key | Default | Effect |
|---|---|---|
| `code_interval_seconds` | 120 | Minimum interval for branches and tags |
| `metadata_interval_seconds` | 120 | Issues, PRs and comments |
| `discovery_interval_seconds` | 300 | Repository inventory |
| `release_interval_seconds` | 900 | Releases |
| `reconcile_interval_seconds` | 86400 | Full reconciliation |
| `max_concurrency` | 1 | Processing is serial; values >1 change nothing |
| `sync_issues` | true | Issues |
| `sync_pull_requests` | true | Native PRs |
| `sync_conversation_comments` | true | Conversation comments |
| `sync_labels` | true | `github:*` labels |
| `sync_milestones` | true | Milestones |
| `sync_reviews` | false | Archives reviews and posts an informative summary (never approvals) |
| `sync_releases` | false | Release metadata |
| `sync_lfs` / `sync_wiki` / `sync_attachments` | false | Not implemented |
| `preserve_local_state` | true | Do not change local states because of remote ones |
| `preserve_deleted_source_objects` | true | Keep what disappears from GitHub |
| `max_refs_per_repo` | 500 | Branch + tag limit per cycle |
| `max_api_calls_per_cycle` | 5000 | Maximum GitHub calls per run; when used up, the next cycle continues |
| `http_timeout_seconds` | 30 | HTTP timeout |

### `[refs]`

Prefixes: `branch_prefix` (`upstream/branches/`), `pr_prefix` (`upstream/pr/`),
`tag_prefix` (`upstream/`) and `archive_prefix` (`upstream-history/`).

### `[local_names]`

`name-on-github = "name-on-forgejo"`, for replicas under another name.

### `[schedule]`

`every`: `daily` (default), `6h`, `hourly`, `15m`, `weekly`, or an interval such as
`45m` or `8h` (minimum `5m`). It only affects the user background mode and is applied
when changed from `gitbridge config`.

### Accounts and names

- The GitHub account can be a user or an organization, in any letter case. It does
  not have to match the destination name.
- The destination can be the token's own user, but then Forgejo cannot tell what you
  do from what is imported, nor stop you from editing `upstream/*`. A separate user
  for GitBridge plus an organization is preferable.
- No users are created: the original author appears in the header of each text.

### Several accounts

Each configuration replicates one account. For another one, create a second file
with different `organization`, `state_db`, `git_cache` and `archive_dir`, and use
it with `-c`:

```bash
gitbridge -c ~/.config/gitbridge/other.toml sync --selected --apply
```

The background mode installed by `gitbridge config` handles a single configuration;
schedule the others with your own timer or cron.

## 6. Commands

```bash
gitbridge [-c CONFIG] [--json] <command> [options]
```

Without `-c`, the configuration is looked up in `$GITBRIDGE_CONFIG`,
`/etc/gitbridge/config.toml` and `~/.config/gitbridge/config.toml`, in that order.

### No command, and `config`

Plain `gitbridge` opens the wizard only if there is no configuration; otherwise it
shows the status and exits. `gitbridge config` opens the settings.

### `doctor`

Read-only. Checks TLS, Forgejo version and API, authentication, destination, rate
limit and GitHub token permissions. Exits with code 1 if anything fails.

### `discover`

Lists the GitHub repositories and detects collisions with Forgejo, without writing
to it. A repository that disappears from the list is **not** deleted.

### `plan --repo REPO`

Shows what a bootstrap would do. Writes nothing to the destination.

### `bootstrap --repo REPO [--apply]`

Without `--apply` it is the same as `plan`. With `--apply`:

1. creates the private repository (if it already exists, it must be linked),
2. disables Actions and protects the `upstream/*` branches and tags,
3. copies branches and tags,
4. initializes the local default branch **once**,
5. runs the first synchronization of issues, PRs and comments.

### `adopt --repo REPO --confirm-adopt [--make-private] [--accept-webhooks]`

Links an existing Forgejo repository. Requires `safety.allow_adoption = true`. It
refuses mirrors, archived repositories and those with push mirrors; if there are
active webhooks it requires `--accept-webhooks`, and if the repository is public,
`--make-private`. It backs up the state first, disables Actions and keeps the default
branch if the repository has content.

### `sync (--repo REPO | --selected | --all) [--apply] [--force]`

Incremental cycle. **Without `--apply` it is a dry run.** `--force` ignores the
configured intervals. `--selected` uses the configured selection; `--all` requires
`allow_all = true`; `--repo` requires the repository to be authorized.

```bash
gitbridge sync --repo demo-repo              # dry run
gitbridge sync --repo demo-repo --apply      # for real
```

### `reconcile --repo REPO [--apply]`

Full non-destructive pass: goes through all issues, PRs and comments, and detects
remote absences (marked, never deleted) and missing local objects.

### `status [--json]`

Mapping, checkpoints, lag per stream, open conflicts and latest runs. Works without
network or tokens.

### `conflicts [--all]`

Lists open conflicts (or all of them). A conflict always means something was **not**
overwritten.

### `resolve-conflict --id N --resolution TEXT [--accept local|remote] --confirm`

`local` (default) keeps what is in Forgejo and does not warn again about those same
values; `remote` lets the next cycle write GitHub's value.

### `export-report [--output FILE]`

JSON coverage report: objects, branches, snapshots, conflicts and limitations.

### `backup-state --output FILE`

Consistent backup of the SQLite state.

## 7. How a cycle works

1. **Checks**: the destination must be private, with no Actions and no push mirrors;
   otherwise it is blocked. Missing protections are put back.
2. **refs**: each branch or tag is downloaded to the cache, its SHA is compared and it
   is pushed to `upstream/...` with a lease. If GitHub rewrote history, a snapshot is
   saved first.
3. **issues**: listed from the last checkpoint, which only advances if the pass
   finished completely.
4. **pulls**: the head is downloaded, its SHA verified and pushed to `upstream/pr/N`,
   and the native PR is created or updated. PRs that were already merged are only
   archived.
5. **comments**: attached to their local issue or PR. If it does not exist yet, they
   are retried up to 5 times and then archived as a conflict.
6. **releases** and **reconcile**, when due.

## 8. Branches and tags

| In Forgejo | Source |
|---|---|
| `upstream/branches/<branch>` | GitHub branch |
| `upstream/pr/<n>` | PR head |
| `upstream/<tag>` (tag) | GitHub tag |
| `upstream-history/...` | Snapshots taken before a rewrite |

`[A-Za-z0-9._-]` is kept and everything else is written as `%XX` (including `/`), so
`foo` and `foo/bar` can coexist.

The local default branch is initialized once and is **never** updated from GitHub.
You work there and in your own branches.

## 9. Markers and duplicates

Each imported object starts with a hidden marker:

```
<!-- gitbridge:v1 pr github_pr_id=7 github_repo_id=42 -->
```

The mapping lives in SQLite; the marker is used to recover after a crash. An intent is
recorded before each object is created; if the process dies, the next cycle looks for
the marker. If there is exactly one object, it is reused; if in doubt, it is left as
`indeterminate` and not created again blindly.

## 10. Remote and local state

- GitHub's state is recorded in the `github:state:*` label and in an informative
  comment. The local state does **not** change.
- `title`, `body`, `base` and `milestone` are merged against the last value applied:
  - untouched locally → the remote value is applied;
  - edited locally and changed remotely → **conflict**, the local value stays;
  - already equal → no change.
- Remote labels are added as `github:<name>`. Local labels are never removed.

## 11. Conflicts

| kind / field | Meaning |
|---|---|
| `issue` / `title`, `body`, `milestone` | Diverging local and remote edits |
| `pr` / `title`, `body`, `base`, `head_sha` | The same, on a PR |
| `ref` / `refs/heads/...` | Managed branch edited locally, or a blocked rewrite |
| `comment` / `body` | Imported comment edited locally |
| `remote_deleted` | No longer exists on GitHub; the local copy is kept |
| `local_missing` | The local object disappeared; it is not recreated |
| `repo` / `rename`, `name_collision` | Rename or collision that needs a decision |

You decide how to resolve them; `resolve-conflict` applies that decision.

### Rebased PRs

Forgejo refuses to rewrite a protected branch, so by default a PR rebased on GitHub
ends up as a `protected_rewrite` conflict. With `safety.allow_pr_rewrite = true`,
GitBridge saves a snapshot, removes only the `upstream/pr/*` rule, pushes with a lease
and restores the rule. During that moment another user with write access could touch
those branches; the lease detects it.

## 12. Environment variables

| Variable | Use |
|---|---|
| `GITBRIDGE_CONFIG` | Configuration path |
| `GITBRIDGE_DEBUG=1` | Shows full tracebacks |
| `GITBRIDGE_ALLOW_INSECURE_SECRET_PERMS=1` | Testing only: accepts tokens with broad permissions |

## 13. Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | A repository failed or is blocked, `doctor` reported a failure, or internal error |
| 2 | Handled error: configuration, security, API, state… |
| 130 | Interrupted (Ctrl-C) |
