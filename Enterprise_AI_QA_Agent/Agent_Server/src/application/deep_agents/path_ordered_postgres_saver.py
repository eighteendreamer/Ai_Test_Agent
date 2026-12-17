"""Pinned Postgres read compatibility for upstream langgraph issue #8382.

Reference: https://github.com/langchain-ai/langgraph/pull/8544
Live writes use task-path order, not hashed task-ID order. Postgres 3.1.2
already stores paths, but drops them on read. Keep official serialization,
storage, and the public BaseCheckpointSaver ancestor walk; only correct the
pending-write ordering. No application-side Delta reducer or schema migration.

Read bounded ancestor pages for the official base walk.
On a separately approved dependency upgrade, run the replay/conformance suite
and remove this compatibility class once upstream supplies the same contract.
"""
from __future__ import annotations

from langgraph.checkpoint.base import BaseCheckpointSaver, get_checkpoint_id
from langgraph.checkpoint.postgres import PostgresSaver


class PathOrderedPostgresSaver(PostgresSaver):
    # Match the pinned SELECT row shape, adding existing columns for Python
    # sorting so correctness does not depend on the database's collation.
    SELECT_SQL = PostgresSaver.SELECT_SQL.replace(
        "cw.blob] order by cw.task_id, cw.idx",
        "cw.blob, cw.task_path::bytea, cw.idx::text::bytea] order by cw.task_id, cw.idx",
    )

    def _load_writes(self, writes):
        ordered = sorted(writes or [], key=lambda row: (
            row[4].decode(), row[0].decode(), int(row[5].decode()),
        ))
        return super()._load_writes([row[:4] for row in ordered])

    def get_delta_channel_history(self, *, config, channels):
        # The pinned optimized history still sorts by task ID. Let the SDK
        # choose ancestors, channel seeds and writes, with a private page per walk.
        return _AncestorReader(self).get_delta_channel_history(config=config, channels=channels)


class _AncestorReader(BaseCheckpointSaver):
    """Serve the official base walk without a SQL round trip for every parent.

    Follow physical parent IDs, never a time range (forks can be interleaved).
    Decode only rows actually requested by the SDK, including legacy sends.
    No page survives a walk, even on the same connection and checkpoint.
    """

    _PAGE = """
        WITH RECURSIVE lineage AS (
            SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, 1 AS depth
            FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = %s AND checkpoint_id = %s
            UNION ALL
            SELECT p.thread_id, p.checkpoint_ns, p.checkpoint_id, p.parent_checkpoint_id, l.depth + 1
            FROM lineage l JOIN checkpoints p ON p.thread_id = l.thread_id
                AND p.checkpoint_ns = l.checkpoint_ns AND p.checkpoint_id = l.parent_checkpoint_id
            WHERE l.depth < 32
        )
    """ + PathOrderedPostgresSaver.SELECT_SQL + """
        WHERE (thread_id, checkpoint_ns, checkpoint_id) IN
            (SELECT thread_id, checkpoint_ns, checkpoint_id FROM lineage)
    """

    def __init__(self, saver):
        super().__init__(serde=saver.serde)
        self._saver = saver
        self._rows = {}
        self._sends = {}
        self._visited = set()

    def get_tuple(self, config):
        location = config["configurable"]
        checkpoint_id = get_checkpoint_id(config)
        if not checkpoint_id:
            # Preserve the database's own ordering for an unspecified head.
            head = self._saver.get_tuple(config)
            if head is not None:
                self._visited.add(get_checkpoint_id(head.config))
            return head
        if checkpoint_id in self._visited:
            raise ValueError("Delta checkpoint ancestry contains a cycle")
        if checkpoint_id not in self._rows:
            thread = location["thread_id"]
            with self._saver._cursor() as cur:
                cur.execute(self._PAGE, (thread, location.get("checkpoint_ns", ""), checkpoint_id))
                self._rows = {row["checkpoint_id"]: row for row in cur.fetchall()}
                parents = [row["parent_checkpoint_id"] for row in self._rows.values()
                    if row["checkpoint"]["v"] < 4 and row["parent_checkpoint_id"]]
                self._sends = {}
                if parents:
                    cur.execute(self._saver.SELECT_PENDING_SENDS_SQL, (thread, parents))
                    self._sends = {row["checkpoint_id"]: row["sends"] for row in cur.fetchall()}
        row = self._rows.pop(checkpoint_id, None)
        if row is None:
            return None
        self._visited.add(checkpoint_id)
        sends = self._sends.get(row["parent_checkpoint_id"])
        if row["checkpoint"]["v"] < 4 and sends:
            if row["channel_values"] is None:
                row["channel_values"] = []
            self._saver._migrate_pending_sends(sends, row["checkpoint"], row["channel_values"])
        return self._saver._load_checkpoint_tuple(row)
