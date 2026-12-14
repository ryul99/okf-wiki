"""User-facing exception types and stable exit codes."""


class OkfError(Exception):
    """Base error carrying the process exit code."""

    exit_code = 3
    code = "OPERATIONAL_ERROR"


class UsageError(OkfError):
    """Invalid command arguments or unsafe requested path."""

    exit_code = 2
    code = "USAGE_ERROR"


class OperationalError(OkfError):
    """Filesystem or parsing failure."""


class IdentityMismatch(OperationalError):
    code = "IDENTITY_MISMATCH"

    def __init__(self, concept: str) -> None:
        self.concept = concept
        super().__init__(f"content identity changed: {concept}")
