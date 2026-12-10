import asyncio
import os
import time

import redis.asyncio as aioredis


class AsyncRateLimiter:
    """
    Distributed & In-Memory Token Bucket Rate Limiter.
    Ensures outbound requests respect configured QPS limits smoothly.
    """

    def __init__(
        self,
        qps_limit: int = 10,
        redis_client: aioredis.Redis | None = None,
        bucket_key_prefix: str = "tuya:ratelimit:",
    ) -> None:
        self.qps_limit = qps_limit
        self.capacity = float(qps_limit)
        self.refill_rate = float(qps_limit) / 1000.0  # tokens per millisecond
        self.redis = redis_client
        self.bucket_key_prefix = bucket_key_prefix

        # In-memory fallback state
        self._mem_tokens = float(qps_limit)
        self._mem_last_update = time.time() * 1000.0
        self._mem_lock = asyncio.Lock()

        # Load Lua script
        lua_path = os.path.join(os.path.dirname(__file__), "token_bucket.lua")
        self._lua_content = ""
        if os.path.exists(lua_path):
            with open(lua_path, encoding="utf-8") as f:
                self._lua_content = f.read()

    async def acquire(self, key_suffix: str = "global", requested_tokens: int = 1) -> None:
        """
        Acquires tokens, pausing asynchronously if the rate limit is exceeded
        to guarantee smooth delivery without dropping requests.
        """
        if self.redis:
            try:
                redis_now_ms = int(time.time() * 1000)
                full_key = f"{self.bucket_key_prefix}{key_suffix}"
                result: list[int] = await self.redis.eval(
                    self._lua_content,
                    1,
                    full_key,
                    self.capacity,
                    self.refill_rate,
                    requested_tokens,
                    redis_now_ms,
                )
                allowed, _, wait_time_ms = result
                if not allowed and wait_time_ms > 0:
                    # Sleep asynchronously to wait for token refill
                    await asyncio.sleep(min(wait_time_ms / 1000.0, 5.0))
                    # Re-try acquire
                    await self.acquire(key_suffix, requested_tokens)
                return
            except Exception:
                # Fallback to in-memory rate limiting if Redis operation fails
                pass

        # In-Memory Token Bucket
        async with self._mem_lock:
            mem_now_ms: float = time.time() * 1000.0
            elapsed = max(0.0, mem_now_ms - self._mem_last_update)
            self._mem_tokens = min(self.capacity, self._mem_tokens + (elapsed * self.refill_rate))
            self._mem_last_update = mem_now_ms

            if self._mem_tokens >= requested_tokens:
                self._mem_tokens -= requested_tokens
            else:
                missing = requested_tokens - self._mem_tokens
                wait_time_s = missing / (self.refill_rate * 1000.0)
                self._mem_tokens = 0.0
                await asyncio.sleep(wait_time_s)
                self._mem_last_update = time.time() * 1000.0
