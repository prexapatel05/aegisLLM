-- Shared circuit breaker. All state changes happen inside this script, so two
-- gateway replicas can never both flip the state (e.g. both send a probe).
--
-- KEYS[1] = cb:{provider}          hash: state, open_until, t:<epoch>, f:<epoch>
-- KEYS[2] = cb:{provider}:probe    lock that lets exactly one probe through
--
-- ARGV[1] = op: 'allow' | 'record' | 'state'
-- ARGV[2] = success (1|0)                       [record]
-- ARGV[3] = retry_after_ms (from a 429), or 0   [record]
-- ARGV[4] = bucket_ms        (10000)
-- ARGV[5] = buckets          (6  -> rolling 60 s window)
-- ARGV[6] = min_failures     (5)
-- ARGV[7] = failure_rate     (0.5)
-- ARGV[8] = cooldown_ms      (30000)
-- ARGV[9] = probe_ttl_ms     (10000)
--
-- allow  -> {allowed (0|1), state}   state is the state the caller acts under;
--                                    allowed + 'half_open' means "you are the probe"
-- record -> state after recording
-- state  -> {state, open_until_ms}

local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

local op = ARGV[1]
local bucket_ms = tonumber(ARGV[4])
local nbuckets = tonumber(ARGV[5])
local min_failures = tonumber(ARGV[6])
local failure_rate = tonumber(ARGV[7])
local cooldown = tonumber(ARGV[8])
local probe_ttl = ARGV[9]

local state = redis.call('HGET', KEYS[1], 'state') or 'closed'
local open_until = tonumber(redis.call('HGET', KEYS[1], 'open_until') or '0')

local function open_for(ms)
  redis.call('DEL', KEYS[1], KEYS[2])  -- also clears the failure buckets
  redis.call('HSET', KEYS[1], 'state', 'open', 'open_until', tostring(now + ms))
  return 'open'
end

if op == 'state' then
  if state == 'open' and now >= open_until then state = 'half_open' end
  return {state, open_until}
end

if op == 'allow' then
  if state == 'open' then
    if now < open_until then return {0, 'open'} end
    redis.call('HSET', KEYS[1], 'state', 'half_open')
    state = 'half_open'
  end
  if state == 'half_open' then
    -- exactly one caller across all replicas wins the probe lock
    if redis.call('SET', KEYS[2], '1', 'NX', 'PX', probe_ttl) then
      return {1, 'half_open'}
    end
    return {0, 'half_open'}
  end
  return {1, 'closed'}
end

if op == 'record' then
  local success = ARGV[2] == '1'
  local retry_after = tonumber(ARGV[3])

  if state == 'half_open' then
    if success then
      redis.call('DEL', KEYS[1], KEYS[2])
      return 'closed'
    end
    return open_for(math.max(cooldown, retry_after))
  end
  if state == 'open' then
    return 'open'  -- late results from requests started before it opened
  end

  -- closed: a 429 with Retry-After opens the breaker for exactly that long
  if (not success) and retry_after > 0 then
    return open_for(retry_after)
  end

  local cur = math.floor(now / bucket_ms)
  redis.call('HINCRBY', KEYS[1], 't:' .. cur, 1)
  if not success then
    redis.call('HINCRBY', KEYS[1], 'f:' .. cur, 1)
  end

  local all = redis.call('HGETALL', KEYS[1])
  local total, fails = 0, 0
  for i = 1, #all, 2 do
    local field = all[i]
    local kind = string.sub(field, 1, 2)
    if kind == 't:' or kind == 'f:' then
      local epoch = tonumber(string.sub(field, 3))
      if epoch <= cur - nbuckets then
        redis.call('HDEL', KEYS[1], field)
      elseif kind == 't:' then
        total = total + tonumber(all[i + 1])
      else
        fails = fails + tonumber(all[i + 1])
      end
    end
  end
  redis.call('PEXPIRE', KEYS[1], bucket_ms * nbuckets * 2)

  if fails >= min_failures and total > 0 and (fails / total) >= failure_rate then
    return open_for(cooldown)
  end
  return 'closed'
end

return redis.error_reply('unknown op ' .. tostring(op))
