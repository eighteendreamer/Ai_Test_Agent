from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from src.runtime.framework_application_projection import FrameworkProjectionWrite

from src.schemas.memory import MemoryPoint, MemorySearchRequest, MemoryWriteRequest, MemoryVectorRecord


class MemoryStoreProtocol(Protocol):
    @property
    def backend(self) -> str: ...

    async def initialize(self) -> None: ...

    async def refresh_connection_status(self) -> str: ...

    async def write(self, request: MemoryWriteRequest, *,
        framework_projection: FrameworkProjectionWrite | None = None,
        framework_memory_execution=None) -> MemoryPoint | None:
        """Check supplied turn/compaction ownership in the memory write transaction."""
        ...

    async def load_observation_projection(self, request: MemoryWriteRequest, *,
        framework_projection: FrameworkProjectionWrite) -> MemoryPoint | None: ...

    async def search(self, request: MemorySearchRequest) -> list[MemoryPoint]: ...

    async def search_candidates(
        self, request: MemorySearchRequest, point_ids: list[str],
    ) -> list[MemoryPoint]: ...

    async def list_points(self, request: MemorySearchRequest) -> list[MemoryPoint]: ...

    async def vector_inventory(self, embedding_version: str) -> dict[int, int]: ...

    async def list_vector_records(
        self, embedding_version: str, *, after_id: str | None = None, limit: int = 64,
    ) -> list[MemoryVectorRecord]: ...

    async def get_vector_record(self, memory_id: str) -> MemoryVectorRecord | None: ...

    async def count_documents(self, request: MemorySearchRequest) -> int: ...

    async def count_missing_embeddings(self) -> int: ...

    async def count_memory_embedding_operation_receipts(self) -> int: ...

    async def list_missing_embeddings(self, limit: int) -> list[MemoryPoint]: ...

    async def update_embeddings(
        self,
        items: list[tuple[str, list[float], dict]],
    ) -> int: ...
