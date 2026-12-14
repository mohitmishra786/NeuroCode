from cycle_b import pong


def ping(n: int) -> int:
    if n <= 0:
        return 0
    return pong(n - 1)
