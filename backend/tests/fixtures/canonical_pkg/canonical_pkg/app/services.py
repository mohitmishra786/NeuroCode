"""Services using aliases, constructors and self-calls."""

from canonical_pkg.app.models import Admin, User
from canonical_pkg.store.persistence import save as save_persist
from ..store.cache import save as save_cache


class Service:
    """Service class."""

    def __init__(self) -> None:
        self.user = User("seed")

    def register(self, name: str) -> User:
        user = User(name)
        save_cache(name)
        self.publish(user)
        return user

    def publish(self, user: User) -> None:
        save_persist(user.display_name())


def report(name: str) -> bool:
    svc = Service()
    user = svc.register(name)
    admin = Admin(user)
    return admin.can_manage()
