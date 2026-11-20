from __future__ import annotations

from copy import deepcopy
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Callable

from src.application.runtime.tool_runtime_service import (
    ToolExecutionContext,
    ToolRuntimeService,
)
from src.application.observability import LangSmithObservabilityAdapter
from src.application.runtime.tool_job_service import ToolJobService
from src.application.security.command_profiles import get_profile_registry
from src.application.testing.verification_service import VerificationService
from src.schemas.agent import ToolDescriptor
from src.schemas.case_management import TestCaseRecord, TestCaseVersionRecord
from src.schemas.run_management import (
    RunEvidenceRef,
    RunItemCompleteRequest,
    TestResultStatus,
    TestRunItemRecord,
    TestRunRecord,
)
from src.schemas.session import VerificationResult, VerificationStatus
from src.schemas.tool_runtime import ModelToolCall, ToolExecutionRecord, is_reserved_tool_argument


@dataclass(frozen=True)
class CaseToolInvocation:
    tool: ToolDescriptor
    call: ModelToolCall
    context: ToolExecutionContext


@dataclass(frozen=True)
class CaseExecutionOutcome:
    completion: RunItemCompleteRequest
    tool_record: ToolExecutionRecord
    verification_results: list[VerificationResult]


class CaseExecutionBlockedError(ValueError):
    """用例定义无法无损编译或 Runner 当前能力尚未就绪。"""


CASE_EXECUTION_ADAPTER_MODE_KEYS = frozenset(
    {
        "api_testing",
        "smoke_testing",
        "compatibility_testing",
        "ui_automation",
        "performance_testing",
        "security_testing",
    }
)


def resolve_case_execution_tool(mode_registry, tool_registry, mode_key: str):
    """解析已有用例编译器的 required/optional 执行入口。"""
    mode = mode_registry.get(mode_key)
    if mode.case_driven_policy == "exempt" or not mode.public_entry_tool_key:
        raise ValueError(f"Mode does not provide a case execution entry: {mode_key}")
    if mode_key not in CASE_EXECUTION_ADAPTER_MODE_KEYS:
        raise ValueError(f"Mode does not have a case execution adapter: {mode_key}")
    return tool_registry.get(mode.public_entry_tool_key)


