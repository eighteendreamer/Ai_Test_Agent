from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest

from src.application.artifacts.artifact_storage_service import ArtifactStorageService


class _ClientError(Exception):
    def __init__(self, status_code: int, code: str = "NotFound") -> None:
        self.response = {
            "ResponseMetadata": {"HTTPStatusCode": status_code},
            "Error": {"Code": code},
        }
        super().__init__(f"S3 error {status_code}: {code}")


class _Body:
    def __init__(self, content: bytes) -> None:
        self._content = content
        self._position = 0
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self._content) - self._position
        chunk = self._content[self._position:self._position + size]
        self._position += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


class _RustFSClient:
    exceptions = SimpleNamespace(ClientError=_ClientError)

    def __init__(self) -> None:
        self.buckets: set[str] = set()
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}

    def head_bucket(self, *, Bucket: str) -> None:
        if Bucket not in self.buckets:
            raise _ClientError(404, "NoSuchBucket")

    def create_bucket(self, *, Bucket: str) -> None:
        self.buckets.add(Bucket)

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
        self.objects[(Bucket, Key)] = (Body, ContentType)

    def upload_file(
        self,
        filename: str,
        bucket: str,
        key: str,
        *,
        ExtraArgs: dict[str, str],
    ) -> None:
        self.objects[(bucket, key)] = (Path(filename).read_bytes(), ExtraArgs["ContentType"])

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
        content, content_type = self.objects[(Bucket, Key)]
        return {
            "Body": _Body(content),
            "ContentType": content_type,
            "ContentLength": len(content),
            "ETag": '"test-etag"',
        }

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self.objects.pop((Bucket, Key), None)

    def close(self) -> None:
        pass


def _settings(tmp_path: Path, *, backend: str = "rustfs") -> SimpleNamespace:
    return SimpleNamespace(
        storage=SimpleNamespace(
            artifact_root_dir=str(tmp_path / "artifacts"),
            artifact_storage_backend=backend,
            artifact_keep_local_copy=True,
            rustfs_endpoint="127.0.0.1:9000",
            rustfs_access_key="rustfsadmin",
            rustfs_secret_key="rustfsadmin",
            rustfs_session_token="",
            rustfs_bucket="qa-agent",
            rustfs_secure=False,
        ),
    )


def test_rustfs_uploaded_bytes_round_trip_and_delete(tmp_path: Path) -> None:
    client = _RustFSClient()
    service = ArtifactStorageService(_settings(tmp_path))
    service._rustfs_client = lambda: client

    stored = asyncio.run(
        service.store_uploaded_bytes(
            content=b"report body",
            filename="report.txt",
            object_prefix="sessions/session-1",
            content_type="text/plain",
        )
    )

    assert stored == {
        "path": "rustfs://qa-agent/sessions/session-1/report.txt",
        "uri": "rustfs://qa-agent/sessions/session-1/report.txt",
        "storage_backend": "rustfs",
        "bucket": "qa-agent",
        "object_name": "sessions/session-1/report.txt",
        "content_type": "text/plain",
        "original_filename": "report.txt",
        "size_bytes": 11,
    }
    assert client.buckets == {"qa-agent"}

    loaded = asyncio.run(service.read_object_uri(stored["uri"]))
    assert loaded["content"] == b"report body"
    assert loaded["content_type"] == "text/plain"
    assert loaded["etag"] == "test-etag"

    asyncio.run(service.delete_object_uri(stored["uri"]))
    assert client.objects == {}


