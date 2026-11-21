"""One deterministic matrix projection over the frozen selection and native reads."""
from copy import deepcopy
import logging

from src.application.runtime.case_action_binding import _digest
from src.application.compatibility.browser_environment import evaluate_browser_environment
from src.application.testing.browser_task_checks import evaluate_browser_task_checks
from src.modes.compatibility_testing_mode.fixed_plan import _selected_ids
from src.schemas.browser_environment import BrowserEnvironmentObservation


PROTOCOL = "compatibility-matrix-adjudication-v1"
logger = logging.getLogger(__name__)


def matrix_selection(plan, *, selected_case_ids=None, selected_environment_ids=None):
    return {
        "selected_case_ids": _selected_ids(selected_case_ids, [case.case_id for case in plan.cases]),
        "selected_environment_ids": _selected_ids(selected_environment_ids,
            [environment.environment_id for environment in plan.environments]),
    }


def _terminal_browser_row(case, environment, row):
    """Recheck the original comparator and native environment projection, not counts."""
    expected_count = len(case.browser_task.assertions)
    if (row.get("scope") != "compatibility_native_browser_assertions_only"
        or row.get("execution_authority") is not False
        or any(not isinstance(row.get(key), str) or not row[key] for key in
            ("tool_job_id", "execution_id", "artifact_id"))
        or any(type(row.get(key)) is not int for key in ("assertion_count", "passed_count", "failed_count"))
        or row["assertion_count"] != expected_count
        or not isinstance(row.get("checks"), list) or len(row["checks"]) != expected_count
        or any(not isinstance(check, dict) or "actual" not in check for check in row["checks"])):
        raise ValueError("Matrix browser observation lacks complete native assertion material")
    observations = [{"index": index, "actual": check["actual"]} for index, check in enumerate(row["checks"])]
    result = evaluate_browser_task_checks(case.browser_task, observations)
    if _digest({key: row.get(key) for key in result}) != _digest(result):
        raise ValueError("Matrix browser assertion projection differs from its fixed criteria")
    raw = row.get("browser_environment")
    native = BrowserEnvironmentObservation.model_validate(raw)
    if (native.allocation is None or native.execution_authority is not False
        or raw.get("execution_authority") is not False
        or any(raw.get(key) != getattr(native, key) for key in ("implementation_version", "scope", "acquisition"))):
        raise ValueError("Matrix browser observation lacks original native allocation")
    result = evaluate_browser_environment(environment, native)
    if _digest({key: row.get(key) for key in result}) != _digest(result):
        raise ValueError("Matrix browser environment projection differs from its fixed requirements")


