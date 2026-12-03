"""Preserve the observed denied-PUT/closed-DELETE sequence without credentials."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from threading import Thread

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, ConnectionClosedError
import pytest

from tests import test_rustfs_scoped_runtime as scopes


def test_scope_observation_retains_denials_before_transport_failure(tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def denied(self):
            requests.append(self.command)
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = b"<Error><Code>AccessDenied</Code><Message>private-response-marker</Message></Error>"
            self.send_response(403)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Amz-Security-Token", "private-response-token")
            self.end_headers()
            self.wfile.write(body)

        do_GET = denied
        do_PUT = denied

        def do_DELETE(self):
            requests.append(self.command)
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = boto3.session.Session().client("s3", endpoint_url=f"http://127.0.0.1:{server.server_port}",
        region_name="us-east-1", aws_access_key_id="SYNTHETIC_SCOPE_ID", aws_secret_access_key="SYNTHETIC_SCOPE_SECRET",
        config=Config(signature_version="s3v4", retries={"max_attempts": 0}, connect_timeout=2, read_timeout=2))
    try:
        scopes.observe_scope_http(client, tmp_path)
        for action in (lambda: client.get_object(Bucket="owned-test", Key="foreign/retained.json"),
                lambda: client.put_object(Bucket="owned-test", Key="foreign/unallowed.json", Body=b"must-not-write")):
            with pytest.raises(ClientError) as denied:
                action()
            assert scopes.error_code(denied.value)[1] == 403
        with pytest.raises(ConnectionClosedError):
            client.delete_object(Bucket="owned-test", Key="foreign/retained.json")
        raw = (tmp_path / "scoped-http-observations.json").read_text(encoding="utf-8")
        rows = json.loads(raw)
        assert [(row["operation"], row.get("status"), row.get("transport_error")) for row in rows] == [
            ("GetObject", 403, None), ("PutObject", 403, None), ("DeleteObject", None, "ConnectionClosedError")]
        assert requests == ["GET", "PUT", "DELETE"]
        assert all(row["retry_attempts"] == 0 for row in rows[:2])
        assert all(marker not in raw for marker in ("SYNTHETIC_SCOPE", "private-response", "foreign/", "Authorization"))
    finally:
        client.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
