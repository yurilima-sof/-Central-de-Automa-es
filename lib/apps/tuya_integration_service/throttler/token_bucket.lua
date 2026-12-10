-- Redis Lua Script for Atomic Token Bucket Rate Limiting
-- KEYS[1]: rate limit bucket key
-- ARGV[1]: max capacity (e.g. 10)
-- ARGV[2]: refill rate per millisecond (e.g. 10 tokens / 1000ms = 0.01)
-- ARGV[3]: requested tokens (e.g. 1)
-- ARGV[4]: current timestamp in milliseconds

local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])
local requested = tonumber(ARGV[3])
local now = tonumber(ARGV[4])

-- Get current tokens and last updated timestamp
local data = redis.call('HMGET', key, 'tokens', 'last_updated')
local tokens = tonumber(data[1])
local last_updated = tonumber(data[2])

if tokens == nil then
    tokens = capacity
    last_updated = now
else
    local elapsed = math.max(0, now - last_updated)
    tokens = math.min(capacity, tokens + (elapsed * refill_rate))
    last_updated = now
end

if tokens >= requested then
    tokens = tokens - requested
    redis.call('HMSET', key, 'tokens', tokens, 'last_updated', last_updated)
    -- Set TTL to 1 hour
    redis.call('EXPIRE', key, 3600)
    return {1, tokens, 0} -- Allowed, remaining tokens, wait_time_ms = 0
else
    local missing = requested - tokens
    local wait_time_ms = math.ceil(missing / refill_rate)
    redis.call('HMSET', key, 'tokens', tokens, 'last_updated', last_updated)
    redis.call('EXPIRE', key, 3600)
    return {0, tokens, wait_time_ms} -- Throttled, remaining tokens, wait_time_ms
end
