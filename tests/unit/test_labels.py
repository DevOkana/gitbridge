from gitbridge.forgejo_sync import MAX_LABEL_NAME, managed_label_name, managed_state_label


def test_short_label_namespaced():
    assert managed_label_name("bug") == "github:bug"


def test_long_label_truncated_deterministically():
    name = "a-very-long-label-name-" * 5
    first = managed_label_name(name)
    second = managed_label_name(name)
    assert first == second
    assert len(first) <= MAX_LABEL_NAME
    assert first.startswith("github:")


def test_long_labels_do_not_collide():
    base = "x" * 60
    assert managed_label_name(base + "1") != managed_label_name(base + "2")


def test_state_label():
    assert managed_state_label("merged") == "github:state:merged"