def adjudicate_matrix(*, plan, tasks, api_observations=(), browser_observations=(),
    selected_case_ids=None, selected_environment_ids=None):
    """The plan selection defines required cells, including unavailable environments.

    Only independent native readers supply observations. A typed case containing
    both API and browser requirements needs both components. Queue omissions and
    Runner delivery flags never redefine the matrix.
    """
    selection = matrix_selection(plan, selected_case_ids=selected_case_ids,
        selected_environment_ids=selected_environment_ids)
    cases = [case for case in plan.cases if case.case_id in selection["selected_case_ids"]]
    environments = [env for env in plan.environments if env.environment_id in selection["selected_environment_ids"]]
    expected = {(env.environment_id, case.case_id) for env in environments for case in cases}
    by_cell, task_ids = {}, set()
    for task in tasks:
        if task.task_id in task_ids or len(task.case_ids) != len(set(task.case_ids)):
            raise ValueError("Matrix task identities are duplicated")
        task_ids.add(task.task_id)
        for case_id in task.case_ids:
            key = task.environment_id, case_id
            if key not in expected or key in by_cell:
                raise ValueError("Matrix task cells differ from the frozen selection")
            by_cell[key] = task.task_id
    by_kind = {}
    for kind, rows in (("api", api_observations), ("browser", browser_observations)):
        for row in rows:
            key = row.get("environment_id"), row.get("case_id")
            identity = (*key, kind)
            if (key not in expected or identity in by_kind
                or row.get("task_id") != by_cell.get(key)):
                raise ValueError("Matrix observations differ from their original selected cells")
            by_kind[identity] = row
    cells, complete = [], bool(expected)
    for environment in environments:
        for case in cases:
            key = environment.environment_id, case.case_id
            components = {kind: deepcopy(by_kind[(*key, kind)]) for kind in ("api", "browser")
                if (*key, kind) in by_kind}
            required = [kind for kind, definition in (("api", case.api_task), ("browser", case.browser_task))
                if definition is not None]
            status = "not_run"
            verified = bool(required) and set(components) == set(required) and key in by_cell
            for kind, row in components.items():
                if kind not in required:
                    raise ValueError("Matrix contains a component absent from its fixed case")
                if row.get("status") not in {"passed", "failed"} or row.get("environment_verified") is not True:
                    verified = False
                    continue
                if kind == "browser":
                    _terminal_browser_row(case, environment, row)
                else:
                    # The existing API reader explicitly proves no Runner
                    # environment. It cannot acquire one through a summary.
                    raise ValueError("Matrix API observation cannot claim a native browser environment")
            if verified:
                status = "failed" if any(row["status"] == "failed" for row in components.values()) else "passed"
            complete = complete and verified
            cells.append({"task_id": by_cell.get(key), "environment_id": key[0], "case_id": key[1],
                "status": status, "environment_verified": verified, "components": components})
    base = {"protocol": PROTOCOL, "plan_sha256": _digest(plan.model_dump(mode="json")),
        **selection, "cells": cells}
    if not complete:
        result = {**base, "adjudication_status": "not_assessed", "status": "not_run", "actual": None,
            "assertion_count": 0, "passed_count": 0, "failed_count": 0, "pass_rate": 0,
            "reason": "runner_matrix_not_assessed"}
    else:
        rows = [row for cell in cells for row in cell["components"].values()]
        total = sum(row["assertion_count"] for row in rows)
        passed = sum(row["passed_count"] for row in rows)
        failed = sum(row["failed_count"] for row in rows)
        result = {**base, "adjudication_status": "assessed", "status": "failed" if failed else "passed",
            "actual": deepcopy(cells), "assertion_count": total, "passed_count": passed, "failed_count": failed,
            "pass_rate": round(passed / total * 100, 2),
            "reason": "native_matrix_assertion_failed" if failed else "native_browser_matrix_adjudicated"}
    logger.info("compatibility_matrix_adjudicated", extra={"plan_id": plan.plan_id,
        "plan_sha256": base["plan_sha256"], "selected_case_count": len(cases),
        "selected_environment_count": len(environments), "matrix_cell_count": len(cells),
        "adjudication_status": result["adjudication_status"], "status": result["status"],
        "reason_code": result["reason"], "assertion_count": result["assertion_count"]})
    return result


def validate_matrix_projection(plan, value, *, selected_case_ids=None, selected_environment_ids=None, tasks=None):
    """Read the complete projection, including its explicitly unexecuted cells."""
    from src.modes.compatibility_testing_mode.contracts import CompatibilityRunnerTask, RunnerSelector

    if not isinstance(value, dict) or value.get("protocol") != PROTOCOL:
        raise ValueError("Matrix adjudication format is unavailable")
    try:
        task_cells, rows = {}, {"api": [], "browser": []}
        for cell in value["cells"]:
            task_id = cell["task_id"]
            if task_id is None and cell["components"] == {} and cell["status"] == "not_run" and cell["environment_verified"] is False:
                continue
            if not isinstance(task_id, str) or not task_id:
                raise ValueError("Matrix observed cell has no original task")
            row = task_cells.setdefault(task_id, {"environment_id": cell["environment_id"], "case_ids": []})
            if row["environment_id"] != cell["environment_id"]:
                raise ValueError("Matrix task spans different environments")
            row["case_ids"].append(cell["case_id"])
            for kind, component in cell["components"].items():
                rows[kind].append(component)
        if tasks is None:
            tasks = [CompatibilityRunnerTask(task_id=key, **row, runner_selector=RunnerSelector(provider="local_browser"))
                for key, row in task_cells.items()]
        projected = adjudicate_matrix(plan=plan, tasks=tasks, api_observations=rows["api"],
            browser_observations=rows["browser"], selected_case_ids=selected_case_ids,
            selected_environment_ids=selected_environment_ids)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Matrix adjudication lacks complete original cell material") from exc
    if _digest(projected) != _digest(value):
        raise ValueError("Matrix adjudication differs from its frozen requirements and native material")
    return deepcopy(projected)


def validate_assessed_matrix(plan, value, *, selected_case_ids=None, selected_environment_ids=None, tasks=None):
    """Stored positive/negative criteria still require a complete assessed matrix."""
    projected = validate_matrix_projection(plan, value, selected_case_ids=selected_case_ids,
        selected_environment_ids=selected_environment_ids, tasks=tasks)
    if projected["adjudication_status"] != "assessed":
        raise ValueError("Matrix adjudication differs from its frozen requirements and native material")
    return projected
