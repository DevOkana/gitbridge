"""GitBridge command line interface."""

from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import contextmanager
from typing import Any, Iterator

from . import __version__
from .bootstrap import bootstrap_repo, plan_repo
from .config import Config, load_config, repo_is_allowed, resolve_repo_selector
from .discovery import discover
from .doctor import run_doctor
from .errors import ConfigError, GitBridgeError, SecurityError
from .reconcile import reconcile_repo
from .report import export_report, status_report, write_report
from .runtime import ProcessLock, Runtime
from .service import has_errors, sync_all, sync_repo, sync_selected
from .state import State

SYSTEM_CONFIG = "/etc/gitbridge/config.toml"


def default_config() -> str:
    """Explicit variable, then the system service, then the current user."""
    explicit = os.environ.get("GITBRIDGE_CONFIG")
    if explicit:
        return explicit
    if os.path.exists(SYSTEM_CONFIG):
        return SYSTEM_CONFIG
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "gitbridge", "config.toml")


DEFAULT_CONFIG = default_config()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gitbridge",
        description="One-way continuous GitHub -> Forgejo replica with native pull requests",
    )
    parser.set_defaults(config=DEFAULT_CONFIG, json=False)
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="TOML config path")
    parser.add_argument("--json", action="store_true", help="JSON output")
    parser.add_argument("--version", action="version", version=f"gitbridge {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("config", help="interactive settings (setup wizard the first time)")

    sub.add_parser("doctor", help="read-only environment diagnostics")
    sub.add_parser("discover", help="inventory GitHub org and detect collisions")

    plan = sub.add_parser("plan", help="show bootstrap plan (no writes)")
    plan.add_argument("--repo", required=True)

    boot = sub.add_parser("bootstrap", help="create/map an authorized repository")
    boot.add_argument("--repo", required=True)
    boot.add_argument("--apply", action="store_true")

    adopt = sub.add_parser("adopt", help="adopt an existing Forgejo repository")
    adopt.add_argument("--repo", required=True)
    adopt.add_argument("--confirm-adopt", action="store_true")
    adopt.add_argument("--make-private", action="store_true")
    adopt.add_argument("--accept-webhooks", action="store_true", help="keep the repository's active webhooks")

    sync = sub.add_parser("sync", help="incremental sync cycle")
    target = sync.add_mutually_exclusive_group(required=True)
    target.add_argument("--repo")
    target.add_argument("--all", action="store_true", help="whole account (requires allow_all)")
    target.add_argument(
        "--selected", action="store_true", help="the configured selection: allowlist, or all with allow_all"
    )
    sync.add_argument("--apply", action="store_true", help="perform writes (default: dry-run)")
    sync.add_argument("--force", action="store_true", help="ignore interval gating")

    rec = sub.add_parser("reconcile", help="full non-destructive reconciliation")
    rec.add_argument("--repo", required=True)
    rec.add_argument("--apply", action="store_true")

    sub.add_parser("status", help="show mapping and lag")
    conflicts = sub.add_parser("conflicts", help="list conflicts")
    conflicts.add_argument("--all", action="store_true", help="include resolved")

    resolve = sub.add_parser("resolve-conflict", help="resolve one conflict explicitly")
    resolve.add_argument("--id", type=int, required=True)
    resolve.add_argument("--resolution", required=True)
    resolve.add_argument(
        "--accept", choices=("local", "remote"), default="local",
        help="keep the Forgejo value (default) or let the next sync write GitHub's",
    )
    resolve.add_argument("--confirm", action="store_true")

    report = sub.add_parser("export-report", help="export coverage report")
    report.add_argument("--output")

    backup = sub.add_parser("backup-state", help="consistent SQLite backup")
    backup.add_argument("--output", required=True)

    return parser


def reorder_argv(argv: list[str]) -> list[str]:
    """Allow global options before or after the subcommand."""
    globals_: list[str] = []
    rest: list[str] = []
    it = iter(argv)
    for arg in it:
        if arg in ("-c", "--config"):
            globals_.extend([arg, next(it)])
        elif arg.startswith("--config="):
            globals_.append(arg)
        elif arg == "--json":
            globals_.append(arg)
        else:
            rest.append(arg)
    return globals_ + rest


@contextmanager
def runtime_for(
    config: Config,
    *,
    dry_run: bool,
    lock: bool = True,
    require_tokens: bool = True,
    with_clients: bool = True,
) -> Iterator[Runtime]:
    lock_obj = ProcessLock(config.storage.state_db + ".lock") if lock else None
    if lock_obj is not None:
        lock_obj.acquire()
    temp_path: str | None = None
    state: State | None = None
    rt: Runtime | None = None
    try:
        if dry_run:
            base = State(config.storage.state_db)
            temp_path = config.storage.state_db + f".dryrun.{os.getpid()}"
            base.backup(temp_path)
            base.close()
            state = State(temp_path)
        else:
            state = State(config.storage.state_db)
        rt = Runtime(
            config, dry_run=dry_run, state=state,
            require_tokens=require_tokens, with_clients=with_clients,
        )
        yield rt
    finally:
        if rt is not None:
            rt.close()
        if state is not None:
            state.close()
        if temp_path:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(temp_path + suffix)
                except FileNotFoundError:
                    pass
        if lock_obj is not None:
            lock_obj.release()


def _emit(args: argparse.Namespace, data: Any, human: str | None = None) -> None:
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, ensure_ascii=False, default=str))
    else:
        print(human if human is not None else json.dumps(data, indent=2, ensure_ascii=False, default=str))


