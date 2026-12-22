import pytest

from gitbridge.errors import SecurityError
from gitbridge.refs import RefMapper, decode_ref_component, encode_ref_component


def test_roundtrip_plain():
    for name in ["main", "feature/x", "release-1.2.3", "a_b-c.d"]:
        assert decode_ref_component(encode_ref_component(name)) == name


def test_roundtrip_unicode():
    for name in ["ñandú", "日本語", "emoji-🚀"]:
        assert decode_ref_component(encode_ref_component(name)) == name


def test_hierarchical_collision_avoided():
    assert encode_ref_component("foo") != encode_ref_component("foo/bar")
    assert "/" not in encode_ref_component("foo/bar")


def test_percent_is_escaped():
    assert encode_ref_component("a%b") == "a%25b"
    assert decode_ref_component("a%25b") == "a%b"


def test_unsafe_names_rejected():
    with pytest.raises(SecurityError):
        encode_ref_component("")
    with pytest.raises(SecurityError):
        encode_ref_component("-leading")
    with pytest.raises(SecurityError):
        encode_ref_component("bad\nname")


def test_mapper_namespaces_distinct():
    m = RefMapper()
    assert m.branch_ref("main") == "refs/heads/upstream/branches/main"
    assert m.pr_ref(7) == "refs/heads/upstream/pr/7"
    assert m.tag_ref("v1.0") == "refs/tags/upstream/v1.0"
    assert m.archive_branch_ref("main", "a" * 40).startswith("refs/heads/upstream-history/branches/main/")
    with pytest.raises(SecurityError):
        m.pr_ref(0)
