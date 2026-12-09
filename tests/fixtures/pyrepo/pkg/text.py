"""String helpers."""

UNCOUNTABLES = {"fish", "sheep"}


def shout(word, times=1):
    """Upper-case `word`, repeated; uncountable words are left alone."""
    if word.lower() in UNCOUNTABLES:
        return word
    return " ".join([word.upper()] * times)
