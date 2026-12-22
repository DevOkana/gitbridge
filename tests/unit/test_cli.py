import os

import pytest

from gitbridge.cli import build_parser, main, reorder_argv, runtime_for
from gitbridge.config import load_config
from gitbridge.state import State

from .test_config import write_config


def test_parser_defaults_and_json_positions(tmp_path):
    parser = build_parser()
    args = parser.parse_args(["status"])
    assert args.command == "status"
    assert args.json is False
    assert parser.parse_args(["--json", "status"]).json is True
    assert parser.parse_args(reorder_argv(["status", "--json"])).json is True
    assert reorder_argv(["sync", "--repo", "x", "-c", "/tmp/c.toml"]) == ["-c", "/tmp/c.toml", "sync", "--repo", "x"]


def test_sync_requires_exactly_one_target():
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["sync"])
    with pytest.raises(SystemExit):
        parser.parse_args(["sync", "--repo", "x", "--all"])
    assert parser.parse_args(["sync", "--repo", "x"]).apply is False


def test_missing_config_exits_2(capsys):
    assert main(["status", "-c", "/nonexistent/config.toml"]) == 2
    assert "config" in capsys.readouterr().err.lower()


def test_runtime_for_dry_run_uses_disposable_state(tmp_path):
    config = load_config(write_config(tmp_path))
    with runtime_for(config, dry_run=True, require_tokens=False) as rt:
        rt.state.set_meta("probe", "1")
        temp_path = rt.state.path
        assert temp_path != config.storage.state_db
    assert not os.path.exists(temp_path), "temporary dry-run state must be removed"
    state = State(config.storage.state_db)
    try:
        assert state.get_meta("probe") is None
    finally:
        state.close()


def test_runtime_for_apply_uses_real_state(tmp_path):
    config = load_config(write_config(tmp_path))
    with runtime_for(config, dry_run=False, require_tokens=False) as rt:
        rt.state.set_meta("probe", "1")
    state = State(config.storage.state_db)
    try:
        assert state.get_meta("probe") == "1"
    finally:
        state.close()


def test_version_matches_the_package_metadata(capsys):
    import tomllib
    from pathlib import Path

    import pytest

    from gitbridge import cli

    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    project = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())["project"]
    assert exc.value.code == 0 and capsys.readouterr().out == f"gitbridge {project['version']}\n"
