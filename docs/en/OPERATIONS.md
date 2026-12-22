# Operations and recovery

**English** · [Español](../es/OPERATIONS.md)

Server deployment, monitoring, conflicts and recovery. For a personal computer, the
wizard in the [README](../../README.md) is enough.

## 1. Requirements

- Linux with Python 3.11+, Git and systemd.
- Network access to `api.github.com`, `github.com` and your Forgejo.
- Your Forgejo's CA, if it is private, installed in the system or set in `forgejo.ca_file`.

## 2. Credentials

**GitHub**: *fine-grained* token with **read** permission on Metadata, Contents, Issues
and Pull requests. Do not use a classic token with the `repo` scope, which includes
writing: `doctor` reports it as a failure. An organization may require approval.

**Forgejo**: token of a separate user that can create repositories in the destination,
manage issues, PRs, labels and milestones, configure protections and push. Other people
and tools use **their own** accounts, never this token.

Store them in `0600` files owned by the service user:

```bash
sudo install -m 0600 -o gitbridge -g gitbridge token.txt \
  /etc/gitbridge/secrets/github-read-token
```

## 3. Installation

```bash
deploy/install.sh --dry-run        # default, touches nothing
sudo deploy/install.sh --apply
sudo cp config.example.toml /etc/gitbridge/config.toml
sudo editor /etc/gitbridge/config.toml
```

It creates the `gitbridge` user, copies the code to `/opt/gitbridge`, installs the
systemd units and creates `/etc/gitbridge/secrets`. It does not start services or
overwrite an existing configuration.

To begin with, use `allow_all = false` and a single repository in `repo_allowlist`.

## 4. First repository

```bash
gitbridge doctor                                # checks, read-only
gitbridge plan --repo demo-repo                 # what it would do
gitbridge bootstrap --repo demo-repo --apply    # creates it and runs the first sync
gitbridge sync --repo demo-repo --apply         # later cycles
gitbridge status
gitbridge conflicts
```

If it already exists in Forgejo, review `plan` and link it (requires
`safety.allow_adoption = true`):

```bash
gitbridge adopt --repo demo-repo --confirm-adopt --make-private --accept-webhooks
```

## 5. systemd service

The unit does not start until `/etc/gitbridge/AUTHORIZED` exists, so that enabling it
is a deliberate decision:

```bash
sudo touch /etc/gitbridge/AUTHORIZED
sudo systemctl daemon-reload
sudo systemctl start gitbridge.service          # one cycle by hand
sudo systemctl enable --now gitbridge.timer
journalctl -u gitbridge.service -f
```

The timer runs `sync --selected --apply` about every 120 s, without overlapping. If
something fails it exits with code 1 and systemd marks it as `failed`.

## 6. Monitoring

```bash
gitbridge status --json
gitbridge export-report --output report.json
```

Watch for a persistent `last_error`, growing lag, new conflicts, or an unexpected push
mirror in the destination, which blocks synchronization.

## 7. Conflicts

```bash
gitbridge conflicts
gitbridge resolve-conflict --id 12 --resolution "keep mine" --confirm
gitbridge resolve-conflict --id 13 --resolution "use GitHub" --accept remote --confirm
```

`--accept remote` works for title, body, base, milestone and comments: the next cycle
writes GitHub's value, unless the local one has changed again. Conflicts caused by
transient failures close by themselves.

PRs rebased on GitHub are common: with `safety.allow_pr_rewrite = true` they update by
themselves. For other `protected_rewrite` conflicts:

1. Review the snapshot in `upstream-history/...` and the remote SHA.
2. Temporarily remove the protection in Forgejo.
3. `gitbridge sync --repo X --apply --force`.
4. Restore the protection.

## 8. Backup and restore

```bash
gitbridge backup-state --output /var/backups/gitbridge/state-$(date +%F).sqlite3
```

Back up the state and `archive_dir` daily; the Git cache can be rebuilt. To restore:

1. `sudo systemctl stop gitbridge.timer`.
2. Copy the backup to `storage.state_db`.
3. `gitbridge status`, then `gitbridge sync --repo X` (dry run) and with `--apply`.
4. Start the timer.

If the state is lost but the Forgejo repositories exist, do **not** bootstrap blindly:
use `discover` and `adopt` after confirming there are no duplicates.

To uninstall, disable the timer and remove the units. Forgejo repositories are left
untouched.

## 9. Changing a token

With a user installation: `gitbridge config` and the change token option, which checks
it before saving. On a server:

1. Create the new token with the same permissions.
2. Replace the `0600` file.
3. `gitbridge doctor`.
4. Revoke the old token.

## 10. Troubleshooting

| Message or symptom | What to do |
|---|---|
| `github API error 401` | The token expired or was revoked: change it |
| Missing repositories | The token cannot see them: check *Repository access* and, for an organization, its approval |
| `ya existe un repositorio con ese nombre` | A repository with that name already exists: `gitbridge config`, change repositories, and decide |
| `Actions are enabled on destination` | Disable Actions in that Forgejo repository |
| `push mirror detected` | Remove the push mirror: it would publish what was imported |
| `API budget exhausted` | Normal in a large first copy: the next cycle continues |
| `another GitBridge process holds the state lock` | A cycle is already running |
| `$DBUS_SESSION_BUS_ADDRESS and $XDG_RUNTIME_DIR not defined` | Fixed in 0.1.1. With 0.1.0, run `export XDG_RUNTIME_DIR=/run/user/$(id -u)` first |
| `tu usuario no tiene una sesión de systemd` | No systemd session for your user: `sudo loginctl enable-linger $USER`, then `gitbridge config` |
| Stops syncing when you log out | `loginctl enable-linger $USER` |

Background log: `journalctl --user -u gitbridge.service` (without `--user` if you set it up
as root, which uses a system service).

## 11. Limitations

- Inline reviews are archived, not recreated line by line.
- Release binaries, LFS, wikis and attachments are not downloaded.
- A repository disappearing from GitHub may just be lost permissions: nothing local is
  ever deleted.
