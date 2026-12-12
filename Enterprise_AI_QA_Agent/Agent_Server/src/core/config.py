from __future__ import annotations

import platform
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from src.schemas.operator_identity import OperatorCredentialConfig

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


class DatabaseConfig(BaseModel):
    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3307
    mysql_user: str = "root"
    mysql_password: str = ""
    mysql_database: str = "QA_Agent"
    mysql_charset: str = "utf8mb4"
    mysql_preinitialized_components: list[Literal[
        "model_configs", "application_configs", "channel_configs", "sponsor_configs", "email_configs",
    ]] = Field(default_factory=list)
    mysql_schema_check_timeout_seconds: int = Field(default=30, gt=0)

    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5432
    postgres_user: str = "postgres"
    postgres_password: str = "postgres"
    postgres_database: str = "QA-Agent"
    postgres_connect_timeout_seconds: float = 5.0
    postgres_pool_size: int = 12
    postgres_preinitialized_components: list[Literal[
        "resource_quotas", "projects", "business_environments", "sessions",
        "api_credential_references", "task_outbox", "agent_tasks", "framework_model_calls",
        "resource_allocations", "browser_allocations",
        "compaction_records", "vector_rebuild_jobs",
        "embedding_jobs", "session_resources",
        "api_documents", "mcp_servers", "memory", "security_bugs", "test_cases", "case_imports",
        "case_vectors", "case_plans", "planning_tasks", "document_parse", "document_diff", "document_impact",
        "requirements", "business_applicability", "document_case_gen", "test_suites", "test_runs", "tool_jobs",
        "case_operations", "case_effect_evidence", "case_consumption", "smoke_catalog", "recordings", "recording_replay",
        "recording_scenes", "performance_metrics",
    ]] = Field(default_factory=list)
    postgres_schema_check_timeout_ms: int = Field(default=30_000, gt=0)

    postgres_memory_table: str = "agent_memories"
    postgres_session_table: str = "agent_sessions"
    postgres_message_table: str = "agent_session_messages"
    postgres_event_table: str = "agent_session_events"
    postgres_snapshot_table: str = "agent_session_snapshots"
    postgres_approval_table: str = "agent_session_approvals"
    postgres_tool_job_table: str = "agent_tool_jobs"
    postgres_tool_artifact_table: str = "agent_tool_artifacts"
    postgres_session_resource_table: str = "agent_session_resources"
    postgres_security_bug_table: str = "agent_security_bugs"
    postgres_project_table: str = "agent_projects"
    postgres_api_doc_table: str = "agent_api_docs"
    postgres_test_case_table: str = "agent_test_cases"
    postgres_test_case_version_table: str = "agent_test_case_versions"
    postgres_case_import_source_table: str = "agent_case_import_sources"
    postgres_case_import_batch_table: str = "agent_case_import_batches"
    postgres_case_plan_table: str = "agent_case_plans"
    postgres_case_planning_task_table: str = "agent_case_planning_tasks"
    postgres_test_suite_table: str = "agent_test_suites"
    postgres_test_suite_item_table: str = "agent_test_suite_items"
    postgres_test_run_table: str = "agent_test_runs"
    postgres_test_run_item_table: str = "agent_test_run_items"
    postgres_test_run_attempt_table: str = "agent_test_run_attempts"
    postgres_test_case_result_table: str = "agent_test_case_results"
    postgres_mcp_server_table: str = "agent_mcp_servers"
    postgres_recording_table: str = "ui_recording"
    postgres_recording_event_table: str = "ui_recording_event"
    postgres_recording_scene_table: str = "ui_recording_scene"
    postgres_recording_scene_version_table: str = "ui_recording_scene_version"
    postgres_perf_runs_table: str = "agent_perf_runs"
    postgres_task_outbox_table: str = "agent_task_outbox"
    postgres_agent_task_table: str = "agent_turn_tasks"
    postgres_agent_attempt_table: str = "agent_turn_attempts"
    postgres_compaction_table: str = "agent_compaction_records"
    postgres_vector_rebuild_job_table: str = "agent_vector_rebuild_jobs"
    postgres_embedding_job_table: str = "agent_embedding_jobs"
    postgres_test_case_embedding_table: str = "agent_test_case_embeddings"
    postgres_resource_quota_table: str = "agent_resource_quotas"
    postgres_resource_cleanup_table: str = "agent_resource_cleanup_jobs"
    postgres_resource_allocation_table: str = "agent_resource_allocations"
    postgres_browser_allocation_table: str = "agent_browser_allocations"

    memgraph_host: str = "127.0.0.1"
    memgraph_port: int = 7687
    memgraph_user: str = ""
    memgraph_password: str = ""

    redis_url: str
    redis_metrics_url: str | None = Field(default=None, repr=False)

    llm_model_table: str = "llm_model_config"
    email_config_table: str = "system_email_config"
    channel_config_table: str = "system_channel_config"
    sponsor_config_table: str = "system_sponsor_config"
    application_config_table: str = "system_application_config"
    channel_credential_encryption_key: str = ""

    @field_validator("postgres_pool_size")
    @classmethod
    def validate_postgres_pool_size(cls, value: int) -> int:
        return max(1, value)


