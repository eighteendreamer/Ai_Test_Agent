"""Shared fixtures for knowledge graph projection regression tests."""
from __future__ import annotations

from types import SimpleNamespace

from src.application.knowledge.knowledge_graph_service import KnowledgeGraphService


class _FakeProvider:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.read_queries: list[str] = []
        self.write_queries: list[str] = []

    def execute(self, query: str, _parameters=None):
        self.read_queries.append(query)
        return list(self.rows)

    def execute_write(self, query: str, _parameters=None):
        self.write_queries.append(query)
        return []


class _FakeProjects:
    def __init__(self, project=None):
        self.project = project or SimpleNamespace(
            id="project-1", name="测试项目", graph_scope_key="legacy-scope", status="active"
        )

    async def require_active(self, project_id: str):
        return await self.get(project_id)

    async def get(self, project_id: str):
        if project_id != self.project.id:
            raise KeyError(project_id)
        return self.project


def _service(provider: _FakeProvider) -> KnowledgeGraphService:
    service = object.__new__(KnowledgeGraphService)
    service._provider = provider
    service._projects = _FakeProjects()
    service._last_failure = None
    service._project_cache = None
    return service
