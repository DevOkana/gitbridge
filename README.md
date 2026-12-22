# GitBridge

**English** · [Español](README.es.md)

Continuously copies your GitHub repositories to your own Forgejo, so you can work
there without touching GitHub. **It only reads from GitHub.** Pull requests arrive
as **native Forgejo PRs**, with their diff, comments and labels.

## Getting started

You need Python 3.11+, Git and, to run in the background, systemd. There are no
other dependencies.

```bash
git clone https://github.com/<account>/gitbridge.git
cd gitbridge
python3 -m gitbridge
```

The first run opens a setup wizard (its prompts are in Spanish), which asks for:

1. **GitHub**: the token and the account to replicate (yours, one of your
   organizations or another one). Then, the whole account or only some repositories.
2. **Forgejo**: address, token and where to store the replicas. If a repository
   already exists, you decide what to do with it.
3. **Schedule**: daily by default.
4. **Summary**: nothing is saved until you accept it.

When it finishes it can stay running in the background, and it installs the
`~/.local/bin/gitbridge` command. The wizard does not appear again:

```bash
gitbridge            # show the status
gitbridge config     # change repositories, schedule, tokens or background mode
```

### Tokens

| Service | Type | Permissions |
|---|---|---|
| GitHub | Fine-grained, from the owner of the repositories | **Read-only**: Metadata, Contents, Issues, Pull requests |
| Forgejo | Preferably from a separate user for GitBridge | Write on repositories, issues and organizations; read on user |

For an organization, the GitHub token's *Resource owner* must be that organization,
which may require an administrator to approve it. The token only sees the
repositories you grant: to replicate the whole account, choose *All repositories*.

## Examples

**A whole organization, including future repositories.** In step 1 choose the
organization and "Todo" (everything). Each cycle looks for new repositories and
creates them, always private. The equivalent configuration is:

```toml
[github]
organization = "my-organization"

[safety]
allow_all = true
auto_create_new_repos = true
```

**Only some repositories.** Choose "Solo los que yo elija" (only the ones I pick) and
type numbers, ranges or names: `1,4-6,my-repo`.

**The account has a different name on each side.** The wizard shows the mapping
(`GitHub/Acme → Forgejo/my-org`) and asks you to confirm it:

```toml
[github]
organization = "Acme"

[forgejo]
organization = "my-org"     # an organization, or the user who owns the token
```

**The repository already exists in Forgejo.** It is never touched without asking. You can:

- **skip it** (default);
- **create the replica under another name**, for example `web-github`;
- **link it**: your branches, issues, PRs and default branch are kept, and the
  `upstream/*` branches are added. It becomes private and its Actions are disabled.

```toml
[safety]
allow_adoption = true
adopt_repos = ["api"]       # linked

[local_names]
web = "web-github"          # replica under another name
```

**Try it without writing anything**, or run a cycle by hand:

```bash
gitbridge sync --selected            # dry run
gitbridge sync --selected --apply    # for real
gitbridge conflicts                  # what it chose not to overwrite
```

## What you will see in Forgejo

| On GitHub | On Forgejo |
|---|---|
| Branch `main` | `upstream/branches/main`, protected. Your local `main` is yours |
| Tag `v1` | `upstream/v1`, protected |
| PR 42 | Native PR from `upstream/pr/42` (with a different number) |
| Issues, comments, labels, milestones | The same, with a link and the original author |
| Closed PR | **Open** PR labelled `github:state:closed`: closing it is up to you |
| PR already merged before the import | JSON file only |

If you edit something that was imported and it also changes on GitHub, your version
stays and a conflict is recorded.

## What it does not do

- It does not write to GitHub: the API client only allows `GET`/`HEAD`, and Git can
  only push to Forgejo.
- It does not run imported workflows, hooks, submodules or code.
- It does not merge, close or delete anything in Forgejo because of GitHub changes.
- It does not copy LFS, wikis, attachments or release binaries.
- One configuration replicates one account. For several, see "Several accounts" in
  the [manual](docs/en/MANUAL.md).

## Documentation

- [Manual](docs/en/MANUAL.md): configuration, commands and how it works.
- [Operations](docs/en/OPERATIONS.md): server setup, tokens, conflicts, backups and troubleshooting.
- [Changelog](CHANGELOG.md)

## Development

Tested with Forgejo 17.

```bash
python3 -m pytest tests/unit -q          # no network
FORGEJO_TEST_URL=http://127.0.0.1:33000 FORGEJO_TEST_TOKEN=... \
  python3 -m pytest tests/integration -q  # with a disposable Forgejo
```

## License

[MIT](LICENSE)
