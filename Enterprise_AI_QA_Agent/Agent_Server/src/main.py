from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

# Support both:
# 1. `python Agent_Server/src/main.py`
# 2. `uvicorn src.main:app --reload`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from src.api.api_auth_middleware import APIAuthenticationMiddleware
from src.api.routes.auth import router as auth_router
from src.api.routes.attachments import router as attachments_router
from src.api.routes.api_docs import router as api_docs_router
from src.api.routes.compatibility import router as compatibility_router
from src.api.routes.docker import router as docker_router
from src.api.routes.health import router as health_router
from src.api.routes.integrations import router as integrations_router
from src.api.routes.knowledge import router as knowledge_router
from src.api.routes.oauth import router as oauth_router
from src.api.routes.projects import router as projects_router
from src.api.routes.business_environments import router as business_environments_router
from src.api.routes.business_applicability import router as business_applicability_router
from src.api.routes.recordings import router as recordings_router
from src.api.routes.reports import router as reports_router
from src.api.routes.registry import router as registry_router
from src.api.routes.sessions import router as sessions_router
from src.api.routes.case_management import router as test_cases_router
from src.api.routes.case_imports import router as case_imports_router
from src.api.routes.case_plans import router as case_plans_router
from src.api.routes.case_planning_tasks import router as case_planning_tasks_router
from src.api.routes.document_parsing import router as document_parsing_router
from src.api.routes.document_differences import router as document_differences_router
from src.api.routes.document_impacts import router as document_impacts_router
from src.api.routes.requirements import router as requirements_router
from src.api.routes.case_generation_tasks import router as case_generation_tasks_router
from src.api.routes.document_git import router as document_git_router
from src.api.routes.suite_management import router as test_suites_router
from src.api.routes.run_management import router as test_runs_router
from src.api.routes.security_bugs import router as security_bugs_router
from src.api.routes.settings import router as settings_router
from src.api.routes.sponsors import router as sponsors_router
from src.api.routes.task_pool import router as task_pool_router
from src.api.routes.resource_quotas import router as resource_quotas_router, run_router as run_resource_quotas_router
from src.api.routes.resource_occupancy import router as resource_occupancy_router
from src.api.routes.mail import router as mail_router
from src.api.routes.metrics import router as metrics_router
from src.api.http_metrics_middleware import HttpMetricsMiddleware
from src.api.request_context_middleware import RequestContextMiddleware
from src.core.log_format import configure_logging
from src.core.safety_gate import SafetyGate
from src.runtime.store import SessionWriteConflictError
from src.application.mail.auth_monitor import TencentAuthMonitor
from src.application.models.oauth_token_service import OAuthTokenService
from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.runtime.framework_approval_projection import FrameworkApprovalProjection
from src.runtime.framework_approval_continuation import FrameworkApprovalContinuation
from src.runtime.framework_approval_observations import FrameworkApprovalObservationJournal
from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.application.compatibility import CompatibilityRunnerService
from src.application.documents.api_docs_service import ApiDocsService
from src.application.documents.parsing_service import DocumentParsingService, DOCUMENT_PARSE_STREAM
from src.runtime.postgres_document_parse_store import PostgresDocumentParseStore
from src.application.documents.difference_service import DocumentDifferenceService, DOCUMENT_DIFFERENCE_STREAM
from src.runtime.postgres_document_difference_store import PostgresDocumentDifferenceStore
from src.runtime.document_impact_runtime import DOCUMENT_IMPACT_STREAM, build_document_impact_runtime
from src.runtime.generation_runtime import GENERATION_STREAM, build_generation_runtime
from src.application.documents.api_doc_store import PostgresApiDocStore
from src.application.docker_management_service import DockerManagementService
from src.application.integrations.integration_catalog_service import IntegrationCatalogService
from src.application.knowledge.knowledge_graph_service import KnowledgeGraphService
from src.application.mcp.host.connection_manager import McpConnectionManager
from src.application.mcp.host.tool_bridge import McpToolBridge
from src.application.mcp.manager_service import MCPManagerService
from src.application.mcp.runtime_manager import MCPRuntimeManager
from src.application.mcp.server_store import PostgresMCPServerStore
from src.application.orchestration.coordinator_runtime_service import CoordinatorRuntimeService
from src.application.orchestration.redis_execution_dispatcher import RedisExecutionDispatcher
from src.application.orchestration.input_orchestrator_service import InputOrchestratorService
from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.application.context.memory_vector_rebuild_service import (
    MemoryVectorRebuildService,
)
from src.application.context.embedding_runtime_service import EmbeddingRuntimeService
from src.application.context.mcp_runtime_service import MCPRuntimeService
from src.application.models.model_runtime_service import ModelRuntimeService
from src.application.deep_agents import DeepAgentRuntimeAdapter
from src.application.observability import LangSmithObservabilityAdapter
from src.application.observability import metrics_collector
from src.application.intent.semantic_intent_service import SemanticIntentService
from src.application.context.observation_runtime_service import ObservationRuntimeService
from src.application.permissions.permission_service import PermissionService
from src.application.prompting.prompt_assembly_service import PromptAssemblyService
from src.application.prompting.prompt_service import PromptSubmissionService
from src.application.projects.project_service import ProjectService
from src.application.projects.project_overview_service import ProjectOverviewService
from src.application.projects.legacy_smoke_history_service import LegacySmokeHistoryService
from src.application.projects.project_store import PostgresProjectStore
from src.application.registries.registry_service import RegistryService
from src.application.report_service import ReportService
from src.application.resources.session_resource_service import SessionResourceService
from src.application.runtime.runtime_service import RuntimeService
from src.application.sessions.session_service import SessionService
from src.application.test_runs.agent_case_execution import AgentCaseExecutionAdapter
from src.application.test_runs.agent_regression_service import AgentRegressionService
from src.application.test_runs.plan_run_service import CasePlanRunService
from src.application.test_runs.revision_planning_service import RunRevisionPlanningService
from src.application.test_cases.planning_task_service import CasePlanningTaskService
from src.runtime.postgres_planning_task_store import PostgresPlanningTaskStore
from src.application.security.upload_security_service import UploadSecurityService
from src.application.skills.skill_management_service import SkillManagementService
from src.application.skills.skill_marketplace_service import SkillMarketplaceService
from src.application.skills.skill_runtime_service import SkillRuntimeService
from src.application.settings.settings_service import SettingsService
from src.application.task_pool_service import TaskPoolService
from src.application.test_cases.generation_pipeline import (
    ModelTestCaseGenerator,
    ProjectTestCaseContextProvider,
)
from src.application.test_cases.case_service import TestCaseService
from src.application.test_cases.case_store import PostgresTestCaseStore
from src.application.test_cases.embedding_service import TestCaseEmbeddingService
from src.application.test_suites.suite_service import TestSuiteService
from src.application.test_suites.suite_store import PostgresTestSuiteStore
from src.application.test_runs.run_service import TestRunService
from src.application.test_runs.run_store import PostgresTestRunStore
from src.application.test_runs.case_execution import (
    CaseExecutionAdapter,
    resolve_case_execution_tool as resolve_case_execution_entry,
)
from src.application.test_runs.execution_service import TestRunExecutionService
from src.modes.smoke_testing_mode.catalog_store import SmokeCatalogStore
from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolRuntimeService
from src.application.context.transcript_hygiene_service import TranscriptHygieneService
from src.application.context.context_compaction_service import ContextCompactionService
from src.application.exploration.recording_graph_store import RecordingGraphStore
from src.application.recorder.drivers import EmbeddedBridge, build_default_registry
from src.application.recorder.recorder_session_service import RecorderSessionService
from src.application.recorder.recording_case_draft_service import RecordingCaseDraftService
from src.application.recorder.recording_approval_service import RecordingApprovalService
from src.application.recorder.ui_resource_assessor import UIResourceAssessor
from src.core.config import get_settings
from src.containers import AppContainer
from src.graph.builder import build_agent_graph, build_turn_context_assembly
from src.infrastructure.channel_config_store import MySQLChannelConfigStore
from src.infrastructure.email_config_store import MySQLEmailConfigStore
from src.infrastructure.memgraph_runtime import MemgraphRuntimeProvider
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.infrastructure.redis_export_task_store import RedisExportTaskStore
from src.infrastructure.postgres_test_case_embedding_store import (
    PostgresTestCaseEmbeddingStore,
)
from src.infrastructure.recording_store import PostgresRecordingStore
from src.infrastructure.sponsor_config_store import MySQLSponsorConfigStore
from src.modes.security_testing_mode.security_bug_service import SecurityBugService
from src.modes.security_testing_mode.security_bug_store import PostgresSecurityBugStore
from src.registry.agents import AgentRegistry
from src.registry.mcp import MCPRegistry
from src.registry.modes import ModeRegistry
from src.registry.models import ModelRegistry
from src.registry.skills import SkillRegistry
from src.registry.tools import ToolRegistry
from src.runtime.postgres_session_store import PostgresSessionStore
from src.runtime.session_resource_store import PostgresSessionResourceStore
from src.runtime.control import RuntimeControlRegistry
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.runtime.postgres_api_credential_store import PostgresApiCredentialStore
from src.modes.api_testing_mode.credential_reference_service import ApiCredentialReferenceService
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.postgres_agent_task_store import PostgresAgentTaskStore
from src.runtime.controlled_case_settlement_recovery import ControlledCaseSettlementRecovery
from src.runtime.controlled_case_assessment import ControlledCaseAssessments
from src.runtime.controlled_case_settlement import ControlledCaseSettlements
from src.runtime.controlled_case_approval_wait import ControlledCaseApprovalWaits
from src.runtime.controlled_case_approval_submission import ControlledCaseApprovalSubmission
from src.runtime.controlled_case_approval_continuation import ControlledCaseApprovalContinuations
from src.runtime.controlled_case_approval_repark import ControlledCaseApprovalReparks
from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.application.models.framework_model_call_policy import FrameworkModelCallPolicy
from src.application.models.framework_model_evidence import FrameworkModelEvidence
from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.application.runtime.controlled_case_adapter import ControlledCaseGraphAdapter
from src.application.runtime.controlled_case_executor import ControlledCaseExecutor
from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.application.test_runs.controlled_case_admission import ControlledCaseAdmission
from src.application.test_runs.controlled_case_submission import ControlledCaseSubmission
from src.application.orchestration.framework_submission_service import FrameworkReleaseSubmissionLoader
from src.runtime.postgres_resource_allocation_store import PostgresResourceAllocationStore
from src.runtime.postgres_browser_allocation_store import PostgresBrowserAllocationStore
from src.runtime.compaction_worker import CompactionWorker
from src.runtime.postgres_compaction_record_store import PostgresCompactionRecordStore
from src.runtime.postgres_vector_rebuild_job_store import (
    PostgresVectorRebuildJobStore,
)
from src.runtime.postgres_embedding_job_store import PostgresEmbeddingJobStore
from src.runtime.resource_lease_manager import RedisResourceLeaseManager
from src.runtime.resource_quota_store import ResourceQuotaStore
from src.application.resources.resource_quota_service import ResourceQuotaService
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.infrastructure.redis_hot_memory_store import RedisHotMemoryStore
from src.infrastructure.redis_vector_store import RedisVectorStore
from src.infrastructure.sqlalchemy_runtime import sqlalchemy_engine_lifespan


