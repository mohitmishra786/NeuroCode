from service import run


def test_run() -> None:
    assert run() == "row"
