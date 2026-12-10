import asyncio
import time
import uuid
from collections.abc import Callable

import httpx
import redis.asyncio as aioredis

from packages.tuya_common.exceptions import TuyaApiException
from packages.tuya_crypto.signer import TuyaSigner


class AsyncTuyaTokenManager:
    """
    Centralized Tuya OAuth Token Manager with distributed locking (Redlock)
    and concurrent renewal coalescence.
    """

    SAFE_EXPIRATION_THRESHOLD_SECONDS = 300  # 5 minutes buffer
    TOKEN_CACHE_KEY = "tuya:auth:access_token"
    TOKEN_EXPIRY_KEY = "tuya:auth:expire_at"
    LOCK_KEY = "tuya:auth:lock:token_renewal"
    LOCK_TIMEOUT_SECONDS = 10

    def __init__(
        self,
        client_id: str,
        secret: str,
        base_url_getter: Callable[[], str],
        redis_client: aioredis.Redis | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.client_id = client_id
        self.secret = secret
        self.base_url_getter = base_url_getter
        self.redis = redis_client
        self._http_client = http_client or httpx.AsyncClient(timeout=10.0)

        # In-memory token cache fallback
        self._mem_access_token: str | None = None
        self._mem_expire_at: float = 0.0
        self._mem_lock = asyncio.Lock()

        # Telemetry / verification stats
        self.http_fetch_count = 0

    async def get_access_token(self, force_refresh: bool = False) -> str:
        """
        Retrieves a valid Tuya access token, automatically acquiring a distributed lock
        to renew if expired or about to expire (< 300s).
        """
        now = time.time()

        # 1. Check Redis cache if available
        if self.redis and not force_refresh:
            try:
                cached_token = await self.redis.get(self.TOKEN_CACHE_KEY)
                cached_expiry = await self.redis.get(self.TOKEN_EXPIRY_KEY)
                if cached_token and cached_expiry:
                    expire_at = float(cached_expiry)
                    if (expire_at - now) > self.SAFE_EXPIRATION_THRESHOLD_SECONDS:
                        return cached_token.decode("utf-8") if isinstance(cached_token, bytes) else str(cached_token)
            except Exception:
                pass
        elif not force_refresh:
            if self._mem_access_token and (self._mem_expire_at - now) > self.SAFE_EXPIRATION_THRESHOLD_SECONDS:
                return self._mem_access_token

        # 2. Token needs refresh. Acquire distributed lock.
        lock_val = str(uuid.uuid4())
        lock_acquired = False

        if self.redis:
            try:
                # Acquire Redis lock using SET NX EX
                lock_acquired = bool(
                    await self.redis.set(self.LOCK_KEY, lock_val, ex=self.LOCK_TIMEOUT_SECONDS, nx=True)
                )
            except Exception:
                lock_acquired = False

        if not lock_acquired and self.redis:
            # Another worker is currently renewing the token. Wait and poll cache.
            for _ in range(20):
                await asyncio.sleep(0.2)
                try:
                    cached_token = await self.redis.get(self.TOKEN_CACHE_KEY)
                    cached_expiry = await self.redis.get(self.TOKEN_EXPIRY_KEY)
                    if cached_token and cached_expiry:
                        expire_at = float(cached_expiry)
                        if (expire_at - time.time()) > self.SAFE_EXPIRATION_THRESHOLD_SECONDS:
                            return (
                                cached_token.decode("utf-8") if isinstance(cached_token, bytes) else str(cached_token)
                            )
                except Exception:
                    pass

        # Perform the actual token renewal
        async with self._mem_lock:
            # Double check memory after entering lock
            if (
                not force_refresh
                and self._mem_access_token
                and (self._mem_expire_at - time.time()) > self.SAFE_EXPIRATION_THRESHOLD_SECONDS
            ):
                return self._mem_access_token

            try:
                token, ttl = await self._fetch_token_from_tuya()
                self._mem_access_token = token
                self._mem_expire_at = time.time() + ttl

                if self.redis:
                    try:
                        await self.redis.set(self.TOKEN_CACHE_KEY, token, ex=ttl)
                        await self.redis.set(self.TOKEN_EXPIRY_KEY, str(time.time() + ttl), ex=ttl)
                    except Exception:
                        pass
                return token
            finally:
                # Release Redis lock safely via Lua script
                if self.redis and lock_acquired:
                    lua_release = """
                    if redis.call("get", KEYS[1]) == ARGV[1] then
                        return redis.call("del", KEYS[1])
                    else
                        return 0
                    end
                    """
                    try:
                        await self.redis.eval(lua_release, 1, self.LOCK_KEY, lock_val)
                    except Exception:
                        pass

    async def _fetch_token_from_tuya(self) -> tuple[str, int]:
        """Performs signed HTTP request GET /v1.0/token?grant_type=1 to Tuya Cloud."""
        self.http_fetch_count += 1
        base_url = self.base_url_getter().rstrip("/")
        path = "/v1.0/token?grant_type=1"
        url = f"{base_url}{path}"

        t = TuyaSigner.get_timestamp_ms()
        nonce = TuyaSigner.generate_nonce()
        headers = TuyaSigner.sign_request(
            client_id=self.client_id,
            secret=self.secret,
            method="GET",
            url=path,
            body=None,
            access_token=None,
            t=t,
            nonce=nonce,
        )

        response = await self._http_client.get(url, headers=headers)
        if response.status_code != 200:
            raise TuyaApiException(f"HTTP error {response.status_code} fetching token: {response.text}")

        data = response.json()
        if not data.get("success"):
            code = data.get("code")
            msg = data.get("msg", "Unknown error fetching token")
            raise TuyaApiException(f"Tuya error fetching token [{code}]: {msg}", code=code)

        result = data.get("result", {})
        access_token = result.get("access_token")
        expire_time = int(result.get("expire_time", 7200))

        if not access_token:
            raise TuyaApiException("Tuya response missing access_token in result payload")

        return access_token, expire_time