class CaseExecutionAdapter:
    """把固定用例版本投影到现有 ToolRuntime，并只依据运行证据生成结果。"""

    def __init__(
        self,
        *,
        tool_resolver: Callable[[str], ToolDescriptor],
        runtime_service: ToolRuntimeService | None = None,
        tool_job_service: ToolJobService | None = None,
        verification_service: VerificationService | None = None,
        observability_service: LangSmithObservabilityAdapter | None = None,
    ) -> None:
        self._tool_resolver = tool_resolver
        self._runtime = runtime_service
        self._jobs = tool_job_service
        self._verification = verification_service or VerificationService()
        self._observability = observability_service

    def build_invocation(
        self,
        *,
        case: TestCaseRecord,
        version: TestCaseVersionRecord,
        run: TestRunRecord,
        item: TestRunItemRecord,
        trusted_context_bundle: dict[str, Any] | None = None,
        attempt_id: str = "",
        tool_job_id: str = "",
        server_approval_granted: bool = False,
    ) -> CaseToolInvocation:
        if run.execution_strategy == "agent":
            raise CaseExecutionBlockedError(
                "The frozen plan requires Agent execution; the legacy mode-parameter adapter cannot execute this strategy."
            )
        if version.content_json is not None:
            raise CaseExecutionBlockedError(
                "This JSON case requires the Agent execution strategy; the legacy mode-parameter adapter cannot execute it."
            )
        tool = self._tool_resolver(run.mode_key)
        if tool.owner_mode_key and tool.owner_mode_key != run.mode_key:
            raise ValueError(
                f"Mode entry tool {tool.key} does not belong to test run mode: {run.mode_key}"
            )
        if case.mode_key != run.mode_key:
            raise ValueError(f"Test case mode does not match test run: {case.id}")
        if version.case_id != case.id or item.case_version_id != version.id:
            raise ValueError(f"Test case version does not match run item: {item.id}")
        if not run.session_id:
            raise CaseExecutionBlockedError(
                f"Case-driven execution requires a bound session: {run.id}"
            )

        sanitized_test_data = deepcopy(version.test_data)
        envelope_runner_arguments = sanitized_test_data.get("runner_arguments")
        if isinstance(envelope_runner_arguments, dict):
            for key in list(envelope_runner_arguments):
                if is_reserved_tool_argument(key):
                    envelope_runner_arguments.pop(key)
        test_case_envelope = {
            "project_id": run.project_id,
            "run_id": run.id,
            "run_item_id": item.id,
            "case_id": case.id,
            "case_key": case.case_key,
            "version_id": version.id,
            "version": version.version,
            "title": case.title,
            "case_type": case.case_type,
            "priority": case.priority,
            "preconditions": list(version.preconditions),
            "steps": [step.model_dump(mode="json") for step in version.steps],
            "assertions": [item.model_dump(mode="json") for item in version.assertions],
            "test_data": sanitized_test_data,
            "cleanup": list(version.cleanup),
            "content_hash": version.content_hash,
        }
        raw_arguments = version.test_data.get("runner_arguments", {})
        if raw_arguments and not isinstance(raw_arguments, dict):
            raise CaseExecutionBlockedError(
                f"test_data.runner_arguments must be an object for case version: {version.id}"
            )
        arguments = self._build_mode_arguments(
            case=case,
            version=version,
            raw_arguments=raw_arguments if isinstance(raw_arguments, dict) else {},
            execution_identity=f"{run.id}:{item.id}",
        )
        for key in list(arguments):
            if is_reserved_tool_argument(key):
                arguments.pop(key)
        if server_approval_granted and run.mode_key != "security_testing":
            raise CaseExecutionBlockedError(
                "Server approval grants are only valid for security test cases."
            )
        arguments["test_case"] = test_case_envelope
        execution_checkpoint = (trusted_context_bundle or {}).get("execution_checkpoint")
        if isinstance(execution_checkpoint, dict):
            arguments["execution_checkpoint"] = deepcopy(execution_checkpoint)

        call_id = f"test-run-item:{item.id}:attempt:{item.attempt_no}"
        trace_id = f"test-run:{run.id}:item:{item.id}:attempt:{item.attempt_no}"
        context_bundle = {
            "project_id": run.project_id,
            "test_run_id": run.id,
            "run_item_id": item.id,
            "test_run_item_id": item.id,
            "attempt_id": attempt_id,
            "thread_id": run.session_id or run.id,
            "mode_key": run.mode_key,
            "test_case": test_case_envelope,
            f"{run.mode_key}_request": deepcopy(arguments),
        }
        if trusted_context_bundle:
            for key in (
                "trusted_security_authorization",
                "safety_assessment",
                "environment",
                "execution_checkpoint",
            ):
                if key in trusted_context_bundle:
                    context_bundle[key] = deepcopy(trusted_context_bundle[key])
        context = ToolExecutionContext(
            session_id=run.session_id,
            turn_id=call_id,
            trace_id=trace_id,
            user_message=str(arguments.get("objective") or case.title),
            normalized_input=str(arguments.get("objective") or case.title),
            context_bundle=context_bundle,
            tool_job_id=tool_job_id,
            tool_key=tool.key,
            call_id=call_id,
            server_approval_granted=server_approval_granted,
            trusted_case_run_item_id=item.id if run.mode_key == "smoke_testing" else "",
        )
        return CaseToolInvocation(
            tool=tool,
            call=ModelToolCall(id=call_id, name=tool.key, arguments=arguments),
            context=context,
        )

    def _build_mode_arguments(
        self,
        *,
        case: TestCaseRecord,
        version: TestCaseVersionRecord,
        raw_arguments: dict[str, Any],
        execution_identity: str = "",
    ) -> dict[str, Any]:
        """按模式把通用版本信封转换成现有 Runner 的公开参数。"""
        arguments = deepcopy(raw_arguments)
        arguments.setdefault("objective", case.title)
        if case.mode_key == "api_testing":
            return self._build_api_arguments(case, version, arguments)
        if case.mode_key == "smoke_testing":
            return self._build_smoke_arguments(
                case,
                version,
                arguments,
                execution_identity=execution_identity,
            )
        if case.mode_key == "compatibility_testing":
            arguments.setdefault("action", "execute_approved_plan")
            return arguments
        if case.mode_key == "ui_automation":
            arguments.setdefault("direction", "browser")
            arguments.setdefault("subdirection", "test_execution")
            data = version.steps[0].data
            arguments.setdefault(
                "target_url",
                str(data.get("endpoint") or data.get("url") or data.get("page_url") or ""),
            )
            return arguments
        if case.mode_key == "performance_testing":
            return self._build_performance_arguments(version, arguments)
        if case.mode_key == "security_testing":
            return self._build_security_arguments(case, version, arguments)
        raise CaseExecutionBlockedError(
            f"Mode does not have a case execution adapter: {case.mode_key}"
        )

    @staticmethod
    def _build_api_arguments(
        case: TestCaseRecord,
        version: TestCaseVersionRecord,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """优先复用显式 task；缺失时从步骤与断言确定性构建单接口任务。"""
        task = arguments.get("task")
        if not isinstance(task, dict):
            first_step = version.steps[0]
            data = first_step.data
            endpoint = str(
                data.get("endpoint")
                or data.get("url")
                or data.get("full_url")
                or ""
            ).strip()
            path = str(data.get("path") or endpoint).strip()
            method = str(data.get("method") or "GET").strip().upper()
            if not endpoint and not path:
                raise CaseExecutionBlockedError(
                    f"API test case step requires endpoint/url/path: {version.id}"
                )
            task = {
                "task_id": case.id,
                "name": case.title,
                "method": method,
                "path": path,
                "full_url": endpoint,
                "execution_mode": str(data.get("execution_mode") or "read"),
                "request_headers": deepcopy(data.get("headers") or {}),
                "request_query": deepcopy(data.get("query") or {}),
                "request_body": deepcopy(data.get("body")),
                "assertions": [
                    {
                        "kind": assertion.kind,
                        "expected": deepcopy(assertion.expected),
                        "path": assertion.target,
                        "description": assertion.description,
                    }
                    for assertion in version.assertions
                ],
                "timeout_seconds": float(data.get("timeout_seconds") or 30.0),
            }
            arguments["task"] = task
        arguments["worker_action"] = "execute_task"
        return arguments

    @staticmethod
    def _build_smoke_arguments(
        case: TestCaseRecord,
        version: TestCaseVersionRecord,
        arguments: dict[str, Any],
        *,
        execution_identity: str = "",
    ) -> dict[str, Any]:
        """把可无损表达的 HTTP/页面步骤编译为单用例 SmokeExecutionPlan。"""
        arguments.setdefault("action", "execute_approved_plan")
        if isinstance(arguments.get("plan"), dict):
            return arguments
        smoke_steps: list[dict[str, Any]] = []
        expected_status = 200
        expected_fields: list[str] = []
        unsupported_assertions: list[str] = []
        smoke_assertions: list[dict[str, Any]] = []
        for assertion in version.assertions:
            smoke_assertions.append(
                {
                    "kind": assertion.kind,
                    "target": assertion.target or "response.status",
                    "expected": deepcopy(assertion.expected),
                    "operator": assertion.operator,
                    "description": assertion.description,
                }
            )
            if assertion.kind == "status_code":
                expected_status = int(assertion.expected)
            elif assertion.kind == "json_field_present" and assertion.target:
                expected_fields.append(assertion.target)
            else:
                unsupported_assertions.append(assertion.kind)
        if unsupported_assertions:
            raise CaseExecutionBlockedError(
                "Smoke runner cannot losslessly translate assertions: "
                + ", ".join(sorted(set(unsupported_assertions)))
            )
        target_url = ""
        for step in version.steps:
            data = step.data
            page_url = str(data.get("page_url") or "").strip()
            endpoint = str(
                data.get("endpoint")
                or data.get("url")
                or data.get("full_url")
                or ""
            ).strip()
            is_ui_step = bool(page_url) and not endpoint and not data.get("method")
            url = page_url if is_ui_step else endpoint
            if not url:
                raise CaseExecutionBlockedError(f"Smoke test step requires a URL: {version.id}")
            target_url = target_url or url
            if is_ui_step:
                smoke_steps.append(
                    {
                        "step_id": f"{case.id}-step-{step.order}",
                        "title": step.action,
                        "step_type": "ui",
                        "ui": {
                            "page_url": url,
                            "action": str(data.get("action") or "open"),
                            "locator": str(data.get("locator") or ""),
                            "input": str(data.get("input") or ""),
                            "expected_visible_text": str(
                                data.get("expected_visible_text") or step.expected or ""
                            ),
                        },
                        "assertions": deepcopy(smoke_assertions),
                    }
                )
            else:
                method = str(data.get("method") or "GET").strip().upper()
                smoke_steps.append(
                    {
                        "step_id": f"{case.id}-step-{step.order}",
                        "title": step.action,
                        "step_type": "api",
                        "api": {
                            "method": method,
                            "url": url,
                            "headers": deepcopy(data.get("headers") or {}),
                            "query": deepcopy(data.get("query") or {}),
                            "body": deepcopy(data.get("body")),
                            "expected_status": expected_status,
                            "expected_fields": expected_fields,
                        },
                        "assertions": deepcopy(smoke_assertions),
                    }
                )
        smoke_case_type = "ui" if smoke_steps and all(
            item["step_type"] == "ui" for item in smoke_steps
        ) else "api"
        plan_id = f"test-run-{case.id}-v{version.version}"
        if execution_identity:
            plan_id = f"{plan_id}-{execution_identity}"
        arguments["plan"] = {
            "plan_id": plan_id,
            "version": version.version,
            "title": case.title,
            "objective": str(arguments.get("objective") or case.title),
            "project_scope": "",
            "target_url": target_url,
            "status": "approved_for_execution",
            "cases": [
                {
                    "case_id": case.id,
                    "title": case.title,
                    "case_type": smoke_case_type,
                    "description": case.title,
                    "steps": smoke_steps,
                    "assertions": smoke_assertions,
                    "selected": True,
                    "execution_eligible": True,
                    "source_refs": [
                        {
                            "source_type": ref.source_type,
                            "source_id": ref.source_id,
                            "title": ref.label,
                            "uri": ref.uri or "",
                            "metadata": deepcopy(ref.metadata),
                        }
                        for ref in version.source_refs
                    ],
                }
            ],
        }
        arguments["selected_case_ids"] = [case.id]
        return arguments

    @staticmethod
    def _build_performance_arguments(
        version: TestCaseVersionRecord,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """只补固定步骤中的目标信息，负载、SLA 与确认必须来自评审版本。"""
        data = version.steps[0].data
        target_url = str(
            arguments.get("target_url")
            or data.get("endpoint")
            or data.get("url")
            or data.get("full_url")
            or data.get("path")
            or ""
        ).strip()
        if not target_url:
            raise CaseExecutionBlockedError(
                f"Performance test case requires target_url or endpoint: {version.id}"
            )
        if arguments.get("confirm_target") is not True:
            raise CaseExecutionBlockedError(
                f"Performance test case requires explicit confirm_target=true: {version.id}"
            )

        def is_positive_number(value: Any) -> bool:
            if isinstance(value, bool) or value is None:
                return False
            try:
                return float(value) > 0
            except (TypeError, ValueError):
                return False

        if not any(
            is_positive_number(arguments.get(key))
            for key in ("target_rate_rps", "virtual_users")
        ):
            raise CaseExecutionBlockedError(
                "Performance test case requires positive target_rate_rps or "
                f"virtual_users: {version.id}"
            )
        run_intent = str(arguments.get("run_intent") or "").strip().lower()
        if run_intent not in {"probe", "regression"}:
            raise CaseExecutionBlockedError(
                "Performance test case requires explicit run_intent "
                f"probe/regression: {version.id}"
            )
        arguments.setdefault("target_url", target_url)
        arguments.setdefault("method", str(data.get("method") or "GET").strip().upper())
        arguments["run_intent"] = run_intent
        return arguments

    @staticmethod
    def _build_security_arguments(
        case: TestCaseRecord,
        version: TestCaseVersionRecord,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Compile a reviewed case into one explicit, profile-bound SecurityTask."""
        profile_key = str(arguments.get("command_profile") or "").strip()
        if not profile_key:
            raise CaseExecutionBlockedError(
                f"Security test case requires explicit command_profile: {version.id}"
            )
        registry = get_profile_registry()
        profile = registry.get(profile_key)
        if profile is None:
            raise CaseExecutionBlockedError(
                f"Security test case references unknown command_profile {profile_key}: {version.id}"
            )
        registry.verification_capabilities(profile_key)
        for assertion in version.assertions:
            validation_error = registry.validate_assertion(
                profile_key,
                kind=assertion.kind,
                target=assertion.target,
                operator=assertion.operator,
            )
            if validation_error == "unsupported_assertion_kind":
                raise CaseExecutionBlockedError(
                    f"Security profile {profile_key} does not support assertion kind "
                    f"{assertion.kind}: {version.id}"
                )
            if validation_error == "unsupported_assertion_operator":
                raise CaseExecutionBlockedError(
                    f"Security profile {profile_key} does not support operator "
                    f"{assertion.operator} for {assertion.kind}: {version.id}"
                )
            if validation_error == "unsupported_assertion_target":
                raise CaseExecutionBlockedError(
                    f"Security profile {profile_key} does not expose parsed field "
                    f"{assertion.target or '<empty>'}: {version.id}"
                )
        target = resolve_security_case_target(version, arguments)
        if not target:
            raise CaseExecutionBlockedError(
                f"Security test case requires an explicit target: {version.id}"
            )
        timeout_seconds = _positive_int(arguments.get("timeout_seconds"), default=300)
        task = {
            "task_id": case.id,
            "name": case.title,
            "description": case.title,
            "surface_type": case.case_type,
            "tool_family": str(arguments.get("tool_family") or "general_scan"),
            "command_profile": profile_key,
            "target": target,
            "target_port": arguments.get("target_port"),
            "risk_level": str(arguments.get("risk_level") or "low"),
            "requires_approval": bool(arguments.get("requires_approval", False)),
            "timeout_seconds": timeout_seconds,
            "max_retries": 0,
            "status": "pending",
        }
        arguments["worker_action"] = "execute_security_task"
        arguments["command_profile"] = profile_key
        arguments["target"] = target
        arguments["task"] = task
        return arguments

    async def execute(
        self,
        *,
        case: TestCaseRecord,
        version: TestCaseVersionRecord,
        run: TestRunRecord,
        item: TestRunItemRecord,
        trusted_context_bundle: dict[str, Any] | None = None,
        attempt_id: str = "",
        tool_job_id: str = "",
        server_approval_granted: bool = False,
    ) -> CaseExecutionOutcome:
        if self._runtime is None or self._jobs is None:
            raise RuntimeError("Case execution runtime dependencies are not configured")
        invocation = self.build_invocation(
            case=case,
            version=version,
            run=run,
            item=item,
            trusted_context_bundle=trusted_context_bundle,
            attempt_id=attempt_id,
            tool_job_id=tool_job_id,
            server_approval_granted=server_approval_granted,
        )
        trace_context = (
            self._observability.context_from_mapping(
                {
                    "session_id": invocation.context.session_id,
                    "turn_id": invocation.context.turn_id,
                    "trace_id": invocation.context.trace_id,
                    **invocation.context.context_bundle,
                }
            )
            if self._observability is not None
            else None
        )
        tool_trace = (
            self._observability.trace_node(
                trace_context,
                node_name=f"test_run_item.stage.tool.{invocation.tool.key}",
                inputs={
                    "tool_key": invocation.tool.key,
                    "run_item_id": invocation.context.context_bundle.get("run_item_id", ""),
                },
            )
            if self._observability is not None and trace_context is not None
            else nullcontext()
        )
        with tool_trace:
            tool_record = await self._runtime.execute(
                invocation.tool,
                invocation.call,
                invocation.context,
            )
        job_detail = (
            await self._jobs.get_job_detail(tool_record.job_id)
            if tool_record.job_id
            else None
        )
        full_output = (
            deepcopy(job_detail.output_payload)
            if job_detail is not None and isinstance(job_detail.output_payload, dict)
            else deepcopy(tool_record.output)
        )
        artifacts = list(getattr(job_detail, "artifacts", []) or [])
        tool_result = {
            "call_id": tool_record.call_id,
            "job_id": tool_record.job_id,
            "tool_key": tool_record.tool_key,
            "status": tool_record.status,
            "summary": str(
                getattr(job_detail, "summary", "") or tool_record.summary
            ),
            "output": full_output,
        }
        assertion_trace = (
            self._observability.trace_node(
                trace_context,
                node_name="test_run_item.assertion.evaluate",
                inputs={
                    "tool_key": tool_record.tool_key,
                    "run_item_id": invocation.context.context_bundle.get("run_item_id", ""),
                },
            )
            if self._observability is not None and trace_context is not None
            else nullcontext()
        )
        with assertion_trace:
            verification_results = self._verification.build_results(
                session_id=invocation.context.session_id,
                turn_id=invocation.context.turn_id,
                trace_id=invocation.context.trace_id,
                tool_results=[tool_result],
                context_bundle=invocation.context.context_bundle,
            )
        status = self._result_status(tool_record, verification_results)
        artifact_ids = [str(artifact.id) for artifact in artifacts]
        evidence_refs = [
            RunEvidenceRef(
                evidence_type="artifact",
                evidence_id=str(artifact.id),
                label=str(getattr(artifact, "label", "") or getattr(artifact, "path", "")),
                uri=str(getattr(artifact, "path", "") or "") or None,
                metadata={"tool_key": tool_record.tool_key},
            )
            for artifact in artifacts
        ]
        evidence_refs.extend(
            RunEvidenceRef(
                evidence_type="verification",
                evidence_id=result.id,
                label=result.verifier,
                metadata={"status": result.status.value},
            )
            for result in verification_results
        )
        actual = deepcopy(full_output)
        actual["verification_results"] = [
            result.model_dump(mode="json") for result in verification_results
        ]
        metrics = self._extract_metrics(full_output)
        summary = str(
            full_output.get("summary")
            or getattr(job_detail, "summary", "")
            or tool_record.summary
            or "Test case execution finished."
        )
        error_message = None
        if status in {"failed", "error", "blocked"}:
            error_message = str(
                full_output.get("error")
                or getattr(job_detail, "error_message", "")
                or summary
            )
        completion = RunItemCompleteRequest(
            lease_token=str(item.lease_token or ""),
            status=status,
            summary=summary,
            actual=actual,
            evidence_refs=evidence_refs,
            artifact_ids=artifact_ids,
            verification_ids=[result.id for result in verification_results],
            tool_job_id=tool_record.job_id,
            metrics=metrics,
            error_message=error_message,
        )
        return CaseExecutionOutcome(
            completion=completion,
            tool_record=tool_record,
            verification_results=verification_results,
        )

    @staticmethod
    def _result_status(
        tool_record: ToolExecutionRecord,
        verification_results: list[VerificationResult],
    ) -> TestResultStatus:
        # ToolJob 只证明工具流程结束；只有结构化 Verification 能证明用例通过。
        if tool_record.status in {"failed", "denied"}:
            return "error"
        if any(result.status == VerificationStatus.failed for result in verification_results):
            return "failed"
        if verification_results and all(
            result.status == VerificationStatus.passed for result in verification_results
        ):
            return "passed"
        return "blocked"

    @staticmethod
    def _extract_metrics(output: dict[str, Any]) -> dict[str, Any]:
        metrics = output.get("metrics")
        if isinstance(metrics, dict):
            return deepcopy(metrics)
        task_result = output.get("task_result")
        if isinstance(task_result, dict) and task_result.get("duration_ms") is not None:
            return {"duration_ms": task_result.get("duration_ms")}
        return {}


def resolve_security_case_target(
    version: TestCaseVersionRecord,
    runner_arguments: dict[str, Any] | None = None,
) -> str:
    arguments = runner_arguments or {}
    for key in ("target", "target_url", "endpoint", "url", "host"):
        value = str(arguments.get(key) or "").strip()
        if value:
            return value
    for step in version.steps:
        for key in ("target", "target_url", "endpoint", "url", "full_url", "host"):
            value = str(step.data.get(key) or "").strip()
            if value:
                return value
    return ""


def _positive_int(value: Any, *, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default
