"""First module named worker.py; calls the cache save."""

from ...store.cache import save


def work(key: str) -> str:
    return save(key)
