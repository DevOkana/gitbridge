import os
from types import SimpleNamespace as NS

import pytest

from gitbridge import background, cli, console
from gitbridge.config import load_config
from gitbridge.errors import ConfigError, GitBridgeError

from .test_config import write_config

REPOS = [{"name": n, "private": True, "size": 10} for n in ("alpha", "beta", "gamma")]


@pytest.fixture
def terminal(tmp_path, monkeypatch):
    """Scripted terminal with stubbed services and an isolated home."""
    answers: list[str] = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr("builtins.input", lambda prompt="": print(prompt) or answers.pop(0))
    monkeypatch.setattr(console.getpass, "getpass", lambda prompt="": answers.pop(0))
    monkeypatch.setattr(console, "interactive", lambda: True)
    enabled, synced = [], []
    monkeypatch.setattr(background, "enable", lambda *a: enabled.append(a))
    monkeypatch.setattr(background, "is_active", lambda: False)
    monkeypatch.setattr(console, "sync_now", lambda config: synced.append(config) or True)
    scopes = {"value": ""}
    response = NS(json=lambda: {"login": "Acme"}, header=lambda n: scopes["value"])
    monkeypatch.setattr(console, "GitHubClient", lambda *a, **k: NS(
        get_authenticated_user_response=lambda: response, iter_owner_repos=lambda owner: iter(REPOS),
        list_user_orgs=lambda: ["MyOrg"], get_account=lambda name: {"login": "Canonical"}))
    local: dict[str, dict] = {}
    monkeypatch.setattr(console, "ForgejoClient", lambda *a, **k: NS(
        get_authenticated_user=lambda: {"login": "bot"}, list_user_orgs=lambda: [{"username": "Local"}],
        iter_owner_repos=lambda owner: iter(local.values()), get_repo=lambda o, n: local[n],
        list_push_mirrors=lambda o, n: local[n].get("push", []), list_hooks=lambda o, n: local[n].get("hooks", [])))
    return NS(local=local, answers=answers, enabled=enabled, synced=synced, scopes=scopes, path=str(tmp_path / "cfg" / "c.toml"))


def test_wizard_saves_everything_with_daily_default(terminal):
    terminal.answers += ["gh-secret", "", "2", "1,3", "http://127.0.0.1:3000", "fj-secret", "", "", "", "", "", ""]
    assert cli.main(["-c", terminal.path]) == 0
    config = load_config(terminal.path)
    assert config.safety.repo_allowlist == ("alpha", "gamma") and not config.safety.allow_all
    assert config.schedule == "daily" and config.forgejo.organization == "Local"
    assert config.github_token().reveal() == "gh-secret"
    assert config.forgejo_token().reveal() == "fj-secret"
    assert "secret" not in open(terminal.path).read().replace("secrets/", "")
    assert len(terminal.enabled) == len(terminal.synced) == 1 and not terminal.answers


def test_configured_start_only_shows_status(terminal, tmp_path, capsys):
    path = write_config(tmp_path)
    assert cli.main(["-c", path]) == 0  # no answers scripted: any prompt would fail
    assert "demo-repo" in capsys.readouterr().out


def test_interrupted_wizard_leaves_nothing(terminal, monkeypatch):
    def interrupt(prompt=""):
        raise KeyboardInterrupt
    monkeypatch.setattr("builtins.input", interrupt)
    terminal.answers += ["gh-secret"]
    assert cli.main(["-c", terminal.path]) == 130
    assert not os.path.exists(os.path.dirname(terminal.path))


def test_unconfigured_without_terminal_fails_cleanly(terminal, monkeypatch, capsys):
    monkeypatch.setattr(console, "interactive", lambda: False)
    assert cli.main(["-c", terminal.path]) == 2
    assert "not configured" in capsys.readouterr().err


def test_write_capable_token_needs_confirmation(terminal, capsys):
    terminal.scopes["value"] = "repo, delete_repo"
    terminal.answers += ["risky", "n", "risky", "s"]
    console.connect_github("https://api.github.com")
    assert "delete_repo" in capsys.readouterr().out and not terminal.answers


def test_menu_changes_repos_and_schedule(terminal, tmp_path):
    path = write_config(tmp_path)
    terminal.answers += ["3", "1", "4", "6", "45m", "1"]
    assert cli.main(["-c", path, "config"]) == 0
    config = load_config(path)
    assert config.safety.allow_all is True and config.schedule == "45m"


@pytest.mark.parametrize("text,expected", [("1,3", ["a", "c"]), ("2-3 A", ["a", "b", "c"]), ("b", ["b"])])
def test_selection(text, expected):
    assert console.parse_selection(text, ["a", "b", "c"]) == expected


@pytest.mark.parametrize("text", ["", "0", "4", "3-1", "nope"])
def test_bad_selection(text):
    with pytest.raises(ValueError):
        console.parse_selection(text, ["a", "b", "c"])


def test_schedules():
    assert "OnCalendar=daily\nPersistent=true" in background.timer_unit("daily")
    assert "OnUnitInactiveSec=45min" in background.timer_unit("45m")
    for bad in ("4m", "0h", "x", "10s", "1h\nExecStart=evil"):
        with pytest.raises(ConfigError):
            background.validate_schedule(bad)


