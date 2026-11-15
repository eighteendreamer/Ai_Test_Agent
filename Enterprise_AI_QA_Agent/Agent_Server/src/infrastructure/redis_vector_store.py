"""Redis RediSearch vector replica with versioned, dynamic dimensions."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import struct
import hashlib
from datetime import datetime
from time import perf_counter
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError
from src.application.observability.business_metrics import (
    REDIS_VECTOR_STORE,
    vector_errors_total,
    vector_queries_total,
    vector_query_seconds,
)
from src.infrastructure.storage_utils import ensure_utc_datetime
from src.schemas.case_embedding_replica import CaseEmbeddingReplicaTarget
from src.schemas.memory_vector_replica import MemoryVectorReplicaTarget, memory_vector_replica_metadata
from src.schemas.framework_approval import approval_value_hash


LOGGER = logging.getLogger(__name__)

# No upstream counterpart (checked: MemoryVectorRebuildService, resource lease
# Lua, PostgreSQL INSERT/date-time docs, Redis scripting docs): this replica
# protocol orders updates by the authoritative memory row's updated_at.
_UPSERT_REPLICA_SCRIPT = """
local current = redis.call('HGET', KEYS[1], '_source_updated_at')
if current and (ARGV[1] == '' or current > ARGV[1]) then return 0 end
redis.call('HSET', KEYS[1], unpack(ARGV, 2))
return 1
"""


def _index_is_missing(error):
    text = str(error).lower()
    # Includes the error code returned by the local Redis Search service.
    return text.startswith("search_index_not_found ") or "unknown index" in text or "no such index" in text


class RedisVectorStore:
    def __init__(
        self, redis_url: str, *, client: Redis | Any | None = None,
        socket_timeout_seconds: float = 5.0,
    ) -> None:
        self._redis_url = redis_url
        self._client = client
        if socket_timeout_seconds <= 0:
            raise ValueError("Redis vector timeout must be positive")
        self._socket_timeout_seconds = socket_timeout_seconds

    async def connect(self) -> None:
        await self._ensure_client().ping()

    def _ensure_client(self):
        # Pool creation parses effective target options without contacting Redis.
        if self._client is None:
            self._client = Redis.from_url(
                self._redis_url, decode_responses=False,
                socket_timeout=self._socket_timeout_seconds,
                socket_connect_timeout=self._socket_timeout_seconds,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and hasattr(self._client, "aclose"):
            await self._client.aclose()

    def case_replica_target(self, source) -> CaseEmbeddingReplicaTarget:
        # Installed redis ConnectionPool.connection_kwargs describe the effective
        # host/port/db after URL query precedence; credentials are never copied.
        return CaseEmbeddingReplicaTarget(redis_sha256=self._target_redis_sha256(),
            index_name=self.index_name("test_case", source.embedding_version),
            redis_key=self.prefix("test_case", source.embedding_version) + source.point_id,
            vector_sha256=hashlib.sha256(self.pack_vector(list(source.vector))).hexdigest(),
            metadata_sha256=approval_value_hash(dict(source.metadata)))

    def memory_replica_target(self, source) -> MemoryVectorReplicaTarget:
        metadata = memory_vector_replica_metadata(source)
        return MemoryVectorReplicaTarget(redis_sha256=self._target_redis_sha256(),
            index_name=self.index_name("memory", str(source.metadata.get("embedding_version") or "")),
            redis_key=self.prefix("memory", str(source.metadata.get("embedding_version") or "")) + source.id,
            vector_sha256=hashlib.sha256(self.pack_vector(list(source.embedding))).hexdigest(),
            metadata_sha256=approval_value_hash(metadata))

    def _target_redis_sha256(self) -> str:
        pool = self._ensure_client().connection_pool
        options = pool.connection_kwargs
        address = {"host": options.get("host", "localhost"), "port": options.get("port", 6379),
            "db": options.get("db", 0), "path": options.get("path"),
            "connection_class": pool.connection_class.__module__ + "." + pool.connection_class.__name__}
        return approval_value_hash(address)

    async def get_active_version(self, *, entity: str) -> str | None:
        """Read the version selected for online retrieval.

        The pointer is deliberately separate from versioned RediSearch indexes.
        A missing pointer means that no replica is ready and callers should use
        their durable fallback instead of guessing a version.
        """
        raw = await self._client.get(self.active_key(entity))
        if raw is None:
            return None
        version = _text(raw).strip()
        if not version:
            return None
        _safe(version)
        return version

    async def get_active_index(self, *, entity: str) -> str | None:
        version = await self.get_active_version(entity=entity)
        return self.index_name(entity, version) if version else None

    async def activate_index(
        self,
        *,
        entity: str,
        embedding_version: str,
        dimension: int,
    ) -> str:
        """Atomically publish a fully validated version as the active index.

        Index construction and population happen before this method.  Redis'
        single-key ``SET`` is atomic, so readers observe either the previous
        pointer or this complete version; they never observe a partially
        written pointer.  The old index is intentionally retained for delayed
        cleanup and rollback.
        """
        dimension = int(dimension)
        if dimension <= 0:
            raise ValueError("Vector index dimension must be greater than zero")
        _safe(embedding_version)
        await self.validate_index(
            entity=entity,
            embedding_version=embedding_version,
            dimension=dimension,
        )
        await self._client.set(self.active_key(entity), embedding_version)
        LOGGER.info(
            "redis_vector_index_activated",
            extra={
                "entity": entity,
                "embedding_version": embedding_version,
                "dimension": dimension,
            },
        )
        return self.index_name(entity, embedding_version)

    async def validate_replica(
        self,
        *,
        entity: str,
        embedding_version: str,
        dimension: int,
        expected_count: int,
        probe_id: str | None = None,
        probe_vector: list[float] | None = None,
        timeout_seconds: float = 30.0,
        poll_interval_seconds: float = 0.2,
    ) -> None:
        """Wait for RediSearch indexing and verify one authoritative sample."""
        if expected_count < 0:
            raise ValueError("Expected Redis vector document count cannot be negative")
        if timeout_seconds <= 0 or poll_interval_seconds <= 0:
            raise ValueError("Redis vector validation timing must be positive")
        if bool(probe_id) != bool(probe_vector):
            raise ValueError("Redis vector validation probe id and vector are required together")
        deadline = perf_counter() + timeout_seconds
        last_count = -1
        while True:
            await self.validate_index(
                entity=entity,
                embedding_version=embedding_version,
                dimension=dimension,
            )
            last_count = await self.document_count(
                entity=entity,
                embedding_version=embedding_version,
            )
            if last_count == expected_count:
                break
            if perf_counter() >= deadline:
                raise TimeoutError(
                    "Redis vector replica document count did not match PostgreSQL."
                )
            await asyncio.sleep(poll_interval_seconds)

        if probe_id and probe_vector:
            expected_key = f"{self.prefix(entity, embedding_version)}{probe_id}"
            if not await self._client.exists(expected_key):
                raise ValueError(
                    "Redis vector replica is missing the probe document."
                )
            hits = await self.search(
                entity=entity,
                embedding_version=embedding_version,
                vector=probe_vector,
                top_k=1,
            )
            # Tied vectors are ordered arbitrarily by RediSearch, so rank is not
            # a usable signal; a zero distance proves the probe vector itself
            # is indexed without truncation or zero padding.
            distance = float(hits[0].get("vector_distance")) if hits else float("nan")
            if not math.isfinite(distance) or distance > 1e-6:
                raise ValueError(
                    "Redis vector replica did not index the probe vector exactly."
                )
        LOGGER.info(
            "redis_vector_replica_validated",
            extra={
                "entity": entity,
                "embedding_version": embedding_version,
                "dimension": dimension,
                "document_count": last_count,
                "probe_id": probe_id,
            },
        )

    async def document_count(self, *, entity: str, embedding_version: str) -> int:
        info = _mapping(
            await self._client.execute_command(
                "FT.INFO", self.index_name(entity, embedding_version)
            )
        )
        try:
            count = int(info.get("num_docs", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError("Redis vector index returned an invalid document count") from exc
        if count < 0:
            raise ValueError("Redis vector index returned a negative document count")
        return count

    async def deactivate_index(self, *, entity: str) -> bool:
        """Clear the active pointer without deleting any versioned index."""
        deleted = await self._client.delete(self.active_key(entity))
        return bool(deleted)

    async def create_index(self, *, entity: str, embedding_version: str, dimension: int) -> str:
        dimension = int(dimension)
        if dimension <= 0:
            raise ValueError("Vector index dimension must be greater than zero")
        client = self._ensure_client()
        connection_kwargs = getattr(getattr(client, "connection_pool", None), "connection_kwargs", {})
        database = connection_kwargs.get("db") if isinstance(connection_kwargs, dict) else None
        if database not in (None, 0):
            raise ValueError(
                f"Redis vector indexes require logical database 0; configured db is {database}"
            )
        index = self.index_name(entity, embedding_version)
        prefix = self.prefix(entity, embedding_version)
        try:
            await self._client.execute_command(
                "FT.CREATE", index, "ON", "HASH", "PREFIX", "1", prefix,
                "SCHEMA", "embedding", "VECTOR", "HNSW", "6",
                "TYPE", "FLOAT32", "DIM", str(dimension),
                "DISTANCE_METRIC", "COSINE",
                "project_id", "TAG", "case_version_id", "TAG", "status", "TAG",
                "environment", "TAG",
            )
        except ResponseError as exc:
            if "Index already exists" not in str(exc):
                raise
        await self.validate_index(entity=entity, embedding_version=embedding_version, dimension=dimension)
        return index

    async def validate_index(self, *, entity: str, embedding_version: str, dimension: int) -> None:
        """Verify FT.INFO (RESP2/RESP3), not a cached assumption about an index."""
        info = _mapping(await self._client.execute_command("FT.INFO", self.index_name(entity, embedding_version)))
        definition = _mapping(info.get("index_definition", {}))
        prefixes = [_text(value) for value in definition.get("prefixes", [])]
        vector_fields = [_mapping(value) for value in info.get("attributes", [])]
        field = next((value for value in vector_fields if _text(value.get("attribute")) == "embedding"), {})
        if (prefixes != [self.prefix(entity, embedding_version)]
                or _text(definition.get("key_type")) != "HASH"
                or _text(field.get("type")) != "VECTOR"
                or _text(field.get("algorithm")) != "HNSW"
                or _text(field.get("data_type")) != "FLOAT32"
                or _text(field.get("distance_metric")) != "COSINE"
                or int(field.get("dim", 0)) != dimension):
            raise ValueError("Redis vector index contract does not match requested version/dimension")

    async def upsert(
        self,
        *,
        entity: str,
        embedding_version: str,
        point_id: str,
        vector: list[float],
        metadata: dict[str, str] | None = None,
        source_updated_at: datetime | None = None,
    ) -> str:
        blob = self.pack_vector(vector)
        await self.validate_index(entity=entity, embedding_version=embedding_version, dimension=len(vector))
        key = f"{self.prefix(entity, embedding_version)}{point_id}"
        fields: dict[str, Any] = {"embedding": blob}
        fields.update({name: str(value) for name, value in (metadata or {}).items() if name in {"project_id", "case_version_id", "status", "environment"}})
        timestamp = ensure_utc_datetime(source_updated_at)
        revision = timestamp.isoformat(timespec="microseconds") if timestamp is not None else ""
        if revision:
            fields["_source_updated_at"] = revision
        if hasattr(self._client, "eval"):
            args = [value for item in fields.items() for value in item]
            updated = bool(await self._client.eval(_UPSERT_REPLICA_SCRIPT, 1, key, revision, *args))
        else:
            # Compatibility for deterministic client doubles without EVAL.
            current = await self._client.hget(key, "_source_updated_at")
            updated = not current or bool(revision and _text(current) <= revision)
            if updated:
                await self._client.hset(key, mapping=fields)
        if not updated:
            LOGGER.info("memory_vector_replica_outdated_update_skipped", extra={
                "entity": entity, "embedding_version": embedding_version, "point_id": point_id,
            })
        return key

    async def is_current(
        self,
        *,
        entity: str,
        embedding_version: str,
        point_id: str,
        dimension: int,
        source_updated_at: datetime | None,
    ) -> bool:
        """Return whether a versioned point has the authoritative row revision."""
        expected = ensure_utc_datetime(source_updated_at)
        if expected is None:
            return False
        try:
            await self.validate_index(
                entity=entity, embedding_version=embedding_version, dimension=int(dimension)
            )
        except ResponseError as exc:
            if _index_is_missing(exc):
                return False
            raise
        key = f"{self.prefix(entity, embedding_version)}{point_id}"
        raw = await self._client.hget(key, "_source_updated_at")
        return raw is not None and _text(raw) == expected.isoformat(timespec="microseconds")

    async def matches_replica(self, *, entity: str, embedding_version: str, point_id: str,
        vector: list[float], metadata: dict[str, str], source_updated_at: datetime) -> bool:
        """Read the actual indexed target, including revision, vector and declared tags."""
        revision = ensure_utc_datetime(source_updated_at)
        if revision is None:
            raise ValueError("Replica verification requires an authoritative source revision")
        blob = self.pack_vector(vector)
        try:
            await self.validate_index(entity=entity, embedding_version=embedding_version, dimension=len(vector))
        except ResponseError as exc:
            if _index_is_missing(exc):
                return False
            raise
        key = f"{self.prefix(entity, embedding_version)}{point_id}"
        target = {_text(name): value for name, value in (await self._client.hgetall(key)).items()}
        return (target.get("embedding") == blob
            and _text(target.get("_source_updated_at", "")) == revision.isoformat(timespec="microseconds")
            and all(name in target and _text(target[name]) == str(value) for name, value in metadata.items()))

    async def search(
        self,
        *,
        entity: str,
        embedding_version: str,
        vector: list[float],
        top_k: int = 5,
        filters: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        started = perf_counter()
        try:
            blob = self.pack_vector(vector)
            await self.validate_index(entity=entity, embedding_version=embedding_version, dimension=len(vector))
            index = self.index_name(entity, embedding_version)
            query_filter = "*"
            if filters:
                clauses = [f"@{name}:{{{self._escape_tag(value)}}}" for name, value in filters.items() if name in {"project_id", "case_version_id", "status", "environment"}]
                query_filter = " ".join(clauses) if clauses else "*"
            count = max(1, int(top_k))
            query = f"({query_filter})=>[KNN {count} @embedding $query AS vector_distance]"
            raw = await self._client.execute_command(
                "FT.SEARCH", index, query, "PARAMS", "2", "query", blob,
                "SORTBY", "vector_distance", "LIMIT", "0", str(count),
                "RETURN", "5", "vector_distance", "project_id", "case_version_id", "status", "environment", "DIALECT", "2",
            )
            decoded = self._decode_search(raw)
            missing = sum("vector_distance" not in hit for hit in decoded)
            null = sum("vector_distance" in hit and hit["vector_distance"] is None for hit in decoded)
            if missing or null:
                # §264 retained None at the validator boundary but no wire
                # reply. Preserve behavior; record shape, never keys/values,
                # so a future occurrence can distinguish absent vs null alias.
                warnings = raw.get(b"warning", raw.get("warning", [])) if isinstance(raw, dict) else []
                LOGGER.warning("redis_vector_search_distance_unavailable", extra={
                    "operation_id": index, "reply_type": type(raw).__name__, "result_count": len(decoded),
                    "missing_distance_count": missing, "null_distance_count": null,
                    "reply_warning_count": len(warnings) if isinstance(warnings, (list, tuple)) else 0,
                })
            return decoded
        except Exception:
            vector_errors_total().labels(store=REDIS_VECTOR_STORE).inc()
            raise
        finally:
            vector_queries_total().labels(store=REDIS_VECTOR_STORE).inc()
            vector_query_seconds().labels(store=REDIS_VECTOR_STORE).observe(
                max(0.0, perf_counter() - started)
            )

    @staticmethod
    def pack_vector(vector: list[float]) -> bytes:
        if not vector or any(isinstance(value, bool) or not isinstance(value, (int, float))
                             or not math.isfinite(value) for value in vector):
            raise ValueError("Vector must contain finite numeric values")
        try:
            blob = struct.pack(f"<{len(vector)}f", *vector)
        except (OverflowError, struct.error) as exc:
            raise ValueError("Vector is not representable as FLOAT32") from exc
        if not any(value != 0 for (value,) in struct.iter_unpack("<f", blob)):
            raise ValueError("Cosine vector must be nonzero after FLOAT32 encoding")
        return blob

    @staticmethod
    def index_name(entity: str, embedding_version: str) -> str:
        return f"qa:vector:{_safe(entity)}:{_safe(embedding_version)}"

    @staticmethod
    def active_key(entity: str) -> str:
        return f"qa:vector:active:{_safe(entity)}"

    @staticmethod
    def prefix(entity: str, embedding_version: str) -> str:
        return f"qa:vector:doc:{_safe(entity)}:{_safe(embedding_version)}:"

    @staticmethod
    def _escape_tag(value: str) -> str:
        return re.sub(r"([\\,.<>\\{\\}\[\"':;!@#$%^&*()\-+=~| ])", r"\\\1", str(value))

    @staticmethod
    def _decode_search(raw: Any) -> list[dict[str, Any]]:
        if isinstance(raw, dict):
            decoded: list[dict[str, Any]] = []
            results = raw.get(b"results", raw.get("results", []))
            for item in results or []:
                if not isinstance(item, dict):
                    continue
                raw_id = item.get(b"id", item.get("id", ""))
                attrs = item.get(b"extra_attributes", item.get("extra_attributes", {})) or {}
                values: dict[str, Any] = {"id": raw_id.decode() if isinstance(raw_id, bytes) else str(raw_id)}
                for name, value in attrs.items():
                    key = name.decode() if isinstance(name, bytes) else str(name)
                    values[key] = value.decode() if isinstance(value, bytes) else value
                decoded.append(values)
            return decoded
        if not raw or len(raw) < 2:
            return []
        results: list[dict[str, Any]] = []
        for index in range(1, len(raw), 2):
            key = raw[index]
            fields = raw[index + 1]
            values: dict[str, Any] = {}
            for offset in range(0, len(fields), 2):
                name = fields[offset].decode() if isinstance(fields[offset], bytes) else str(fields[offset])
                value = fields[offset + 1]
                values[name] = value.decode() if isinstance(value, bytes) else value
            values["id"] = key.decode() if isinstance(key, bytes) else str(key)
            results.append(values)
        return results


def _safe(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(value)):
        raise ValueError("Vector entity/version must be a nonempty alphanumeric identifier")
    return str(value)


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return {_text(key): item for key, item in value.items()}
    if isinstance(value, (list, tuple)) and len(value) % 2 == 0:
        return {_text(value[index]): value[index + 1] for index in range(0, len(value), 2)}
    raise ValueError("Unexpected Redis index metadata response")