def _repo_row(rt: Runtime, repo: str) -> dict[str, Any]:
    row = rt.state.get_repo_by_gh_name(rt.config.github.organization, repo)
    if row is None:
        raise GitBridgeError(
            f"repository {repo!r} not discovered; run `gitbridge discover` first",
            code="not_discovered",
        )
    return row


def _require_allowed(config: Config, repo: str) -> None:
    if not repo_is_allowed(config, repo):
        raise SecurityError(
            f"repository {repo!r} is not allowlisted (safety.repo_allowlist) and allow_all=false"
        )


# ------------------------------------------------------------------ commands

def cmd_doctor(args: argparse.Namespace, config: Config) -> int:
    with runtime_for(config, dry_run=True, require_tokens=True) as rt:
        result = run_doctor(rt)
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    else:
        for check in result["checks"]:
            print(f"{check['status'].upper():5} {check['name']}: {check['detail']}")
    return 0 if result["ok"] else 1


def cmd_discover(args: argparse.Namespace, config: Config) -> int:
    with runtime_for(config, dry_run=False) as rt:
        result = discover(rt)
    _emit(args, result)
    return 0


def cmd_plan(args: argparse.Namespace, config: Config) -> int:
    repo = resolve_repo_selector(config, args.repo)
    with runtime_for(config, dry_run=True) as rt:
        result = plan_repo(rt, repo)
    _emit(args, result)
    return 0


def cmd_bootstrap(args: argparse.Namespace, config: Config) -> int:
    repo = resolve_repo_selector(config, args.repo)
    _require_allowed(config, repo)
    if args.apply:
        with runtime_for(config, dry_run=False) as rt:
            result = bootstrap_repo(rt, repo, apply=True)
            row = _repo_row(rt, repo)
            result["initial_sync"] = sync_repo(rt, row, force=True, reconcile_if_due=False)
        _emit(args, result)
        return 1 if has_errors({repo: result["initial_sync"]}) else 0
    else:
        with runtime_for(config, dry_run=True) as rt:
            result = bootstrap_repo(rt, repo, apply=False)
    _emit(args, result)
    return 0


def cmd_adopt(args: argparse.Namespace, config: Config) -> int:
    repo = resolve_repo_selector(config, args.repo)
    _require_allowed(config, repo)
    if not args.confirm_adopt:
        raise GitBridgeError(
            "adoption requires --confirm-adopt after reviewing `gitbridge plan --repo`",
            code="confirmation_required",
        )
    with runtime_for(config, dry_run=False) as rt:
        result = bootstrap_repo(
            rt, repo, apply=True, adopt_confirm=True, make_private=args.make_private,
            accept_webhooks=args.accept_webhooks,
        )
        row = _repo_row(rt, repo)
        result["initial_sync"] = sync_repo(rt, row, force=True, reconcile_if_due=False)
    _emit(args, result)
    return 1 if has_errors({repo: result["initial_sync"]}) else 0


def run_sync(
    config: Config, *, repo: str = "", selected: bool = False, apply: bool, force: bool = False
) -> dict[str, Any]:
    """One recorded cycle over a repository, the selection or everything."""
    with runtime_for(config, dry_run=not apply) as rt:
        run_id = rt.state.start_run("sync")
        try:
            if repo:
                _require_allowed(config, repo)
                results = {repo: sync_repo(rt, _repo_row(rt, repo), force=True)}
            elif selected:
                results = sync_selected(rt, force=force)
            else:
                results = sync_all(rt, force=force)
        except Exception as exc:
            rt.state.finish_run(run_id, status="error", stats=rt.stats.as_dict(), error=str(exc))
            raise
        status = "error" if has_errors(results) else ("ok" if apply else "dry_run")
        rt.state.finish_run(run_id, status=status, stats={"result": results, **rt.stats.as_dict()})
    return results