def test_install_app_never_replaces_a_foreign_launcher(terminal, tmp_path):
    launcher = tmp_path / ".local" / "bin" / "gitbridge"
    assert background.install_app(str(tmp_path / "data")) == str(launcher)
    assert background.install_app(str(tmp_path / "data")) == str(launcher)
    launcher.write_text("#!/bin/sh\necho mine\n")
    with pytest.raises(GitBridgeError):
        background.install_app(str(tmp_path / "data"))


def test_whole_organization_can_be_chosen(terminal):
    terminal.answers += ["t", "2", "1", "http://127.0.0.1:3000", "t", "3", "", "", "", "n", "n"]
    console_client = console.ForgejoClient
    console.ForgejoClient = lambda *a, **k: NS(**vars(console_client()), create_org=lambda n: {"username": n})
    assert cli.main(["-c", terminal.path]) == 0
    config = load_config(terminal.path)
    assert config.github.organization == config.forgejo.organization == "MyOrg"
    assert config.safety.allow_all and config.safety.auto_create_new_repos


def test_other_account_keeps_githubs_spelling(terminal):
    terminal.answers += ["3", "canonical"]
    assert console.pick_owner(console.GitHubClient(), "Acme") == "Canonical"


def test_personal_destination_warns(terminal, capsys):
    terminal.answers += ["http://127.0.0.1:3000", "t", "2", "s"]
    _, forgejo = console.connect_forgejo("Acme")
    out = capsys.readouterr().out
    assert forgejo.organization == "bot" and "AVISO" in out and "GitHub/Acme → Forgejo/bot" in out


def test_existing_repositories_are_decided_one_by_one(terminal, capsys):
    terminal.local.update({
        "Alpha": {"name": "Alpha", "private": False, "has_actions": True, "hooks": [{"active": True, "config": {"url": "x"}}]},
        "beta": {"name": "beta", "private": True, "push": [1]},
        "gamma": {"name": "gamma", "private": True},
    })
    client = console.ForgejoClient()
    names = ("alpha", "beta", "gamma", "new")
    # link alpha accepting effects; beta is blocked, so 3 is refused; gamma skipped
    terminal.answers += ["2", "3", "s", "3", "2", "gamma", "", "1"]
    assert console.pick_existing(client, "Local", names) == (("alpha",), {"beta": "beta-github"})
    out = capsys.readouterr().out
    assert "Actions" in out and "privado" in out and "webhooks" in out and "push mirrors" in out
    terminal.answers += ["1"]
    assert console.pick_existing(client, "Local", names) == ((), {})
    assert console.pick_existing(client, "Local", ("alpha",), frozenset({"alpha"})) == ((), {})
    assert not terminal.answers


def test_local_names_round_trip_and_validation(tmp_path):
    from dataclasses import replace
    path = write_config(tmp_path)
    config = console.save_config(replace(load_config(path), local_names={"Mi.repo": "otro"}))
    assert config.local_name("mi.REPO") == "otro" and config.local_name("x") == "x"
    for bad in ('a = "../b"', 'a = "x.git"', 'a = "z"\nb = "Z"'):
        with open(write_config(tmp_path, extra=f"[local_names]\n{bad}")) as fh:
            assert bad in fh.read()
        with pytest.raises(ConfigError, match="local_names"):
            load_config(path)


@pytest.fixture
def systemd(monkeypatch, tmp_path):
    """Records systemctl calls; HOME and the system unit directory are temporary."""
    fake = NS(calls=[], code=0, uid=1000)

    def run(command, env=None, **kwargs):
        fake.calls.append((command, env))
        return NS(returncode=fake.code, stdout="", stderr="no bus")

    monkeypatch.setattr(background.subprocess, "run", run)
    monkeypatch.setattr(background.os, "geteuid", lambda: fake.uid)
    monkeypatch.setattr(background, "SYSTEM_UNIT_DIR", tmp_path / "system")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return fake


def test_shell_without_session_variables_finds_the_user_session(systemd, monkeypatch, tmp_path):
    for name in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(background.os.path, "isdir", lambda p: True)
    background.enable("/c.toml", str(tmp_path / "data"), "daily")
    command, env = systemd.calls[0]
    assert command[:2] == ["systemctl", "--user"]
    assert env["XDG_RUNTIME_DIR"] == f"/run/user/{background.os.getuid()}"
    assert (tmp_path / ".config/systemd/user/gitbridge.timer").exists()


def test_without_any_session_it_says_what_to_run_and_leaves_nothing(systemd, tmp_path):
    systemd.code = 1
    with pytest.raises(Exception, match="sudo loginctl enable-linger"):
        background.enable("/c.toml", str(tmp_path / "data"), "daily")
    assert list(tmp_path.iterdir()) == []


def test_root_uses_system_units_and_respects_foreign_ones(systemd, tmp_path):
    systemd.uid = 0
    background.enable("/c.toml", str(tmp_path / "data"), "daily")
    background.enable("/c.toml", str(tmp_path / "data"), "hourly")
    assert all("--user" not in command for command, _ in systemd.calls)
    service = tmp_path / "system" / "gitbridge.service"
    assert "User=root" in service.read_text() and background.stays_after_logout()
    service.write_text("[Service]\nExecStart=/opt/other\n")
    with pytest.raises(Exception, match="no se sobrescribe"):
        background.enable("/c.toml", str(tmp_path / "data"), "daily")
    assert "/opt/other" in service.read_text()
