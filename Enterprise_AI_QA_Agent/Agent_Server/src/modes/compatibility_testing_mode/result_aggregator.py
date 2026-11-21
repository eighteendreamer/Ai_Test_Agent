from __future__ import annotations

from copy import deepcopy
from typing import Any

from src.modes.api_testing_mode.campaign_state import ApiTestTask
from src.modes.api_testing_mode.credential_manager import CredentialManager
from src.modes.api_testing_mode.executor import ApiTaskExecutor
from src.modes.compatibility_testing_mode.contracts import (
    CaseRunResult,
    CompatibilityDispatchPlan,
    CompatibilityPlan,
    CompatibilityRun,
    EnvironmentRunResult,
)


class CompatibilityResultAggregator:
    @staticmethod
    def adjudicate_matrix(*, plan, tasks, api_observations=None, browser_observations=None,
        selected_case_ids=None, selected_environment_ids=None):
        from src.application.compatibility.matrix_adjudication import adjudicate_matrix

        return adjudicate_matrix(plan=plan, tasks=tasks, api_observations=api_observations or [],
            browser_observations=browser_observations or [], selected_case_ids=selected_case_ids,
            selected_environment_ids=selected_environment_ids)

    @staticmethod
    def evaluate_api_response(definition, response: ApiTestTask) -> dict[str, Any]:
        """Reevaluate original assertions; reported status/check booleans are not criteria."""
        task = ApiTestTask.model_validate(definition.model_dump(mode="json"))
        for field in ("response_status", "response_headers", "response_body", "duration_ms"):
            setattr(task, field, deepcopy(getattr(response, field)))
        checks = ApiTaskExecutor(credential_manager=CredentialManager())._evaluate_assertions(task)
        passed = sum(check["passed"] is True for check in checks)
        return {"status": "passed" if passed == len(checks) else "failed",
            "assertion_count": len(checks), "passed_count": passed, "failed_count": len(checks) - passed,
            "checks": checks, "reason": "native_api_assertions_evaluated"}

    @staticmethod
    def unassessed_matrix() -> dict[str, Any]:
        """One domain projection for the current dispatch-only result format.

        Counterparts: CompatibilityExecutionReport.adjudication_status and
        the fixed-case server criterion. Runner delivery counts/booleans
        contain no independently evaluated matrix assertions. All readers
        retain that absence; a future adjudicator must supply domain facts
        here before any consumer can publish a positive matrix verdict.
        """
        return {"adjudication_status": "not_assessed", "status": "not_run", "actual": None,
            "assertion_count": 0, "passed_count": 0, "failed_count": 0, "pass_rate": 0,
            "reason": "runner_matrix_not_assessed"}
    def build_dispatch_run(
        self,
        *,
        plan: CompatibilityPlan,
        dispatch_plan: CompatibilityDispatchPlan,
        context: Any,
    ) -> CompatibilityRun:
        selected_case_ids_by_env = {
            task.environment_id: task.case_ids
            for task in dispatch_plan.tasks
        }
        results: list[EnvironmentRunResult] = []
        for environment in plan.environments:
            if environment.environment_id in selected_case_ids_by_env:
                case_ids = selected_case_ids_by_env[environment.environment_id]
                results.append(
                    EnvironmentRunResult(
                        environment_id=environment.environment_id,
                        status="ready_for_runner",
                        case_results=[
                            CaseRunResult(
                                case_id=case_id,
                                environment_id=environment.environment_id,
                                status="pending",
                                summary="等待 Runner 执行并回传结果。",
                            )
                            for case_id in case_ids
                        ],
                    )
                )
                continue
            if environment in dispatch_plan.skipped_environments:
                results.append(
                    EnvironmentRunResult(
                        environment_id=environment.environment_id,
                        status="skipped",
                        skipped=len(plan.cases),
                        case_results=[
                            CaseRunResult(
                                case_id=case.case_id,
                                environment_id=environment.environment_id,
                                status="skipped",
                                failure_type="environment_unavailable",
                                summary=environment.unavailable_reason or "环境 Provider/Runner 尚未接入。",
                            )
                            for case in plan.cases
                        ],
                    )
                )

        return CompatibilityRun(
            session_id=str(getattr(context, "session_id", "") or ""),
            phase="dispatching",
            plan_id=plan.plan_id,
            status="ready_for_runner",
            summary=(
                f"已生成 Runner 调度计划：{len(dispatch_plan.tasks)} 个可执行环境任务，"
                f"{len(dispatch_plan.skipped_environments)} 个环境待接入 Runner/Provider。"
            ),
            environment_results=results,
        )
