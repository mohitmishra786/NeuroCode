"""Circular import A."""

from canonical_pkg.app import circular_b


def start() -> str:
    return circular_b.finish()