class StorageConfig(BaseModel):
    artifact_root_dir: str = "data/artifacts"
    artifact_storage_backend: str = "rustfs"
    artifact_keep_local_copy: bool = False

    rustfs_endpoint: str = "127.0.0.1:9000"
    rustfs_access_key: str = ""
    rustfs_secret_key: str = ""
    rustfs_session_token: str = Field(default="", repr=False)
    rustfs_bucket: str = "qa-agent"
    rustfs_secure: bool = False
    rustfs_upload_temp_bucket: str = "upload-temp"
    rustfs_upload_safe_bucket: str = "upload-safe"
    rustfs_upload_quarantine_bucket: str = "upload-quarantine"


class SecurityConfig(BaseModel):
    upload_scan_max_bytes: int = 10 * 1024 * 1024
    data_import_max_bytes: int = Field(default=100 * 1024 * 1024, gt=0)
    upload_scan_medium_risk_threshold: int = 30
    upload_scan_high_risk_threshold: int = 70

    security_runner_backend: str = "local"
    security_runner_docker_image: str = "vxcontrol/kali-linux"
    security_runner_docker_container_prefix: str = "qa-security-runner"
    security_runner_docker_workdir: str = "/work"
    security_runner_docker_network: str = ""
    security_runner_docker_net_raw: bool = True
    security_runner_docker_net_admin: bool = False
    security_runner_docker_pull_policy: str = "never"
    security_runner_container_reuse: bool = False
    security_runner_docker_cleanup_after_run: bool | None = None
    security_runner_wrap_timeout: bool = True
    security_runner_rewrite_localhost: bool = True
    security_target_allowlist: str = ""
    security_runner_detach_poll_interval_seconds: float = 3.0
    security_runner_output_summary_threshold_bytes: int = 16384

    security_attack_chain_enabled: bool = True
    security_campaign_max_loops: int = 5
    security_campaign_max_attempts: int = 30
    security_bug_registry_enabled: bool = True
    security_bug_reproduction_required: bool = True
    security_attack_session_enabled: bool = False
    security_attack_session_timeout_seconds: int = 900
    security_attack_session_command_timeout_seconds: int = 120

    security_callback_broker_enabled: bool = False
    security_callback_port_range: str = "28000-28100"
    security_callback_lease_timeout_seconds: int = 300
    security_graph_memory_enabled: bool = False

    security_tool_bootstrap_enabled: bool = False
    security_tool_bootstrap_package_allowlist: str = ""
    security_tool_bootstrap_image_allowlist: str = ""
    security_tool_bootstrap_repository_allowlist: str = ""
    security_tool_bootstrap_timeout_seconds: int = 300
    security_tool_bootstrap_cleanup_required: bool = True


class ModelConfig(BaseModel):
    llm_request_timeout_seconds: float = 60.0
    # Keep the LangChain path opt-in until its provider contract and rollback
    # tests are complete.  The legacy client remains the default runtime path.
    langchain_model_adapter_enabled: bool = False

    oauth_azure_ad_client_id: str = ""
    oauth_azure_ad_client_secret: str = ""
    oauth_azure_ad_tenant_id: str = ""
    oauth_google_client_id: str = ""
    oauth_google_client_secret: str = ""
    oauth_google_project_id: str = ""
    oauth_github_client_id: str = ""
    oauth_github_client_secret: str = ""
    oauth_codebuddy_client_id: str = ""
    oauth_codebuddy_client_secret: str = ""
    oauth_codebuddy_poll_url: str = ""
    oauth_codebuddy_models_endpoint: str = ""
    oauth_trae_client_id: str = ""
    oauth_trae_client_secret: str = ""
    oauth_codex_client_id: str = ""
    oauth_codex_client_secret: str = ""

    anysearch_api_base_url: str = "https://api.anysearch.com"
    anysearch_api_key: str = ""


