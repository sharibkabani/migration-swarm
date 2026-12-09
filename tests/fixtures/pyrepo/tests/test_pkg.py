import pytest

import pkg


def test_shout():
    assert pkg.shout("hi") == "HI"
    assert pkg.shout("hi", times=2) == "HI HI"
    assert pkg.shout("fish") == "fish"


def test_uncountables_are_shared_state():
    pkg.UNCOUNTABLES.add("moose")
    try:
        assert pkg.shout("moose") == "moose"
    finally:
        pkg.UNCOUNTABLES.discard("moose")


def test_clamp():
    assert pkg.clamp(15, 0, 10) == 10
    with pytest.raises(pkg.ClampError):
        pkg.clamp(1, 5, 0)
    assert issubclass(pkg.ClampError, ValueError)


def test_summary():
    assert pkg.summary("go", 42) == "GO: 10"
