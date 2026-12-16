"""Models with inheritance and nesting."""


class User:
    """A user."""

    def __init__(self, name: str) -> None:
        self.name = name

    def display_name(self) -> str:
        return self.name


class Admin(User):
    """Admin user."""

    def can_manage(self) -> bool:
        return True


class Outer:
    """Nesting demo."""

    class Inner:
        def run(self) -> str:
            return "inner"

    def helper(self) -> str:
        return "outer"
