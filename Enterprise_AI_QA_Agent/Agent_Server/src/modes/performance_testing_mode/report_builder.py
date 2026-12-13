"""Performance report builder.

Constructs PerfReport from parsed metrics: SLA judgment, error classification,
engine threshold crosscheck, load-side observations, and markdown/HTML output.
"""
from __future__ import annotations

import uuid
import logging
import json
from html import escape
from typing import Any
from src.application.performance.request_validation import request_validation
from src.application.performance.ai_stream_sla import AIStreamSLA, AI_STREAM_SLA_THRESHOLDS

from src.modes.performance_testing_mode.contracts import (
    RUN_INTENT_PROBE,
    RUN_INTENT_REGRESSION,
    VERDICT_BASELINE,
    VERDICT_FAIL,
    VERDICT_INCONCLUSIVE,
    VERDICT_PASS,
    Verdict,
)
from src.modes.performance_testing_mode.plan_state import (
    BaselineComparison,
    EngineThresholdCrosscheck,
    ErrorBreakdown,
    PerfMetrics,
    PerfPlan,
    PerfReport,
    PerfRun,
    SLAConfig,
    SLAResult,
    SLAViolation,
)
from src.modes.performance_testing_mode.result_parser import ParsedMetrics

logger = logging.getLogger(__name__)

