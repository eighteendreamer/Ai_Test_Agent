"""Redis Lua for lease ownership, fencing and hierarchical quota accounting."""

# Shared by explicit execution retirement and expiry sweeps. Publishing cleanup
# must precede releasing ownership: Redis scripts do not roll back command errors.
_RETIRE_ONE = """
local function retire_one(member, registry, usage, metadata_key, stream, now, reason)
  local raw = redis.call('HGET', metadata_key, member)
  if not raw then
    redis.call('ZREM', registry, member)
    return nil
  end
  local metadata = cjson.decode(raw)
  local lease = metadata['lease'] or {}
  if metadata['status'] == 'cleanup_pending' then
    redis.call('ZREM', registry, member)
    return nil
  end
  local external = lease['external_resource_id']
  local allocation = lease['allocation_id']
  local has_external = (external and external ~= cjson.null and external ~= '')
      or (allocation and allocation ~= cjson.null and allocation ~= '')
  if lease['resource_id'] and (has_external or reason == 'lease_expired') then
    lease['schema_version'] = 1
    lease['task_id'] = 'task_cleanup_' .. tostring(lease['lease_token'] or '')
    lease['task_type'] = 'cleanup_task'
    lease['cleanup_enqueued_at_ms'] = now
    lease['cleanup_reason'] = reason
    -- Publish before removing recovery state; failed XADD must keep the owner.
    redis.call('XADD', lease['cleanup_stream'] or stream, '*', 'payload', cjson.encode(lease))
  end
  if has_external then
    metadata['status'] = 'cleanup_pending'
    metadata['lease'] = lease
    redis.call('HSET', metadata_key, member, cjson.encode(metadata))
  else
    for _, field in ipairs(metadata['quota'] or metadata) do
      local current = tonumber(redis.call('HINCRBY', usage, field, -1))
      if current <= 0 then redis.call('HDEL', usage, field) end
    end
    redis.call('HDEL', metadata_key, member)
  end
  redis.call('ZREM', registry, member)
  return cjson.encode(lease)
end
"""

_REAP_ONE = _RETIRE_ONE + """
local function reap_one(member, registry, usage, metadata_key, stream, now)
  if redis.call('EXISTS', member) == 1 then return nil end
  return retire_one(member, registry, usage, metadata_key, stream, now, 'lease_expired')
end
"""

CLAIM = _REAP_ONE + """
local clock = redis.call('TIME')
local now = clock[1] * 1000 + math.floor(clock[2] / 1000)
local expired = redis.call('ZRANGEBYSCORE', KEYS[5], '-inf', tostring(now), 'LIMIT', 0, 100)
for _, member in ipairs(expired) do
  reap_one(member, KEYS[5], KEYS[3], KEYS[6], KEYS[7], now)
end
if redis.call('EXISTS', KEYS[1]) == 1 then return {0, 'resource_busy'} end
-- A bounded sweep may not yet have reached this slot. Never overwrite the
-- previous owner's recovery metadata before its cleanup task is published.
if redis.call('HEXISTS', KEYS[6], KEYS[1]) == 1 then return {0, 'resource_pending_reap'} end
local quota_count = #ARGV - 3
for i = 1, quota_count do
  local limit = tonumber(redis.call('HGET', KEYS[4], ARGV[3 + i]) or '0')
  local used = tonumber(redis.call('HGET', KEYS[3], ARGV[3 + i]) or '0')
  if limit > 0 and used >= limit then return {0, ARGV[3 + i]} end
end
local token = redis.call('INCR', KEYS[2])
local payload = cjson.decode(ARGV[1])
payload['fencing_token'] = token
payload['lease_expire_at_ms'] = now + tonumber(ARGV[3])
local encoded = cjson.encode(payload)
redis.call('SET', KEYS[1], encoded, 'PX', ARGV[3])
for i = 1, quota_count do redis.call('HINCRBY', KEYS[3], ARGV[3 + i], 1) end
redis.call('ZADD', KEYS[5], tostring(now + tonumber(ARGV[3])), KEYS[1])
local fields = {}
for i = 1, quota_count do fields[i] = ARGV[3 + i] end
redis.call('HSET', KEYS[6], KEYS[1], cjson.encode({quota = fields, lease = payload}))
return {token, 'ok'}
"""

REAP = _REAP_ONE + """
local clock = redis.call('TIME')
local now = clock[1] * 1000 + math.floor(clock[2] / 1000)
local expired = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', tostring(now), 'LIMIT', 0, ARGV[1])
local result = {}
for _, member in ipairs(expired) do
  local result_lease = reap_one(member, KEYS[1], KEYS[2], KEYS[3], KEYS[4], now)
  if result_lease then table.insert(result, result_lease) end
end
return result
"""

COMPLETE_CLEANUP = """
local raw = redis.call('HGET', KEYS[2], KEYS[1])
if not raw then return 0 end
local metadata = cjson.decode(raw)
local lease = metadata['lease'] or {}
if metadata['status'] ~= 'cleanup_pending' then return 0 end
local allocation = lease['allocation_id']
if not allocation or allocation == cjson.null then allocation = '' end
local external = lease['external_resource_id']
if not external or external == cjson.null then external = '' end
if lease['lease_token'] ~= ARGV[1]
    or tonumber(lease['fencing_token']) ~= tonumber(ARGV[2])
    or allocation ~= ARGV[4] then return 0 end
if external ~= ARGV[3] and not (allocation ~= '' and external == '') then return 0 end
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
for _, field in ipairs(metadata['quota']) do
  local current = tonumber(redis.call('HINCRBY', KEYS[3], field, -1))
  if current <= 0 then redis.call('HDEL', KEYS[3], field) end
end
redis.call('HDEL', KEYS[2], KEYS[1])
return 1
"""

