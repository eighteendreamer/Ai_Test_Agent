"""Real Redis native archives preserve delivery state and absolute expiry."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4
import zipfile

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from src.infrastructure.redis_task_queue import RedisTaskQueue


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_REDIS_TESTS") != "1", reason="requires the authorized existing test Redis")


@pytest_asyncio.fixture
async def redis_scope():
    url = os.getenv("QA_ISOLATED_RUNTIME_REDIS_URL", "").strip()
    assert url, "An explicit isolated Redis URL is required; this fixture starts no service"
    client = Redis.from_url(url, decode_responses=False)
    prefix = "qa:test:h12redis:" + uuid4().hex + ":"
    keys = [prefix + name for name in ("deliveries", "ttl", "binary", "absent")]
    assert not await client.exists(*keys)
    try:
        yield client, keys, url
    finally:
        await client.delete(*keys)
        await client.aclose()


@pytest.mark.asyncio
async def test_native_archive_preserves_stream_groups_pel_and_original_queue_consumer(redis_scope, tmp_path):
    from src.runtime.framework_redis_backup import backup_redis_keys, restore_redis_keys

    client, keys, url = redis_scope
    stream, ttl, binary, absent = keys
    queue = RedisTaskQueue(url, stream=stream, group="original-group", retention_seconds=0)
    await queue.connect()
    try:
        ids = [await queue.enqueue({"task_id": "original-" + str(i)}) for i in range(4)]
        first, second = await queue.consume(consumer="original-worker", count=2, block_ms=1)
        assert await queue.ack_owned(first, consumer="original-worker") == 1
        third, = await queue.consume(consumer="second-worker", block_ms=1)
        await client.set(ttl, b"lease-original", px=60_000)
        await client.set(binary, b"\x00private-original\xff")
        original = {key: await client.dump(key) for key in keys}
        expiry = await client.pexpiretime(ttl)
        groups = await client.xinfo_groups(stream)
        path = tmp_path / "private-redis.zip"
        reference = await backup_redis_keys(client, keys, path)
        assert reference.key_count == 4
        assert {key: await client.dump(key) for key in keys} == original
        await client.delete(*keys)
        assert await restore_redis_keys(client, path, reference) == {"created": 3, "expired": 0, "absent": 1}
        assert {key: await client.dump(key) for key in keys} == original
        assert await client.pexpiretime(ttl) == expiry
        assert await client.xinfo_groups(stream) == groups
        pending = await queue.pending()
        assert [(row["message_id"], row["consumer"], row["times_delivered"]) for row in pending] == [
            (ids[1], "original-worker", 1), (ids[2], "second-worker", 1)]
        await queue.connect()  # Existing group must remain intact.
        recovered = await queue.reclaim(consumer="restored-worker", min_idle_ms=1, count=2)
        assert {row.message_id for row in recovered} == {second.message_id, third.message_id}
        for row in recovered:
            assert await queue.ack_owned(row, consumer="restored-worker") == 1
        remaining, = await queue.consume(consumer="restored-worker", block_ms=1)
        assert remaining.message_id == ids[3] and remaining.payload == {"task_id": "original-3"}
        assert await queue.ack_owned(remaining, consumer="restored-worker") == 1
        assert await queue.pending() == []
    finally:
        await queue.close()


@pytest.mark.asyncio
async def test_expired_archive_does_not_resurrect_lease_and_occupied_target_is_untouched(redis_scope, tmp_path):
    from src.runtime.framework_redis_backup import backup_redis_keys, restore_redis_keys

    client, keys, _ = redis_scope
    ttl = keys[1]
    await client.set(ttl, b"original", px=120)
    path = tmp_path / "lease.zip"
    reference = await backup_redis_keys(client, [ttl], path)
    await asyncio.sleep(.18)
    assert await restore_redis_keys(client, path, reference) == {"created": 0, "expired": 1, "absent": 0}
    assert not await client.exists(ttl)
    await client.set(ttl, b"new-owner")
    with pytest.raises(ValueError, match="occupied"):
        await restore_redis_keys(client, path, reference)
    assert await client.get(ttl) == b"new-owner"


@pytest.mark.asyncio
async def test_corrupt_archive_and_occupied_declaration_never_partially_write(redis_scope, tmp_path):
    from src.runtime.framework_redis_backup import backup_redis_keys, restore_redis_keys

    client, keys, _ = redis_scope
    await client.set(keys[1], b"one")
    await client.set(keys[2], b"two")
    path = tmp_path / "keys.zip"
    reference = await backup_redis_keys(client, keys, path)
    raw = path.read_bytes()
    await client.delete(*keys)
    path.write_bytes(raw + b"corrupt")
    with pytest.raises(ValueError, match="differs"):
        await restore_redis_keys(client, path, reference)
    assert not await client.exists(*keys)
    path.write_bytes(raw)
    await client.set(keys[-1], b"occupied")
    with pytest.raises(ValueError, match="occupied"):
        await restore_redis_keys(client, path, reference)
    assert not await client.exists(*keys[:-1])
    assert await client.get(keys[-1]) == b"occupied"


@pytest.mark.asyncio
async def test_dump_destination_is_not_overwritten_and_internal_corruption_is_rejected(redis_scope, tmp_path):
    from src.runtime.framework_redis_backup import backup_redis_keys, restore_redis_keys, RedisBackupReference

    client, keys, _ = redis_scope
    await client.set(keys[2], b"original")
    path = tmp_path / "keys.zip"
    reference = await backup_redis_keys(client, keys, path)
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        await backup_redis_keys(client, keys, path)
    assert path.read_bytes() == original
    with zipfile.ZipFile(path) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    name, = [name for name in members if name.startswith("values/")]
    members[name] = b"broken-rdb"
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    raw = path.read_bytes()
    modified = RedisBackupReference(**{**reference.model_dump(), "archive_sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)})
    await client.delete(*keys)
    with pytest.raises(ValueError, match="differs"):
        await restore_redis_keys(client, path, modified)
    assert not await client.exists(*keys)


@pytest.mark.asyncio
async def test_concurrent_writer_after_preflight_cannot_be_replaced(redis_scope, tmp_path, monkeypatch):
    from src.runtime.framework_redis_backup import backup_redis_keys, restore_redis_keys, RESTORE_ONE

    client, keys, _ = redis_scope
    key = keys[2]
    await client.set(key, b"original")
    path = tmp_path / "race.zip"
    reference = await backup_redis_keys(client, [key], path)
    await client.delete(key)
    evaluate = client.eval

    async def concurrent(script, *args):
        if script == RESTORE_ONE:
            await client.set(key, b"new-owner")
        return await evaluate(script, *args)

    monkeypatch.setattr(client, "eval", concurrent)
    with pytest.raises(ValueError, match="occupied"):
        await restore_redis_keys(client, path, reference)
    assert await client.get(key) == b"new-owner"


def test_operator_cli_requires_explicit_key_inventory_and_database(tmp_path):
    observed = subprocess.run([sys.executable, "-m", "src.cli.framework_redis_backup", "dump", "--help"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
    (tmp_path / "cli-help.stdout").write_bytes(observed.stdout)
    (tmp_path / "cli-help.stderr").write_bytes(observed.stderr)
    assert observed.returncode == 0, (observed.stdout, observed.stderr)
    assert all(value in observed.stdout for value in (b"--keys", b"--database", b"--archive", b"--reference"))


@pytest.mark.asyncio
async def test_independent_operator_cli_roundtrip_and_wrong_database_rejection(redis_scope, tmp_path):
    client, keys, url = redis_scope
    await client.set(keys[2], b"\x00cli-original\xff")
    inventory = tmp_path / "private-keys.json"
    inventory.write_text(json.dumps(keys), encoding="utf-8")
    archive, reference = tmp_path / "redis.zip", tmp_path / "reference.json"
    env = {name: value for name, value in os.environ.items() if name.upper().split("__")[0] != "DATABASE"}
    env["DATABASE__REDIS_URL"] = url
    database = client.connection_pool.connection_kwargs.get("db", 0)

    async def cli(operation, selected=database, expected=0):
        args = [sys.executable, "-m", "src.cli.framework_redis_backup", operation,
            "--database", str(selected), "--archive", str(archive), "--reference", str(reference)]
        if operation == "dump":
            args += ["--keys", str(inventory)]
        observed = await asyncio.to_thread(subprocess.run, args, env=env,
            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=45)
        (tmp_path / (operation + "-" + str(selected) + ".stdout")).write_bytes(observed.stdout)
        (tmp_path / (operation + "-" + str(selected) + ".stderr")).write_bytes(observed.stderr)
        assert observed.returncode == expected, (observed.stdout, observed.stderr)
        return observed

    rejected = await cli("dump", selected=database + 1, expected=1)
    assert b"ValueError" in rejected.stderr and not archive.exists()
    assert json.loads((await cli("dump")).stdout)["key_count"] == 4
    await client.delete(*keys)
    assert json.loads((await cli("restore")).stdout) == {"created": 1, "expired": 0, "absent": 3}
    assert await client.get(keys[2]) == b"\x00cli-original\xff"


@pytest.mark.asyncio
async def test_expired_native_resource_lease_preserves_original_fence_and_quota_reconciliation(redis_scope, tmp_path):
    from src.runtime.framework_redis_backup import backup_redis_keys, restore_redis_keys
    from src.runtime.resource_lease_manager import RedisResourceLeaseManager

    client, scope, url = redis_scope
    prefix = scope[0] + ":resources"
    cleanup = prefix + ":cleanup"
    manager = RedisResourceLeaseManager(url, key_prefix=prefix, cleanup_stream=cleanup)
    keys = [prefix + ":" + suffix for suffix in ("lease:agent:slot", "fencing:agent", "quota:usage",
        "quota:limits", "lease:registry", "lease:metadata")] + [cleanup]
    assert not await client.exists(*keys)
    await manager.connect()
    try:
        lease = await manager.acquire(resource_type="agent", resource_id="slot", worker_id="original",
            lease_seconds=1, project_id="owned-project", session_id="owned-session", run_id="owned-run")
        assert lease.fencing_token == 1
        path = tmp_path / "resource-lease.zip"
        reference = await backup_redis_keys(client, keys, path)
        await client.delete(*keys)
        await asyncio.sleep(1.1)
        assert await restore_redis_keys(client, path, reference) == {"created": 4, "expired": 1, "absent": 2}
        assert await manager.get(resource_type="agent", resource_id="slot") is None
        assert not await manager.renew(lease, lease_seconds=10)
        assert await manager.usage_snapshot() == {"resource_type:agent": 1,
            "project_resource_type:owned-project:agent": 1, "run_resource_type:owned-run:agent": 1}
        assert await manager.retire(lease)
        assert await manager.usage_snapshot() == {}
        replacement = await manager.acquire(resource_type="agent", resource_id="slot", worker_id="replacement",
            lease_seconds=10, project_id="owned-project", session_id="owned-session", run_id="owned-run")
        assert replacement.fencing_token == 2
        assert not await manager.retire(lease)
        assert await manager.release(replacement)
        assert await manager.usage_snapshot() == {}
    finally:
        await manager.close()
        await client.delete(*keys)
