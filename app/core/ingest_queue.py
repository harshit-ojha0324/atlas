"""Redis delivery for the durable work stored in pending document rows.

Publishing is idempotent while the entry exists. A missing stream/entry is
repaired on reconciliation, even when a stale deduplication marker survives.
Only acknowledged entries are removed; a backlog is never trimmed for length.
"""

from redis.asyncio import Redis

from app.config import Settings

PUBLISH = """
local previous = redis.call('HGET', KEYS[2], ARGV[2])
if previous and #redis.call('XRANGE', KEYS[1], previous, previous) > 0 then
    redis.call('SADD', KEYS[3], ARGV[1])
    return previous
end
local entry = redis.call('XADD', KEYS[1], '*', 'doc_id', ARGV[2])
redis.call('HSET', KEYS[2], ARGV[2], entry)
redis.call('SADD', KEYS[3], ARGV[1])
return entry
"""

ACK = """
local entries = redis.call('XRANGE', KEYS[1], ARGV[2], ARGV[2])
redis.call('XACK', KEYS[1], ARGV[1], ARGV[2])
redis.call('XDEL', KEYS[1], ARGV[2])
if #entries > 0 then
    local fields = entries[1][2]
    for i = 1, #fields, 2 do
        if fields[i] == 'doc_id' and redis.call('HGET', KEYS[2], fields[i+1]) == ARGV[2] then
            redis.call('HDEL', KEYS[2], fields[i+1])
        end
    end
end
return 1
"""


async def publish(redis: Redis, settings: Settings, tenant_id: int, document_id: int) -> str:
    stream = settings.tenant_stream(tenant_id)
    return await redis.eval(
        PUBLISH, 3, stream, f"{stream}:entries", settings.tenants_key, str(tenant_id), str(document_id)
    )


async def acknowledge(redis: Redis, settings: Settings, stream: str, entry_id: str) -> None:
    await redis.eval(ACK, 2, stream, f"{stream}:entries", settings.stream_group, entry_id)