def cmd_sync(args: argparse.Namespace, config: Config) -> int:
    repo = resolve_repo_selector(config, args.repo) if args.repo else ""
    results = run_sync(config, repo=repo, selected=args.selected, apply=args.apply, force=args.force)
    _emit(args, {"dry_run": not args.apply, "results": results})
    return 1 if has_errors(results) else 0


def cmd_console(args: argparse.Namespace) -> int:
    """No arguments: wizard if unconfigured, otherwise just the status."""
    from . import console

    if not os.path.exists(args.config):
        if not console.interactive():
            raise ConfigError(f"not configured ({args.config} missing); run `gitbridge` in a terminal")
        console.run_wizard(args.config)
        return 0
    config = load_config(args.config)
    if args.command is None:
        console.show_status(config)
        return 0
    if not console.interactive():
        raise ConfigError("`gitbridge config` needs a terminal")
    console.run_menu(config)
    return 0


def cmd_reconcile(args: argparse.Namespace, config: Config) -> int:
    repo = resolve_repo_selector(config, args.repo)
    _require_allowed(config, repo)
    dry = not args.apply
    with runtime_for(config, dry_run=dry) as rt:
        row = _repo_row(rt, repo)
        result = reconcile_repo(rt, row, apply=not dry)
    _emit(args, {"dry_run": dry, **result})
    return 1 if result["failed"] else 0


def cmd_status(args: argparse.Namespace, config: Config) -> int:
    with runtime_for(
        config, dry_run=False, lock=False, require_tokens=False, with_clients=False
    ) as rt:
        result = status_report(rt)
    _emit(args, result)
    return 0


def cmd_conflicts(args: argparse.Namespace, config: Config) -> int:
    state = State(config.storage.state_db)
    try:
        rows = state.list_conflicts(open_only=not args.all)
    finally:
        state.close()
    _emit(args, rows)
    return 0


def cmd_resolve_conflict(args: argparse.Namespace, config: Config) -> int:
    if not args.confirm:
        raise GitBridgeError("use --confirm to resolve a conflict", code="confirmation_required")
    lock = ProcessLock(config.storage.state_db + ".lock")
    lock.acquire()
    try:
        state = State(config.storage.state_db)
        try:
            state.resolve_conflict(args.id, args.resolution, args.accept)
        finally:
            state.close()
    finally:
        lock.release()
    _emit(args, {"resolved": args.id, "accept": args.accept})
    return 0


def cmd_export_report(args: argparse.Namespace, config: Config) -> int:
    with runtime_for(
        config, dry_run=False, lock=False, require_tokens=False, with_clients=False
    ) as rt:
        report = export_report(rt)
    output = write_report(report, args.output)
    if args.output:
        print(f"report written to {output}")
    else:
        print(output)
    return 0


def cmd_backup_state(args: argparse.Namespace, config: Config) -> int:
    state = State(config.storage.state_db)
    try:
        state.backup(args.output)
    finally:
        state.close()
    _emit(args, {"backup": args.output})
    return 0


COMMANDS = {
    "doctor": cmd_doctor,
    "discover": cmd_discover,
    "plan": cmd_plan,
    "bootstrap": cmd_bootstrap,
    "adopt": cmd_adopt,
    "sync": cmd_sync,
    "reconcile": cmd_reconcile,
    "status": cmd_status,
    "conflicts": cmd_conflicts,
    "resolve-conflict": cmd_resolve_conflict,
    "export-report": cmd_export_report,
    "backup-state": cmd_backup_state,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(reorder_argv(list(sys.argv[1:] if argv is None else argv)))
    try:
        if args.command in (None, "config"):
            return cmd_console(args)
        config = load_config(args.config)
        return COMMANDS[args.command](args, config)
    except GitBridgeError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(exc), "code": exc.code}, ensure_ascii=False))
        else:
            print(f"error [{exc.code}]: {exc}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print()
        return 130
    except Exception as exc:  # noqa: BLE001 - never leak a traceback with private data
        if os.environ.get("GITBRIDGE_DEBUG") == "1":
            raise
        from .security import redact

        print(f"error [internal]: {type(exc).__name__}: {redact(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
