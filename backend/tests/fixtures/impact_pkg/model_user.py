from models import SqlRepo


def open_repo() -> SqlRepo:
    return SqlRepo()
