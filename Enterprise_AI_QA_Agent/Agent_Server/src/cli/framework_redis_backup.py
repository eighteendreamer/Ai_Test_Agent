"""Private native Redis archives of explicit keys; no namespace scan or replace."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

from redis.asyncio import Redis

from src.core.config import get_settings
from src.core.log_format import configure_logging
from src.runtime.framework_redis_backup import RedisBackupReference, backup_redis_keys, restore_redis_keys


async def execute(args):
    client = Redis.from_url(get_settings().database.redis_url, decode_responses=False)
    try:
        # redis-py's URL query/path database wins over a db kwarg. Confirm the
        # resolved target rather than silently overriding the operator's URL.
        actual = client.connection_pool.connection_kwargs.get("db", 0)
        if args.database < 0 or args.database != actual:
            raise ValueError("Explicit Redis database differs from configured connection")
        if args.command == "dump":
            if args.reference.exists():
                raise FileExistsError("Redis backup reference already exists")
            keys = json.loads(args.keys.read_text(encoding="utf-8-sig"))
            if not isinstance(keys, list):
                raise ValueError("Redis backup inventory must be a private key list")
            reference = await backup_redis_keys(client, keys, args.archive)
            with args.reference.open("x", encoding="utf-8") as stream:
                stream.write(reference.model_dump_json(indent=2))
            return reference.model_dump(mode="json")
        reference = RedisBackupReference.model_validate_json(args.reference.read_text(encoding="utf-8-sig"))
        return await restore_redis_keys(client, args.archive, reference)
    finally:
        await client.aclose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("dump", "restore"):
        command = commands.add_parser(name)
        command.add_argument("--archive", type=Path, required=True, help="Private ZIP of native Redis values")
        command.add_argument("--reference", type=Path, required=True, help="Archive SHA/size reference")
        command.add_argument("--database", type=int, required=True, help="Must equal the database in configured Redis URL")
        if name == "dump":
            command.add_argument("--keys", type=Path, required=True, help="Private JSON list of exact keys")
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args)), sort_keys=True))
    except Exception as exc:
        # Private key names, RDB values and connection credentials are excluded.
        print(f"framework_redis_backup_failed operation={args.command} error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
