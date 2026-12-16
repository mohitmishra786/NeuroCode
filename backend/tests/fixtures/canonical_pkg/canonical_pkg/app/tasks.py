"""Second module named work in a different package; calls the other save."""

from canonical_pkg.store.persistence import save


def work(data: str) -> str:
    return save(data)
