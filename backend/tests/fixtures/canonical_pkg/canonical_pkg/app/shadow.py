"""Local definition shadows the import."""

from canonical_pkg.store.persistence import save


def save(local_data: str) -> str:
    return local_data


def run(data: str) -> str:
    return save(data)