logger = logging.getLogger(__name__)


async def _close_lifespan_resource(
    resource: str, close: Callable[[], Awaitable[None]],
) -> None:
    try:
        await close()
        logger.info("lifespan_resource_closed", extra={"resource": resource})
    except Exception as exc:
        logger.error(
            "lifespan_resource_cleanup_failed",
            extra={"resource": resource, "error_type": type(exc).__name__},
        )
        raise


async def _initialize_lifespan_resources(
    app: FastAPI, cleanup: AsyncExitStack, final_cleanup: AsyncExitStack,
) -> None:
    settings = get_settings()
    container = AppContainer()
    task_queue = None
    if settings.orchestration.redis_task_dispatch_enabled:
        task_queue = RedisTaskQueue(
            settings.database.redis_url,
            stream=settings.orchestration.redis_task_stream,
            group=settings.orchestration.redis_task_consumer_group,
            socket_timeout_seconds=settings.orchestration.redis_task_socket_timeout_seconds,
            retention_seconds=settings.orchestration.redis_task_retention_seconds,
            retention_interval_seconds=settings.orchestration.redis_task_retention_interval_seconds,
            retention_batch_size=settings.orchestration.redis_task_retention_batch_size,
        )
        cleanup.push_async_callback(_close_lifespan_resource, "task_queue", task_queue.close)
        await task_queue.connect()
    app.state.task_queue = task_queue
    hot_memory_store = RedisHotMemoryStore(
        settings.database.redis_url,
        ttl_seconds=settings.orchestration.redis_hot_memory_ttl_seconds,
        max_events=settings.orchestration.redis_hot_memory_max_events,
    )
    cleanup.push_async_callback(_close_lifespan_resource, "hot_memory_store", hot_memory_store.close)
    await hot_memory_store.connect()
    app.state.hot_memory_store = hot_memory_store
    export_task_store = RedisExportTaskStore(settings.database.redis_url)
    cleanup.push_async_callback(
        _close_lifespan_resource, "export_task_store", export_task_store.close,
    )
    await export_task_store.connect()
    vector_store = RedisVectorStore(
        settings.database.redis_url,
        socket_timeout_seconds=settings.orchestration.redis_vector_socket_timeout_seconds,
    ) if settings.orchestration.redis_vector_enabled else None
    if vector_store is not None:
        cleanup.push_async_callback(_close_lifespan_resource, "vector_store", vector_store.close)
        await vector_store.connect()
    app.state.vector_store = vector_store
    resource_lease_manager = RedisResourceLeaseManager(
        settings.database.redis_url,
        socket_timeout_seconds=settings.orchestration.redis_task_socket_timeout_seconds,
        cleanup_stream=settings.orchestration.cleanup_task_stream,
        key_prefix=settings.orchestration.resource_lease_namespace,
    )
    cleanup.push_async_callback(_close_lifespan_resource, "resource_lease_manager", resource_lease_manager.close)
    await resource_lease_manager.connect()
    await resource_lease_manager.configure_quota(
        scope="global", identifier="all", limit=settings.orchestration.resource_global_limit,
    )
    app.state.resource_lease_manager = resource_lease_manager
    await resource_lease_manager.configure_quota(
        scope="resource_type", identifier="agent", limit=settings.orchestration.agent_task_limit,
    )
    await resource_lease_manager.configure_quota(scope="resource_type", identifier="browser",
        limit=settings.orchestration.resource_browser_limit)
    resource_quota_service = ResourceQuotaService(ResourceQuotaStore(settings), resource_lease_manager)
    await resource_quota_service.initialize()
    app.state.resource_quota_service = resource_quota_service

    # ── Async initialization of stores ───────────────────────────────
    project_store = container.project_store()
    project_service = container.project_service()
    await project_service.initialize()
    business_environment_service = container.business_environment_service()
    await business_environment_service.initialize()

    store = container.session_store()
    await store.initialize()
    store.set_hot_memory_store(hot_memory_store)
    api_credential_references = ApiCredentialReferenceService(
        store=PostgresApiCredentialStore(settings), session_store=store)
    await api_credential_references.initialize()
    logger.info("lifespan_api_credentials_initialized")

    # Durable task intent is initialized independently of Redis delivery.
    # Business services can write the outbox in the same PostgreSQL transaction
    # before a relay publishes to Redis.
    task_outbox = PostgresTaskOutbox(settings)
    await task_outbox.initialize()
    agent_task_store = PostgresAgentTaskStore(settings, store)
    await agent_task_store.initialize()
    app.state.agent_task_store = agent_task_store
    framework_model_calls = PostgresFrameworkModelCalls(settings)
    await framework_model_calls.initialize()
    app.state.framework_model_calls = framework_model_calls
    logger.info("lifespan_framework_model_ledger_initialized", extra={
        "budgets_table": framework_model_calls.budgets_table, "calls_table": framework_model_calls.calls_table,
        "uploads_table": framework_model_calls.uploads_table})
    await PostgresResourceAllocationStore(settings).initialize()
    await PostgresBrowserAllocationStore(settings).initialize()
    app.state.task_outbox = task_outbox
    compaction_record_store = PostgresCompactionRecordStore(
        settings,
        lease_seconds=int(settings.orchestration.redis_task_timeout_seconds),
    )
    await compaction_record_store.initialize()
    app.state.compaction_record_store = compaction_record_store
    vector_rebuild_job_store = PostgresVectorRebuildJobStore(
        settings,
        lease_seconds=int(settings.orchestration.redis_task_timeout_seconds),
    )
    await vector_rebuild_job_store.initialize()
    app.state.vector_rebuild_job_store = vector_rebuild_job_store
    embedding_job_store = PostgresEmbeddingJobStore(
        settings,
        lease_seconds=int(settings.orchestration.redis_task_timeout_seconds),
    )
    await embedding_job_store.initialize()
    app.state.embedding_job_store = embedding_job_store
    configure_compaction_outbox = getattr(store, "set_compaction_task_outbox", None)
    compaction_stream = settings.orchestration.compaction_task_stream
    if callable(configure_compaction_outbox) and compaction_stream in settings.orchestration.task_stream_names:
        configure_compaction_outbox(
            table_name=settings.database.postgres_task_outbox_table,
            stream=compaction_stream,
        )

    task_pool_service = container.task_pool_service()

    agent_registry = container.agent_registry()
    tool_registry = container.tool_registry()

    model_config_store = container.model_config_store()
    model_config_store.initialize()

    oauth_token_service = container.oauth_token_service()
    embedding_runtime_service = container.embedding_runtime_service()
    cleanup.push_async_callback(_close_lifespan_resource, "embedding_runtime_service", embedding_runtime_service.close)

    email_config_store = container.email_config_store()
    email_config_store.initialize()
    channel_config_store = container.channel_config_store()
    channel_config_store.initialize()
    sponsor_config_store = container.sponsor_config_store()
    sponsor_config_store.initialize()
    workspace_settings_service = container.workspace_settings_service()
    await asyncio.to_thread(workspace_settings_service.initialize)

    model_registry = container.model_registry()

    skill_registry = container.skill_registry()
    mcp_registry = container.mcp_registry()
    mode_registry = container.mode_registry()
    skill_runtime_service = container.skill_runtime_service()

    session_resource_store = container.session_resource_store()
    session_resource_service = container.session_resource_service()
    await session_resource_service.initialize()

    mcp_runtime_service = container.mcp_runtime_service()
    cleanup.push_async_callback(_close_lifespan_resource, "mcp_runtime_service", mcp_runtime_service.close)
    mcp_runtime_service.set_resource_lease_manager(resource_lease_manager)
    session_resource_service.set_browser_cleanup(mcp_runtime_service.close_browser_session)

    artifact_storage_service = container.artifact_storage_service()
    cleanup.push_async_callback(
        _close_lifespan_resource, "artifact_storage_service", artifact_storage_service.close,
    )
    upload_security_service = container.upload_security_service()

    api_doc_store = container.api_doc_store()
    api_docs_service = container.api_docs_service()
    await api_docs_service.initialize()
    app.state.document_git_service = container.document_git_service()

    integration_catalog_service = container.integration_catalog_service()
    mcp_server_store = container.mcp_server_store()
    await mcp_server_store.initialize()
    await mcp_server_store.migrate_legacy_integrations(
        await integration_catalog_service.list_legacy_mcp_integrations()
    )

    mcp_tool_bridge = container.mcp_tool_bridge()
    mcp_connection_manager = container.mcp_connection_manager()
    cleanup.push_async_callback(_close_lifespan_resource, "mcp_connection_manager", mcp_connection_manager.shutdown)
    mcp_runtime_manager = container.mcp_runtime_manager()
    mcp_manager_service = container.mcp_manager_service()

    skill_management_service = container.skill_management_service()
    skill_marketplace_service = container.skill_marketplace_service()

    memory_store = container.memory_store()
    memory_runtime_service = container.memory_runtime_service()
    await memory_runtime_service.initialize()
    memory_runtime_service.set_vector_store(vector_store)
    memory_vector_rebuild_service = (
        MemoryVectorRebuildService(
            memory_store,
            vector_store,
            batch_size=settings.orchestration.redis_vector_rebuild_batch_size,
            validation_timeout_seconds=(
                settings.orchestration.redis_vector_validation_timeout_seconds
            ),
            validation_poll_interval_seconds=(
                settings.orchestration.redis_vector_validation_poll_interval_seconds
            ),
        )
        if vector_store is not None
        else None
    )
    app.state.memory_vector_rebuild_service = memory_vector_rebuild_service
    app.state.compaction_worker = CompactionWorker(
        hot_memory_store=hot_memory_store,
        memory_runtime_service=memory_runtime_service,
        compression_version=settings.orchestration.redis_compaction_compression_version,
        record_store=compaction_record_store,
        durable_event_store=store,
    )

    tool_job_store = container.tool_job_store()
    security_bug_store = container.security_bug_store()
    security_bug_service = container.security_bug_service()
    await security_bug_service.initialize()

    knowledge_graph_service = container.knowledge_graph_service()
    final_cleanup.push_async_callback(_close_lifespan_resource, "knowledge_graph_service", knowledge_graph_service.close)
    knowledge_graph_service.set_project_service(project_service)

    tool_job_service = container.tool_job_service()

    report_service = container.report_service(framework_capabilities=app.state.framework_worker_capabilities)
    permission_service = container.permission_service()
    compatibility_runner_service = container.compatibility_runner_service()

    input_orchestrator_service = container.input_orchestrator_service()
    prompt_service = container.prompt_service()
    prompt_assembly_service = container.prompt_assembly_service()
    observation_runtime_service = container.observation_runtime_service()
    transcript_hygiene_service = container.transcript_hygiene_service()
    runtime_control = container.runtime_control()

    model_runtime_service = container.model_runtime_service()
    framework_model_evidence = (FrameworkModelEvidence(objects=artifact_storage_service, writes=framework_model_calls)
        if artifact_storage_service.enabled else None)
    if framework_model_evidence is None:
        logger.info("framework_model_evidence_storage_disabled", extra={"backend": "disabled"})
    framework_model_call_policy = FrameworkModelCallPolicy(
        calls=framework_model_calls, model_config_resolver=model_runtime_service.get_model_config,
        evidence=framework_model_evidence)
    model_runtime_service.set_framework_model_call_policy(framework_model_call_policy)

    test_case_store = container.test_case_store()
    test_case_template_service = container.test_case_template_service()
    await test_case_template_service.initialize()
    test_case_context_provider = container.test_case_context_provider()
    test_case_generator = container.test_case_generator()
    test_case_service = container.test_case_service()
    await test_case_service.initialize()
    case_import_service = container.case_import_service()
    await case_import_service.initialize()
    test_case_embedding_store = container.test_case_embedding_store()
    test_case_embedding_service = container.test_case_embedding_service()
    test_case_embedding_service.set_vector_store(vector_store)
    await test_case_embedding_service.initialize()
    case_planning_service = container.case_planning_service()
    await case_planning_service.initialize()
    planning_task_store = PostgresPlanningTaskStore(settings,
        lease_seconds=settings.orchestration.task_outbox_lease_seconds,
        environment_store=container.business_planning_store())
    planning_stream = settings.orchestration.case_planning_task_stream
    case_planning_task_service = CasePlanningTaskService(store=planning_task_store,
        planning_service=case_planning_service, project_service=project_service,
        dispatch_stream=(planning_stream if settings.orchestration.redis_task_dispatch_enabled
                         and planning_stream in settings.orchestration.task_stream_names else None))
    await case_planning_task_service.initialize()
    app.state.planning_task_store = planning_task_store
    app.state.case_planning_task_service = case_planning_task_service
    document_parse_store = PostgresDocumentParseStore(settings,
        lease_seconds=settings.orchestration.task_outbox_lease_seconds)
    document_parser_config_service = container.document_parser_config_service()
    document_parsing_service = DocumentParsingService(store=document_parse_store,
        documents=api_docs_service, projects=project_service, configs=document_parser_config_service,
        objects=container.artifact_storage_service(), stream=(DOCUMENT_PARSE_STREAM
            if settings.orchestration.redis_task_dispatch_enabled
            and DOCUMENT_PARSE_STREAM in settings.orchestration.task_stream_names else None))
    await document_parsing_service.initialize()
    api_docs_service.set_parsing_service(document_parsing_service)
    app.state.document_parse_store = document_parse_store
    app.state.document_parser_config_service = document_parser_config_service
    app.state.document_parsing_service = document_parsing_service
    document_difference_store = PostgresDocumentDifferenceStore(settings,
        lease_seconds=settings.orchestration.task_outbox_lease_seconds)
    document_difference_config_service = container.document_difference_config_service()
    document_difference_service = DocumentDifferenceService(store=document_difference_store,
        documents=api_docs_service, projects=project_service, configs=document_difference_config_service,
        objects=container.artifact_storage_service(), parsing=document_parsing_service, stream=(DOCUMENT_DIFFERENCE_STREAM
            if settings.orchestration.redis_task_dispatch_enabled
            and DOCUMENT_DIFFERENCE_STREAM in settings.orchestration.task_stream_names else None))
    await document_difference_service.initialize()
    app.state.document_difference_store = document_difference_store
    app.state.document_difference_config_service = document_difference_config_service
    app.state.document_difference_service = document_difference_service
    document_impact_config_service = container.document_impact_config_service()
    await document_impact_config_service.initialize()
    document_impact_runtime = build_document_impact_runtime(settings, container,
        parsing=document_parsing_service, differences=document_difference_service,
        stream=(DOCUMENT_IMPACT_STREAM if settings.orchestration.redis_task_dispatch_enabled
            and DOCUMENT_IMPACT_STREAM in settings.orchestration.task_stream_names else None))
    await document_impact_runtime.tasks.initialize()
    app.state.document_impact_config_service = document_impact_config_service
    app.state.document_impact_task_service = document_impact_runtime.tasks
    app.state.document_impact_workflow = document_impact_runtime.workflow
    app.state.document_impact_store = document_impact_runtime.store
    await document_impact_runtime.requirements.initialize()
    app.state.requirement_service = document_impact_runtime.requirements
    business_applicability_service = container.business_applicability_service()
    await business_applicability_service.initialize()
    app.state.business_applicability_service = business_applicability_service
    generation_runtime = build_generation_runtime(settings, container,
        requirements=document_impact_runtime.requirements, impact_tasks=document_impact_runtime.tasks,
        parsing=document_parsing_service,
        stream=(GENERATION_STREAM if settings.orchestration.redis_task_dispatch_enabled
            and GENERATION_STREAM in settings.orchestration.task_stream_names else None))
    await generation_runtime.service.initialize()
    app.state.generation_task_service = generation_runtime.service
    app.state.generation_task_store = generation_runtime.store
    app.state.generation_task_config = generation_runtime.config
    embedding_stream = settings.orchestration.embedding_task_stream
    if embedding_stream in settings.orchestration.task_stream_names:
        test_case_service.set_embedding_task_outbox(
            embedding_job_table=settings.database.postgres_embedding_job_table,
            outbox_table=settings.database.postgres_task_outbox_table,
            stream=embedding_stream,
        )

    test_case_vector_rebuild_service = (
        MemoryVectorRebuildService(
            test_case_embedding_store,
            vector_store,
            entity="test_case",
            batch_size=settings.orchestration.redis_vector_rebuild_batch_size,
            validation_timeout_seconds=(
                settings.orchestration.redis_vector_validation_timeout_seconds
            ),
            validation_poll_interval_seconds=(
                settings.orchestration.redis_vector_validation_poll_interval_seconds
            ),
        )
        if vector_store is not None
        else None
    )
    app.state.test_case_embedding_store = test_case_embedding_store
    app.state.test_case_embedding_service = test_case_embedding_service
    app.state.vector_rebuild_services = {
        key: value
        for key, value in {
            "memory": memory_vector_rebuild_service,
            "test_case": test_case_vector_rebuild_service,
        }.items()
        if value is not None
    }

    test_suite_store = container.test_suite_store()
    test_suite_service = container.test_suite_service()
    await test_suite_service.initialize()

    test_run_store = container.test_run_store()
    # Tool consumption references run items; create their schema after cases
    # and suites, before tool admission and the run service's recovery work.
    await test_run_store.initialize()
    await test_run_store.initialize_plan_revision_storage()
    logger.info("lifespan_run_schema_initialized")
    await tool_job_service.initialize()
    logger.info("lifespan_tool_jobs_initialized")
    test_run_service = container.test_run_service()
    cleanup.push_async_callback(_close_lifespan_resource, "test_run_lease_reaper", test_run_service.stop_lease_reaper)
    if task_queue is not None:
        test_run_service.set_task_outbox(
            task_outbox,
            table_name=settings.database.postgres_task_outbox_table,
            stream=task_queue.stream,
        )
    await test_run_service.initialize()
    case_plan_run_service = CasePlanRunService(run_store=test_run_store, suite_store=test_suite_store,
        plan_store=container.case_plan_store(), case_service=test_case_service, project_service=project_service,
        session_store=store, mode_registry=mode_registry,
        outbox_table=settings.database.postgres_task_outbox_table if task_queue is not None else None,
        dispatch_stream=task_queue.stream if task_queue is not None else None)
    test_run_service.set_agent_regression_service(AgentRegressionService(plan_store=container.case_plan_store(),
        plan_run_service=case_plan_run_service, planning_service=case_planning_service, run_store=test_run_store,
        planning_task_service=case_planning_task_service))
    app.state.run_revision_planning_service = RunRevisionPlanningService(tasks=planning_task_store,
        planner=case_planning_service, runs=test_run_store, projects=project_service,
        revision_service=case_plan_run_service,
        dispatch_stream=planning_stream if planning_stream in settings.orchestration.task_stream_names else None)

    legacy_smoke_catalog = container.legacy_smoke_catalog()
    legacy_smoke_history_service = container.legacy_smoke_history_service()
    await legacy_smoke_history_service.initialize()

    project_overview_service = container.project_overview_service()

    input_orchestrator_service.set_semantic_intent_service(
        SemanticIntentService(
            model_runtime_service=model_runtime_service,
            enabled=settings.orchestration.intent_semantic_classifier_enabled,
            deterministic_confidence_threshold=settings.orchestration.intent_deterministic_confidence_threshold,
        )
    )
    from src.application.test_runs.execution_replanning import ExecutionReplanningService
    from src.application.performance.perf_runner_service import PerfRunnerService
    ai_stream_load_runner = PerfRunnerService.from_ai_stream_configuration(settings,
        model_runtime_service=model_runtime_service, tool_job_service=tool_job_service,
        artifact_storage_service=artifact_storage_service,
        framework_capabilities=app.state.framework_worker_capabilities)
    tool_runtime_service = ToolRuntimeService(
        request_timeout_seconds=settings.model.llm_request_timeout_seconds,
        settings=settings,
        mcp_runtime_service=mcp_runtime_service,
        memory_runtime_service=memory_runtime_service,
        tool_job_service=tool_job_service,
        session_store=store,
        api_credential_reference_service=api_credential_references,
        execution_replanning_service=ExecutionReplanningService(planning=app.state.run_revision_planning_service,
            tasks=planning_task_store, runs=test_run_store, jobs=tool_job_service),
        transcript_hygiene_service=transcript_hygiene_service,
        artifact_storage_service=artifact_storage_service,
        api_docs_service=api_docs_service,
        project_service=project_service,
        knowledge_graph_service=knowledge_graph_service,
        mcp_connection_manager=mcp_connection_manager,
        compatibility_runner_service=compatibility_runner_service,
        session_resource_service=session_resource_service,
        runtime_control=runtime_control,
        security_bug_service=security_bug_service,
        ai_stream_load_runner=ai_stream_load_runner,
    )
    cleanup.push_async_callback(_close_lifespan_resource, "tool_runtime_service", tool_runtime_service.close)

    def resolve_case_execution_tool(mode_key: str):
        """从模式清单解析专业执行入口，避免在运行服务中复制模式映射。"""
        return resolve_case_execution_entry(mode_registry, tool_registry, mode_key)

    observability_service = LangSmithObservabilityAdapter(
        settings.langsmith,
        environment=settings.app_env,
    )
    final_cleanup.push_async_callback(
        _close_lifespan_resource, "observability_service", observability_service.flush,
    )
    case_execution_adapter = CaseExecutionAdapter(
        tool_resolver=resolve_case_execution_tool,
        runtime_service=tool_runtime_service,
        tool_job_service=tool_job_service,
        observability_service=observability_service,
    )
    test_run_execution_service = TestRunExecutionService(
        run_service=test_run_service,
        test_case_service=test_case_service,
        adapter=case_execution_adapter,
        session_store=store,
        permission_service=permission_service,
        tool_job_service=tool_job_service,
        security_settings=settings,
        observability_service=observability_service,
    )
    test_run_execution_service.set_resource_lease_manager(resource_lease_manager)
    if task_queue is not None:
        app.state.redis_execution_dispatcher = RedisExecutionDispatcher(
            queue=task_queue,
            test_run_service=test_run_service,
            execution_service=test_run_execution_service,
            outbox=task_outbox,
        )
    model_runtime_service.set_observability_service(observability_service)
    tool_runtime_service.set_observability_service(observability_service)
    deep_agent_checkpoint_provider = (
        DeepAgentCheckpointProvider(settings)
        if settings.deep_agents.enabled and settings.deep_agents.checkpoint_enabled
        else None
    )
    if deep_agent_checkpoint_provider is not None:
        cleanup.push_async_callback(
            _close_lifespan_resource, "deep_agent_checkpoint_provider", deep_agent_checkpoint_provider.close,
        )
    deep_agent_adapter_kwargs = {
        "model_resolver": model_runtime_service.resolve_langchain_chat_model,
        "checkpointer_factory": (
            deep_agent_checkpoint_provider.open
            if deep_agent_checkpoint_provider is not None else None
        ),
        "skill_registry": skill_registry,
    }
    deep_agent_runtime_adapter = DeepAgentRuntimeAdapter(**deep_agent_adapter_kwargs)
    deep_agent_bound_runtime_adapter = DeepAgentRuntimeAdapter(
        **deep_agent_adapter_kwargs,
        model_call_policy=framework_model_call_policy,
    )
    turn_context_assembly = build_turn_context_assembly(
        agent_registry=agent_registry, tool_registry=tool_registry, model_registry=model_registry,
        skill_registry=skill_registry, skill_runtime_service=skill_runtime_service,
        mcp_runtime_service=mcp_runtime_service, memory_runtime_service=memory_runtime_service,
        test_case_embedding_service=test_case_embedding_service, permission_service=permission_service,
        prompt_assembly_service=prompt_assembly_service,
        project_service=project_service,
    )
    graph = build_agent_graph(
        agent_registry=agent_registry,
        tool_registry=tool_registry,
        model_registry=model_registry,
        skill_registry=skill_registry,
        skill_runtime_service=skill_runtime_service,
        mcp_runtime_service=mcp_runtime_service,
        memory_runtime_service=memory_runtime_service,
        test_case_embedding_service=test_case_embedding_service,
        permission_service=permission_service,
        prompt_assembly_service=prompt_assembly_service,
        model_runtime_service=model_runtime_service,
        tool_runtime_service=tool_runtime_service,
        tool_job_service=tool_job_service,
        tool_message_max_chars=settings.orchestration.tool_message_max_chars,
        safety_gate=SafetyGate(),
        observability_service=observability_service,
        runtime_control=runtime_control,
        turn_context_assembly=turn_context_assembly,
    )
    context_compaction_service = ContextCompactionService(
        model_runtime_service=model_runtime_service,
        transcript_hygiene_service=transcript_hygiene_service,
        watermark=settings.orchestration.context_compaction_watermark,
        max_tail_messages=settings.orchestration.context_max_tail_messages,
    )
    framework_approval_projection = FrameworkApprovalProjection(settings, sessions=store, jobs=tool_job_service)
    runtime_service = RuntimeService(
        graph=graph,
        model_runtime_service=model_runtime_service,
        tool_runtime_service=tool_runtime_service,
        tool_registry=tool_registry,
        runtime_control=runtime_control,
        transcript_hygiene_service=transcript_hygiene_service,
        max_iterations=settings.orchestration.runtime_max_iterations,
        session_resource_service=session_resource_service,
        context_compaction_service=context_compaction_service,
        context_max_tail_messages=settings.orchestration.context_max_tail_messages,
        observability_service=observability_service,
        deep_agent_runtime_adapter=deep_agent_runtime_adapter,
        deep_agent_bound_runtime_adapter=deep_agent_bound_runtime_adapter,
        deep_agent_enabled=settings.deep_agents.enabled,
        deep_agent_new_turns_enabled=settings.deep_agents.new_turns_enabled,
        deep_agent_pause_requests_enabled=settings.deep_agents.pause_requests_enabled,
        deep_agent_subagent_pause_enabled=settings.deep_agents.subagent_pause_enabled,
        framework_capabilities=app.state.framework_worker_capabilities,
        deep_agent_pilot_mode_keys=settings.deep_agents.pilot_mode_keys,
        deep_agent_read_only_filesystem_enabled=settings.deep_agents.read_only_filesystem_enabled,
        deep_agent_read_only_max_file_size_mb=settings.deep_agents.read_only_max_file_size_mb,
        deep_agent_read_only_max_output_chars=settings.deep_agents.read_only_max_output_chars,
        deep_agent_cognitive_planning_enabled=settings.deep_agents.cognitive_planning_enabled,
        deep_agent_turn_timeout_seconds=settings.deep_agents.turn_timeout_seconds,
        deep_agent_cognitive_subagents_enabled=settings.deep_agents.cognitive_subagents_enabled,
        deep_agent_max_subagent_calls_per_turn=settings.deep_agents.max_subagent_calls_per_turn,
        deep_agent_subagent_model_call_limit=settings.deep_agents.subagent_model_call_limit,
        deep_agent_subagent_tool_call_limit=settings.deep_agents.subagent_tool_call_limit,
        permission_service=permission_service,
        agent_registry=agent_registry,
        skill_registry=skill_registry,
        deep_agent_governed_tools_enabled=settings.deep_agents.governed_tools_enabled,
        deep_agent_structured_output_enabled=settings.deep_agents.structured_output_enabled,
        tool_job_service=tool_job_service,
        framework_approval_projection=framework_approval_projection,
        framework_approval_continuation=FrameworkApprovalContinuation(settings, sessions=store, jobs=tool_job_service),
        turn_context_assembly=turn_context_assembly,
    )

    app.state.settings = settings
    app.state.store = store
    app.state.export_task_store = export_task_store
    app.state.agent_registry = agent_registry
    app.state.tool_registry = tool_registry
    app.state.model_config_store = model_config_store
    app.state.email_config_store = email_config_store
    app.state.channel_config_store = channel_config_store
    app.state.sponsor_config_store = sponsor_config_store
    app.state.model_registry = model_registry
    app.state.skill_registry = skill_registry
    app.state.skill_management_service = skill_management_service
    app.state.skill_marketplace_service = skill_marketplace_service
    app.state.mcp_registry = mcp_registry
    app.state.mode_registry = mode_registry
    app.state.skill_runtime_service = skill_runtime_service
    app.state.mcp_runtime_service = mcp_runtime_service
    app.state.artifact_storage_service = artifact_storage_service
    app.state.upload_security_service = upload_security_service
    app.state.api_docs_service = api_docs_service
    app.state.api_doc_store = api_doc_store
    app.state.project_store = project_store
    app.state.project_service = project_service
    app.state.business_environment_service = business_environment_service
    app.state.integration_catalog_service = integration_catalog_service
    app.state.mcp_server_store = mcp_server_store
    app.state.mcp_tool_bridge = mcp_tool_bridge
    app.state.mcp_connection_manager = mcp_connection_manager
    app.state.mcp_runtime_manager = mcp_runtime_manager
    app.state.mcp_manager_service = mcp_manager_service
    app.state.memory_store = memory_store
    app.state.session_resource_store = session_resource_store
    app.state.session_resource_service = session_resource_service
    app.state.memory_runtime_service = memory_runtime_service
    app.state.session_backend = settings.orchestration.session_backend
    app.state.task_pool_service = task_pool_service
    app.state.tool_job_store = tool_job_store
    app.state.tool_job_service = tool_job_service
    app.state.security_bug_store = security_bug_store
    app.state.security_bug_service = security_bug_service
    app.state.report_service = report_service
    app.state.tool_job_backend = settings.orchestration.tool_job_backend
    app.state.knowledge_graph_service = knowledge_graph_service
    app.state.project_overview_service = project_overview_service
    app.state.test_case_store = test_case_store
    app.state.test_case_context_provider = test_case_context_provider
    app.state.test_case_generator = test_case_generator
    app.state.test_case_service = test_case_service
    app.state.case_import_service = case_import_service
    app.state.case_planning_service = case_planning_service
    app.state.case_plan_run_service = case_plan_run_service
    app.state.test_case_template_service = test_case_template_service
    app.state.test_suite_store = test_suite_store
    app.state.test_suite_service = test_suite_service
    app.state.test_run_store = test_run_store
    app.state.test_run_service = test_run_service
    app.state.case_execution_adapter = case_execution_adapter
    app.state.test_run_execution_service = test_run_execution_service
    app.state.legacy_smoke_history_service = legacy_smoke_history_service
    app.state.memory_backend = memory_runtime_service.backend
    app.state.ui_graph_backend = settings.orchestration.ui_graph_backend
    app.state.permission_service = permission_service
    app.state.input_orchestrator_service = input_orchestrator_service
    app.state.prompt_service = prompt_service
    app.state.prompt_assembly_service = prompt_assembly_service
    app.state.observation_runtime_service = observation_runtime_service
    app.state.transcript_hygiene_service = transcript_hygiene_service
    app.state.runtime_control = runtime_control
    app.state.graph = graph
    app.state.model_runtime_service = model_runtime_service
    app.state.tool_runtime_service = tool_runtime_service
    app.state.mail_service = tool_runtime_service._mail_service
    app.state.docker_management_service = DockerManagementService(settings)
    tencent_auth_monitor = TencentAuthMonitor(
        settings=settings,
        email_config_store=email_config_store,
        registry=app.state.mail_service._registry,
    )
    cleanup.push_async_callback(_close_lifespan_resource, "tencent_auth_monitor", tencent_auth_monitor.shutdown)
    app.state.tencent_auth_monitor = tencent_auth_monitor
    app.state.compatibility_runner_service = compatibility_runner_service
    app.state.runtime_service = runtime_service
    app.state.observability_service = observability_service
    session_service = SessionService(
        store=store,
        input_orchestrator_service=input_orchestrator_service,
        runtime_service=runtime_service,
        mode_registry=mode_registry,
        memory_runtime_service=memory_runtime_service,
        observation_runtime_service=observation_runtime_service,
        transcript_hygiene_service=transcript_hygiene_service,
        session_resource_service=session_resource_service,
        project_service=project_service,
        approval_continuation_lease_seconds=(
            settings.orchestration.approval_continuation_lease_seconds
        ),
        approval_continuation_heartbeat_seconds=(
            settings.orchestration.approval_continuation_heartbeat_seconds
        ),
        turn_execution_lease_seconds=settings.orchestration.turn_execution_lease_seconds,
        event_buffer_capacity=settings.orchestration.session_event_buffer_capacity,
        turn_execution_heartbeat_seconds=(
            settings.orchestration.turn_execution_heartbeat_seconds
        ),
        turn_reaper_interval_seconds=settings.orchestration.turn_reaper_interval_seconds,
    )
    session_service.set_framework_approval_observation_journal(FrameworkApprovalObservationJournal(settings))
    cleanup.push_async_callback(_close_lifespan_resource, "session_service", session_service.close)
    test_run_execution_service.set_agent_execution_adapter(AgentCaseExecutionAdapter(
        run_service=test_run_service, session_service=session_service,
        session_store=store, tool_job_service=tool_job_service,
        model_runtime_service=model_runtime_service, artifact_storage_service=artifact_storage_service))
    coordinator_runtime_service = CoordinatorRuntimeService(
        settings=settings,
        store=store,
        session_service=session_service,
        agent_registry=agent_registry,
    )
    cleanup.push_async_callback(
        _close_lifespan_resource, "coordinator_dispatch_reaper", coordinator_runtime_service.stop_dispatch_reaper,
    )
    cleanup.push_async_callback(
        _close_lifespan_resource, "coordinator_child_watchers", coordinator_runtime_service.stop_child_watchers,
    )
    coordinator_runtime_service.set_observability_service(observability_service)
    tool_runtime_service.set_coordinator_runtime_service(coordinator_runtime_service)
    tool_runtime_service.set_model_registry(model_registry)
    tool_runtime_service.set_session_store(store)
    app.state.coordinator_runtime_service = coordinator_runtime_service
    app.state.session_service = session_service
    session_service.set_agent_task_store(agent_task_store)
    controlled_case_graph_adapter = ControlledCaseGraphAdapter(
        model_resolver=model_runtime_service.resolve_langchain_chat_model,
        checkpointer_factory=(deep_agent_checkpoint_provider.open
            if deep_agent_checkpoint_provider is not None else None),
        model_call_policy=framework_model_call_policy,
    )
    controlled_case_approval_waits = ControlledCaseApprovalWaits(agent_task_store, projection=framework_approval_projection)
    controlled_case_approval_submission = ControlledCaseApprovalSubmission(controlled_case_approval_waits)
    controlled_case_approval_continuations = ControlledCaseApprovalContinuations(
        controlled_case_approval_submission)
    controlled_case_executor = ControlledCaseExecutor(
        task_store=agent_task_store, graph_adapter=controlled_case_graph_adapter,
        approval_continuations=controlled_case_approval_continuations)
    controlled_case_runtime = ControlledCaseRuntime(
        runtime_service=runtime_service, session_service=session_service,
        assessment_service=ControlledCaseAssessments(agent_task_store),
        settlement_service=ControlledCaseSettlements(agent_task_store), executor=controlled_case_executor,
        approval_wait_service=controlled_case_approval_waits,
        approval_repark_service=ControlledCaseApprovalReparks(controlled_case_approval_continuations))
    controlled_case_admission = ControlledCaseAdmission(
        run_store=test_run_store, case_store=test_case_store, task_store=agent_task_store)
    controlled_case_submission = ControlledCaseSubmission(
        run_service=test_run_service, test_case_service=test_case_service,
        session_service=session_service, session_store=store, admission=controlled_case_admission,
        runtime=controlled_case_runtime,
        submission_loader=FrameworkReleaseSubmissionLoader.from_configuration(
            settings.deep_agents, app.state.framework_worker_capabilities,
            agent_registry=agent_registry, model_registry=model_registry, runtime_kind="langgraph"))
    app.state.agent_task_dispatcher = AgentTaskDispatcher(
        settings, agent_task_store, session_service, resource_lease_manager,
        framework_capabilities=app.state.framework_worker_capabilities,
        framework_model_calls=framework_model_calls,
        controlled_case_settlements=ControlledCaseSettlementRecovery(agent_task_store,
            controlled_case_reader_factory=partial(ControlledCaseResultReader, agent_task_store,
                approval_continuations=controlled_case_approval_continuations)),
        controlled_case_runtime=controlled_case_runtime,
        controlled_case_approval_submission=controlled_case_approval_submission,
        controlled_case_submission=controlled_case_submission,
        framework_native_reader=(deep_agent_bound_runtime_adapter.open_native_reader
            if deep_agent_bound_runtime_adapter is not None else None),
        framework_submission_loader=FrameworkReleaseSubmissionLoader.from_configuration(
            settings.deep_agents, app.state.framework_worker_capabilities,
            agent_registry=agent_registry, model_registry=model_registry),
    )
    cleanup.push_async_callback(
        _close_lifespan_resource, "agent_task_child_reaper", app.state.agent_task_dispatcher.stop_child_reaper,
    )
    session_service.set_agent_task_dispatcher(app.state.agent_task_dispatcher)
    test_run_execution_service.set_controlled_case_approval_dispatcher(app.state.agent_task_dispatcher)
    test_run_execution_service.set_controlled_case_initial_dispatcher(app.state.agent_task_dispatcher)
    coordinator_runtime_service.set_agent_task_store(agent_task_store)
    coordinator_runtime_service.set_agent_task_dispatcher(app.state.agent_task_dispatcher)
    app.state.agent_task_dispatcher.set_coordinator_service(coordinator_runtime_service)
    app.state.registry_service = RegistryService(
        agent_registry=agent_registry,
        tool_registry=tool_registry,
        model_registry=model_registry,
        skill_registry=skill_registry,
        mcp_registry=mcp_registry,
        mode_registry=mode_registry,
        mcp_manager_service=mcp_manager_service,
    )
    app.state.oauth_token_service = oauth_token_service
    app.state.embedding_runtime_service = embedding_runtime_service
    app.state.settings_service = SettingsService(
        settings=settings,
        model_config_store=model_config_store,
        email_config_store=email_config_store,
        channel_config_store=channel_config_store,
        workspace_settings_service=workspace_settings_service,
        oauth_token_service=oauth_token_service,
        embedding_runtime_service=embedding_runtime_service,
    )
    await tencent_auth_monitor.startup()
    await test_run_service.start_lease_reaper()
    await app.state.agent_task_dispatcher.start_child_reaper()
    cleanup.push_async_callback(_close_lifespan_resource, "metrics_collector", metrics_collector.stop)
    await metrics_collector.start(
        settings,
        compaction_store=compaction_record_store,
        lease_manager=resource_lease_manager,
    )
    await session_service.recover_expired_turn_executions()
    await coordinator_runtime_service.recover_orphaned_dispatches()

    # UI 录制域（方案第 8 章）：PG 事件流 + Memgraph 固化 + embedded 桥 + 会话编排
    recording_store = PostgresRecordingStore(settings)
    await recording_store.initialize()
    recording_graph_store = RecordingGraphStore(settings)
    final_cleanup.push_async_callback(_close_lifespan_resource, "recording_graph_store", recording_graph_store.close)
    embedded_bridge = EmbeddedBridge()
    from src.application.recorder.finish_config_service import RecordingFinishConfigService
    recording_finish_configs = RecordingFinishConfigService(
        config_store=container.application_config_store(), project_service=project_service)
    await recording_finish_configs.initialize()
    from src.application.recorder.capture_config_service import RecordingCaptureConfigService
    recording_capture_configs = RecordingCaptureConfigService(
        config_store=container.application_config_store(), project_service=project_service)
    await recording_capture_configs.initialize()
    recorder_service = RecorderSessionService(
        settings=settings,
        store=recording_store,
        graph_store=recording_graph_store,
        bridge=embedded_bridge,
        finish_config_service=recording_finish_configs,
        capture_config_service=recording_capture_configs,
        registry=build_default_registry(embedded_bridge, settings=settings,
            resource_manager=mcp_runtime_service.browser_resources),
    )
    cleanup.push_async_callback(_close_lifespan_resource, "recorder_service", recorder_service.close)
    app.state.recording_store = recording_store
    app.state.recording_graph_store = recording_graph_store
    container.project_planning_sources().set_recording_sources(
        recording_store=recording_store, recording_graph_store=recording_graph_store,
    )
    app.state.embedded_bridge = embedded_bridge
    app.state.recorder_service = recorder_service
    # P2-2：录制 → 用例草稿（进既有评审 → 固定版本 → 套件冻结链路）
    recording_case_draft_service = RecordingCaseDraftService(
        recorder_service=recorder_service,
        test_case_service=test_case_service,
    )
    app.state.recording_case_draft_service = recording_case_draft_service
    from src.infrastructure.recording_replay_store import PostgresRecordingReplayStore
    from src.application.recorder.replay_service import RECORDING_REPLAY_STREAM, RecordingReplayService
    recording_replay_store = PostgresRecordingReplayStore(settings)
    await recording_replay_store.initialize()
    recording_replay_stream = (RECORDING_REPLAY_STREAM
        if settings.orchestration.redis_task_dispatch_enabled
        and RECORDING_REPLAY_STREAM in settings.orchestration.task_stream_names else None)
    app.state.recording_replay_service = RecordingReplayService(recordings=recorder_service,
        projects=project_service, store=recording_replay_store,
        dispatch_stream=recording_replay_stream)
    app.state.recording_replay_store = recording_replay_store
    from src.infrastructure.recording_scene_store import PostgresRecordingSceneStore
    from src.application.recorder.scene_service import RecordingSceneService
    scene_store = PostgresRecordingSceneStore(settings)
    await scene_store.initialize()
    container.project_planning_sources().set_scene_sources(scene_store)
    app.state.recording_scene_service = RecordingSceneService(store=scene_store,
        recorder_service=recorder_service, project_service=project_service, case_service=test_case_service)
    from src.application.recorder.scene_knowledge import RecordingSceneKnowledge
    tool_runtime_service.set_recording_scene_knowledge(RecordingSceneKnowledge(
        scenes=scene_store, projects=project_service, sessions=store))

    # UI 录制编排接线（方案第 4 章 / P0-8）：
    # 三源资源检索（图谱/用例/记忆）→ 录制审批 → 审批通过自动 launch
    recording_approval_service = RecordingApprovalService(
        recorder_service=recorder_service,
        session_store=store,
    )
    session_service.set_recording_approval_service(recording_approval_service)
    ui_assessor_memgraph_provider = MemgraphRuntimeProvider(settings)

    async def close_ui_assessor_memgraph() -> None:
        await asyncio.to_thread(ui_assessor_memgraph_provider.close)

    final_cleanup.push_async_callback(_close_lifespan_resource, "ui_assessor_memgraph", close_ui_assessor_memgraph)
    ui_resource_assessor = UIResourceAssessor(
        settings=settings,
        test_case_service=test_case_service,
        memory_runtime_service=memory_runtime_service,
        memgraph_provider=ui_assessor_memgraph_provider,
    )

    async def _project_catalog() -> list[dict[str, Any]]:
        page = await project_service.list(status=None, query=None, limit=50, offset=0)
        return [
            {"project_id": item.id, "name": getattr(item, "name", "")}
            for item in page.items
        ]

    tool_runtime_service.ui_automation_mode_runtime.set_recording_orchestration(
        resource_assessor=ui_resource_assessor,
        recording_approval_service=recording_approval_service,
        project_catalog_provider=_project_catalog,
    )

    await session_service.start_turn_reaper()
    await coordinator_runtime_service.start_dispatch_reaper()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.framework_worker_capabilities = None
    app.state.framework_worker_capabilities = await asyncio.to_thread(
        FrameworkWorkerCapabilities.from_configuration, get_settings().deep_agents)
    async with AsyncExitStack() as final_cleanup:
        await final_cleanup.enter_async_context(sqlalchemy_engine_lifespan(get_settings()))
        async with AsyncExitStack() as cleanup:
            try:
                await _initialize_lifespan_resources(app, cleanup, final_cleanup)
            except Exception as exc:
                logger.error("lifespan_startup_failed", extra={"error_type": type(exc).__name__})
                raise
            yield


