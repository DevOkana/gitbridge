"""Safe Git subprocess layer.

* never ``shell=True``; arguments are always passed as a list
* controlled environment (no global/system config, no prompts)
* HTTPS-only transports (file:// only when an explicit test policy allows it)
* redirects disabled at the Git HTTP layer
* credentials via askpass helper, never in argv, URLs or logs
* no auto-push of tags/branches: every refspec is explicit and validated
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from typing import Iterable

from .errors import GitError, SecurityError
from .security import UrlPolicy, ensure_private_dir, redact

_ASKPASS_SCRIPT = """#!/usr/bin/env python3
import os, sys
prompt = sys.argv[1] if len(sys.argv) > 1 else ""
token_file = os.environ.get("GITBRIDGE_ASKPASS_TOKEN_FILE", "")
username = os.environ.get("GITBRIDGE_ASKPASS_USERNAME", "x-access-token")
token = ""
if token_file:
    try:
        with open(token_file, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError:
        token = ""
if "username" in prompt.lower():
    print(username)
elif "password" in prompt.lower():
    print(token)
else:
    print(username if "user" in prompt.lower() else token)
"""

_REFSPEC_RE = re.compile(r"^\+?[A-Za-z0-9._/%~^@{}\-]+:[A-Za-z0-9._/%~^@{}\-]+$")


@dataclass(frozen=True)
class BotIdentity:
    name: str = "GitBridge"
    email: str = "gitbridge@localhost"


class GitRunner:
    def __init__(
        self,
        *,
        policy: UrlPolicy,
        push_policy: UrlPolicy | None = None,
        runtime_dir: str,
        ca_file: str = "",
        timeout: int = 300,
        identity: BotIdentity = BotIdentity(),
    ):
        self.policy = policy
        self.push_policy = push_policy or policy
        self.runtime_dir = runtime_dir
        self.ca_file = ca_file
        self.timeout = timeout
        self.identity = identity
        ensure_private_dir(runtime_dir)
        self._hooks_dir = os.path.join(runtime_dir, "empty-hooks")
        os.makedirs(self._hooks_dir, mode=0o700, exist_ok=True)
        self._askpass = os.path.join(runtime_dir, "askpass.py")
        if not os.path.exists(self._askpass):
            with open(self._askpass, "w", encoding="utf-8") as fh:
                fh.write(_ASKPASS_SCRIPT)
            os.chmod(self._askpass, 0o700)
        self._home = os.path.join(runtime_dir, "home")
        ensure_private_dir(self._home)

    # ------------------------------------------------------------------ env
    def _base_env(self) -> dict[str, str]:
        protocols = ["https"]
        if self.policy.allow_http_loopback:
            protocols.append("http")
        if self.policy.allow_file:
            protocols.append("file")
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": self._home,
            "XDG_CONFIG_HOME": os.path.join(self._home, ".config"),
            "LC_ALL": "C.UTF-8",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_ASKPASS": self._askpass,
            "GIT_HTTP_LOW_SPEED_LIMIT": "1000",
            "GIT_HTTP_LOW_SPEED_TIME": str(self.timeout),
            "GIT_HTTP_MAX_REDIRECTS": "0",
            "GIT_ALLOW_PROTOCOL": ":".join(protocols),
            "GIT_AUTHOR_NAME": self.identity.name,
            "GIT_AUTHOR_EMAIL": self.identity.email,
            "GIT_COMMITTER_NAME": self.identity.name,
            "GIT_COMMITTER_EMAIL": self.identity.email,
        }
        return env

    def _config_args(self) -> list[str]:
        args = [
            "-c", "credential.helper=",
            "-c", f"core.askPass={self._askpass}",
            "-c", "http.followRedirects=false",
            "-c", "http.sslVerify=true",
            "-c", f"core.hooksPath={self._hooks_dir}",
            "-c", "protocol.ext.allow=never",
            "-c", f"protocol.file.allow={'always' if self.policy.allow_file else 'never'}",
            "-c", "submodule.recurse=false",
            "-c", "fetch.recurseSubmodules=no",
            "-c", "advice.detachedHead=false",
            "-c", "init.defaultBranch=main",
        ]
        if self.ca_file:
            args += ["-c", f"http.sslCAInfo={self.ca_file}"]
        return args

    def run(
        self,
        args: Iterable[str],
        *,
        cwd: str | None = None,
        token_file: str | None = None,
        token_username: str = "x-access-token",
        timeout: int | None = None,
        check: bool = True,
        input_bytes: bytes | None = None,
    ) -> subprocess.CompletedProcess:
        argv = ["git"] + self._config_args() + [str(a) for a in args]
        env = self._base_env()
        if token_file:
            env["GITBRIDGE_ASKPASS_TOKEN_FILE"] = token_file
            env["GITBRIDGE_ASKPASS_USERNAME"] = token_username
        try:
            proc = subprocess.run(
                argv,
                cwd=cwd,
                env=env,
                input=input_bytes,
                capture_output=True,
                timeout=timeout or self.timeout,
                shell=False,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise GitError("git command timed out", args=list(args)) from None
        if check and proc.returncode != 0:
            stderr = redact(proc.stderr.decode("utf-8", "replace"))[-2000:]
            raise GitError(
                f"git {args[0] if args else ''} failed with exit {proc.returncode}",
                args=list(args),
                stderr=stderr,
            )
        return proc

    # -------------------------------------------------------------- remotes
    def validate_remote(self, url: str) -> None:
        self.policy.validate_git_remote(url)

    def ls_remote(self, url: str, patterns: list[str], *, token_file: str | None = None, username: str = "x-access-token") -> dict[str, str]:
        self.validate_remote(url)
        proc = self.run(
            ["ls-remote", "--", url, *patterns],
            token_file=token_file,
            token_username=username,
        )
        result: dict[str, str] = {}
        for line in proc.stdout.decode("utf-8", "replace").splitlines():
            if not line.strip():
                continue
            sha, _, ref = line.partition("\t")
            result[ref] = sha
        return result

    def fetch(
        self,
        url: str,
        refspecs: list[str],
        *,
        cwd: str,
        token_file: str | None = None,
        username: str = "x-access-token",
        prune: bool = False,
        force: bool = True,
    ) -> None:
        self.validate_remote(url)
        if not refspecs:
            raise SecurityError("fetch requires explicit refspecs")
        args = ["fetch", "--no-tags", "--no-recurse-submodules", "--quiet"]
        if prune:
            args.append("--prune")
        args.append("--")
        args.append(url)
        for refspec in refspecs:
            if "*" in refspec:
                raise SecurityError("wildcard fetch refspecs are not allowed")
            src, sep, dst = refspec.partition(":")
            src = src.removeprefix("+")
            if not sep or not src.startswith("refs/") or not dst.startswith("refs/cache/"):
                raise SecurityError(f"fetch refspec must map a source ref to refs/cache/: {refspec!r}")
            args.append(("+" if force else "") + src + ":" + dst)
        self.run(args, cwd=cwd, token_file=token_file, token_username=username)

    def push(
        self,
        url: str,
        refspecs: list[str],
        *,
        cwd: str,
        token_file: str | None = None,
        username: str = "x-access-token",
        force_with_lease: dict[str, str] | None = None,
        dry_run: bool = False,
    ) -> str:
        self.push_policy.validate_git_remote(url)
        if not refspecs:
            raise SecurityError("push requires explicit refspecs")
        args = ["push", "--porcelain", "--no-verify"]
        if dry_run:
            args.append("--dry-run")
        for dest, expected in (force_with_lease or {}).items():
            if not dest.startswith("refs/heads/"):
                raise SecurityError(f"force-with-lease is only allowed on managed branches: {dest}")
            args.append(f"--force-with-lease={dest}:{expected}")
        args.append("--")
        args.append(url)
        for refspec in refspecs:
            if "*" in refspec or refspec.startswith("+"):
                raise SecurityError(f"push refspec must be explicit and non-forced: {refspec!r}")
            if not _REFSPEC_RE.match(refspec):
                raise SecurityError(f"invalid push refspec: {refspec!r}")
            src, _, dst = refspec.partition(":")
            if not src.startswith("refs/") or not dst.startswith("refs/"):
                raise SecurityError(f"push refspec must use full refs: {refspec!r}")
            args.append(refspec)
        proc = self.run(args, cwd=cwd, token_file=token_file, token_username=username)
        output = proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")
        return redact(output)

    # ------------------------------------------------------------- local ops
    def init_bare(self, path: str) -> None:
        if os.path.exists(os.path.join(path, "HEAD")):
            return
        os.makedirs(path, mode=0o700, exist_ok=True)
        proc = self.run(["init", "--bare", "--quiet", path], check=False)
        if proc.returncode != 0:
            # git init wants an existing empty dir; ensure clean retry
            raise GitError(
                "git init --bare failed",
                args=["init", "--bare", path],
                stderr=redact(proc.stderr.decode("utf-8", "replace")),
            )
        self.run(["config", "core.hooksPath", self._hooks_dir], cwd=path)
        self.run(["config", "gc.auto", "0"], cwd=path)
        self.run(["config", "http.followRedirects", "false"], cwd=path)

    def rev_parse(self, cwd: str, ref: str) -> str:
        proc = self.run(["rev-parse", "--verify", "--quiet", ref], cwd=cwd, check=False)
        if proc.returncode != 0:
            raise GitError(f"ref not found: {ref}", args=["rev-parse", ref])
        return proc.stdout.decode().strip()

    def rev_parse_optional(self, cwd: str, ref: str) -> str | None:
        proc = self.run(["rev-parse", "--verify", "--quiet", ref], cwd=cwd, check=False)
        if proc.returncode != 0:
            return None
        return proc.stdout.decode().strip()

    def is_ancestor(self, cwd: str, old: str, new: str) -> bool:
        """True only when moving ``old`` to ``new`` is a verified fast-forward."""
        proc = self.run(["merge-base", "--is-ancestor", old, new], cwd=cwd, check=False)
        return proc.returncode == 0

    def check_ref_format(self, ref: str) -> bool:
        proc = self.run(["check-ref-format", ref], check=False)
        return proc.returncode == 0

    def for_each_ref(self, cwd: str, pattern: str) -> dict[str, str]:
        proc = self.run(
            ["for-each-ref", "--format=%(refname) %(objectname)", pattern], cwd=cwd
        )
        result = {}
        for line in proc.stdout.decode().splitlines():
            if line.strip():
                ref, _, sha = line.partition(" ")
                result[ref] = sha
        return result

    def empty_commit(self, cwd: str, message: str) -> str:
        tree = self.run(["mktree"], cwd=cwd, input_bytes=b"").stdout.decode().strip()
        sha = self.run(["commit-tree", tree, "-m", message], cwd=cwd).stdout.decode().strip()
        return sha
