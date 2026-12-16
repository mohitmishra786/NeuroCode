"""Circular import B."""

from canonical_pkg.app.circular_a import start


def finish() -> str:
    return start()
