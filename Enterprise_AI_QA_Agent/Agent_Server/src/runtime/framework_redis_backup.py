"""Operator archives of explicit Redis keys using native DUMP/RESTORE.

Quiesce all producers/consumers before coordinating this point with PostgreSQL,
objects and releases. No SCAN, queue reconstruction, REPLACE or runtime route.
The archive includes private delivery/lease data; it is not a diagnostic log.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
import tempfile
from typing import Literal
import zipfile

from pydantic import BaseModel, ConfigDict, Field, model_validator


logger = logging.getLogger(__name__)

# Redis 7+ PEXPIRETIME retains the original absolute deadline. Capturing the
# declared keys in one read-only Lua execution avoids a per-key moving point.
CAPTURE = """
local time = redis.call('TIME')
local rows = {}
for i, key in ipairs(KEYS) do
  rows[i] = {key, redis.call('DUMP', key) or false, redis.call('PEXPIRETIME', key)}
end
return {time[1] * 1000 + math.floor(time[2] / 1000), rows}
"""

# No upstream counterpart (checked: native DUMP/RESTORE/PEXPIRETIME, project
# Redis task/lease scripts): the application must not resurrect an old lease or
# overwrite a concurrent writer. Keep that check atomic with native RESTORE.
RESTORE_ONE = """
if redis.call('EXISTS', KEYS[1]) ~= 0 then return 'occupied' end
local expiry = tonumber(ARGV[1])
if expiry == -2 then return 'absent' end
local time = redis.call('TIME')
local now = time[1] * 1000 + math.floor(time[2] / 1000)
if expiry >= 0 and expiry <= now then return 'expired' end
redis.call('RESTORE', KEYS[1], math.max(0, expiry), ARGV[2], 'ABSTTL')
return 'created'
"""


class RedisBackupReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0, strict=True)
    key_count: int = Field(gt=0, strict=True)


class _Key(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str = Field(min_length=1)
    expire_at_ms: int = Field(ge=-2, strict=True)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    size_bytes: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def complete_value(self):
        absent = self.expire_at_ms == -2
        if absent != (self.sha256 is None and self.size_bytes is None):
            raise ValueError("Redis key expiry and native value disagree")
        if not absent and (self.sha256 is None or self.size_bytes is None):
            raise ValueError("Redis native value is incomplete")
        return self


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    captured_at_ms: int = Field(gt=0, strict=True)
    redis_version: str = Field(min_length=1)
    keys: tuple[_Key, ...] = Field(min_length=1)


async def backup_redis_keys(client, keys: list[str], destination: Path) -> RedisBackupReference:
    """Freeze an explicit inventory; use a binary Redis client, never scan it.

    Native RDB values own stream/group/PEL, hashes and binary data formats. The
    surrounding private ZIP follows the existing release/object publication
    pattern; it does not imply a complete cross-service reference inventory.
    """
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("Redis backup destination already exists")
    if not keys or any(not isinstance(key, str) or not key for key in keys) or len(set(keys)) != len(keys):
        raise ValueError("Redis backup requires unique explicit nonempty keys")
    temporary = None
    try:
        version = (await client.info("server"))["redis_version"]
        captured_at, rows = await client.eval(CAPTURE, len(keys), *keys)
        entries, values = [], {}
        for key, raw, expiry in rows:
            if not isinstance(key, bytes) or (raw is not None and not isinstance(raw, bytes)):
                raise ValueError("Redis backup requires a binary client")
            digest = hashlib.sha256(raw).hexdigest() if raw is not None else None
            entries.append(_Key(key=key.decode("utf-8"), expire_at_ms=expiry, sha256=digest,
                size_bytes=len(raw) if raw is not None else None))
            if digest is not None:
                values[digest] = raw
        if [entry.key for entry in entries] != keys:
            raise ValueError("Redis snapshot inventory differs from the declared keys")
        manifest = _Manifest(captured_at_ms=captured_at, redis_version=version, keys=tuple(entries))
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".redis-backup-", delete=False) as stream:
            temporary = Path(stream.name)
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for digest, content in sorted(values.items()):
                    await asyncio.to_thread(archive.writestr, "values/" + digest, content)
                archive.writestr("manifest.json", manifest.model_dump_json())
            stream.flush()
            os.fsync(stream.fileno())
        with temporary.open("rb") as stream:
            reference = RedisBackupReference(archive_sha256=hashlib.file_digest(stream, "sha256").hexdigest(),
                size_bytes=os.fstat(stream.fileno()).st_size, key_count=len(entries))
        os.link(temporary, destination)
        logger.info("framework_redis_backup_created", extra={"archive_sha256": reference.archive_sha256,
            "size_bytes": reference.size_bytes, "request_count": reference.key_count})
        return reference
    except Exception as exc:
        logger.error("framework_redis_backup_failed", extra={"error_type": type(exc).__name__})
        raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _verify_archive(archive, reference):
    manifest = _Manifest.model_validate_json(archive.read("manifest.json"))
    names = archive.namelist()
    keys = [value.key for value in manifest.keys]
    expected = {"manifest.json", *("values/" + value.sha256 for value in manifest.keys if value.sha256)}
    if (len(keys) != reference.key_count or len(keys) != len(set(keys))
        or len(names) != len(set(names)) or set(names) != expected):
        raise ValueError("Redis archive inventory differs from its reference")
    for value in manifest.keys:
        if value.sha256 is None:
            continue
        with archive.open("values/" + value.sha256) as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != value.sha256 or archive.getinfo("values/" + value.sha256).file_size != value.size_bytes:
            raise ValueError("Redis archived value differs from its reference")
    return manifest


async def restore_redis_keys(client, path: Path, reference: RedisBackupReference) -> dict[str, int]:
    """Native restore into absent declared keys; expired keys stay absent.

    Integrity does not authenticate private data. Quiescence, target/namespace,
    credentials and coordination with other stores remain the operator's duty.
    A transport or native RDB error may leave valid prior writes; inspect them,
    never retry with REPLACE or remove them automatically.
    """
    reference = RedisBackupReference.model_validate(reference)
    result = {"created": 0, "expired": 0, "absent": 0}
    try:
        with Path(path).open("rb") as stream:
            if (os.fstat(stream.fileno()).st_size != reference.size_bytes
                or hashlib.file_digest(stream, "sha256").hexdigest() != reference.archive_sha256):
                raise ValueError("Redis archive differs from its backup reference")
            stream.seek(0)
            with zipfile.ZipFile(stream) as archive:
                manifest = await asyncio.to_thread(_verify_archive, archive, reference)
                if await client.exists(*(value.key for value in manifest.keys)):
                    raise ValueError("Redis restore target contains occupied declared keys")
                for value in manifest.keys:
                    content = await asyncio.to_thread(archive.read, "values/" + value.sha256) if value.sha256 else b""
                    if value.sha256 and (len(content) != value.size_bytes or hashlib.sha256(content).hexdigest() != value.sha256):
                        raise ValueError("Redis archived value differs from its reference")
                    outcome = await client.eval(RESTORE_ONE, 1, value.key, value.expire_at_ms, content)
                    outcome = outcome.decode() if isinstance(outcome, bytes) else outcome
                    if outcome == "occupied":
                        raise ValueError("Redis restore target contains an occupied declared key")
                    if outcome not in result:
                        raise ValueError("Redis native restore returned an unexpected outcome")
                    result[outcome] += 1
        logger.info("framework_redis_backup_restored", extra={"archive_sha256": reference.archive_sha256,
            "created_count": result["created"], "result_count": result["expired"] + result["absent"]})
        return result
    except Exception as exc:
        logger.error("framework_redis_restore_failed", extra={"archive_sha256": reference.archive_sha256,
            "created_count": result["created"], "error_type": type(exc).__name__})
        raise


async def validate_redis_restore_target(client, path: Path, reference: RedisBackupReference):
    """Validate Redis archive members and target occupancy without writing."""

    reference = RedisBackupReference.model_validate(reference)
    with Path(path).open("rb") as stream:
        if (os.fstat(stream.fileno()).st_size != reference.size_bytes
            or hashlib.file_digest(stream, "sha256").hexdigest() != reference.archive_sha256):
            raise ValueError("Redis archive differs from its backup reference")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            manifest = await asyncio.to_thread(_verify_archive, archive, reference)
            keys = tuple(value.key for value in manifest.keys)
            if await client.exists(*keys):
                raise ValueError("Redis restore target contains occupied declared keys")
            return manifest
