from __future__ import annotations

from copy import deepcopy
import hashlib
import json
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


def key_to_cell(key):
    task_id, environment_id, case_id = key
    return {"task_id": task_id, "environment_id": environment_id, "case_id": case_id}


class CompatibilityResultAggregator:
    @staticmethod
    def adjudicate_matrix(*, plan, tasks, api_observations=None, browser_observations=None):
        """Adjudicate only cells backed by independently evaluated native observations.

        Runner delivery flags are deliberately ignored. A cell is assessable
        only when its native assertions are terminal and its execution
        environment is explicitly verified. Missing, duplicate, malformed or
        unverifiable cells keep the matrix unassessed.
        """
        api_rows = api_observations or []
        browser_rows = browser_observations or []
        cells = []
        expected = []
        for task in tasks or []:
            task_id = task.task_id if hasattr(task, "task_id") else task.get("task_id")
            environment_id = task.environment_id if hasattr(task, "environment_id") else task.get("environment_id")
            case_ids = task.case_ids if hasattr(task, "case_ids") else task.get("case_ids", [])
            for case_id in case_ids:
                expected.append((task_id, environment_id, case_id))
        by_key = {}
        for row in [*api_rows, *browser_rows]:
            key = (row.get("task_id"), row.get("environment_id"), row.get("case_id"))
            by_key.setdefault(key, []).append(row)
        if not expected:
            return {**CompatibilityResultAggregator.unassessed_matrix(),
                "cells": [], "reason": "matrix_cells_missing"}
        for key in expected:
            rows = by_key.get(key, [])
            if len(rows) != 1:
                return {**CompatibilityResultAggregator.unassessed_matrix(),
                    "cells": cells, "reason": "matrix_cell_observation_missing_or_duplicated"}
            row = rows[0]
            cells.append({**key_to_cell(key), "status": row.get("status"),
                "assertion_count": row.get("assertion_count", 0),
                "passed_count": row.get("passed_count", 0),
                "failed_count": row.get("failed_count", 0),
                "environment_status": row.get("environment_status"),
                "environment_verified": row.get("environment_verified") is True})
            if row.get("status") not in {"passed", "failed"} or row.get("environment_verified") is not True:
                return {**CompatibilityResultAggregator.unassessed_matrix(),
                    "cells": cells, "reason": "matrix_cell_not_independently_assessed"}
        assertion_count = sum(int(cell["assertion_count"]) for cell in cells)
        passed_count = sum(int(cell["passed_count"]) for cell in cells)
        failed_count = sum(int(cell["failed_count"]) for cell in cells)
        failed = any(cell["status"] == "failed" for cell in cells)
        plan_sha256 = hashlib.sha256(json.dumps(plan.model_dump(mode="json"), sort_keys=True,
            separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
        return {"adjudication_status": "assessed", "status": "failed" if failed else "passed",
            "actual": [deepcopy(cell) for cell in cells], "assertion_count": assertion_count,
            "passed_count": passed_count, "failed_count": failed_count,
            "pass_rate": round(passed_count / assertion_count * 100, 2) if assertion_count else 0,
            "reason": "native_browser_matrix_adjudicated" if not failed else "native_matrix_assertion_failed",
            "cells": cells, "plan_sha256": plan_sha256}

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
