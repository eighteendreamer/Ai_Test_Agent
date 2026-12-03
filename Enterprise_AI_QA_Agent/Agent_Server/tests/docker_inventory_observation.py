"""Observe acceptance-only CLI IO without replacing the production cleanup path.

Reference: performance_live_fixture command observations and OutputSafetyPolicy.
Only inventory stderr is retained, redacted; container Command stdout stays private.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
from threading import Lock
import time

from src.application.security.output_safety_policy import OutputSafetyPolicy


@contextmanager
def observe_inventory(path, *, known_sensitive_values=()):
    path = Path(path)
    original = subprocess.run
    policy = OutputSafetyPolicy(known_sensitive_values=known_sensitive_values)
    lock = Lock()

    def observed(args, **kwargs):
        selected = (isinstance(args, (tuple, list)) and len(args) > 1
            and Path(str(args[0])).stem.lower() == "docker" and args[1] == "ps")
        if not selected:
            return original(args, **kwargs)
        started = time.monotonic()

        def record(stdout, stderr, exit_code, timed_out):
            stdout = stdout if isinstance(stdout, bytes) else str(stdout or "").encode("utf-8")
            stderr = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else str(stderr or "")
            row = {"observed_at": datetime.now(timezone.utc).isoformat(), "operation": "ps",
                "timeout_seconds": kwargs.get("timeout"), "exit_code": exit_code,
                "elapsed_seconds": time.monotonic() - started, "timed_out": timed_out,
                "stdout_bytes": len(stdout), "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
                "stderr": policy.sanitize_text(stderr)[0]}
            with lock, path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

        try:
            result = original(args, **kwargs)
        except subprocess.TimeoutExpired as exc:
            record(exc.stdout, exc.stderr, None, True)
            raise
        record(result.stdout, result.stderr, result.returncode, False)
        return result

    subprocess.run = observed
    try:
        yield
    finally:
        subprocess.run = original


def _sensitive_values(value, key=""):
    if isinstance(value, dict):
        for name, item in value.items():
            yield from _sensitive_values(item, name)
    elif hasattr(value, "get_secret_value"):
        yield value.get_secret_value()
    elif isinstance(value, str) and any(word in key.lower() for word in ("password", "secret", "token", "access_key", "api_key")):
        yield value


def main():
    from src.core.config import get_settings

    path, *arguments = sys.argv[1:]
    settings = get_settings()
    sys.argv = ["src.cli.run_resource_cleanup_worker", *arguments]
    with observe_inventory(path, known_sensitive_values=_sensitive_values(settings.model_dump())):
        runpy.run_module("src.cli.run_resource_cleanup_worker", run_name="__main__")


if __name__ == "__main__":
    main()
