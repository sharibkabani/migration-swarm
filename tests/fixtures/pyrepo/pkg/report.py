"""Uses both leaves."""

from pkg.calc import clamp
from pkg.text import shout


def summary(word, score):
    return f"{shout(word)}: {clamp(score, 0, 10)}"
