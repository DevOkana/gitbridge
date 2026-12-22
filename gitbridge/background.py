"""Background execution with a systemd *user* timer (no root needed)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .errors import ConfigError, GitBridgeError

DEFAULT_SCHEDULE = "daily"
# name -> (OnCalendar expression, label)
PRESETS = {
    "daily": ("daily", "cada día"),
    "6h": ("0/6:00:00", "cada 6 horas"),
    "hourly": ("hourly", "cada hora"),
    "15m": ("*:0/15", "cada 15 minutos"),
    "weekly": ("weekly", "cada semana"),
}
_INTERVAL_RE = re.compile(r"^([1-9]\d{0,3})(m|h)$")
_WRAPPER_TAG = "# gitbridge-wrapper"
UNIT = "gitbridge"


def validate_schedule(value: str) -> str:
    if value in PRESETS:
        return value
    match = _INTERVAL_RE.match(value)
    if not match:
        raise ConfigError(
            f"schedule.every is invalid: {value!r}; use {', '.join(PRESETS)}, or a number like 45m or 8h"
        )
    if match.group(2) == "m" and int(match.group(1)) < 5:
        raise ConfigError("schedule.every must be at least 5m")
    return value


def describe_schedule(value: str) -> str:
    if value in PRESETS:
        return PRESETS[value][1]
    amount, unit = _INTERVAL_RE.match(validate_schedule(value)).groups()  # type: ignore[union-attr]
    return f"cada {amount} {'minutos' if unit == 'm' else 'horas'}"


def timer_unit(schedule: str) -> str:
    validate_schedule(schedule)
    if schedule in PRESETS:
        # Persistent: a run missed while the computer was off happens on wake-up.
        when = f"OnCalendar={PRESETS[schedule][0]}\nPersistent=true\nRandomizedDelaySec=30"
    else:
        amount, unit = _INTERVAL_RE.match(schedule).groups()  # type: ignore[union-attr]
        span = f"{amount}{'min' if unit == 'm' else 'h'}"
        when = f"OnActiveSec={span}\nOnStartupSec=2min\nOnUnitInactiveSec={span}"
    return (
        f"[Unit]\nDescription=GitBridge: GitHub -> Forgejo ({schedule})\n\n"
        f"[Timer]\n{when}\nUnit={UNIT}.service\n\n[Install]\nWantedBy=timers.target\n"
    )


def _quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def service_unit(command: str, config_path: str) -> str:
    return (
        "[Unit]\nDescription=GitBridge: GitHub -> Forgejo sync cycle\n\n"
        "[Service]\nType=oneshot\n"
        f"ExecStart={_quote(command)} -c {_quote(config_path)} sync --selected --apply\n"
        "UMask=0077\nNoNewPrivileges=true\nNice=10\nTimeoutStartSec=2h\n"
    )


def _unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "systemd" / "user"


def install_app(data_dir: str) -> str:
    """Copy the running package to a stable place and return its launcher.

    The timer must not depend on the source checkout, its branch or its path.
    """
    source = Path(__file__).resolve().parent
    target = Path(data_dir) / "app" / "gitbridge"
    if source != target:
        target.mkdir(parents=True, exist_ok=True)
        for file in source.glob("*.py"):
            shutil.copyfile(file, target / file.name)
    launcher = Path.home() / ".local" / "bin" / "gitbridge"
    if launcher.exists() and _WRAPPER_TAG not in launcher.read_text(errors="replace"):
        raise GitBridgeError(f"{launcher} exists and is not ours; not overwritten", code="launcher_exists")
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(
        f"#!/bin/sh\n{_WRAPPER_TAG}\n"
        f"PYTHONPATH='{target.parent}' exec '{sys.executable}' -m gitbridge \"$@\"\n"
    )
    launcher.chmod(0o755)
    return str(launcher)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["systemctl", "--user", *args], capture_output=True, text=True, timeout=30, check=False
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise GitBridgeError(f"systemctl --user is not available: {type(exc).__name__}", code="no_systemd") from None


def enable(config_path: str, data_dir: str, schedule: str) -> None:
    launcher = install_app(data_dir)
    units = _unit_dir()
    units.mkdir(parents=True, exist_ok=True)
    (units / f"{UNIT}.service").write_text(service_unit(launcher, os.path.abspath(config_path)))
    (units / f"{UNIT}.timer").write_text(timer_unit(schedule))
    for args in (("daemon-reload",), ("enable", f"{UNIT}.timer"), ("restart", f"{UNIT}.timer")):
        proc = _systemctl(*args)
        if proc.returncode != 0:
            raise GitBridgeError(f"systemctl {args[0]} failed: {proc.stderr.strip()[:300]}", code="systemd")


def disable() -> None:
    if (_unit_dir() / f"{UNIT}.timer").exists():
        proc = _systemctl("disable", "--now", f"{UNIT}.timer")
        if proc.returncode != 0:
            raise GitBridgeError(f"systemctl disable failed: {proc.stderr.strip()[:300]}", code="systemd")


def is_active() -> bool:
    try:
        return _systemctl("is-active", f"{UNIT}.timer").stdout.strip() == "active"
    except GitBridgeError:
        return False


def next_run() -> str:
    try:
        return _systemctl("show", f"{UNIT}.timer", "-p", "NextElapseUSecRealtime", "--value").stdout.strip()
    except GitBridgeError:
        return ""
