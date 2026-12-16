from database import read


def fetch() -> str:
    return read()


def unrelated_sibling() -> str:
    return "sibling"
