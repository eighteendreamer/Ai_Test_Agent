from __future__ import annotations

import logging
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from src.schemas.run_management import (
    ProjectExecutionSummary,
    LeaseRecoveryResponse,
    RegressionBatchPage,
    RegressionContext,
    RegressionFailurePage,
    RegressionFailureStatus,
    RegressionRunCreateRequest,
    RegressionPlanningTaskRequest,
    RunCancelRequest,
    RunClaimRequest,
    RunClaimResponse,
    RunItemApprovalDecisionRequest,
    RunItemCompleteRequest,
    RunItemApprovalPending,
    RunItemExecuteRequest,
    RunItemHeartbeatRequest,
    RunItemCheckpointRequest,
    RunItemLeaseRequest,
    RunPlanRevisionRequest,
    TestCaseResultRecord,
    TestRunCreateRequest,
    TestRunDetail,
    TestRunItemRecord,
    TestRunPlanRevisionRecord,
    TestRunAttemptRecord,
    TestRunPage,
    TestRunStatus,
)
from src.schemas.run_dispatch import RunDispatchAccepted
from src.schemas.agent_task import AgentTaskAccepted
from src.schemas.case_planning_task import CasePlanningTaskRecord
from src.schemas.run_revision_planning import RunRevisionPlanningRequest
from src.core.request_context import correlation_fields
from src.runtime.task_deferred import TaskDeferred


router = APIRouter(tags=["test-runs"])
logger = logging.getLogger(__name__)

