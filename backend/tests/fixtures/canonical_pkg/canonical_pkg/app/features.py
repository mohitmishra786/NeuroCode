"""Decorators, async, static/class methods, nested functions."""
import functools


def wrapper(func):
    return func


@wrapper
def decorated() -> str:
    return "decorated"


async def fetch() -> str:
    return "fetched"


class Registry:
    version = 1

    def instance_method(self) -> str:
        return "instance"

    @staticmethod
    def static_method() -> str:
        return "static"

    @classmethod
    def create(cls) -> "Registry":
        return Registry()

    def outer(self) -> str:
        def inner() -> str:
            return "inner"

        return inner()


def use() -> str:
    return decorated() + fetch()
