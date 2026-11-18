"""Verify checkpoint readiness or explicitly run the pinned maintenance setup."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.core.config import get_settings
from src.core.log_format import configure_logging


async def execute(args):
    if not args.postgres_database.strip():
        raise ValueError("Explicit existing PostgreSQL database is required")
    settings = get_settings().model_copy(deep=True)
    settings.database.postgres_database = args.postgres_database
    settings.deep_agents.checkpoint_auto_setup = args.execute
    provider = DeepAgentCheckpointProvider(settings)
    try:
        async with provider.open():
            pass
        return {"execute": args.execute, "schema": settings.deep_agents.checkpoint_schema,
            "status": "initialized" if args.execute else "verified"}
    finally:
        await provider.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-database", required=True, help="Explicit existing checkpoint database")
    parser.add_argument("--execute", action="store_true",
        help="Run the pinned schema setup with maintenance credentials; default only verifies readiness")
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args)), sort_keys=True))
    except Exception as exc:
        # Never expose connection credentials or driver/validation input text.
        print(f"framework_checkpoint_initialization_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