class OrchestrConfig(BaseModel):
    redis_task_dispatch_enabled: bool = False
    redis_task_stream: str = "enterprise_ai_qa_agent:tasks"
    # Additional streams are consumed by the independent outbox relay.  Keep
    # the primary stream separate so existing TestRun workers can continue to
    # use the configured stream while lower-priority task classes are routed
    # explicitly.
    redis_task_outbox_streams: str = ""
    redis_task_consumer_group: str = "enterprise_ai_qa_agent:workers"
    # Separate delivery bookkeeping for the v2 stream. Schema and durable
    # binding validation, rather than the consumer group, enforce isolation.
    agent_task_v2_consumer_group: str = "enterprise_ai_qa_agent:workers:agent-v2"
    redis_task_block_ms: int = 1000
    redis_task_reclaim_idle_ms: int = 120000
    redis_task_max_retries: int = Field(default=3, ge=0)
    redis_task_retry_base_ms: int = Field(default=1000, gt=0)
    redis_task_retry_max_ms: int = Field(default=60000, gt=0)
    redis_task_timeout_seconds: float = Field(default=900, gt=0)
    redis_task_socket_timeout_seconds: float = Field(default=5, gt=0)
    # Retention is based on the Stream ID's server-time age; 0 disables cleanup.
    # Unread and pending messages are retained regardless of age.
    redis_task_retention_seconds: int = Field(default=86400, ge=0)
    redis_task_retention_interval_seconds: float = Field(default=60, gt=0)
    redis_task_retention_batch_size: int = Field(default=1000, ge=1, le=10000)
    task_outbox_lease_seconds: int = Field(default=30, gt=0)
    task_outbox_retry_seconds: int = Field(default=5, gt=0)
    redis_hot_memory_ttl_seconds: int = 86400
    redis_hot_memory_max_events: int = 2000
    redis_compaction_compression_version: str = "v1"
    redis_vector_enabled: bool = True
    redis_vector_socket_timeout_seconds: float = Field(default=5.0, gt=0)
    redis_vector_rebuild_batch_size: int = Field(default=64, ge=1, le=1000)
    redis_vector_validation_timeout_seconds: float = Field(default=30.0, gt=0)
    redis_vector_validation_poll_interval_seconds: float = Field(default=0.2, gt=0)
    test_case_vector_top_k: int = Field(default=6, ge=1, le=50)
    test_case_vector_candidate_multiplier: int = Field(default=8, ge=2, le=50)
    resource_global_limit: int = Field(default=20, ge=1)
    agent_task_limit: int = Field(default=20, ge=1)
    # Redis lease state and its cleanup stream must be scoped per deployment or
    # isolated runtime.  The default preserves the existing production
    # namespace; test/deployment compositions may select an explicit prefix.
    resource_lease_namespace: str = "qa"
    agent_task_stream: str = "qa:tasks:agent"
    agent_task_v2_stream: str = "qa:tasks:agent:v2"
    agent_task_control_poll_seconds: float = Field(default=1.0, ge=0.05)
    session_event_buffer_capacity: int = Field(default=4096, ge=1)
    session_sse_poll_seconds: float = Field(default=0.5, ge=0.05)
    session_sse_keepalive_seconds: float = Field(default=15.0, ge=1)
    session_sse_batch_size: int = Field(default=200, ge=1, le=5000)
    resource_default_lease_seconds: int = Field(default=300, gt=0)
    resource_docker_slots: int = Field(default=10, ge=1)
    resource_docker_command_timeout_seconds: float = Field(default=60.0, gt=0)
    resource_docker_reconcile_batch_size: int = Field(default=100, ge=1, le=1000)
    resource_mock_target_max_lifetime_seconds: float = Field(default=3600, gt=0)
    resource_cleanup_interval_seconds: float = Field(default=30.0, gt=0)
    compaction_idle_seconds: int = Field(default=900, gt=0)
    compaction_sweep_interval_seconds: float = Field(default=300.0, gt=0)
    resource_browser_host_id: str = Field(default_factory=lambda: re.sub(r"[^A-Za-z0-9_.-]", "_", platform.node()) or "localhost")
    resource_browser_limit: int = Field(default=10, ge=1)
    resource_browser_max_lifetime_seconds: float = Field(default=900, gt=0)
    resource_browser_cleanup_timeout_seconds: float = Field(default=10, gt=0)
    resource_browser_reconcile_batch_size: int = Field(default=100, ge=1, le=1000)
    resource_recording_launch_timeout_seconds: float = Field(default=120, gt=0)

    langchain_middleware_enabled: bool = False
    langchain_tool_adapter_enabled: bool = False
    intent_semantic_classifier_enabled: bool = True
    intent_deterministic_confidence_threshold: float = 0.82

    memory_backend: str = "postgres"
    session_backend: str = "postgres"
    tool_job_backend: str = "postgres"
    ui_graph_backend: str = "memgraph"
    memory_top_k: int = 6

    tool_job_heartbeat_timeout_seconds: int = 90
    approval_continuation_lease_seconds: int = 120
    approval_continuation_heartbeat_seconds: float = 30.0
    turn_execution_lease_seconds: int = 120
    turn_execution_heartbeat_seconds: float = 30.0
    turn_reaper_interval_seconds: float = Field(default=30.0, gt=0)
    test_run_lease_reaper_interval_seconds: float = 30.0
    compatibility_runner_heartbeat_timeout_seconds: int = 120
    compatibility_runner_max_automatic_retries: int = Field(default=3, ge=0)
    compatibility_runner_catalog_mode: Literal["single_process", "shared_local"] = "single_process"

    mcp_stdio_command_allowlist: list[str] = Field(
        default_factory=lambda: ["npx", "uvx", "node", "python", "python3"]
    )
    mcp_health_check_interval_seconds: float = 30.0

    browser_backend: str = "playwright-cli"
    browser_default_name: str = "chromium"
    browser_headless: bool = True
    browser_window_width: int = 1440
    browser_window_height: int = 960
    browser_action_timeout_seconds: int = 15

    runtime_max_iterations: int = 8
    coordinator_max_workers: int = 4
    coordinator_durable_children: bool = False
    coordinator_child_timeout_seconds: int = Field(
        default=1800,
        gt=0,
        description=(
            "Stalled claimed child timeout without task progress or a matching "
            "execution lease; excludes queue wait."
        ),
    )

    context_compaction_watermark: float = 0.7
    context_max_tail_messages: int = 24
    tool_message_max_chars: int = 24000

    performance_runner_backend: str = "auto"
    performance_runner_ephemeral: bool = True
    performance_default_engine: str = "k6"
    performance_default_workload_model: str = "open"
    k6_docker_image_key: str = "perf_k6_default"
    jmeter_docker_image_key: str = "perf_jmeter_default"
    k6_docker_image: str = "grafana/k6:latest"
    jmeter_docker_image: str = "alpine/jmeter:5.6.3"
    perf_engine_pull_policy: str = "missing"
    performance_runner_docker_cpus: str = ""
    performance_runner_docker_memory: str = ""
    performance_max_concurrent_runs: int = 1
    performance_rewrite_localhost: bool = True
    performance_smoke_required: bool = True
    performance_smoke_iterations: int = 3
    performance_target_allowlist: str = ""
    performance_max_vus: int = 2000
    performance_max_rate_rps: int = 1000
    performance_max_duration_seconds: int = 1800
    performance_runner_docker_container_prefix: str = "qa-perf"
    performance_runner_docker_workdir: str = "/work"

    @property
    def task_stream_names(self) -> tuple[str, ...]:
        """Return configured task streams once, preserving declaration order."""
        values = [self.redis_task_stream, self.agent_task_stream, self.agent_task_v2_stream]
        values.extend(self.redis_task_outbox_streams.split(","))
        result: list[str] = []
        for value in values:
            stream = value.strip()
            if stream and stream not in result:
                result.append(stream)
        return tuple(result)

    @property
    def compaction_task_stream(self) -> str:
        """Resolve the configured low-priority Session compaction stream."""
        for stream in self.task_stream_names:
            if stream.endswith(":compaction"):
                return stream
        return "qa:tasks:compaction"

    @property
    def embedding_task_stream(self) -> str:
        """Resolve the low-priority Redis embedding stream."""
        for stream in self.task_stream_names:
            if stream.endswith(":embedding"):
                return stream
        return "qa:tasks:embedding"

    @property
    def case_planning_task_stream(self) -> str:
        """Planning uses an explicitly registered stream, like Embedding jobs."""
        for stream in self.task_stream_names:
            if stream.endswith(":case_planning"):
                return stream
        return "qa:tasks:case_planning"

    @property
    def vector_rebuild_task_stream(self) -> str:
        """Resolve the low-priority Redis vector rebuild stream."""
        for stream in self.task_stream_names:
            if stream.endswith(":vector_rebuild"):
                return stream
        return "qa:tasks:vector_rebuild"

    @property
    def cleanup_task_stream(self) -> str:
        """Resolve the resource compensation cleanup stream."""
        for stream in self.task_stream_names:
            if stream.endswith(":cleanup"):
                return stream
        return "qa:tasks:cleanup"

    @property
    def browser_cleanup_task_stream(self) -> str:
        return f"{self.cleanup_task_stream}:browser:{self.resource_browser_host_id}"

    @field_validator("resource_browser_host_id")
    @classmethod
    def validate_browser_host_id(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value):
            raise ValueError("resource_browser_host_id must identify one host using ASCII letters, digits, _, . or -")
        return value

    @field_validator("resource_lease_namespace")
    @classmethod
    def validate_resource_lease_namespace(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
            raise ValueError(
                "resource_lease_namespace must identify one lease namespace using ASCII letters, digits, _, ., : or -"
            )
        return value

    @field_validator("mcp_stdio_command_allowlist", mode="before")
    @classmethod
    def split_mcp_stdio_command_allowlist(cls, value):
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("approval_continuation_lease_seconds")
    @classmethod
    def validate_approval_continuation_lease_seconds(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("approval_continuation_lease_seconds must be greater than zero")
        return value

    @field_validator("turn_execution_lease_seconds")
    @classmethod
    def validate_turn_execution_lease_seconds(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("turn_execution_lease_seconds must be greater than zero")
        return value

    @field_validator("approval_continuation_heartbeat_seconds")
    @classmethod
    def validate_approval_continuation_heartbeat_seconds(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("approval_continuation_heartbeat_seconds must be greater than zero")
        return value

    @field_validator("turn_execution_heartbeat_seconds")
    @classmethod
    def validate_turn_execution_heartbeat_seconds(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("turn_execution_heartbeat_seconds must be greater than zero")
        return value

    @model_validator(mode="after")
    def validate_approval_continuation_timing(self):
        if (
            self.approval_continuation_heartbeat_seconds
            >= self.approval_continuation_lease_seconds
        ):
            raise ValueError(
                "approval_continuation_heartbeat_seconds must be shorter than the lease"
            )
        if self.turn_execution_heartbeat_seconds >= self.turn_execution_lease_seconds:
            raise ValueError(
                "turn_execution_heartbeat_seconds must be shorter than the lease"
            )
        return self


class DockerConfig(BaseModel):
    docker_managed_container_prefix: str
    docker_managed_volume_root: str
    docker_redis_image: str
    docker_rustfs_image: str
    docker_mysql_image: str
    docker_postgres_image: str
    docker_memgraph_image: str


class MailConfig(BaseModel):
    agently_cli_config_root: str
    agently_auth_lock_ttl_seconds: int
    agently_auth_lock_wait_seconds: float
    agently_auth_check_interval_seconds: float

    @field_validator("agently_auth_lock_ttl_seconds")
    @classmethod
    def validate_agently_auth_lock_ttl(cls, value: int) -> int:
        return max(5, value)

    @field_validator("agently_auth_lock_wait_seconds", "agently_auth_check_interval_seconds")
    @classmethod
    def validate_agently_positive_seconds(cls, value: float) -> float:
        return max(0.1, value)


class FrontendConfig(BaseModel):
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )

    @field_validator("cors_origins", mode="before")
    @classmethod
    def split_cors_origins(cls, value):
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

class LangSmithConfig(BaseModel):
    enabled: bool = False
    project: str = "enterprise-ai-qa-agent-dev"
    endpoint: str = ""
    # The secret is loaded only from the nested environment configuration.  It
    # is never included in trace metadata or application logs.
    api_key: SecretStr | None = None
    workspace_id: str = ""
    api_key_env: str = "LANGSMITH_API_KEY"
    workspace_id_env: str = "LANGSMITH_WORKSPACE_ID"
    tracing_mode: str = "off"
    sample_rate: float = 1.0
    capture_inputs: bool = False
    capture_outputs: bool = False
    timeout_ms: int = 3000

    @field_validator("tracing_mode")
    @classmethod
    def validate_tracing_mode(cls, value: str) -> str:
        normalized = str(value or "off").strip().lower()
        allowed = {"off", "errors_only", "sampled", "full"}
        if normalized not in allowed:
            raise ValueError(f"tracing_mode must be one of: {', '.join(sorted(allowed))}")
        return normalized

    @field_validator("sample_rate")
    @classmethod
    def validate_sample_rate(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("sample_rate must be between 0.0 and 1.0")
        return value

    @field_validator("timeout_ms")
    @classmethod
    def validate_timeout_ms(cls, value: int) -> int:
        return max(100, value)


class FrameworkMessageSubmissionPolicy(BaseModel):
    """Server-only admission limits; absent policy preserves legacy writers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    checkpoint_namespace: str = Field(min_length=1, max_length=255)
    max_calls: int = Field(ge=1, le=100_000)
    max_tokens: int = Field(ge=1, le=1_000_000_000_000)
    deadline_seconds: float = Field(gt=0, allow_inf_nan=False)
    graph_input_reservation_version: int = Field(default=1, ge=1, le=2, strict=True)

    @field_validator("checkpoint_namespace")
    @classmethod
    def require_nonblank_namespace(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Submission checkpoint namespace must not be blank")
        return value


class DeepAgentsConfig(BaseModel):
    """Opt-in runtime capability and independent new-turn route switches.

    The default is deliberately disabled so installing the optional package
    cannot alter the existing runtime path. Stop new admission with
    new_turns_enabled, not by removing execution capability from bound Turns.
    """

    enabled: bool = False
    new_turns_enabled: bool = True
    pause_requests_enabled: bool = False
    subagent_pause_enabled: bool = False
    release_store: Path | None = None
    release_reference: Path | None = None
    message_submission_policy: FrameworkMessageSubmissionPolicy | None = None
    controlled_case_submission_policy: FrameworkMessageSubmissionPolicy | None = None
    controlled_case_execution_enabled: bool = False
    ai_stream_load_enabled: bool = False
    ai_stream_history_enabled: bool = False
    pilot_mode_keys: list[str] = Field(default_factory=lambda: ["code_review"])
    read_only_filesystem_enabled: bool = False
    read_only_max_file_size_mb: int = 10
    read_only_max_output_chars: int = 120000
    cognitive_planning_enabled: bool = False
    turn_timeout_seconds: float = 600.0
    cognitive_subagents_enabled: bool = False
    governed_tools_enabled: bool = False
    structured_output_enabled: bool = False
    checkpoint_enabled: bool = False
    checkpoint_auto_setup: bool = True
    checkpoint_schema: str = "deepagents_checkpoint"
    checkpoint_pool_size: int = Field(default=4, ge=1, le=32)
    checkpoint_lock_timeout_ms: int = Field(default=5000, ge=1)
    checkpoint_statement_timeout_ms: int = Field(default=30000, ge=1)
    max_subagent_calls_per_turn: int = 1
    subagent_model_call_limit: int = 6
    subagent_tool_call_limit: int = 12

    @field_validator("release_store", "release_reference", mode="before")
    @classmethod
    def normalize_release_paths(cls, value):
        if isinstance(value, str):
            return value.strip() or None
        return value

    @model_validator(mode="after")
    def validate_release_paths(self):
        if (self.release_store is None) != (self.release_reference is None):
            raise ValueError("release_store and release_reference must be configured together")
        if self.message_submission_policy is not None and (
            not self.enabled or not self.checkpoint_enabled or self.release_reference is None
        ):
            raise ValueError("Message submission policy requires enabled checkpoint runtime and configured release")
        if self.controlled_case_submission_policy is not None and (
            not self.enabled or not self.checkpoint_enabled or self.release_reference is None
        ):
            raise ValueError("Controlled case submission policy requires enabled checkpoint runtime and configured release")
        if self.controlled_case_execution_enabled and (
            not self.enabled or not self.checkpoint_enabled or not self.governed_tools_enabled or self.release_reference is None
        ):
            raise ValueError("Controlled case execution requires enabled checkpoint runtime, tool governance and configured release")
        if self.ai_stream_load_enabled and not self.controlled_case_execution_enabled:
            raise ValueError("SDK load execution requires configured controlled case execution")
        if self.ai_stream_history_enabled and self.release_reference is None:
            raise ValueError("SDK history requires a configured release")
        return self

    @field_validator("checkpoint_schema")
    @classmethod
    def validate_checkpoint_schema(cls, value: str) -> str:
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", value):
            raise ValueError("checkpoint_schema must be a lowercase PostgreSQL identifier")
        return value

    @field_validator("read_only_max_file_size_mb")
    @classmethod
    def validate_read_only_max_file_size_mb(cls, value: int) -> int:
        return max(1, value)

    @field_validator("read_only_max_output_chars")
    @classmethod
    def validate_read_only_max_output_chars(cls, value: int) -> int:
        return max(1000, value)

    @field_validator("turn_timeout_seconds")
    @classmethod
    def validate_turn_timeout_seconds(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("turn_timeout_seconds must be greater than zero")
        return value

    @field_validator(
        "max_subagent_calls_per_turn",
        "subagent_model_call_limit",
        "subagent_tool_call_limit",
    )
    @classmethod
    def validate_subagent_limits(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("Deep Agents subagent limits must be greater than zero")
        return value

    @field_validator("pilot_mode_keys", mode="before")
    @classmethod
    def split_pilot_mode_keys(cls, value):
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value


class Settings(BaseSettings):
    app_name: str = "Enterprise AI QA Agent"
    app_env: str = "development"
    api_v1_prefix: str = "/api/v1"
    api_auth_token: SecretStr | None = None
    operator_credentials: list[OperatorCredentialConfig] = Field(default_factory=list)
    data_dir: str = "data"
    channel_pairing_public_base_url: str = ""

    database: DatabaseConfig
    storage: StorageConfig
    security: SecurityConfig
    model: ModelConfig
    orchestration: OrchestrConfig
    docker: DockerConfig
    mail: MailConfig
    frontend: FrontendConfig
    langsmith: LangSmithConfig = Field(default_factory=LangSmithConfig)
    deep_agents: DeepAgentsConfig = Field(default_factory=DeepAgentsConfig)

    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        env_nested_delimiter="__",
        hide_input_in_errors=True,
    )

    @field_validator("api_auth_token", mode="before")
    @classmethod
    def normalize_api_auth_token(
        cls, value: str | SecretStr | None
    ) -> SecretStr | None:
        if value is None:
            return None
        token = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        token = token.strip()
        return SecretStr(token) if token else None

    @model_validator(mode="after")
    def validate_api_auth_token(self) -> Settings:
        token = self.api_auth_token.get_secret_value() if self.api_auth_token else None
        if token is not None and (
            len(token) < 32 or any(char.isspace() for char in token)
        ):
            raise ValueError(
                "API_AUTH_TOKEN must contain at least 32 non-whitespace characters."
            )
        if (
            self.app_env.strip().lower() in {"prod", "production"}
            and token is None
        ):
            raise ValueError(
                "API_AUTH_TOKEN must be configured when APP_ENV is production."
            )
        return self

    @field_validator("operator_credentials")
    @classmethod
    def unique_operator_credentials(cls, values):
        ids = [item.credential_id for item in values]
        digests = [item.token_sha256 for item in values]
        if len(set(ids)) != len(ids) or len(set(digests)) != len(digests):
            raise ValueError("Operator credential IDs and digests must be unique")
        return values

    @field_validator(
        "docker",
        mode="before",
    )
    @classmethod
    def validate_docker_required(cls, value):
        return value

    @field_validator(
        "mail",
        mode="before",
    )
    @classmethod
    def validate_mail_required(cls, value):
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