RENEW = """
local function renewal_result(status)
  local clock = redis.call('TIME')
  local redis_time_ms = clock[1] * 1000 + math.floor(clock[2] / 1000)
  local ttl_before = redis.call('PTTL', KEYS[1])
  return {status, redis_time_ms, ttl_before, redis.call('PTTL', KEYS[1])}
end
local raw = redis.call('GET', KEYS[1])
if not raw then return renewal_result(-1) end
local payload = cjson.decode(raw)
if payload['lease_token'] ~= ARGV[1] then return renewal_result(-2) end
local result = redis.call('PEXPIRE', KEYS[1], ARGV[2])
if result ~= 1 then return renewal_result(0) end
local renewed_clock = redis.call('TIME')
redis.call('ZADD', KEYS[2], tostring(renewed_clock[1] * 1000 + math.floor(renewed_clock[2] / 1000) + tonumber(ARGV[2])), KEYS[1])
return 1
"""

RELEASE = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local payload = cjson.decode(raw)
if payload['lease_token'] ~= ARGV[1] then return 0 end
redis.call('DEL', KEYS[1])
redis.call('ZREM', KEYS[3], KEYS[1])
redis.call('HDEL', KEYS[4], KEYS[1])
for i = 1, #ARGV - 1 do
  local current = tonumber(redis.call('HINCRBY', KEYS[2], ARGV[i + 1], -1))
  if current <= 0 then redis.call('HDEL', KEYS[2], ARGV[i + 1]) end
end
return 1
"""

RETIRE = _RETIRE_ONE + """
local metadata_raw = redis.call('HGET', KEYS[4], KEYS[1])
if not metadata_raw then return 0 end
local metadata = cjson.decode(metadata_raw)
local owner = metadata['lease'] or {}
if owner['lease_token'] ~= ARGV[1]
    or tonumber(owner['fencing_token']) ~= tonumber(ARGV[2]) then return 0 end
if metadata['status'] == 'cleanup_pending' then return 2 end
local raw = redis.call('GET', KEYS[1])
if raw then
  local payload = cjson.decode(raw)
  if payload['lease_token'] ~= ARGV[1]
      or tonumber(payload['fencing_token']) ~= tonumber(ARGV[2]) then return 0 end
end
local clock = redis.call('TIME')
local now = clock[1] * 1000 + math.floor(clock[2] / 1000)
retire_one(KEYS[1], KEYS[3], KEYS[2], KEYS[4], KEYS[5], now, 'execution_finished')
-- If publication fails, this DEL is never reached and expiry still recovers it.
redis.call('DEL', KEYS[1])
local external = owner['external_resource_id']
if external and external ~= cjson.null and external ~= '' then return 2 end
local allocation = owner['allocation_id']
if allocation and allocation ~= cjson.null and allocation ~= '' then return 2 end
return 1
"""

BIND = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local payload = cjson.decode(raw)
if payload['lease_token'] ~= ARGV[1] then return 0 end
if tonumber(payload['fencing_token']) ~= tonumber(ARGV[3]) then return 0 end
local field = ARGV[4]
if field ~= 'external_resource_id' and field ~= 'allocation_id' then return 0 end
local external = payload[field]
-- A lease owns one external resource. Rebinding loses the first cleanup duty.
if external and external ~= cjson.null and external ~= '' and external ~= ARGV[2] then return 0 end
local metadata_raw = redis.call('HGET', KEYS[2], KEYS[1])
if not metadata_raw then return 0 end
payload[field] = ARGV[2]
redis.call('SET', KEYS[1], cjson.encode(payload), 'KEEPTTL')
if metadata_raw then
  local metadata = cjson.decode(metadata_raw)
  metadata['lease'] = payload
  redis.call('HSET', KEYS[2], KEYS[1], cjson.encode(metadata))
end
return 1
"""

ENQUEUE_ORPHAN = """
local payload = cjson.decode(ARGV[1])
local raw = redis.call('GET', KEYS[1])
if raw then
  local owner = cjson.decode(raw)
  if owner['lease_token'] == payload['lease_token']
      and tonumber(owner['fencing_token']) == tonumber(payload['fencing_token']) then return 0 end
end
if redis.call('HEXISTS', KEYS[3], payload['task_id']) == 1 then return 0 end
local message = redis.call('XADD', KEYS[2], '*', 'payload', ARGV[1])
redis.call('HSET', KEYS[3], payload['task_id'], message)
return 1
"""

RECONCILE_QUOTA = """
local counts = {}
local metadata = redis.call('HGETALL', KEYS[1])
for i = 2, #metadata, 2 do
  local record = cjson.decode(metadata[i])
  local fields = record['quota'] or record
  for _, field in ipairs(fields) do
    counts[field] = (counts[field] or 0) + 1
  end
end
redis.call('DEL', KEYS[2])
local changed = 0
for field, count in pairs(counts) do
  redis.call('HSET', KEYS[2], field, count)
  changed = changed + 1
end
return changed
"""
