from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
import logging
from types import SimpleNamespace
import pytest
from redis.exceptions import ResponseError

from src.infrastructure.redis_vector_store import RedisVectorStore


class FakeRedis:
    def __init__(self):
        self.commands = []
        self.indexes = {}
        self.values = {}
        self.hashes = {}
    async def ping(self): return True
    async def get(self, key): return self.values.get(key)
    async def set(self, key, value): self.values[key] = value; return True
    async def delete(self, key): return int(self.values.pop(key, None) is not None)
    async def exists(self, *keys): return sum(key in self.hashes or key in self.values for key in keys)
    async def execute_command(self, *args):
        self.commands.append(args)
        if args[0] == "FT.CREATE":
            if args[1] in self.indexes:
                raise ResponseError("Index already exists")
            self.indexes[args[1]] = {
                b"index_definition": {b"key_type": b"HASH", b"prefixes": [args[6]]},
                b"attributes": [{b"attribute": b"embedding", b"type": b"VECTOR",
                                 b"algorithm": b"HNSW", b"data_type": b"FLOAT32",
                                 b"dim": int(args[args.index("DIM") + 1]), b"distance_metric": b"COSINE"}],
            }
        if args[0] == "FT.INFO":
            stored = self.indexes[args[1]]
            if isinstance(stored, list):
                return [*stored, b"num_docs", len(self.hashes)]
            info = dict(stored)
            prefix = info[b"index_definition"][b"prefixes"][0]
            info[b"num_docs"] = sum(key.startswith(prefix) for key in self.hashes)
            return info
        if args[0] == "FT.SEARCH":
            info = self.indexes[args[1]]
            prefix = info[b"index_definition"][b"prefixes"][0]
            keys = [key for key in self.hashes if key.startswith(prefix)]
            if not keys:
                return [0]
            key = keys[0]
            return [1, key, [b"vector_distance", b"0"]]
        return [0]
    async def hset(self, key, mapping):
        self.commands.append(("HSET", key, mapping))
        self.hashes[key] = mapping
    async def hget(self, key, field): return self.hashes.get(key, {}).get(field)


@pytest.mark.asyncio
async def test_vector_index_rejects_nonzero_redis_database_before_ft_create():
    client = FakeRedis()
    client.connection_pool = SimpleNamespace(connection_kwargs={"db": 2})
    store = RedisVectorStore("redis://unused", client=client)

    with pytest.raises(ValueError, match="logical database 0"):
        await store.create_index(entity="memory", embedding_version="db2", dimension=2)

    assert client.commands == []


def test_vector_index_uses_dynamic_dimension_and_versioned_names():
    async def run():
        client = FakeRedis(); store = RedisVectorStore("redis://unused", client=client)
        await store.create_index(entity="memory", embedding_version="emb_v2", dimension=4096)
        await store.upsert(entity="memory", embedding_version="emb_v2", point_id="p1", vector=[1.] + [0.] * 4095, metadata={"project_id": "p"})
        assert "qa:vector:memory:emb_v2" in client.commands[0]
        assert "DIM" in client.commands[0] and "4096" in client.commands[0]
        assert client.commands[-1][0] == "HSET"
    asyncio.run(run())


@pytest.mark.asyncio
async def test_replica_orders_utc_microseconds_and_upgrades_legacy_hash():
    client = FakeRedis()
    store = RedisVectorStore("unused", client=client)
    await store.create_index(entity="memory", embedding_version="v1", dimension=2)
    common = {"entity": "memory", "embedding_version": "v1", "point_id": "p1"}
    key = await store.upsert(**common, vector=[1., 0.])
    timestamp = datetime(2026, 10, 1, 12, tzinfo=UTC)
    await store.upsert(**common, vector=[0., 1.], source_updated_at=timestamp)
    await store.upsert(**common, vector=[1., 0.], source_updated_at=timestamp-timedelta(microseconds=1))
    await store.upsert(**common, vector=[1., 0.])
    assert client.hashes[key]["embedding"] == store.pack_vector([0., 1.])
    await store.upsert(**common, vector=[0., 1.], source_updated_at=timestamp.astimezone(timezone(timedelta(hours=8))))
    assert client.hashes[key]["_source_updated_at"] == "2026-10-01T12:00:00.000000"


@pytest.mark.asyncio
async def test_active_index_pointer_switches_only_after_index_contract_validation():
    client = FakeRedis()
    store = RedisVectorStore("redis://unused", client=client)
    await store.create_index(entity="memory", embedding_version="v1", dimension=2)
    await store.create_index(entity="memory", embedding_version="v2", dimension=2)

    assert await store.get_active_version(entity="memory") is None
    assert await store.activate_index(
        entity="memory", embedding_version="v1", dimension=2,
    ) == "qa:vector:memory:v1"
    assert await store.get_active_version(entity="memory") == "v1"
    assert await store.get_active_index(entity="memory") == "qa:vector:memory:v1"

    with pytest.raises(ValueError, match="contract"):
        await store.activate_index(
            entity="memory", embedding_version="v1", dimension=3,
        )
    assert await store.get_active_version(entity="memory") == "v1"

    await store.activate_index(entity="memory", embedding_version="v2", dimension=2)
    assert await store.get_active_version(entity="memory") == "v2"
    assert await store.deactivate_index(entity="memory") is True
    assert await store.get_active_index(entity="memory") is None