@pytest.mark.parametrize("in_artifact_root", [False, True])
def test_rustfs_rewrites_file_artifact_and_rejects_minio_uri(tmp_path: Path, in_artifact_root: bool) -> None:
    client = _RustFSClient()
    service = ArtifactStorageService(_settings(tmp_path))
    service._rustfs_client = lambda: client
    artifact = (service._artifact_root / "owned" if in_artifact_root else tmp_path) / "result.json"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text('{"ok": true}', encoding="utf-8")

    output = asyncio.run(
        service.store_output_artifacts(
            {"artifacts": [{"path": str(artifact), "label": "result"}]},
            session_id="session-1",
            turn_id="turn-1",
            tool_key="api-test",
        )
    )

    stored = output["artifacts"][0]
    assert stored["sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()
    source = hashlib.sha256(str(artifact.resolve()).encode("utf-8")).hexdigest()
    expected = "owned/result.json" if in_artifact_root else f"session-1/turn-1/api-test/source-{source}/result.json"
    assert stored["path"] == f"rustfs://qa-agent/{expected}"
    assert stored["storage_backend"] == "rustfs"
    assert artifact.exists()

    with pytest.raises(ValueError, match="Unsupported artifact URI"):
        asyncio.run(service.read_object_uri("minio://qa-agent/result.json"))
    with pytest.raises(ValueError, match="Unsupported artifact URI"):
        asyncio.run(service.delete_object_uri("minio://qa-agent/result.json"))


def test_rustfs_rewrites_inline_content_artifact_and_reuses_embedded_copy(tmp_path: Path) -> None:
    client = _RustFSClient()
    service = ArtifactStorageService(_settings(tmp_path))
    service._rustfs_client = lambda: client
    content = '{"summary":"订单报告","completed":1}'
    artifact = {
        "type": "api_test_report_json",
        "filename": "api-report.json",
        "content_type": "application/json",
        "label": "API 报告",
        "content": content,
    }

    output = asyncio.run(service.store_output_artifacts(
        {"artifacts": [artifact], "report": {"artifacts": [dict(artifact)]}},
        session_id="session-1",
        turn_id="turn-1",
        tool_key="api-test-runner",
    ))

    stored = output["artifacts"][0]
    embedded = output["report"]["artifacts"][0]
    assert stored["path"].startswith("rustfs://qa-agent/session-1/turn-1/api-test-runner/api-report-")
    assert stored["path"].endswith(".json")
    assert embedded["path"] == stored["path"]
    assert stored["storage_backend"] == "rustfs"
    assert stored["size_bytes"] == len(content.encode("utf8"))
    assert stored["sha256"] == hashlib.sha256(content.encode("utf8")).hexdigest()
    assert embedded["sha256"] == stored["sha256"]
    assert "content" not in stored and "content" not in embedded
    assert len(client.objects) == 1
    assert next(iter(client.objects.values())) == (content.encode("utf8"), "application/json")


def test_existing_rustfs_artifact_reference_is_frozen_to_current_object_sha256(tmp_path: Path) -> None:
    client = _RustFSClient()
    client.buckets.add("qa-agent")
    client.objects[("qa-agent", "owned/existing.json")] = (b"frozen object bytes", "application/json")
    service = ArtifactStorageService(_settings(tmp_path))
    service._rustfs_client = lambda: client

    result = asyncio.run(service.store_output_artifacts(
        {"artifacts": [{"type": "json", "label": "existing.json",
            "path": "rustfs://qa-agent/owned/existing.json"}]},
        session_id="session-1", turn_id="turn-1", tool_key="api-test"))

    descriptor = result["artifacts"][0]
    assert descriptor["sha256"] == hashlib.sha256(b"frozen object bytes").hexdigest()
    untyped = asyncio.run(service.store_output_artifacts(
        {"artifacts": [{"path": descriptor["path"]}]},
        session_id="session-1", turn_id="turn-1", tool_key="api-test"))["artifacts"][0]
    assert untyped["sha256"] == descriptor["sha256"]
    with pytest.raises(ValueError, match="differs from its supplied SHA256"):
        asyncio.run(service.store_output_artifacts(
            {"artifacts": [{"type": "json", "label": "existing.json",
                "path": descriptor["path"], "sha256": "0" * 64}]},
            session_id="session-1", turn_id="turn-1", tool_key="api-test"))
    client.objects[("qa-agent", "owned/existing.json")] = (b"changed object bytes", "application/json")
    assert service.read_object_sha256_sync(descriptor["path"]) == hashlib.sha256(b"changed object bytes").hexdigest()


def test_non_rustfs_backend_is_disabled(tmp_path: Path) -> None:
    service = ArtifactStorageService(_settings(tmp_path, backend="local"))

    assert service.enabled is False
    with pytest.raises(RuntimeError, match="not enabled"):
        asyncio.run(
            service.store_uploaded_bytes(
                content=b"data",
                filename="data.bin",
                object_prefix="test",
            )
        )


def test_rustfs_client_uses_configured_s3_endpoint(tmp_path: Path) -> None:
    service = ArtifactStorageService(_settings(tmp_path))

    client = service._rustfs_client()

    assert client.meta.endpoint_url == "http://127.0.0.1:9000"
    assert client.meta.config.signature_version == "s3v4"
    assert client.meta.config.s3 == {"addressing_style": "path"}


def test_rustfs_operations_reuse_one_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clients: list[_RustFSClient] = []
    buckets: set[str] = set()
    objects: dict[tuple[str, str], tuple[bytes, str]] = {}

    def create_client(service_name: str, **kwargs):
        assert service_name == "s3"
        client = _RustFSClient()
        client.buckets = buckets
        client.objects = objects
        clients.append(client)
        return client

    monkeypatch.setattr(boto3, "client", create_client)
    monkeypatch.setattr(boto3.session, "Session", lambda: SimpleNamespace(client=create_client))
    service = ArtifactStorageService(_settings(tmp_path))

    stored = asyncio.run(service.store_uploaded_bytes(
        content=b"payload", filename="artifact.txt", object_prefix="session",
    ))
    assert asyncio.run(service.read_object_uri(stored["uri"]))["content"] == b"payload"
    asyncio.run(service.delete_object_uri(stored["uri"]))

    assert len(clients) == 1


def test_concurrent_first_access_creates_one_client_and_closes_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clients: list[_RustFSClient] = []
    closes: list[_RustFSClient] = []

    class ClosableClient(_RustFSClient):
        def close(self):
            closes.append(self)

    def create_client(service_name: str, **kwargs):
        assert service_name == "s3"
        client = ClosableClient()
        clients.append(client)
        return client

    monkeypatch.setattr(boto3, "client", create_client)
    monkeypatch.setattr(boto3.session, "Session", lambda: SimpleNamespace(client=create_client))
    service = ArtifactStorageService(_settings(tmp_path))

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: service._rustfs_client(), range(8)))

    assert len(clients) == 1
    assert all(result is clients[0] for result in results)
    asyncio.run(service.close())
    asyncio.run(service.close())
    assert closes == clients
    with pytest.raises(RuntimeError, match="closed"):
        service._rustfs_client()
