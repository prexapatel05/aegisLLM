-- Atomic per-key rate limit (token bucket, requests/minute) + daily token budget.
--
-- Both checks run in ONE script, so they are atomic: no other command can run
-- between "check" and "charge". As two separate calls, two replicas could both
-- read "1 request left" and both proceed (a classic check-then-act race).
--
-- KEYS[1] = rl:{key_id}                token bucket hash {tokens, ts}
-- KEYS[2] = budget:{key_id}:{yyyymmdd} tokens charged today
-- Both keys share the {key_id} hash tag, so they land in the same Redis Cluster
-- slot and the script stays legal on a cluster.
--
-- ARGV[1] = rpm limit (bucket capacity; refills fully every 60 s)
-- ARGV[2] = estimated tokens for this request
-- ARGV[3] = daily token budget
--
-- Returns {allowed (0|1), remaining_requests, remaining_tokens, retry_after_ms, reason}
-- If either check fails NOTHING is charged.

-- Redis server time: every replica sees the same clock (no client clock skew).
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

local capacity = tonumber(ARGV[1])
local cost = tonumber(ARGV[2])
local budget = tonumber(ARGV[3])
local refill_per_ms = capacity / 60000.0

local b = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(b[1])
local ts = tonumber(b[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now_ms
end
local elapsed = now_ms - ts
if elapsed < 0 then elapsed = 0 end
tokens = math.min(capacity, tokens + elapsed * refill_per_ms)

local used = tonumber(redis.call('GET', KEYS[2]) or '0')
local remaining_budget = budget - used
if remaining_budget < 0 then remaining_budget = 0 end

if tokens < 1 then
  local retry = math.ceil((1 - tokens) / refill_per_ms)
  return {0, 0, remaining_budget, retry, 'rpm'}
end

if used + cost > budget then
  -- budget resets at the next UTC midnight
  local secs_today = tonumber(t[1]) % 86400
  return {0, math.floor(tokens), remaining_budget, (86400 - secs_today) * 1000, 'budget'}
end

tokens = tokens - 1
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now_ms))
redis.call('PEXPIRE', KEYS[1], 120000)
local new_used = redis.call('INCRBY', KEYS[2], cost)
redis.call('EXPIRE', KEYS[2], 172800)
return {1, math.floor(tokens), budget - new_used, 0, 'ok'}
