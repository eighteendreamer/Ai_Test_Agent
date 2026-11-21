"""Serialize the existing JSON catalog across explicitly co-located services."""
from __future__ import annotations

import asyncio
import logging
import sqlite3


logger = logging.getLogger(__name__)


class SharedLocalCatalogLock:
    """A lock sidecar contains no task state; JSON stays the sole catalog.

    Reuse RunnerJournal's SQLite BEGIN EXCLUSIVE process ownership. The short
    per-operation lock replaces its lifetime ownership here: API and Workers
    must reload the same committed JSON before inspecting or changing it.
    """
    def __init__(self, path, reload):
        self._path, self._reload = path, reload
        self._local = asyncio.Lock()
        self._connection = None

    def _acquire(self):
        connection = sqlite3.connect(self._path, timeout=5, check_same_thread=False)
        try:
            connection.execute("BEGIN EXCLUSIVE")
        except BaseException:
            connection.close()
            raise
        return connection

    async def __aenter__(self):
        await self._local.acquire()
        acquiring = asyncio.create_task(asyncio.to_thread(self._acquire))
        try:
            try:
                self._connection = await asyncio.shield(acquiring)
            except asyncio.CancelledError:
                # As with Docker CLI spawning, cancellation must collect the
                # thread's result before releasing local ownership. Otherwise
                # a later successful BEGIN could leak its native file lock.
                self._connection = await acquiring
                raise
            self._reload()
        except BaseException as exc:
            self._close()
            self._local.release()
            logger.warning("compatibility_catalog_lock_failed", extra={
                "filesystem_boundary": "shared_local_json", "error_type": type(exc).__name__})
            raise
        return self

    def _close(self):
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    async def __aexit__(self, error_type, error, traceback):
        try:
            self._close()
        finally:
            self._local.release()
