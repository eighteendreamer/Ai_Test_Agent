from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
from copy import deepcopy
from pathlib import Path, PurePosixPath
from threading import Lock
from typing import Any

from src.core.config import Settings

logger = logging.getLogger(__name__)


class ArtifactStorageService:
    """Uploads tool artifacts to the configured object storage backend."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._artifact_root = (Path(__file__).resolve().parents[2] / settings.storage.artifact_root_dir).resolve()
        self._client_lock = Lock()
        self._client: Any | None = None
        self._closed = False

    @property
    def enabled(self) -> bool:
        return self._settings.storage.artifact_storage_backend.lower() == "rustfs"

    async def store_output_artifacts(
        self,
        output: dict[str, Any],
        *,
        session_id: str,
        turn_id: str,
        tool_key: str,
    ) -> dict[str, Any]:
        if not self.enabled:
            return output
        cache: dict[str, dict[str, Any]] = {}
        normalized = deepcopy(output)
        return await asyncio.to_thread(
            self._rewrite_artifact_paths,
            normalized,
            session_id=session_id,
            turn_id=turn_id,
            tool_key=tool_key,
            cache=cache,
        )

    async def store_uploaded_bytes(
        self,
        *,
        content: bytes,
        filename: str,
        object_prefix: str,
        content_type: str | None = None,
        bucket_name: str | None = None,
        object_name: str | None = None,
    ) -> dict[str, Any]:
        target = self.describe_uploaded_bytes(content=content, filename=filename, object_prefix=object_prefix,
            content_type=content_type, bucket_name=bucket_name, object_name=object_name)
        await asyncio.to_thread(self._put_object, bucket_name=target["bucket"], object_name=target["object_name"],
            content=content, content_type=target["content_type"])
        return target

    def describe_uploaded_bytes(
        self, *, content: bytes, filename: str, object_prefix: str, content_type: str | None = None,
        bucket_name: str | None = None, object_name: str | None = None,
    ) -> dict[str, Any]:
        """Resolve the same upload target without creating a client or writing."""
        if not self.enabled:
            raise RuntimeError("Artifact storage backend is not enabled.")

        target_bucket = bucket_name or self._settings.storage.rustfs_bucket
        resolved_object_name = (
            self._safe_object_name(object_name)
            if object_name
            else self._build_uploaded_object_name(object_prefix=object_prefix, filename=filename)
        )
        resolved_content_type = content_type or self._content_type(Path(filename))
        rustfs_uri = f"rustfs://{target_bucket}/{resolved_object_name}"
        return {
            "path": rustfs_uri,
            "uri": rustfs_uri,
            "storage_backend": "rustfs",
            "bucket": target_bucket,
            "object_name": resolved_object_name,
            "content_type": resolved_content_type,
            "original_filename": filename,
            "size_bytes": len(content),
        }

    async def store_uploaded_file(self, *, path: Path, object_prefix: str,
                                  object_name: str | None = None) -> dict[str, Any]:
        """Stream a file to an explicit object identity using the shared client."""
        if not self.enabled:
            raise RuntimeError("Artifact storage backend is not enabled.")
        path = Path(path).resolve()
        size = path.stat().st_size
        target = self._safe_object_name(object_name) if object_name else self._build_uploaded_object_name(
            object_prefix=object_prefix, filename=path.name,
        )
        result = await asyncio.to_thread(self._store_artifact_dict, {"path": str(path)},
            session_id="", turn_id="", tool_key="", cache={}, object_name=target)
        return {**result, "original_filename": path.name, "size_bytes": size}

    async def delete_object_uri(self, uri: str) -> None:
        if not self.enabled:
            return
        if not uri.startswith("rustfs://"):
            raise ValueError(f"Unsupported artifact URI: {uri}")
        bucket, object_name = self._parse_rustfs_uri(uri)
        await asyncio.to_thread(self._delete_object, bucket, object_name)

    async def read_object_uri(self, uri: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.read_object_uri_sync, uri)

    def read_object_uri_sync(self, uri: str) -> dict[str, Any]:
        """Read the same object from an existing synchronous transaction."""
        if not self.enabled:
            raise RuntimeError("Artifact storage backend is not enabled.")
        if not uri.startswith("rustfs://"):
            raise ValueError(f"Unsupported artifact URI: {uri}")

        bucket, object_name = self._parse_rustfs_uri(uri)
        return self._read_object(uri, bucket, object_name)

    async def read_object_uri_if_exists(self, uri: str) -> dict[str, Any] | None:
        """Read an operator target; only S3's confirmed NoSuchKey means absent."""
        if not self.enabled or not uri.startswith("rustfs://"):
            raise ValueError("Object inspection requires an enabled RustFS URI")
        bucket, object_name = self._parse_rustfs_uri(uri)
        return await asyncio.to_thread(self._read_object, uri, bucket, object_name, allow_missing=True)

    async def restore_object_uri_if_absent(self, uri: str, *, content: bytes, content_type: str) -> bool:
        """Operator restore only: preserve the exact URI in an existing bucket.

        S3 PutObject IfNoneMatch='*' is atomic; a pre-read cannot protect a
        concurrent writer. False means the caller must verify existing bytes,
        not that an existing object's integrity has already been established.
        """
        if not self.enabled or not uri.startswith("rustfs://"):
            raise ValueError("Object restoration requires an enabled RustFS URI")
        bucket, object_name = self._parse_rustfs_uri(uri)
        return await asyncio.to_thread(self._restore_object_if_absent, bucket, object_name, content, content_type)

    def _restore_object_if_absent(self, bucket, object_name, content, content_type):
        from botocore.exceptions import ClientError

        try:
            self._rustfs_client().put_object(Bucket=bucket, Key=object_name, Body=content,
                ContentType=content_type, IfNoneMatch="*")
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status == 412:
                logger.info("rustfs_restore_object_already_exists")
                return False
            logger.error("rustfs_restore_object_failed", extra={"error_type": type(exc).__name__,
                "status_code": status})
            raise
        except Exception as exc:
            logger.error("rustfs_restore_object_unsettled", extra={"error_type": type(exc).__name__})
            raise
        logger.info("rustfs_restore_object_created", extra={"size_bytes": len(content)})
        return True

    async def copy_object_uri(
        self,
        uri: str,
        *,
        bucket_name: str,
        object_name: str,
    ) -> dict[str, Any]:
        source = await self.read_object_uri(uri)
        return await self.store_uploaded_bytes(
            content=source["content"],
            filename=Path(source["object_name"]).name,
            object_prefix="",
            content_type=str(source.get("content_type") or "application/octet-stream"),
            bucket_name=bucket_name,
            object_name=object_name,
        )

    async def move_object_uri(
        self,
        uri: str,
        *,
        bucket_name: str,
        object_name: str,
    ) -> dict[str, Any]:
        copied = await self.copy_object_uri(
            uri,
            bucket_name=bucket_name,
            object_name=object_name,
        )
        await self.delete_object_uri(uri)
        return copied

    def _rewrite_artifact_paths(
        self,
        value: Any,
        *,
        session_id: str,
        turn_id: str,
        tool_key: str,
        cache: dict[str, dict[str, Any]],
    ) -> Any:
        if isinstance(value, list):
            for index, item in enumerate(value):
                value[index] = self._rewrite_artifact_paths(
                    item,
                    session_id=session_id,
                    turn_id=turn_id,
                    tool_key=tool_key,
                    cache=cache,
                )
            return value

        if not isinstance(value, dict):
            return value

        inline_key = self._inline_artifact_cache_key(value, session_id=session_id,
            turn_id=turn_id, tool_key=tool_key)
        if inline_key is not None:
            stored_inline = cache.get(inline_key)
            if stored_inline is None:
                stored_inline = self._store_inline_artifact(value, cache_key=inline_key,
                    session_id=session_id, turn_id=turn_id, tool_key=tool_key)
                cache[inline_key] = stored_inline
            value.update(stored_inline)
            value.pop("content", None)
            if stored_inline.get("path"):
                cache[f"rustfs-sha256:{stored_inline['path']}"] = {"sha256": stored_inline["sha256"]}

        cached = self._cached_artifact(value, cache)
        if cached is not None:
            value.update(cached)
        elif self._is_file_artifact(value):
            stored = self._store_artifact_dict(
                value,
                session_id=session_id,
                turn_id=turn_id,
                tool_key=tool_key,
                cache=cache,
            )
            value.update(stored)

        uri = str(value.get("path") or "").strip()
        if uri.startswith("rustfs://"):
            expected_sha256 = value.get("sha256")
            if "content" in value:
                content = value["content"]
                if isinstance(content, str):
                    raw_content = content.encode("utf-8")
                elif isinstance(content, (bytes, bytearray, memoryview)):
                    raw_content = bytes(content)
                else:
                    raise ValueError("RustFS artifact inline content has an unsupported type.")
                content_sha256 = hashlib.sha256(raw_content).hexdigest()
                if expected_sha256 is not None and expected_sha256 != content_sha256:
                    raise ValueError("RustFS artifact inline content differs from its supplied SHA256.")
                expected_sha256 = content_sha256
            object_sha = cache.get(f"rustfs-sha256:{uri}")
            actual_sha256 = (object_sha or {}).get("sha256")
            if actual_sha256 is None:
                actual_sha256 = self.read_object_sha256_sync(uri)
                cache[f"rustfs-sha256:{uri}"] = {"sha256": actual_sha256}
            if expected_sha256 is not None and expected_sha256 != actual_sha256:
                raise ValueError("RustFS artifact content differs from its supplied SHA256.")
            value["sha256"] = actual_sha256

        for key, item in list(value.items()):
            if key == "path" and self._is_file_artifact(value):
                continue
            value[key] = self._rewrite_artifact_paths(
                item,
                session_id=session_id,
                turn_id=turn_id,
                tool_key=tool_key,
                cache=cache,
            )
        return value

    def _inline_artifact_cache_key(
        self,
        value: dict[str, Any],
        *,
        session_id: str,
        turn_id: str,
        tool_key: str,
    ) -> str | None:
        if "content" not in value or not value.get("filename") or not (value.get("type") or value.get("artifact_type")):
            return None
        existing_path = str(value.get("path") or "").strip()
        if existing_path.startswith("rustfs://"):
            return None
        content = value.get("content")
        if isinstance(content, str):
            raw = content.encode("utf-8")
        elif isinstance(content, (bytes, bytearray, memoryview)):
            raw = bytes(content)
        else:
            return None
        digest = hashlib.sha256(raw).hexdigest()
        filename = Path(str(value["filename"])).name
        content_type = str(value.get("content_type") or self._content_type(Path(filename)))
        return ":".join((session_id, turn_id, tool_key, filename, content_type, digest))

    def _store_inline_artifact(
        self,
        value: dict[str, Any],
        *,
        cache_key: str,
        session_id: str,
        turn_id: str,
        tool_key: str,
    ) -> dict[str, Any]:
        content = value["content"]
        raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        digest = hashlib.sha256(raw).hexdigest()
        original_filename = Path(str(value["filename"])).name or "artifact.bin"
        source_path = Path(original_filename)
        safe_stem = self._safe_segment(source_path.stem)[:80] or "artifact"
        raw_suffix = source_path.suffix.lstrip(".")
        safe_suffix = f".{self._safe_segment(raw_suffix)[:20]}" if raw_suffix else ""
        safe_session = self._safe_segment(session_id or "session")
        safe_turn = self._safe_segment(turn_id or "turn")
        safe_tool = self._safe_segment(tool_key or "tool")
        object_name = self._safe_object_name(
            f"{safe_session}/{safe_turn}/{safe_tool}/{safe_stem}-{digest[:16]}{safe_suffix}"
        )
        content_type = str(value.get("content_type") or self._content_type(source_path))
        bucket = self._settings.storage.rustfs_bucket
        self._put_object(bucket_name=bucket, object_name=object_name,
            content=raw, content_type=content_type)
        logger.info("rustfs_inline_artifact_stored", extra={
            "session_id": session_id, "turn_id": turn_id, "tool_key": tool_key,
            "artifact_type": str(value.get("type") or value.get("artifact_type") or "file"),
            "bucket": bucket, "object_name": object_name, "size_bytes": len(raw),
        })
        uri = f"rustfs://{bucket}/{object_name}"
        return {
            "path": uri,
            "uri": uri,
            "storage_backend": "rustfs",
            "bucket": bucket,
            "object_name": object_name,
            "content_type": content_type,
            "original_filename": original_filename,
            "size_bytes": len(raw),
            "sha256": digest,
        }

    def _cached_artifact(self, value: dict[str, Any], cache: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        raw_path = str(value.get("path") or "").strip()
        if not raw_path or "://" in raw_path:
            return None
        try:
            return cache.get(str(Path(raw_path).resolve()))
        except (OSError, ValueError):
            return None

    def _is_file_artifact(self, value: dict[str, Any]) -> bool:
        raw_path = str(value.get("path") or "").strip()
        if not raw_path or "://" in raw_path:
            return False
        try:
            path = Path(raw_path)
        except (OSError, ValueError):
            return False
        return path.exists() and path.is_file()

    def _store_artifact_dict(
        self,
        artifact: dict[str, Any],
        *,
        session_id: str,
        turn_id: str,
        tool_key: str,
        cache: dict[str, dict[str, Any]],
        object_name: str | None = None,
    ) -> dict[str, Any]:
        local_path = Path(str(artifact.get("path") or "")).resolve()
        cache_key = str(local_path)
        if cache_key in cache:
            return cache[cache_key]

        object_name = object_name or self._object_name(
            local_path,
            session_id=session_id,
            turn_id=turn_id,
            tool_key=tool_key,
        )
        source_sha256 = self._sha256_file(local_path)
        content_type = self._content_type(local_path)
        client = self._rustfs_client()
        self._ensure_bucket(client, self._settings.storage.rustfs_bucket)
        try:
            client.upload_file(
                str(local_path),
                self._settings.storage.rustfs_bucket,
                object_name,
                ExtraArgs={"ContentType": content_type},
            )
        except Exception as exc:
            logger.exception(
                "rustfs_file_store_failed bucket=%s object_name=%s local_path=%s",
                self._settings.storage.rustfs_bucket,
                object_name,
                local_path,
            )
            raise RuntimeError(
                f"Failed to store file '{local_path}' as RustFS object "
                f"'{self._settings.storage.rustfs_bucket}/{object_name}': {exc}"
            ) from exc
        logger.info(
            "rustfs_file_stored bucket=%s object_name=%s local_path=%s",
            self._settings.storage.rustfs_bucket,
            object_name,
            local_path,
        )

        rustfs_uri = f"rustfs://{self._settings.storage.rustfs_bucket}/{object_name}"
        if self._sha256_file(local_path) != source_sha256:
            raise RuntimeError("Local artifact file changed during RustFS storage.")
        stored = {
            "path": rustfs_uri,
            "uri": rustfs_uri,
            "storage_backend": "rustfs",
            "bucket": self._settings.storage.rustfs_bucket,
            "object_name": object_name,
            "content_type": content_type,
            "original_local_path": str(local_path),
            "sha256": source_sha256,
        }
        cache[cache_key] = stored
        cache[f"rustfs-sha256:{rustfs_uri}"] = {"sha256": source_sha256}

        if not self._settings.storage.artifact_keep_local_copy:
            self._remove_local_file(local_path)

        return stored

    def _object_name(self, local_path: Path, *, session_id: str, turn_id: str, tool_key: str) -> str:
        try:
            relative = local_path.relative_to(self._artifact_root)
            return self._normalize_object_name(relative)
        except ValueError:
            safe_tool = self._safe_segment(tool_key or "tool")
            safe_session = self._safe_segment(session_id or "session")
            safe_turn = self._safe_segment(turn_id or "turn")
            # External producers can use the same basename in independent
            # workspaces under one turn. Preserve their resolved source identity
            # without including the host path in the public object name.
            source = hashlib.sha256(str(local_path).encode("utf-8")).hexdigest()
            return f"{safe_session}/{safe_turn}/{safe_tool}/source-{source}/{local_path.name}"

    def _normalize_object_name(self, relative: Path) -> str:
        return "/".join(self._safe_segment(part) for part in relative.parts if part)

    def _build_uploaded_object_name(self, *, object_prefix: str, filename: str) -> str:
        safe_prefix = "/".join(self._safe_segment(part) for part in object_prefix.split("/") if part.strip())
        safe_name = self._safe_segment(filename or "upload.bin")
        return f"{safe_prefix}/{safe_name}" if safe_prefix else safe_name

    def _safe_object_name(self, value: str) -> str:
        return "/".join(
            self._safe_segment(part)
            for part in PurePosixPath(str(value)).parts
            if part not in {"", ".", "/"}
        )

    def _safe_segment(self, value: str) -> str:
        normalized = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in str(value))
        return normalized.strip("._") or "artifact"

    def _content_type(self, path: Path) -> str:
        guessed, _ = mimetypes.guess_type(str(path))
        return guessed or "application/octet-stream"

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with Path(path).open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def read_object_sha256_sync(self, uri: str) -> str:
        """Hash the exact current RustFS object without buffering it in memory."""
        if not self.enabled or not uri.startswith("rustfs://"):
            raise ValueError("Object digest inspection requires an enabled RustFS URI.")
        bucket, object_name = self._parse_rustfs_uri(uri)
        try:
            response = self._rustfs_client().get_object(Bucket=bucket, Key=object_name)
        except Exception as exc:
            logger.exception("rustfs_object_digest_read_failed", extra={
                "bucket": bucket, "object_name": object_name, "error_type": type(exc).__name__})
            raise RuntimeError("Failed to read RustFS artifact bytes for integrity verification.") from exc
        body = response["Body"]
        digest, size_bytes = hashlib.sha256(), 0
        try:
            while True:
                chunk = body.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                size_bytes += len(chunk)
        except Exception as exc:
            logger.exception("rustfs_object_digest_stream_failed", extra={
                "bucket": bucket, "object_name": object_name, "size_bytes": size_bytes,
                "error_type": type(exc).__name__})
            raise RuntimeError("RustFS artifact byte stream failed during integrity verification.") from exc
        finally:
            body.close()
        expected_size = response.get("ContentLength")
        if expected_size is not None and expected_size != size_bytes:
            logger.warning("rustfs_object_digest_size_mismatch", extra={
                "bucket": bucket, "object_name": object_name, "expected_size": expected_size,
                "actual_size": size_bytes})
            raise RuntimeError("RustFS artifact size changed during integrity verification.")
        logger.info("rustfs_object_digest_read", extra={
            "bucket": bucket, "object_name": object_name, "size_bytes": size_bytes})
        return digest.hexdigest()

    def _rustfs_client(self):
        with self._client_lock:
            if self._closed:
                raise RuntimeError("RustFS client is closed.")
            if self._client is None:
                self._client = self._create_rustfs_client()
            return self._client

    def _create_rustfs_client(self):
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:
            raise RuntimeError("RustFS artifact storage requires the 'boto3' Python package.") from exc
        scheme = "https" if self._settings.storage.rustfs_secure else "http"
        endpoint = f"{scheme}://{self._settings.storage.rustfs_endpoint}"
        try:
            client = boto3.session.Session().client(
                "s3",
                endpoint_url=endpoint,
                aws_access_key_id=self._settings.storage.rustfs_access_key,
                aws_secret_access_key=self._settings.storage.rustfs_secret_key,
                aws_session_token=self._settings.storage.rustfs_session_token or None,
                region_name="us-east-1",
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                    retries={"mode": "standard", "max_attempts": 3},
                ),
            )
        except Exception:
            logger.exception("rustfs_client_creation_failed", extra={"endpoint": endpoint})
            raise
        logger.info("rustfs_client_created", extra={"endpoint": endpoint})
        return client

    async def close(self) -> None:
        await asyncio.to_thread(self.close_sync)

    def close_sync(self) -> None:
        """Close a short-lived storage reader created by a synchronous transaction."""
        self._close_client()

    def _close_client(self) -> None:
        with self._client_lock:
            if self._closed:
                return
            self._closed = True
            client = self._client
            self._client = None
        if client is not None:
            client.close()
            logger.info("rustfs_client_closed")

    def _ensure_bucket(self, client: Any, bucket_name: str) -> None:
        try:
            client.head_bucket(Bucket=bucket_name)
            return
        except client.exceptions.ClientError as exc:
            status_code = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
            error_code = str(exc.response.get("Error", {}).get("Code", ""))
            if status_code not in {404} and error_code not in {"404", "NoSuchBucket", "NotFound"}:
                raise RuntimeError(f"Failed to inspect RustFS bucket '{bucket_name}': {exc}") from exc
        client.create_bucket(Bucket=bucket_name)
        logger.info("rustfs_bucket_created bucket=%s", bucket_name)

    def _put_object(
        self,
        *,
        bucket_name: str,
        object_name: str,
        content: bytes,
        content_type: str,
    ) -> None:
        client = self._rustfs_client()
        self._ensure_bucket(client, bucket_name)
        try:
            client.put_object(
                Bucket=bucket_name,
                Key=object_name,
                Body=content,
                ContentType=content_type,
            )
        except Exception as exc:
            logger.exception(
                "rustfs_object_store_failed bucket=%s object_name=%s size_bytes=%s",
                bucket_name,
                object_name,
                len(content),
            )
            raise RuntimeError(
                f"Failed to store RustFS object '{bucket_name}/{object_name}': {exc}"
            ) from exc
        logger.info(
            "rustfs_object_stored bucket=%s object_name=%s size_bytes=%s",
            bucket_name,
            object_name,
            len(content),
        )

    def _read_object(self, uri: str, bucket: str, object_name: str, *, allow_missing=False) -> dict[str, Any] | None:
        from botocore.exceptions import ClientError

        client = self._rustfs_client()
        try:
            response = client.get_object(Bucket=bucket, Key=object_name)
        except Exception as exc:
            if (allow_missing and isinstance(exc, ClientError)
                and exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404
                and exc.response.get("Error", {}).get("Code") == "NoSuchKey"):
                logger.info("rustfs_object_inspected_absent")
                return None
            logger.exception(
                "rustfs_object_read_failed bucket=%s object_name=%s",
                bucket,
                object_name,
            )
            raise RuntimeError(f"Failed to read RustFS object '{bucket}/{object_name}': {exc}") from exc
        body = response["Body"]
        try:
            content = body.read()
        finally:
            body.close()
        result = {
            "uri": uri,
            "bucket": bucket,
            "object_name": object_name,
            "content": content,
            "content_type": response.get("ContentType") or self._content_type(Path(object_name)),
            "size_bytes": response.get("ContentLength", len(content)),
            "etag": str(response.get("ETag") or "").strip('"'),
        }
        logger.info(
            "rustfs_object_read bucket=%s object_name=%s size_bytes=%s",
            bucket,
            object_name,
            len(content),
        )
        return result

    def _delete_object(self, bucket: str, object_name: str) -> None:
        client = self._rustfs_client()
        try:
            client.head_bucket(Bucket=bucket)
        except client.exceptions.ClientError as exc:
            status_code = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
            if status_code == 404:
                return
            raise RuntimeError(f"Failed to inspect RustFS bucket '{bucket}': {exc}") from exc
        try:
            client.delete_object(Bucket=bucket, Key=object_name)
        except Exception as exc:
            logger.exception(
                "rustfs_object_delete_failed bucket=%s object_name=%s",
                bucket,
                object_name,
            )
            raise RuntimeError(f"Failed to delete RustFS object '{bucket}/{object_name}': {exc}") from exc
        logger.info("rustfs_object_deleted bucket=%s object_name=%s", bucket, object_name)

    def _remove_local_file(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            return

    def _parse_rustfs_uri(self, uri: str) -> tuple[str, str]:
        raw = uri.removeprefix("rustfs://")
        bucket, _, object_name = raw.partition("/")
        if not bucket or not object_name:
            raise ValueError(f"Invalid RustFS URI: {uri}")
        return bucket, object_name
