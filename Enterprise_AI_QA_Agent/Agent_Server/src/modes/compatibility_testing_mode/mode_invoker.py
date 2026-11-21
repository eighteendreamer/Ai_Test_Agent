from __future__ import annotations

import logging
import re

from src.modes.compatibility_testing_mode.contracts import (
    CompatibilityCase,
    CompatibilityModeCall,
    EnvironmentSpec,
    ProductProfile,
)
from src.schemas.browser_task import BrowserTaskLaunch

logger = logging.getLogger(__name__)


class CompatibilityBrowserEnvironmentError(ValueError):
    pass


class CompatibilityModeInvocationPlanner:
    def plan_calls(
        self,
        *,
        product: ProductProfile,
        environment: EnvironmentSpec,
        cases: list[CompatibilityCase],
    ) -> list[CompatibilityModeCall]:
        legacy_cases = [case for case in cases if case.api_task is None and case.browser_task is None]
        calls = self._legacy_calls(product=product, environment=environment, cases=legacy_cases) if legacy_cases else []
        for case in cases:
            if case.api_task is not None:
                calls.append(CompatibilityModeCall(
                    tool_key="api-test-runner",
                    reason="执行固定兼容用例的原生只读 API 请求与显式断言。",
                    arguments={
                        "worker_action": "execute_task",
                        "task": case.api_task.model_dump(mode="json"),
                        "compatibility_environment": environment.model_dump(),
                        "compatibility_case_ids": [case.case_id],
                    },
                ))
            if case.browser_task is not None:
                calls.append(CompatibilityModeCall(
                    tool_key="browser-control", reason="执行固定兼容浏览器用例并采集原生环境与明确断言。",
                    arguments={"action": "execute_task", "task": case.browser_task.model_dump(mode="json"),
                        "launch": self._browser_launch(environment),
                        "compatibility_environment": environment.model_dump(),
                        "compatibility_case_ids": [case.case_id]},
                ))
        fixed_api_count = sum(case.api_task is not None for case in cases)
        if fixed_api_count:
            logger.info("compatibility_fixed_api_calls_planned", extra={
                "environment_id": environment.environment_id,
                "fixed_api_case_count": fixed_api_count,
                "legacy_case_count": len(legacy_cases),
            })
        return calls

    @staticmethod
    def _browser_launch(environment):
        viewport = None
        if environment.viewport is not None:
            match = re.fullmatch(r"(\d+)[x×](\d+)", environment.viewport.strip().lower())
            if match is None:
                raise CompatibilityBrowserEnvironmentError("Browser viewport requires WIDTHxHEIGHT")
            viewport = {"width": int(match[1]), "height": int(match[2])}
        try:
            return BrowserTaskLaunch(browser=environment.browser.lower() if environment.browser is not None else None,
                viewport=viewport).model_dump(mode="json")
        except ValueError:
            raise CompatibilityBrowserEnvironmentError("Browser launch configuration is invalid") from None

    def _legacy_calls(
        self, *, product: ProductProfile, environment: EnvironmentSpec, cases: list[CompatibilityCase],
    ) -> list[CompatibilityModeCall]:
        calls = [
            CompatibilityModeCall(
                tool_key="smoke-suite-runner",
                reason="每个兼容环境先执行启动/打开/登录基线检查。",
                arguments={
                    "action": "draft_plan",
                    "objective": f"{environment.name} 兼容性基线检查",
                    "target_url": product.entrypoint,
                    "include_ui": product.product_type in {"web", "h5"},
                    "include_api": False,
                    "max_cases": 3,
                    "product": product.model_dump(),
                    "compatibility_environment": environment.model_dump(),
                    "compatibility_case_ids": [case.case_id for case in cases],
                    "external_runner_note": (
                        "非 Web/H5 产品由兼容性 Runner 根据 task.metadata 中的产品、环境和用例信息接管真实执行。"
                        if product.product_type not in {"web", "h5"}
                        else ""
                    ),
                },
            )
        ]
        if product.product_type in {"web", "h5"}:
            calls.append(
                CompatibilityModeCall(
                    tool_key="ui-automation-runner",
                    reason="Web/H5 环境使用 UI 自动化模式执行页面探索、核心流程和证据采集。",
                    arguments={
                        "target_url": product.entrypoint,
                        "objective": self._case_objective(cases),
                        "action": "explore_and_verify",
                        "max_pages": 6,
                        "max_interactions": 20,
                        "same_origin_only": True,
                        "compatibility_environment": environment.model_dump(),
                    },
                )
            )
        if product.product_type in {"web", "h5"} and product.entrypoint:
            calls.append(
                CompatibilityModeCall(
                    tool_key="api-test-runner",
                    reason="如存在 API 文档或接口上下文，执行前置数据准备和后置断言。",
                    arguments={
                        "objective": f"{environment.name} 兼容性测试接口前置/后置校验",
                        "target_url": product.entrypoint,
                        "compatibility_environment": environment.model_dump(),
                        "compatibility_case_ids": [case.case_id for case in cases],
                    },
                )
            )
        return calls

    def _case_objective(self, cases: list[CompatibilityCase]) -> str:
        names = [case.name for case in cases[:6]]
        if not names:
            return "执行兼容性基础 UI 检查"
        return "执行兼容性核心流程：" + "、".join(names)
