"""mig_data — Python client for the Market Insight Global data API."""
from .client import (
    AsyncMIGClient, AuthError, MIGClient, MIGError, QuotaExceeded,
    begin_free_key_signup, confirm_free_key_signup, request_free_key,
)

__version__ = "1.1.0"
__all__ = [
    "MIGClient", "AsyncMIGClient", "MIGError", "QuotaExceeded", "AuthError",
    "begin_free_key_signup", "confirm_free_key_signup", "request_free_key",
]
