from typing import Any


class TuyaBaseException(Exception):
    """Base exception for all Tuya platform operations."""

    def __init__(self, message: str, code: int | None = None, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details or {}


class TuyaApiException(TuyaBaseException):
    """Standard API error returned by Tuya Cloud."""

    pass


class TuyaPermissionDeniedException(TuyaApiException):
    """Raised when Tuya returns permission denied (e.g. code 1106)."""

    pass


class TuyaSignatureInvalidException(TuyaApiException):
    """Raised when Tuya signature check fails (code 1004)."""

    pass


class TuyaTokenExpiredException(TuyaApiException):
    """Raised when Tuya token is invalid or expired (code 1010)."""

    pass


class TuyaRateLimitException(TuyaApiException):
    """Raised when Tuya rate limit (QPS) is exceeded."""

    pass


class OptimisticLockException(TuyaBaseException):
    """Raised when concurrent modification conflict is detected (OCC version mismatch)."""

    def __init__(self, entity_name: str, entity_id: str, current_version: int, expected_version: int) -> None:
        msg = f"Optimistic lock conflict on {entity_name}:{entity_id}. Version in DB is {current_version}, expected {expected_version}"
        super().__init__(
            msg, code=409, details={"entity": entity_name, "id": entity_id, "current_version": current_version}
        )


class ControllableDeviceQuotaExceededException(TuyaBaseException):
    """Raised when account tier device limit is exceeded."""

    pass


class UnsupportedRegionException(TuyaBaseException):
    """Raised when an invalid or unconfigured Tuya region is requested."""

    pass