settings = get_settings()
configure_logging()
app = FastAPI(
    title=settings.app_name,
    version="0.2.0",
    lifespan=lifespan,
)


@app.exception_handler(SessionWriteConflictError)
async def session_write_conflict_handler(
    _request: Request,
    exc: SessionWriteConflictError,
) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})

api_auth_token = (
    settings.api_auth_token.get_secret_value()
    if settings.api_auth_token is not None
    else None
)
app.add_middleware(
    APIAuthenticationMiddleware,
    api_token=api_auth_token,
    operator_credentials=settings.operator_credentials,
    api_v1_prefix=settings.api_v1_prefix,
    app_env=settings.app_env,
)

app.add_middleware(
    RequestContextMiddleware,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.frontend.cors_origins,
    allow_credentials="*" not in settings.frontend.cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(
    HttpMetricsMiddleware,
)

app.include_router(health_router, prefix=settings.api_v1_prefix)
app.include_router(auth_router, prefix=settings.api_v1_prefix)
app.include_router(knowledge_router, prefix=settings.api_v1_prefix)
app.include_router(registry_router, prefix=settings.api_v1_prefix)
app.include_router(attachments_router, prefix=settings.api_v1_prefix)
app.include_router(api_docs_router, prefix=settings.api_v1_prefix)
app.include_router(projects_router, prefix=settings.api_v1_prefix)
app.include_router(business_environments_router, prefix=settings.api_v1_prefix)
app.include_router(business_applicability_router, prefix=settings.api_v1_prefix)
app.include_router(compatibility_router, prefix=settings.api_v1_prefix)
app.include_router(integrations_router, prefix=settings.api_v1_prefix)
app.include_router(reports_router, prefix=settings.api_v1_prefix)
app.include_router(task_pool_router, prefix=settings.api_v1_prefix)
app.include_router(resource_quotas_router, prefix=settings.api_v1_prefix)
app.include_router(run_resource_quotas_router, prefix=settings.api_v1_prefix)
app.include_router(resource_occupancy_router, prefix=settings.api_v1_prefix)
app.include_router(sessions_router, prefix=settings.api_v1_prefix)
app.include_router(test_cases_router, prefix=settings.api_v1_prefix)
app.include_router(case_imports_router, prefix=settings.api_v1_prefix)
app.include_router(case_plans_router, prefix=settings.api_v1_prefix)
app.include_router(case_planning_tasks_router, prefix=settings.api_v1_prefix)
app.include_router(document_parsing_router, prefix=settings.api_v1_prefix)
app.include_router(document_differences_router, prefix=settings.api_v1_prefix)
app.include_router(document_impacts_router, prefix=settings.api_v1_prefix)
app.include_router(requirements_router, prefix=settings.api_v1_prefix)
app.include_router(case_generation_tasks_router, prefix=settings.api_v1_prefix)
app.include_router(document_git_router, prefix=settings.api_v1_prefix)
app.include_router(test_suites_router, prefix=settings.api_v1_prefix)
app.include_router(test_runs_router, prefix=settings.api_v1_prefix)
app.include_router(security_bugs_router, prefix=settings.api_v1_prefix)
app.include_router(settings_router, prefix=settings.api_v1_prefix)
app.include_router(sponsors_router, prefix=settings.api_v1_prefix)
app.include_router(oauth_router, prefix=settings.api_v1_prefix)
app.include_router(mail_router, prefix=settings.api_v1_prefix)
app.include_router(docker_router, prefix=settings.api_v1_prefix)
app.include_router(recordings_router, prefix=settings.api_v1_prefix)
# Prometheus scrapers expect /metrics on the root path, so this one skips api_v1_prefix.
app.include_router(metrics_router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("src.main:app", host="127.0.0.1", port=1032, reload=False)
