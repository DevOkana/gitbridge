from gitbridge.merge import three_way


def test_remote_unchanged():
    assert three_way("a", "a", "a").action == "noop"
    assert three_way("a", "a", "b").action == "apply"


def test_local_only_change_is_not_overwritten():
    decision = three_way("a", "local", "b")
    assert decision.action == "conflict"
    assert decision.value == "local"


def test_already_equal():
    assert three_way("a", "b", "b").action == "noop"


def test_no_baseline():
    assert three_way(None, None, "r").action == "apply"
    assert three_way(None, "", "r").action == "apply"
    assert three_way(None, "local", "r").action == "conflict"


def test_local_untouched_applies_remote():
    decision = three_way("old", "old", "new")
    assert decision.action == "apply"
    assert decision.value == "new"
