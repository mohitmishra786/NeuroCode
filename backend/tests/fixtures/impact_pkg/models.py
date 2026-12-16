class BaseRepo:
    def ping(self) -> str:
        return "ok"


class SqlRepo(BaseRepo):
    def execute(self) -> str:
        return "sql"

    def query(self) -> str:
        return self.execute()
