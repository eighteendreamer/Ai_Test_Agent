from __future__ import annotations

from html import escape
import logging

from src.modes.compatibility_testing_mode.contracts import CompatibilityPlan

logger = logging.getLogger(__name__)


class CompatibilityReportBuilder:
    def build_matrix_markdown(self, plan, matrix, *, tasks, selected_case_ids=None, selected_environment_ids=None):
        """Render the same frozen projection; Runner delivery never changes its verdict."""
        from src.application.compatibility.matrix_adjudication import validate_matrix_projection

        domain = validate_matrix_projection(plan, matrix, tasks=tasks,
            selected_case_ids=selected_case_ids, selected_environment_ids=selected_environment_ids)
        def text(value):
            return escape(str(value)).replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`").replace(
                "\r", " ").replace("\n", " ")
        statuses = {"passed": "通过", "failed": "失败", "not_run": "未运行"}
        assessed = domain["adjudication_status"] == "assessed"
        verdict = statuses[domain["status"]] if assessed else "未裁决"
        counts = f'{domain["passed_count"]} / {domain["assertion_count"]}' if assessed else "未裁决"
        rate = f'{domain["pass_rate"]}%' if assessed else "未裁决"
        lines = ["# 兼容矩阵裁决报告", "", f"- 产品：{text(plan.product.name)}",
            f"- 固定计划：{text(plan.plan_id)} / {text(plan.version)}",
            f'- 计划 SHA256：{domain["plan_sha256"]}', f"- 矩阵结论：{verdict}",
            f'- 已选环境：{len(domain["selected_environment_ids"])}',
            f'- 已选用例：{len(domain["selected_case_ids"])}', f'- 要求 cell：{len(domain["cells"])}',
            f"- 断言通过：{counts}", f"- 通过率：{rate}",
            f'- 失败断言：{domain["failed_count"] if assessed else "未裁决"}',
            "", "仅对应冻结选择的矩阵；未执行或环境未核验的要求保留为未裁决。",
            "Runner 交付状态与本矩阵结论分别记录。", "",
            "| 环境 | 用例 | cell 结论 | 环境核验 | 已观测断言 | 原生工具证据 |",
            "| --- | --- | --- | --- | --- | --- |"]
        cases = {case.case_id: case for case in plan.cases}
        environments = {environment.environment_id: environment for environment in plan.environments}
        failures = []
        for cell in domain["cells"]:
            observed, jobs = [], []
            for kind, component in cell["components"].items():
                label = {"api": "API", "browser": "浏览器"}[kind]
                count = component.get("assertion_count", 0)
                observed.append(f'{label} {component.get("passed_count", 0)} / {count}')
                if component.get("tool_job_id"):
                    jobs.append(text(component["tool_job_id"]))
                for check in component.get("checks", []):
                    if check.get("passed") is False:
                        failures.append(f'- {text(cell["environment_id"])} / {text(cell["case_id"])}：'
                            + text(check.get("name") or check.get("description") or label))
            environment = environments[cell["environment_id"]]
            case = cases[cell["case_id"]]
            lines.append(f'| {text(environment.environment_id)} · {text(environment.name)} | '
                f'{text(case.case_id)} · {text(case.name)} | {statuses[cell["status"]]} | '
                f'{"已核验" if cell["environment_verified"] else "未完成核验"} | '
                f'{"；".join(observed) or "未观测"} | {"；".join(jobs) or "无"} |')
        if failures:
            lines.extend(["", "## 已观测失败断言", *failures])
        logger.info("compatibility_matrix_report_built", extra={"plan_id": plan.plan_id,
            "plan_sha256": domain["plan_sha256"], "status": domain["status"],
            "adjudication_status": domain["adjudication_status"], "matrix_cell_count": len(domain["cells"]),
            "assertion_count": domain["assertion_count"], "reason_code": domain["reason"]})
        return "\n".join(lines)

    def build_plan_markdown(self, plan: CompatibilityPlan) -> str:
        available = sum(1 for item in plan.environments if item.availability == "available")
        unavailable = len(plan.environments) - available
        lines = [
            "# 兼容性测试计划",
            "",
            f"- 产品：{plan.product.name}",
            f"- 类型：{plan.product.product_type}",
            f"- 环境数：{len(plan.environments)}（可执行 {available}，待接入 {unavailable}）",
            f"- 用例数：{len(plan.cases)}",
            f"- 风险项：{len(plan.risks)}",
            f"- 预计任务数：{plan.estimated_task_count}",
            f"- 预计耗时：约 {plan.estimated_duration_minutes} 分钟",
            "",
            "## 环境矩阵",
        ]
        for env in plan.environments:
            suffix = "" if env.availability == "available" else f" - {env.unavailable_reason or env.availability}"
            lines.append(f"- [{env.priority}] {env.name} ({env.provider}, {env.availability}){suffix}")
        lines.extend(["", "## 测试用例"])
        for case in plan.cases:
            approval = "，需审批" if case.requires_manual_approval else ""
            lines.append(f"- [{case.priority}] {case.name}（风险：{case.risk_level}{approval}）")
        if plan.risks:
            lines.extend(["", "## 风险与人工接管"])
            for risk in plan.risks:
                lines.append(f"- {risk.action}：{risk.reason} 建议：{risk.suggested_control}")
        return "\n".join(lines)