@pytest.mark.asyncio
async def test_replica_validation_checks_document_count_and_recall_probe():
    client = FakeRedis()
    store = RedisVectorStore("redis://unused", client=client)
    await store.create_index(entity="memory", embedding_version="v1", dimension=2)
    await store.upsert(
        entity="memory",
        embedding_version="v1",
        point_id="p1",
        vector=[1.0, 0.0],
    )

    await store.validate_replica(
        entity="memory",
        embedding_version="v1",
        dimension=2,
        expected_count=1,
        probe_id="p1",
        probe_vector=[1.0, 0.0],
        timeout_seconds=0.1,
        poll_interval_seconds=0.01,
    )

    with pytest.raises(ValueError, match="probe document"):
        await store.validate_replica(
            entity="memory",
            embedding_version="v1",
            dimension=2,
            expected_count=1,
            probe_id="missing",
            probe_vector=[1.0, 0.0],
            timeout_seconds=0.1,
            poll_interval_seconds=0.01,
        )

    with pytest.raises(TimeoutError, match="document count"):
        await store.validate_replica(
            entity="memory",
            embedding_version="v1",
            dimension=2,
            expected_count=2,
            timeout_seconds=0.01,
            poll_interval_seconds=0.005,
        )


def test_knn_limit_does_not_silently_use_redis_default_ten():
    async def run():
        client = FakeRedis()
        store = RedisVectorStore("redis://unused", client=client)
        await store.create_index(entity="memory", embedding_version="v1", dimension=2)
        await store.search(entity="memory", embedding_version="v1", vector=[1., 0.],
                           top_k=40, filters={"project_id": "project-a", "environment": "qa"})
        command = client.commands[-1]
        assert command[2].startswith("(@project_id:")
        assert command[command.index("LIMIT") + 1:command.index("LIMIT") + 3] == ("0", "40")
    asyncio.run(run())


@pytest.mark.asyncio
async def test_same_version_rejects_dimension_change_without_hash_write():
    client = FakeRedis()
    store = RedisVectorStore("unused", client=client)
    await store.create_index(entity="memory", embedding_version="v1", dimension=2)
    await store.create_index(entity="memory", embedding_version="v1", dimension=2)
    with pytest.raises(ValueError, match="contract"):
        await store.create_index(entity="memory", embedding_version="v1", dimension=3)
    with pytest.raises(ValueError, match="contract"):
        await store.upsert(entity="memory", embedding_version="v1", point_id="bad", vector=[1., 0., 0.])
    assert not any(command[0] == "HSET" for command in client.commands)


@pytest.mark.asyncio
async def test_resp2_metadata_is_validated():
    client = FakeRedis()
    store = RedisVectorStore("unused", client=client)
    name = await store.create_index(entity="memory", embedding_version="v1", dimension=2)
    info = client.indexes[name]
    def flat(value):
        return [part for pair in value.items() for part in pair]
    info[b"index_definition"] = flat(info[b"index_definition"])
    info[b"attributes"] = [flat(info[b"attributes"][0])]
    client.indexes[name] = flat(info)
    await store.validate_index(entity="memory", embedding_version="v1", dimension=2)


@pytest.mark.parametrize("vector", [[], [0., 0.], [float("nan"), 1.], [float("inf")], [1e100], [1e-100], [True]])
def test_invalid_vectors_are_rejected(vector):
    with pytest.raises(ValueError):
        RedisVectorStore.pack_vector(vector)


def test_version_names_do_not_collide_by_lossy_sanitization():
    with pytest.raises(ValueError):
        RedisVectorStore.index_name("memory", "v/1")
    with pytest.raises(ValueError):
        RedisVectorStore.index_name("memory", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", [2, 3])
@pytest.mark.parametrize("distance", ["missing", "null"])
async def test_incomplete_distance_reply_keeps_failure_and_logs_only_safe_shape(caplog, protocol, distance):
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    client = FakeRedis()
    store = RedisVectorStore("unused", client=client)
    await store.create_index(entity="memory", embedding_version="v1", dimension=2)
    key = await store.upsert(entity="memory", embedding_version="v1", point_id="private-probe-id", vector=[1., 0.])
    attributes = {b"status": b"private-reply-payload"}
    if distance == "null":
        attributes[b"vector_distance"] = None
    reply = ({b"total_results": 1, b"results": [{b"id": key.encode(), b"extra_attributes": attributes}],
        b"warning": [b"private-warning-payload"]} if protocol == 3
        else [1, key.encode(), [item for pair in attributes.items() for item in pair]])
    command = client.execute_command

    async def reply_without_distance(*args):
        return reply if args[0] == "FT.SEARCH" else await command(*args)

    client.execute_command = reply_without_distance
    # §264 proves None at the validator boundary, but its original raw reply was
    # not saved. These two controlled shapes do not claim to reproduce that wire.
    with caplog.at_level(logging.WARNING):
        with pytest.raises(TypeError, match="NoneType"):
            await store.validate_replica(entity="memory", embedding_version="v1", dimension=2,
                expected_count=1, probe_id="private-probe-id", probe_vector=[1., 0.])
    record, = [item for item in caplog.records if item.getMessage() == "redis_vector_search_distance_unavailable"]
    assert record.missing_distance_count == int(distance == "missing")
    assert record.null_distance_count == int(distance == "null")
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    assert '"operation_id":"qa:vector:memory:v1"' in rendered
    assert f'"reply_type":"{"dict" if protocol == 3 else "list"}"' in rendered
    assert '"result_count":1' in rendered
    assert f'"missing_distance_count":{int(distance == "missing")}' in rendered
    assert f'"null_distance_count":{int(distance == "null")}' in rendered
    assert '"reply_warning_count":1' in rendered if protocol == 3 else '"reply_warning_count":0' in rendered
    assert "private-" not in rendered and "vector=[" not in rendered
