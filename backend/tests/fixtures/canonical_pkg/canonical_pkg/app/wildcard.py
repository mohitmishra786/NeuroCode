"""Wildcard imports must not create speculative symbol edges."""

from canonical_pkg.store.persistence import *


def use() -> str:
    return load()
