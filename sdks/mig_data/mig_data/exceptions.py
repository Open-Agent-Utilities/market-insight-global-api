class MIGError(Exception):
    """Base error for MIG API failures."""


class AuthError(MIGError):
    """Invalid or disabled API key."""


class QuotaExceeded(MIGError):
    """Monthly quota exhausted. payload carries upgrade options."""

    def __init__(self, message: str, payload: dict | None = None):
        super().__init__(message)
        self.payload = payload or {}
