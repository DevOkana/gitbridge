"""Static guarantees: no GitHub write surface, no shell, no GraphQL."""

import pathlib
import re

PACKAGE = pathlib.Path(__file__).resolve().parents[2] / "gitbridge"


def sources():
    return sorted(PACKAGE.glob("*.py"))


def test_no_graphql_anywhere():
    for path in sources():
        text = path.read_text()
        assert "graphql" not in text.lower(), f"{path.name} mentions GraphQL"


def test_no_shell_true():
    for path in sources():
        assert "shell=True," not in path.read_text(), f"{path.name} uses shell=True"


def test_github_module_has_no_mutating_calls():
    text = (PACKAGE / "github.py").read_text()
    for method in ("post(", "patch(", "put(", "delete("):
        assert f".{method}" not in text, f"github.py calls {method}"
    assert "READ_ONLY_METHODS" in text


def test_forgejo_client_only_targets_configured_host():
    text = (PACKAGE / "forgejo.py").read_text()
    assert "https://" not in text
    assert "http://" not in text


def test_no_mirror_push_flags():
    # Only git_ops assembles push argv; no global/mirror refspecs may appear.
    text = (PACKAGE / "git_ops.py").read_text()
    for flag in ("--mirror", "--all", "--tags"):
        assert f'"{flag}"' not in text, f"git_ops.py uses {flag}"


def test_no_token_logging():
    for path in sources():
        text = path.read_text()
        for match in re.finditer(r"(print|log|logger)\([^\n]*reveal\(\)", text):
            raise AssertionError(f"{path.name} may log a token: {match.group(0)}")
