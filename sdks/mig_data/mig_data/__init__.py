"""mig_data — Python client for the Market Insight Global data API."""
from .client import MIGClient, AsyncMIGClient, MIGError, QuotaExceeded, AuthError, request_free_key

__version__ = "1.0.0"
__all__ = ["MIGClient", "AsyncMIGClient", "MIGError", "QuotaExceeded", "AuthError", "request_free_key"]
