from gitbridge import markers


def test_marker_deterministic_and_parseable():
    a = markers.make_marker("issue", github_repo_id=1, github_issue_id=2)
    b = markers.make_marker("issue", github_issue_id=2, github_repo_id=1)
    assert a == b
    parsed = markers.parse_marker("prefix\n" + a + "\nbody")
    assert parsed == {
        "version": "v1", "kind": "issue", "github_repo_id": "1", "github_issue_id": "2"
    }


def test_multiple_markers_detected():
    text = (
        markers.make_marker("issue", github_repo_id=1, github_issue_id=2)
        + "\n"
        + markers.make_marker("comment", github_repo_id=1, github_comment_id=9)
    )
    found = markers.find_markers(text)
    assert [m["kind"] for m in found] == ["issue", "comment"]


def test_remove_marker():
    marker = markers.make_marker("pr", github_repo_id=1, github_pr_id=5)
    assert markers.remove_marker(marker + "\nbody").strip() == "body"


def test_issue_body_contains_header_and_original():
    body = markers.issue_body(
        marker="<!-- m -->", html_url="https://github.com/o/r/issues/1",
        label="o/r#1", author="alice", created_at="2024-01-01T00:00:00Z", original="hello",
    )
    assert body.startswith("<!-- m -->")
    assert "Importado de GitHub" in body
    assert "`@alice`" in body
    assert "hello" in body


def test_state_comment_is_informative_only():
    body = markers.state_comment(
        marker="<!-- s -->", remote_state="merged", detail_lines=["x"], updated_at="now"
    )
    assert "merged" in body
    assert "No editar" in body
