import json
import time
from typing import Any, cast

import httpx

from packages.tuya_common.exceptions import (
    TuyaApiException,
    TuyaPermissionDeniedException,
    TuyaRateLimitException,
    TuyaSignatureInvalidException,
    TuyaTokenExpiredException,
)
from packages.tuya_crypto.signer import TuyaSigner

from ..auth.token_manager import AsyncTuyaTokenManager
from ..router.region_router import RegionRouter
from ..throttler.rate_limiter import AsyncRateLimiter


class CircuitBreaker:
    """Async Circuit Breaker to prevent cascading failures to Tuya Cloud."""

    def __init__(self, failure_threshold: int = 5, recovery_timeout_s: float = 30.0) -> None:
        self.failure_threshold = failure_threshold
        self.recovery_timeout_s = recovery_timeout_s
        self.failure_count = 0
        self.last_failure_time = 0.0
        self.state = "CLOSED"  # CLOSED, OPEN, HALF_OPEN

    def record_success(self) -> None:
        self.failure_count = 0
        self.state = "CLOSED"

    def record_failure(self) -> None:
        self.failure_count += 1
        self.last_failure_time = time.time()
        if self.failure_count >= self.failure_threshold:
            self.state = "OPEN"

    def can_execute(self) -> bool:
        if self.state == "CLOSED":
            return True
        if self.state == "OPEN":
            if (time.time() - self.last_failure_time) > self.recovery_timeout_s:
                self.state = "HALF_OPEN"
                return True
            return False
        if self.state == "HALF_OPEN":
            return True
        return True


class TuyaHttpClient:
    """
    Centralized HTTP client orchestrating Signing, Token Lifecycle,
    Dynamic Multi-Region Routing, Rate Limiting and Circuit Breaking.
    """

    def __init__(
        self,
        client_id: str,
        secret: str,
        token_manager: AsyncTuyaTokenManager,
        region_router: RegionRouter,
        rate_limiter: AsyncRateLimiter,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.client_id = client_id
        self.secret = secret
        self.token_manager = token_manager
        self.region_router = region_router
        self.rate_limiter = rate_limiter
        self.http_client = http_client or httpx.AsyncClient(timeout=15.0)
        self.circuit_breaker = CircuitBreaker()

    async def request(
        self,
        method: str,
        path: str,
        region: str | None = None,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Executes an authenticated, signed, rate-limited and resilient HTTP call to Tuya Cloud.
        """
        if not self.circuit_breaker.can_execute():
            raise TuyaApiException("Tuya Client Circuit Breaker is OPEN due to repeated upstream failures")

        # 1. Rate limiter token acquisition
        await self.rate_limiter.acquire(key_suffix=region or "default")

        # 2. Base URL & full URL computation
        base_url = self.region_router.get_base_url(region)
        formatted_path = path if path.startswith("/") else f"/{path}"

        # Construct query string for signature
        query_str = ""
        if params:
            query_str = "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        url_with_query = f"{formatted_path}{query_str}"
        full_url = f"{base_url}{url_with_query}"

        # 3. Retrieve valid access token
        access_token = await self.token_manager.get_access_token()

        # 4. Serialize body
        body_bytes = json.dumps(json_body).encode("utf-8") if json_body is not None else None

        # 5. Sign Request
        headers = TuyaSigner.sign_request(
            client_id=self.client_id,
            secret=self.secret,
            method=method,
            url=url_with_query,
            body=body_bytes,
            access_token=access_token,
        )
        headers["Content-Type"] = "application/json"

        # 6. Execute Request
        try:
            response = await self.http_client.request(
                method=method,
                url=full_url,
                headers=headers,
                content=body_bytes,
            )
            self.circuit_breaker.record_success()
        except Exception as exc:
            self.circuit_breaker.record_failure()
            raise TuyaApiException(f"Network error calling Tuya Cloud API: {exc}") from exc

        # 7. Parse response and translate error codes
        try:
            data = response.json()
        except Exception as exc:
            raise TuyaApiException(
                f"Invalid JSON from Tuya API (status {response.status_code}): {response.text}"
            ) from exc

        if not data.get("success", False):
            code = data.get("code")
            msg = data.get("msg", "Unknown error")
            if code == 1004:
                raise TuyaSignatureInvalidException(f"Tuya Signature Invalid: {msg}", code=code)
            elif code == 1010:
                raise TuyaTokenExpiredException(f"Tuya Token Expired or Invalid: {msg}", code=code)
            elif code == 1106:
                raise TuyaPermissionDeniedException(f"Tuya Permission Denied: {msg}", code=code)
            elif code in (429, 28841105):
                raise TuyaRateLimitException(f"Tuya QPS Rate Limit Exceeded: {msg}", code=code)
            else:
                raise TuyaApiException(f"Tuya API Error [{code}]: {msg}", code=code)

        return cast(dict[str, Any], data)
