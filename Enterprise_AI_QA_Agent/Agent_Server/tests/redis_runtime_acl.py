"""Owned Redis ACL identity for the original runtime command/key contract."""
from __future__ import annotations

from contextlib import asynccontextmanager
import json
import os
import secrets
from types import SimpleNamespace
from urllib.parse import quote, urlsplit, urlunsplit
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from redis.exceptions import AuthenticationError


# Fixed redis-py 8.1.0 ACL SETUSER and the project's Redis store/Lua call sites
# define this explicit deployment profile; no broad category or root fallback.
CONNECTION_COMMANDS = ("ping", "hello", "select", "client|setinfo", "acl|whoami")
RUNTIME_COMMANDS = (
    "get", "set", "del", "exists", "expire", "ttl", "pttl", "pexpire", "incr", "incrby",
    "hget", "hset", "hgetall", "hsetnx", "hincrby", "hdel", "hexists",
    "zadd", "zrangebyscore", "zrem", "rpush", "lrange", "ltrim", "llen",
    "eval", "time", "xgroup|create", "xreadgroup", "xadd", "xack", "xclaim", "xautoclaim",
    "xpending", "xrange", "xlen", "xinfo|groups", "xtrim",
)
METRICS_COMMANDS = ("info", "slowlog|len", "slowlog|get", "xlen", "xpending", "xinfo|groups")


def resource_lease_key_patterns(settings):
    """Match main/cleanup's configured namespace and the five existing key classes."""
    namespace = settings.orchestration.resource_lease_namespace
    return tuple(f"{namespace}:{suffix}" for suffix in (
        "lease:*", "fencing:*", "quota:limits", "quota:usage", "cleanup:inventory_deliveries"))


@asynccontextmanager
async def scoped_redis_runtime(directory, *, key_patterns, application_commands=RUNTIME_COMMANDS):
    base_url = os.getenv("QA_ISOLATED_RUNTIME_REDIS_URL", "").strip()
    if not base_url:
        pytest.fail("Set the existing isolated test Redis URL; no service is started", pytrace=False)
    parsed = urlsplit(base_url)
    assert parsed.hostname in {"127.0.0.1", "localhost", "::1"} and parsed.scheme == "redis"
    assert key_patterns and all(value != "*" for value in key_patterns)
    admin = Redis.from_url(base_url, decode_responses=True)
    user, password = "qa_runtime_" + uuid4().hex[:16], secrets.token_hex(24)
    netloc = quote(user, safe="") + ":" + quote(password, safe="") + "@" + parsed.netloc.rsplit("@", 1)[-1]
    runtime_url = urlunsplit(parsed._replace(netloc=netloc))
    client = Redis.from_url(runtime_url, decode_responses=True)
    created = False
    original_admin = await admin.acl_getuser(parsed.username or "default")
    try:
        assert await admin.acl_getuser(user) is None
        assert await admin.acl_setuser(user, enabled=True, reset=True, passwords=["+" + password],
            commands=["+" + value for value in (*CONNECTION_COMMANDS, *application_commands)], keys=list(key_patterns))
        created = True
        assert await client.acl_whoami() == user and await client.ping()
        configured = await admin.acl_getuser(user)
        assert "nopass" not in configured["flags"] and "allkeys" not in configured["flags"]
        assert "allcommands" not in configured["flags"] and configured["categories"] == ["-@all"]
        assert set(configured["keys"]) == {"~" + value for value in key_patterns}
        denied_admin = []
        # DRYRUN never executes these commands, even if this profile regresses.
        for args in (("FLUSHALL",), ("FLUSHDB",), ("CONFIG", "GET", "databases"),
                ("ACL", "SETUSER", user, "on")):
            result = await admin.acl_dryrun(user, *args)
            command = args[0].lower() + ("|" + args[1].lower() if args[0] in {"CONFIG", "ACL"} else "")
            assert result == f"User {user} has no permissions to run the '{command}' command"
            denied_admin.append(" ".join(args[:2]))
        (directory / "redis-runtime-policy.json").write_text(json.dumps({
            "username": user, "commands": list((*CONNECTION_COMMANDS, *application_commands)),
            "key_patterns": list(key_patterns), "denied_admin_dryruns": denied_admin,
            "explicit_command_allowlist": True, "root_account_unchanged": True,
            "credentials_persisted": False}, indent=2), encoding="utf-8")
        yield SimpleNamespace(url=runtime_url, username=user, password=password, client=client, admin=admin)
    finally:
        await client.aclose()
        if created:
            assert await admin.acl_deluser(user) == 1
            assert await admin.acl_getuser(user) is None
            revoked = Redis.from_url(runtime_url, decode_responses=True)
            try:
                with pytest.raises(AuthenticationError):
                    await revoked.ping()
            finally:
                await revoked.aclose()
            assert await admin.acl_getuser(parsed.username or "default") == original_admin
            (directory / "redis-runtime-cleanup.json").write_text(json.dumps({
                "owned_acl_user_removed": True, "fresh_authentication_revoked": True,
                "original_admin_acl_unchanged": True, "credentials_persisted": False}), encoding="utf-8")
        await admin.aclose()
