import platform


def test_trial() -> None:
    assert platform.machine() in ("x86_64", "aarch64")
