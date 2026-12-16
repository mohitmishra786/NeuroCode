"""Dynamic attribute access and unresolved calls."""


def process(obj) -> str:
    """Dynamic dispatch; must stay unresolved."""
    return obj.reload()


def shout(value: str) -> str:
    print(value)
    return value.upper()