@router.post("/runs/{run_id}/dispatch", response_model=RunDispatchAccepted, status_code=202)
async def dispatch_test_run_items(run_id: str, request: Request):
    dispatcher = getattr(request.app.state, "redis_execution_dispatcher", None)
    if dispatcher is None:
        raise HTTPException(status_code=503, detail="Redis execution dispatch is disabled")
    try:
        return await dispatcher.dispatch(run_id)
    except (KeyError, ValueError, RuntimeError) as exc:
        raise _http_error(exc) from exc


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, RuntimeError):
        return HTTPException(status_code=503, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


@router.post(
    "/suites/{suite_id}/runs",
    response_model=TestRunDetail,
    status_code=status.HTTP_201_CREATED,
)
async def create_test_run(
    suite_id: str,
    payload: TestRunCreateRequest,
    request: Request,
):
    try:
        return await request.app.state.test_run_service.create_run(suite_id, payload)
    except (KeyError, ValueError, RuntimeError) as exc:
        raise _http_error(exc) from exc


@router.get("/projects/{project_id}/execution-summary", response_model=ProjectExecutionSummary)
async def get_project_execution_summary(project_id: str, request: Request):
    try:
        return await request.app.state.test_run_service.execution_summary(project_id)
    except KeyError as exc:
        raise _http_error(exc) from exc


@router.get("/projects/{project_id}/runs", response_model=TestRunPage)
async def list_test_runs(
    project_id: str,
    request: Request,
    run_status: TestRunStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    try:
        return await request.app.state.test_run_service.list(
            project_id,
            status=run_status,
            limit=limit,
            offset=offset,
        )
    except KeyError as exc:
        raise _http_error(exc) from exc


@router.get(
    "/projects/{project_id}/regression-failures",
    response_model=RegressionFailurePage,
)
async def list_project_regression_failures(
    project_id: str,
    request: Request,
    failure_status: RegressionFailureStatus | None = Query(default=None),
    mode_key: str | None = Query(default=None, max_length=80),
    cursor: str | None = Query(default=None, max_length=1000),
    limit: int = Query(default=50, ge=1, le=200),
):
    try:
        return await request.app.state.test_run_service.list_regression_failures(
            project_id,
            failure_status=failure_status,
            mode_key=mode_key,
            cursor=cursor,
            limit=limit,
        )
    except (KeyError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.get(
    "/test-results/{result_id}/regression-context",
    response_model=RegressionContext,
)
async def get_test_result_regression_context(result_id: str, request: Request):
    try:
        return await request.app.state.test_run_service.get_regression_context(
            result_id
        )
    except (KeyError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.get(
    "/test-results/{result_id}/regression-batches",
    response_model=RegressionBatchPage,
)
async def list_test_result_regression_batches(
    result_id: str,
    request: Request,
    cursor: str | None = Query(default=None, max_length=1000),
    limit: int = Query(default=50, ge=1, le=200),
):
    try:
        return await request.app.state.test_run_service.list_regression_batches(
            result_id,
            cursor=cursor,
            limit=limit,
        )
    except (KeyError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.get("/runs/{run_id}", response_model=TestRunDetail)
async def get_test_run(run_id: str, request: Request):
    try:
        return await request.app.state.test_run_service.get(run_id)
    except KeyError as exc:
        raise _http_error(exc) from exc


@router.post("/projects/{project_id}/runs/{run_id}/plan-revisions",
             response_model=TestRunPlanRevisionRecord)
async def revise_test_run_plan(project_id: str, run_id: str,
                               payload: RunPlanRevisionRequest, request: Request):
    service = getattr(request.app.state, "case_plan_run_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="用例计划修订服务未启用")
    try:
        return await service.revise(project_id, run_id, payload)
    except (KeyError, ValueError, RuntimeError) as exc:
        raise _http_error(exc) from exc


@router.get("/projects/{project_id}/runs/{run_id}/plan-revisions",
            response_model=list[TestRunPlanRevisionRecord])
async def list_test_run_plan_revisions(project_id: str, run_id: str, request: Request):
    service = getattr(request.app.state, "case_plan_run_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="用例计划修订服务未启用")
    try:
        return await service.list_revisions(project_id, run_id)
    except (KeyError, ValueError, RuntimeError) as exc:
        raise _http_error(exc) from exc


@router.post("/projects/{project_id}/runs/{run_id}/revision-planning-tasks",
             response_model=CasePlanningTaskRecord, status_code=202)
async def submit_run_revision_planning(project_id: str, run_id: str,
                                       payload: RunRevisionPlanningRequest, request: Request):
    service = getattr(request.app.state, "run_revision_planning_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="运行重规划服务未启用")
    try:
        return await service.submit(project_id, run_id, payload)
    except (KeyError, ValueError) as exc:
        raise _http_error(exc) from exc
    except Exception as exc:
        logger.error("run_revision_planning_unavailable", extra={"project_id": project_id,
            "run_id": run_id, "error_type": type(exc).__name__})
        raise HTTPException(status_code=503,
            detail="重规划提交尚不能确认，请按原请求编号查询或重试") from None


@router.post("/runs/{run_id}/claim", response_model=RunClaimResponse)
async def claim_test_run_items(
    run_id: str,
    payload: RunClaimRequest,
    request: Request,
):
    try:
        return await request.app.state.test_run_service.claim(run_id, payload)
    except (KeyError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.post("/run-items/{item_id}/start", response_model=TestRunItemRecord)
async def start_test_run_item(
    item_id: str,
    payload: RunItemLeaseRequest,
    request: Request,
):
    try:
        return await request.app.state.test_run_service.start_item(item_id, payload)
    except (KeyError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.post("/run-items/{item_id}/heartbeat", response_model=TestRunItemRecord)
async def heartbeat_test_run_item(
    item_id: str,
    payload: RunItemHeartbeatRequest,
    request: Request,
):
    try:
        return await request.app.state.test_run_service.heartbeat_item(item_id, payload)
    except (KeyError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.post("/run-items/{item_id}/complete", response_model=TestCaseResultRecord)
async def complete_test_run_item(
    item_id: str,
    payload: RunItemCompleteRequest,
    request: Request,
):
    try:
        return await request.app.state.test_run_service.complete_item(item_id, payload)
    except (KeyError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.post("/run-items/{item_id}/checkpoint", response_model=TestRunAttemptRecord)
async def save_test_run_item_checkpoint(
    item_id: str,
    payload: RunItemCheckpointRequest,
    request: Request,
):
    try:
        return await request.app.state.test_run_service.save_checkpoint(item_id, payload)
    except (KeyError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.post(
    "/run-items/{item_id}/execute",
    response_model=RunItemApprovalPending | TestCaseResultRecord | AgentTaskAccepted,
    responses={202: {"model": AgentTaskAccepted}},
)
async def execute_test_run_item(
    item_id: str,
    payload: RunItemExecuteRequest,
    request: Request,
):
    try:
        result = await request.app.state.test_run_execution_service.execute_item(
            item_id,
            payload,
        )
        if isinstance(result, AgentTaskAccepted):
            logger.info("test_run_item_initial_admission_accepted", extra={"run_item_id": item_id, "task_id": result.task.id})
            return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=result.model_dump(mode="json"))
        return result
    except TaskDeferred as exc:
        logger.warning("test_run_item_initial_admission_deferred", extra={"run_item_id": item_id, "defer_reason": str(exc)})
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except (KeyError, ValueError, RuntimeError) as exc:
        raise _http_error(exc) from exc


@router.post("/run-items/{item_id}/approval",
    response_model=RunItemApprovalPending | TestCaseResultRecord | AgentTaskAccepted,
    responses={202: {"model": AgentTaskAccepted}})
async def resolve_test_run_item_approval(
    item_id: str,
    payload: RunItemApprovalDecisionRequest,
    request: Request,
):
    try:
        result = await request.app.state.test_run_execution_service.resolve_item_approval(
            item_id,
            payload,
        )
        if isinstance(result, AgentTaskAccepted):
            logger.info("test_run_item_approval_decision_accepted", extra={
                "run_item_id": item_id, "approval_id": payload.approval_id, "task_id": result.task.id})
            return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=result.model_dump(mode="json"))
        return result
    except TaskDeferred as exc:
        logger.warning("test_run_item_approval_admission_deferred", extra={
            "run_item_id": item_id, "approval_id": payload.approval_id, "defer_reason": str(exc)})
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except (KeyError, ValueError, RuntimeError) as exc:
        raise _http_error(exc) from exc


@router.post("/runs/{run_id}/recover-expired", response_model=LeaseRecoveryResponse)
async def recover_expired_test_run_leases(run_id: str, request: Request):
    try:
        return await request.app.state.test_run_service.recover_expired(run_id)
    except KeyError as exc:
        raise _http_error(exc) from exc


@router.post(
    "/runs/{run_id}/regression",
    response_model=TestRunDetail,
    status_code=status.HTTP_201_CREATED,
)
async def create_regression_test_run(
    run_id: str,
    payload: RegressionRunCreateRequest,
    request: Request,
):
    try:
        return await request.app.state.test_run_service.create_regression(run_id, payload)
    except (KeyError, ValueError, RuntimeError) as exc:
        raise _http_error(exc) from exc


@router.post("/runs/{run_id}/regression-planning-tasks", response_model=CasePlanningTaskRecord, status_code=202)
async def submit_regression_planning(run_id: str, payload: RegressionPlanningTaskRequest, request: Request):
    try:
        return await request.app.state.test_run_service.submit_regression_planning(run_id, payload)
    except KeyError as exc:
        raise _http_error(exc) from exc
    except ValueError as exc:
        logger.warning("regression_planning_rejected", extra={"parent_run_id": run_id})
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except Exception as exc:
        logger.error("regression_planning_unavailable", extra={"parent_run_id": run_id,
            "error_type": type(exc).__name__})
        raise HTTPException(status_code=503,
            detail="回归规划提交结果尚不能确认，请按原请求身份查询或重试") from None


@router.post("/runs/{run_id}/cancel", response_model=TestRunDetail)
async def cancel_test_run(
    run_id: str,
    payload: RunCancelRequest,
    request: Request,
):
    try:
        return await request.app.state.test_run_service.cancel(run_id, payload.reason)
    except (KeyError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.post("/runs/{run_id}/reconcile-resources", response_model=TestRunDetail)
async def reconcile_cancelled_run_resources(run_id: str, request: Request):
    try:
        return await request.app.state.test_run_service.reconcile_cancelled_resources(run_id)
    except (KeyError, ValueError, RuntimeError) as exc:
        raise _http_error(exc) from exc
