"""OKF Wiki CLI."""


def __getattr__(name: str) -> str:
    if name == "__version__":
        from importlib.metadata import version

        return version("okf-wiki")
    raise AttributeError(name)
