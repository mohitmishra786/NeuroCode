from cycle_a import ping


def pong(n: int) -> int:
    if n <= 0:
        return 0
    return ping(n - 1)