class PerfReportBuilder:
    """Builds a complete PerfReport from parsed metrics and plan context."""

    def build(
        self,
        parsed: ParsedMetrics,
        plan: PerfPlan,
        run: PerfRun,
        baseline_metrics: PerfMetrics | None = None,
    ) -> PerfReport:
        report = PerfReport(
            report_id=f"rpt-{uuid.uuid4().hex[:8]}",
            run_id=run.run_id,
            run_intent=plan.run_intent,
            metrics=parsed.metrics,
            execution_status=run.status,
            engine_exit_code=run.exit_code,
            evidence_status=run.evidence.get("status"),
            evidence_warning=str(run.evidence.get("error") or ", ".join(run.evidence.get("missing_artifacts", []))),
            request_validation=request_validation(parsed.raw, plan),
        )

        report.error_breakdown = self._classify_errors(parsed, run)
        report.sla_result = self._judge_sla(parsed.metrics, plan.sla, plan.run_intent)
        report.engine_threshold_crosscheck = self._crosscheck_thresholds(
            run.engine_thresholds, report.sla_result
        )

        if baseline_metrics and plan.run_intent == RUN_INTENT_REGRESSION:
            report.baseline_comparison = self._compare_baseline(
                parsed.metrics, baseline_metrics
            )

        report.load_side_observations = self._observe(parsed, plan)
        return self._finish(report)

    def build_ai_stream_load(self, parsed: ParsedMetrics, *, run_id: str) -> PerfReport:
        """Report the original SDK measurement without inventing an HTTP engine/SLA."""
        load = parsed.metrics.ai_stream_load
        if load is None:
            raise ValueError("AI stage report requires its original load measurement")
        report = PerfReport(report_id=f"rpt-{uuid.uuid4().hex[:8]}", run_id=run_id,
            run_intent=RUN_INTENT_REGRESSION if load.get("sla") is not None else RUN_INTENT_PROBE,
            metrics=parsed.metrics, execution_status=load["status"],
            request_validation={"status": "not_requested"})
        report.sla_result = (self._judge_ai_stream_sla(load) if load.get("sla") is not None
            else self._judge_sla(parsed.metrics, SLAConfig(), RUN_INTENT_PROBE))
        report.engine_threshold_crosscheck = self._crosscheck_thresholds({}, report.sla_result)
        return self._finish(report)

    def _judge_ai_stream_sla(self, load) -> SLAResult:
        sla = AIStreamSLA.model_validate(load["sla"])
        missing, violations = [], []
        def judge(summary, prefix, minimum):
            sufficient = summary["measured_complete_count"] >= minimum
            if not sufficient:
                missing.append(prefix + "measured_complete_count")
            if summary["status"] != "complete":
                missing.append(prefix + "measurements")
            for name, metric, quantile, direction, _ in AI_STREAM_SLA_THRESHOLDS:
                threshold = getattr(sla, name)
                if threshold is None:
                    continue
                actual = summary[metric][quantile] if quantile is not None else summary[metric]
                key = prefix + metric + ("." + quantile if quantile is not None else "")
                # A measured tool-only response contributes tokens and total
                # time but no TTFT. P95 and P99 share one observation count.
                if sufficient and quantile is not None and actual is not None and summary[metric]["count"] < minimum:
                    count_key = prefix + metric + ".count"
                    if count_key not in missing:
                        missing.append(count_key)
                if actual is None:
                    missing.append(key)
                elif (actual < threshold if direction == "lower" else actual > threshold):
                    violations.append(SLAViolation(metric=key, actual=actual, threshold=threshold))
        for index, stage in enumerate(load["stages"]):
            judge(stage["ai_stream"], f"ai_stream.stages.{index}.", sla.min_samples_per_stage)
            if sla.window_seconds is not None:
                if "windows" not in stage:
                    missing.append(f"ai_stream.stages.{index}.windows")
                for window in stage.get("windows", []):
                    judge(window["ai_stream"], f"ai_stream.stages.{index}.windows.{window['index']}.", sla.min_samples_per_window)
        if load["status"] != "completed" or load["unattempted_sample_count"] and load.get("schema_version") not in {3, 4}:
            missing.append("ai_stream.unattempted_or_stopped_work")
        result = SLAResult(scope="ai_stream_stages", passed=False if violations else None if missing else True,
            violations=violations, missing_metrics=missing)
        logger.info("performance_ai_stream_sla_judged", extra={"operation_id": load["workload_id"],
            "event_count": len(load["stages"]), "recovery_reason": "criteria_violated" if violations
                else "measurements_missing" if missing else "criteria_satisfied"})
        return result

    def _finish(self, report: PerfReport) -> PerfReport:
        report.verdict = self._decide_verdict(report)
        logger.info("performance_report_judged", extra={"run_id": report.run_id,
            "verdict": report.verdict, "request_validation_status": report.request_validation.get("status"),
            "failed_checks": report.request_validation.get("failed_checks", []),
            "missing_checks": report.request_validation.get("missing_checks", []),
            "engine_exit_code": report.engine_exit_code, "evidence_status": report.evidence_status})
        report.report_markdown = self._render_markdown(report)
        report.report_html = self._render_html(report)

        return report

    def output(self, report: PerfReport, *, project_id=None, metrics_persistence=None) -> dict[str, Any]:
        """One persisted output/artifact projection for HTTP and SDK reports."""
        persistence = dict(metrics_persistence or {"status": "not_configured", "retryable": False})
        payload = {"run_id": report.run_id, "project_id": project_id, "run_intent": report.run_intent,
            "verdict": report.verdict, "metrics": report.metrics.model_dump(), "sla_result": report.sla_result.model_dump(),
            "execution_status": report.execution_status, "engine_exit_code": report.engine_exit_code,
            "evidence_status": report.evidence_status, "request_validation": report.request_validation,
            "metrics_persistence": persistence, "engine_threshold_crosscheck": report.engine_threshold_crosscheck.model_dump(),
            "baseline_comparison": report.baseline_comparison.model_dump() if report.baseline_comparison else None}
        return {**payload, "error_breakdown": report.error_breakdown.model_dump(),
            "load_side_observations": report.load_side_observations, "evidence_warning": report.evidence_warning,
            "report_markdown": report.report_markdown, "report_html": report.report_html,
            "artifacts": [{"type": "performance_report_markdown", "label": "Performance report (Markdown)",
                "content": report.report_markdown}, {"type": "performance_report_html", "label": "Performance report (HTML)",
                "content": report.report_html}, {"type": "performance_metrics_json", "label": "Performance metrics and SLA (JSON)",
                "content": json.dumps(payload, ensure_ascii=False, indent=2, default=str)}]}

    def _classify_errors(self, parsed: ParsedMetrics, run: PerfRun) -> ErrorBreakdown:
        raw_data = parsed.raw
        if not raw_data:
            return ErrorBreakdown()

        metrics = raw_data.get("metrics", {})
        status_codes = self._extract_status_codes(raw_data)

        protocol_errors = sum(
            count for code, count in status_codes.items()
            if code.startswith("5") or code in ("0", "timeout")
        )
        throttle_errors = sum(
            count for code, count in status_codes.items()
            if code in ("429", "503")
        )
        application_errors = sum(
            count for code, count in status_codes.items()
            if code.startswith("4") and code not in ("429",)
        )

        return ErrorBreakdown(
            protocol_errors=protocol_errors,
            application_errors=application_errors,
            expected_throttle=throttle_errors,
        )

    def _judge_sla(
        self, metrics: PerfMetrics, sla: SLAConfig, intent: str
    ) -> SLAResult:
        violations: list[SLAViolation] = []
        missing = ["samples"] if metrics.samples is None or metrics.samples <= 0 else []
        if intent != RUN_INTENT_PROBE:
            for name, threshold in (
                ("p95_ms", sla.p95_ms), ("p99_ms", sla.p99_ms),
                ("error_rate", sla.error_rate), ("throughput_tps", sla.min_tps),
            ):
                if threshold is None:
                    continue
                actual = getattr(metrics, name)
                if actual is None:
                    missing.append(name)
                elif (actual < threshold if name == "throughput_tps" else actual > threshold):
                    violations.append(SLAViolation(metric=name, actual=actual, threshold=threshold))
        return SLAResult(
            passed=False if violations else (None if missing else True),
            violations=violations, missing_metrics=missing,
        )

    def _crosscheck_thresholds(
        self, engine_thresholds: dict[str, Any], sla_result: SLAResult
    ) -> EngineThresholdCrosscheck:
        if not engine_thresholds:
            return EngineThresholdCrosscheck(agree=True, detail="引擎未输出 thresholds")

        if sla_result.passed is None:
            return EngineThresholdCrosscheck(agree=False, detail="缺少测量，无法与引擎判定交叉验证")

        engine_passed = all(
            v.get("ok", True) if isinstance(v, dict) else True
            for v in engine_thresholds.values()
        )
        sla_passed = sla_result.passed

        if engine_passed == sla_passed:
            return EngineThresholdCrosscheck(agree=True, detail="引擎判定与 SLA 判定一致")

        return EngineThresholdCrosscheck(
            agree=False,
            detail=(
                f"引擎判定={'通过' if engine_passed else '未通过'}，"
                f"SLA 判定={'通过' if sla_passed else '未通过'}，存在分歧需人工确认"
            ),
        )

    def _compare_baseline(
        self, current: PerfMetrics, baseline: PerfMetrics
    ) -> BaselineComparison:
        if baseline.p95_ms is None or baseline.p95_ms <= 0 or current.p95_ms is None:
            return BaselineComparison()

        delta_pct = ((current.p95_ms - baseline.p95_ms) / baseline.p95_ms) * 100
        regressed = delta_pct > 10.0

        return BaselineComparison(p95_delta_pct=round(delta_pct, 2), regressed=regressed)

    def _observe(self, parsed: ParsedMetrics, plan: PerfPlan) -> list[str]:
        observations: list[str] = []
        m = parsed.metrics

        if m.error_rate is not None and m.error_rate > 0.1:
            observations.append(f"错误率较高 ({m.error_rate*100:.1f}%)，建议检查服务端日志")

        if m.p99_ms is not None and m.p95_ms is not None and m.p99_ms > 0 and m.p95_ms > 0:
            tail_ratio = m.p99_ms / m.p95_ms
            if tail_ratio > 3.0:
                observations.append(
                    f"长尾效应明显 (P99/P95={tail_ratio:.1f}x)，可能存在 GC 或锁竞争"
                )

        if m.max_ms is not None and m.p99_ms is not None and m.max_ms > m.p99_ms * 5 and m.max_ms > 5000:
            observations.append(
                f"极端异常值 (max={m.max_ms:.0f}ms >> P99={m.p99_ms:.0f}ms)，"
                "建议排查超时/重试"
            )

        if parsed.inflection_point:
            observations.append(
                f"检测到拐点约在 {parsed.inflection_point:.0f} rps/VU 处，"
                "超过此负载后延迟急剧上升"
            )

        if m.throughput_tps is not None and m.throughput_tps > 0 and plan.workload.target_rate_rps:
            achieved_ratio = m.throughput_tps / plan.workload.target_rate_rps
            if achieved_ratio < 0.8:
                observations.append(
                    f"实际吞吐 ({m.throughput_tps:.0f} tps) 未达目标 "
                    f"({plan.workload.target_rate_rps} rps) 的 80%，系统可能已饱和"
                )

        return observations

    def _decide_verdict(self, report: PerfReport) -> Verdict:
        if report.request_validation.get("status") == "failed":
            return VERDICT_FAIL
        if report.sla_result.passed is False:
            return VERDICT_FAIL
        if report.baseline_comparison and report.baseline_comparison.regressed:
            return VERDICT_FAIL
        if report.sla_result.passed is None:
            return VERDICT_INCONCLUSIVE
        if report.request_validation.get("status") == "missing":
            return VERDICT_INCONCLUSIVE
        if (report.execution_status != "completed" or report.engine_exit_code not in {0, None}
                or report.evidence_status not in {None, "saved"}):
            return VERDICT_INCONCLUSIVE
        if report.metrics.ai_stream is not None:
            # HTTP SLA cannot grant an AI regression pass. The SDK builder
            # separately judges the frozen criteria against original stages.
            if (report.metrics.ai_stream["status"] != "complete" or report.run_intent != RUN_INTENT_PROBE
                    and report.sla_result.scope != "ai_stream_stages"):
                return VERDICT_INCONCLUSIVE
        if report.run_intent == RUN_INTENT_PROBE:
            return VERDICT_BASELINE

        if report.baseline_comparison and report.baseline_comparison.p95_delta_pct is None:
            return VERDICT_INCONCLUSIVE

        if not report.engine_threshold_crosscheck.agree:
            return VERDICT_INCONCLUSIVE
        return VERDICT_PASS

    @staticmethod
    def _measurement(value: float | int | None, suffix: str = "", precision: int = 1, scale: float = 1) -> str:
        return "未采集" if value is None else f"{value * scale:.{precision}f}{suffix}"

    def _render_markdown(self, report: PerfReport) -> str:
        lines: list[str] = []
        m = report.metrics

        lines.append(f"# 性能测试报告 ({report.report_id})")
        lines.append("")
        lines.append(f"**运行 ID**: {report.run_id}")
        lines.append(f"**意图**: {report.run_intent}")
        lines.append(f"**结论**: {report.verdict}")
        lines.append(f"**负载状态**: {report.execution_status}" if report.metrics.ai_stream_load is not None else
            f"**引擎状态**: {report.execution_status}；退出码: {report.engine_exit_code}")
        if report.evidence_status:
            lines.append(f"**原件状态**: {report.evidence_status}")
        if report.evidence_warning:
            lines.append(f"**证据缺口**: {report.evidence_warning}")
        if report.request_validation.get("status") not in {None, "not_requested"}:
            lines.append(f"**响应核验**: {report.request_validation['status']}")
            for key in ("failed_checks", "missing_checks"):
                if report.request_validation.get(key):
                    lines.append(f"- {key}: " + ", ".join(report.request_validation[key]))
            for target in report.request_validation.get("skipped_targets", []):
                lines.append(f"- 依赖缺失，跳过 {target['name']}：{target['iterations']} 轮；来源关联 {target['blocked_by']}")
            for correlation in report.request_validation.get("correlations", []):
                if "value_types" in correlation:
                    usage = f"header可用：{correlation['header_eligibility']['passed']}" if "header_eligibility" in correlation else "仅提取"
                    lines.append(f"- 关联 {correlation['name']} 类型：{correlation['value_types']}；{usage}")
        lines.append("")

        lines.append("## 核心指标")
        lines.append("")
        lines.append("| 指标 | 值 |")
        lines.append("|------|-----|")
        lines.append(f"| 样本数 | {self._measurement(m.samples, precision=0)} |")
        lines.append(f"| 吞吐量 | {self._measurement(m.throughput_tps, ' tps')} |")
        lines.append(f"| 平均延迟 | {self._measurement(m.avg_ms, ' ms')} |")
        lines.append(f"| P50 | {self._measurement(m.p50_ms, ' ms')} |")
        lines.append(f"| P90 | {self._measurement(m.p90_ms, ' ms')} |")
        lines.append(f"| P95 | {self._measurement(m.p95_ms, ' ms')} |")
        lines.append(f"| P99 | {self._measurement(m.p99_ms, ' ms')} |")
        lines.append(f"| 错误率 | {self._measurement(m.error_rate, '%', 2, 100)} |")
        lines.append("")
        if m.stages:
            lines.extend(["## 逐级负载阶段", "",
                "阶段归属按 JMeter 场景准入阶段 ID 确定；吞吐按计划阶段时长计算；分位数采用最近秩法。", "",
                "| 阶段 | VU 变化 | 时长 | 样本数 | 吞吐量 | 错误率 | P50 | P95 | P99 |",
                "|------|--------|------|--------|--------|--------|-----|-----|-----|"])
            for stage in m.stages:
                lines.append(
                    f"| {stage.stage_index + 1} | {stage.from_target}→{stage.target} | "
                    f"{self._measurement(stage.duration_seconds, ' s', 3)} | "
                    f"{self._measurement(stage.samples, precision=0)} | "
                    f"{self._measurement(stage.throughput_tps, ' tps')} | "
                    f"{self._measurement(stage.error_rate, '%', 2, 100)} | "
                    f"{self._measurement(stage.p50_ms, ' ms')} | "
                    f"{self._measurement(stage.p95_ms, ' ms')} | "
                    f"{self._measurement(stage.p99_ms, ' ms')} |"
                )
            lines.append("")
        if m.ai_stream is not None:
            lines.append("## AI 流式观测")
            lines.append("")
            lines.extend(f"- {label}: {value}" for label, value in self._ai_stream_rows(m.ai_stream,
                m.ai_stream_load.get("sla") if m.ai_stream_load is not None else None))
            lines.append("")

        if m.ai_stream_load is not None:
            load = m.ai_stream_load
            lines.extend(["## AI 逐级负载", "", f"- 计划请求: {load['planned_sample_count']}",
                f"- 已尝试请求: {load['attempted_sample_count']}", f"- 未启动请求: {load['unattempted_sample_count']}", ""])
            for index, stage in enumerate(load["stages"], 1):
                lines.extend([f"### 阶段 {index}（并发 {stage['concurrency']}）", "",
                    f"- 状态: {stage['status']}；计划／已尝试: {stage['planned_requests']} / {stage['attempted_requests']}"])
                if stage.get("duration_seconds") is not None:
                    lines.append(f"- 持续时间: {stage['duration_seconds']} 秒；请求上限: {stage['planned_requests']}；"
                        f"结束原因: {stage['termination_reason']}；未使用的上限不算缺失工作")
                lines.extend(f"- {label}: {value}" for label, value in self._ai_stream_rows(stage["ai_stream"], load.get("sla")))
                for window in stage.get("windows", []):
                    lines.extend(["", f"#### 结算完成窗口 {window['index']+1}（{window['start_ms']}–{window['end_ms']} ms；"
                        f"连续窗口数 {window['window_count']}）"])
                    lines.extend(f"- {label}: {value}" for label, value in self._ai_stream_rows(window["ai_stream"], load.get("sla")))
                lines.append("")

        if report.error_breakdown.protocol_errors or report.error_breakdown.application_errors:
            lines.append("## 错误分类")
            lines.append("")
            eb = report.error_breakdown
            lines.append(f"- 协议错误 (5xx/timeout): {eb.protocol_errors}")
            lines.append(f"- 应用错误 (4xx): {eb.application_errors}")
            lines.append(f"- 预期限流 (429/503): {eb.expected_throttle}")
            lines.append("")

        if report.sla_result.missing_metrics:
            lines.append("## 测量缺口")
            lines.append("")
            lines.append("- 无有效样本或未采集必要指标：" + ", ".join(report.sla_result.missing_metrics))
            lines.append("")
        if report.sla_result.violations:
            lines.append("## SLA 违规")
            lines.append("")
            for v in report.sla_result.violations:
                comparator = "<" if v.metric == "throughput_tps" or v.metric.endswith(".completed_output_tokens_per_second") else ">"
                lines.append(f"- **{v.metric}**: 实际 {v.actual:.2f} {comparator} 阈值 {v.threshold:.2f}")
            lines.append("")

        if not report.engine_threshold_crosscheck.agree:
            lines.append("## 引擎交叉验证")
            lines.append("")
            lines.append(f"> {report.engine_threshold_crosscheck.detail}")
            lines.append("")

        if report.baseline_comparison:
            lines.append("## 基线对比")
            lines.append("")
            bc = report.baseline_comparison
            if bc.p95_delta_pct is None:
                lines.append("- P95 变化: 无法计算（缺少测量或基线为零）")
            else:
                direction = "↑" if bc.p95_delta_pct > 0 else "↓"
                lines.append(f"- P95 变化: {direction} {abs(bc.p95_delta_pct):.1f}%")
                lines.append(f"- 回归判定: {'是' if bc.regressed else '否'}")
            lines.append("")

        if report.load_side_observations:
            lines.append("## 负载侧观测")
            lines.append("")
            for obs in report.load_side_observations:
                lines.append(f"- {obs}")
            lines.append("")
            lines.append(f"> {report.bottleneck_note}")
            lines.append("")

        return "\n".join(lines)

    def _render_html(self, report: PerfReport) -> str:
        md = report.report_markdown or self._render_markdown(report)
        lines: list[str] = [
            "<!DOCTYPE html>",
            '<html lang="zh-CN"><head><meta charset="utf-8">',
            f"<title>性能报告 {report.report_id}</title>",
            "<style>",
            "body{font-family:system-ui;max-width:800px;margin:2rem auto;padding:0 1rem}",
            "table{border-collapse:collapse;width:100%}",
            "th,td{border:1px solid #ddd;padding:8px;text-align:left}",
            "th{background:#f5f5f5}",
            ".pass{color:#16a34a}.fail{color:#dc2626}.baseline{color:#2563eb}.inconclusive{color:#b45309}",
            "</style></head><body>",
        ]

        verdict_class = report.verdict
        lines.append(
            f'<h1>性能测试报告 <span class="{verdict_class}">[{report.verdict.upper()}]</span></h1>'
        )
        lines.append(f"<p>运行 ID: {report.run_id} | 意图: {report.run_intent}</p>")
        lines.append(f"<p>负载状态: {escape(report.execution_status)}</p>" if report.metrics.ai_stream_load is not None else
            f"<p>引擎状态: {escape(report.execution_status)} | 退出码: {report.engine_exit_code}</p>")
        if report.evidence_status:
            lines.append(f"<p>原件状态: {escape(report.evidence_status)}</p>")
        if report.evidence_warning:
            lines.append(f"<p>证据缺口: {escape(report.evidence_warning)}</p>")
        if report.request_validation.get("status") not in {None, "not_requested"}:
            lines.append(f"<p>响应核验: {escape(report.request_validation['status'])}</p>")
            for key in ("failed_checks", "missing_checks"):
                if report.request_validation.get(key):
                    lines.append(f"<p>{key}: {escape(', '.join(report.request_validation[key]))}</p>")
            for target in report.request_validation.get("skipped_targets", []):
                lines.append(f"<p>依赖缺失，跳过 {escape(target['name'])}：{target['iterations']} 轮；来源关联 {target['blocked_by']}</p>")
            for correlation in report.request_validation.get("correlations", []):
                if "value_types" in correlation:
                    usage = f"header可用：{correlation['header_eligibility']['passed']}" if "header_eligibility" in correlation else "仅提取"
                    lines.append(f"<p>关联 {escape(correlation['name'])} 类型：{escape(str(correlation['value_types']))}；{usage}</p>")

        m = report.metrics
        lines.append("<h2>核心指标</h2><table><tr><th>指标</th><th>值</th></tr>")
        rows = [
            ("样本数", self._measurement(m.samples, precision=0)),
            ("吞吐量", self._measurement(m.throughput_tps, " tps")),
            ("P95", self._measurement(m.p95_ms, " ms")),
            ("P99", self._measurement(m.p99_ms, " ms")),
            ("错误率", self._measurement(m.error_rate, "%", 2, 100)),
        ]
        for label, val in rows:
            lines.append(f"<tr><td>{label}</td><td>{val}</td></tr>")
        lines.append("</table>")
        if m.stages:
            lines.append("<h2>逐级负载阶段</h2><p>阶段归属按 JMeter 场景准入阶段 ID 确定；"
                "吞吐按计划阶段时长计算；分位数采用最近秩法。</p>")
            lines.append("<table><tr><th>阶段</th><th>VU 变化</th><th>时长</th>"
                "<th>样本数</th><th>吞吐量</th><th>错误率</th><th>P50</th><th>P95</th><th>P99</th></tr>")
            for stage in m.stages:
                values = (
                    str(stage.stage_index + 1), f"{stage.from_target}→{stage.target}",
                    self._measurement(stage.duration_seconds, " s", 3),
                    self._measurement(stage.samples, precision=0),
                    self._measurement(stage.throughput_tps, " tps"),
                    self._measurement(stage.error_rate, "%", 2, 100),
                    self._measurement(stage.p50_ms, " ms"),
                    self._measurement(stage.p95_ms, " ms"),
                    self._measurement(stage.p99_ms, " ms"),
                )
                lines.append("<tr>" + "".join(f"<td>{escape(value)}</td>" for value in values) + "</tr>")
            lines.append("</table>")
        if m.ai_stream is not None:
            lines.append("<h2>AI 流式观测</h2><table><tr><th>指标</th><th>值</th></tr>")
            for label, value in self._ai_stream_rows(m.ai_stream,
                    m.ai_stream_load.get("sla") if m.ai_stream_load is not None else None):
                lines.append(f"<tr><td>{escape(label)}</td><td>{escape(str(value))}</td></tr>")
            lines.append("</table>")

        if m.ai_stream_load is not None:
            load = m.ai_stream_load
            lines.append(f"<h2>AI 逐级负载</h2><p>计划请求: {load['planned_sample_count']}；"
                f"已尝试请求: {load['attempted_sample_count']}；未启动请求: {load['unattempted_sample_count']}</p>")
            for index, stage in enumerate(load["stages"], 1):
                lines.append(f"<h3>阶段 {index}（并发 {stage['concurrency']}）</h3>"
                    f"<p>状态: {escape(stage['status'])}；计划／已尝试: {stage['planned_requests']} / {stage['attempted_requests']}</p>"
                    "<table><tr><th>指标</th><th>值</th></tr>")
                if stage.get("duration_seconds") is not None:
                    lines.append(f"<tr><td>持续时间／请求上限</td><td>{stage['duration_seconds']} 秒 / {stage['planned_requests']}；"
                        f"{escape(stage['termination_reason'])}；未使用的上限不算缺失工作</td></tr>")
                for label, value in self._ai_stream_rows(stage["ai_stream"], load.get("sla")):
                    lines.append(f"<tr><td>{escape(label)}</td><td>{escape(str(value))}</td></tr>")
                lines.append("</table>")

                for window in stage.get("windows", []):
                    lines.append(f"<h4>结算完成窗口 {window['index']+1}（{window['start_ms']}–{window['end_ms']} ms；"
                        f"连续窗口数 {window['window_count']}）</h4><table>")
                    for label, value in self._ai_stream_rows(window["ai_stream"], load.get("sla")):
                        lines.append(f"<tr><td>{escape(label)}</td><td>{escape(str(value))}</td></tr>")
                    lines.append("</table>")

        if report.sla_result.missing_metrics:
            lines.append("<h2>测量缺口</h2><p>无有效样本或未采集必要指标：" + ", ".join(report.sla_result.missing_metrics) + "</p>")

        if report.load_side_observations:
            lines.append("<h2>负载侧观测</h2><ul>")
            for obs in report.load_side_observations:
                lines.append(f"<li>{obs}</li>")
            lines.append("</ul>")
            lines.append(f"<blockquote>{report.bottleneck_note}</blockquote>")

        lines.append("</body></html>")
        return "\n".join(lines)

    def _ai_stream_rows(self, summary, sla=None):
        rows = [("样本状态", summary["status"]),
            ("独立样本／完成／失败／未完成／未知",
                " / ".join(str(summary[name]) for name in (
                    "sample_count", "complete_count", "failed_count", "incomplete_count", "unknown_count"))),
            ("有效完成测量／重复样本", f'{summary["measured_complete_count"]} / {summary["duplicate_count"]}'),
            ("分位算法", summary["percentile_method"]),
            ("AI 错误率", self._measurement(summary["error_rate"], "%", 2, 100)),
            ("负载观测窗口", self._measurement(summary["observation_window_ms"], " ms")),
            ("完成请求输出 Token", self._measurement(summary["completed_output_tokens"], precision=0)),
            ("完成请求输出 Token 吞吐", self._measurement(summary["completed_output_tokens_per_second"], " token/s")),
            ("吞吐范围", summary["token_throughput_scope"]),
            ("AI SLA", "已冻结；逐阶段判定" if sla is not None else "未冻结；不据此判定回归 pass")]
        if sla is not None:
            criteria = AIStreamSLA.model_validate(sla)
            rows.append(("每阶段最少有效完成样本", criteria.min_samples_per_stage))
            if criteria.window_seconds is not None:
                rows.extend([("结算完成窗口长度（秒）", criteria.window_seconds),
                    ("每窗口最少有效完成样本", criteria.min_samples_per_window)])
            rows.extend((label, getattr(criteria, name)) for name, _, _, _, label in AI_STREAM_SLA_THRESHOLDS
                if getattr(criteria, name) is not None)
        for key, title in (("ttft_ms", "TTFT"), ("response_total_ms", "总耗时"), ("headers_ms", "响应头"),
                ("text_span_ms", "文本阶段"), ("response_tail_ms", "尾段")):
            rows.append((f"{title} 有效样本", summary[key]["count"]))
            rows.extend((f"{title} {quantile.upper()}", self._measurement(summary[key][quantile], " ms"))
                for quantile in ("p50", "p95", "p99"))
        rows.append(("测量限制", ", ".join(summary["limitations"]) or "无"))
        rows.append(("排除原因", ", ".join(f"{name}={count}" for name, count in summary["exclusion_reasons"].items()) or "无"))
        return rows

    @staticmethod
    def _extract_status_codes(raw_data: dict[str, Any]) -> dict[str, int]:
        metrics = raw_data.get("metrics", {})
        codes: dict[str, int] = {}

        for key, val in metrics.items():
            if key.startswith("http_req_status{status:"):
                code = key.split("status:")[1].rstrip("}")
                count = 0
                if isinstance(val, dict):
                    count = int(val.get("values", {}).get("count", 0))
                codes[code] = count

        return codes
