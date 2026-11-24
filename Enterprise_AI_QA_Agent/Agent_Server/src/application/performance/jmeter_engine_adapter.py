"""JMeter engine adapter.

Translates PerfPlan into JMeter .jmx XML, builds container commands,
and parses JMeter statistics.json into unified RawMetrics.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import math
import re
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

from src.modes.performance_testing_mode.plan_state import PerfPlan
from src.modes.performance_testing_mode.workload_modeler import build_default_ramp_stages
from .request_validation import correlation_bindings
from .engine_adapter import EngineCommand, RawMetrics, RunOptions, ScriptArtifact, metric_number


class JMeterEngineAdapter:
    """Adapter using a Dockerized JMeter runtime in non-GUI mode."""

    engine_key: str = "jmeter"
    default_image: str = "alpine/jmeter:5.6.3"

    def __init__(
        self,
        image: str = "",
        rewrite_localhost: bool = True,
        docker_host_alias: str = "host.docker.internal",
    ):
        self._image = image or self.default_image
        self._rewrite_localhost = rewrite_localhost
        self._docker_host_alias = docker_host_alias

    def build_script(self, plan: PerfPlan) -> ScriptArtifact:
        lines: list[str] = []
        targets = plan.targets or []
        wl = plan.workload
        if wl.model == "open" and (wl.mode == "ramping_arrival_rate" or wl.ramp_stages):
            raise ValueError("JMeter staged workload ramp_stages require a bounded closed ramping_vus plan")
        ramp_profile = self._closed_ramp_profile(plan) if wl.mode == "ramping_vus" or wl.ramp_stages else None

        # XML prolog
        lines.append('<?xml version="1.0" encoding="UTF-8"?>')
        lines.append('<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">')
        lines.append("  <hashTree>")

        # TestPlan node
        plan_name = _esc_xml(plan.title or "Performance Test Plan")
        lines.append(f'    <TestPlan guiclass="TestPlanGui" testclass="TestPlan" testname="{plan_name}" enabled="true">')
        lines.append('      <stringProp name="TestPlan.comments"></stringProp>')
        lines.append('      <boolProp name="TestPlan.functional_mode">false</boolProp>')
        lines.append('      <boolProp name="TestPlan.tearDown_on_shutdown">true</boolProp>')
        lines.append('      <boolProp name="TestPlan.serialize_threadgroups">false</boolProp>')
        lines.append('      <elementProp name="TestPlan.user_defined_variables" elementType="Arguments" guiclass="ArgumentsPanel" testclass="Arguments" testname="User Defined Variables" enabled="true">')
        lines.append('        <collectionProp name="Arguments.arguments"/>')
        lines.append("      </elementProp>")
        lines.append('      <stringProp name="TestPlan.user_define_classpath"></stringProp>')
        lines.append("    </TestPlan>")
        lines.append("    <hashTree>")

        # One ordered ThreadGroup preserves response correlations between targets.
        if targets:
            self._append_thread_group(lines, plan, targets, ramp_profile)

        # ResultCollector for summary export
        lines.append('      <ResultCollector guiclass="SummaryCollector" testclass="ResultCollector" testname="Summary Report" enabled="true">')
        lines.append('        <boolProp name="ResultCollector.error_logging">false</boolProp>')
        lines.append('        <objProp><name>saveConfig</name><value class="SampleSaveConfiguration">')
        lines.append('          <time>true</time><latency>true</latency><timestamp>true</timestamp>')
        lines.append('          <success>true</success><label>true</label><code>true</code>')
        lines.append('          <message>true</message><threadName>true</threadName>')
        lines.append('          <dataType>true</dataType><encoding>false</encoding>')
        lines.append('          <assertions>true</assertions><bytes>true</bytes><sentBytes>true</sentBytes>')
        lines.append('        </value></objProp>')
        lines.append('        <stringProp name="filename">/work/statistics.json</stringProp>')
        lines.append("      </ResultCollector>")
        lines.append("      <hashTree/>")

        lines.append("    </hashTree>")
        lines.append("  </hashTree>")
        lines.append("</jmeterTestPlan>")

        script_content = "\n".join(lines)
        data_files: dict[str, str] = {}
        for dp in plan.data_params:
            if dp.ref:
                data_files[f"data/{dp.name}.csv"] = dp.ref

        sample_variables = []
        if plan.correlations:
            sample_variables.append("qa_iteration")
            sample_variables.extend(
                name for i, _ in enumerate(plan.correlations)
                for name in (f"qa_extract_{i}", f"qa_dependency_{i}", f"qa_type_{i}", f"qa_header_{i}")
            )
        if ramp_profile:
            sample_variables.append("qa_stage_index")

        return ScriptArtifact(
            engine="jmeter",
            script_content=script_content,
            filename="test.jmx",
            data_files=data_files,
            correlations=list(plan.correlations),
            sample_variables=sample_variables,
        )

    def build_smoke_script(self, plan: PerfPlan) -> ScriptArtifact:
        """Use the existing fixed-iteration ThreadGroup contract for smoke runs."""
        if not plan.workload.ramp_stages and plan.workload.mode != "ramping_vus":
            return self.build_script(plan)
        smoke_workload = plan.workload.model_copy(update={
            "model": "closed",
            "mode": "constant_vus",
            "virtual_users": plan.smoke.vus,
            "target_rate_rps": None,
            "ramp_stages": [],
        })
        return self.build_script(plan.model_copy(update={"workload": smoke_workload}))

    def run_command(self, script: ScriptArtifact, run_opts: RunOptions) -> EngineCommand:
        cmd = [
            "jmeter", "-n", "-t", f"/work/{script.filename}",
            "-l", "/work/result.jtl",
            "-e", "-o", "/work/report",
            "-j", "/work/jmeter.log",
        ]

        if run_opts.is_smoke:
            cmd.extend(["-Jqa_perf.smoke=true"])
            cmd.extend([f"-Jqa_perf.smoke_iterations={run_opts.smoke_iterations}",
                        f"-Jqa_perf.smoke_vus={run_opts.smoke_vus}",
                        "-Jqa_perf.scheduler=false"])

        if script.sample_variables:
            cmd.extend(["-Jsample_variables=" + ",".join(script.sample_variables)])

        env = dict(run_opts.environment)
        for k, v in run_opts.environment.items():
            cmd.extend([f"-J{k}={v}"])

        return EngineCommand(
            image=self._image,
            command=cmd,
            workdir="/work",
            env=env,
        )

    def parse_results(self, summary_json: str, plan: PerfPlan | None = None) -> RawMetrics:
        data = json.loads(summary_json)
        if not isinstance(data, dict) or not isinstance(data.get("Total"), dict):
            raise ValueError("Invalid JMeter summary: expected Total object")
        if plan is not None and plan.workload.mode == "ramping_vus":
            data["stages"] = self._parse_closed_ramp_stage_metrics(data, plan)
            data["stage_metrics_schema_version"] = 1
            data["stage_percentile_method"] = "nearest_rank"
            data["stage_throughput_window"] = "planned_interval"
        total = data["Total"]
        count = metric_number(total, "sampleCount")
        samples = int(count) if count is not None else None
        throughput = metric_number(total, "throughput")
        error_pct = metric_number(total, "errorPct")
        error_count = metric_number(total, "errorCount")

        return RawMetrics(
            samples=samples,
            throughput_tps=throughput,
            avg_ms=metric_number(total, "meanResTime"),
            min_ms=metric_number(total, "minResTime"),
            max_ms=metric_number(total, "maxResTime"),
            p50_ms=metric_number(total, "medianResTime"),
            p90_ms=metric_number(total, "pct1ResTime"),
            p95_ms=metric_number(total, "pct2ResTime"),
            p99_ms=metric_number(total, "pct3ResTime"),
            error_rate=error_pct / 100.0 if error_pct is not None else None,
            error_count=int(error_count) if error_count is not None else None,
            raw_data=data,
        )

    def _parse_closed_ramp_stage_metrics(self, data: dict[str, Any], plan: PerfPlan) -> list[dict[str, Any]]:
        jtl = data.get("__jtl")
        if not isinstance(jtl, str):
            raise ValueError("JMeter ramp metrics require JTL stage identity")

        profile = self._closed_ramp_profile(plan)
        reader = csv.DictReader(io.StringIO(jtl))
        required = {"elapsed", "responseCode", "success", "qa_stage_index"}
        if reader.fieldnames is None or not required.issubset(reader.fieldnames):
            raise ValueError("JMeter ramp metrics require JTL stage identity")

        intervals = profile["intervals"]
        samples_by_stage: list[list[dict[str, Any]]] = [[] for _ in intervals]
        jtl_error_count = 0
        for row_index, row in enumerate(reader, start=1):
            try:
                elapsed_ms = int(row["elapsed"])
            except (TypeError, ValueError):
                raise ValueError(f"JMeter ramp JTL has invalid time values at sample {row_index}") from None
            if elapsed_ms < 0:
                raise ValueError(f"JMeter ramp JTL has negative response time at sample {row_index}")

            success_value = (row.get("success") or "").strip().lower()
            if success_value not in {"true", "false"}:
                raise ValueError(f"JMeter ramp JTL has invalid success value at sample {row_index}")
            succeeded = success_value == "true"
            if not succeeded:
                jtl_error_count += 1
            try:
                stage_index = int(row["qa_stage_index"])
            except (TypeError, ValueError):
                raise ValueError(f"JMeter ramp JTL has invalid stage identity at sample {row_index}") from None
            if stage_index < 0 or stage_index >= len(intervals):
                raise ValueError("JMeter ramp JTL has stage index outside the frozen plan")

            samples_by_stage[stage_index].append({
                "elapsed_ms": elapsed_ms,
                "success": succeeded,
                "response_code": row.get("responseCode") or "unknown",
            })

        total_samples = metric_number(data["Total"], "sampleCount")
        if (total_samples is None or not total_samples.is_integer()
                or int(total_samples) != sum(map(len, samples_by_stage))):
            raise ValueError("JMeter ramp JTL sample count differs from the dashboard total")
        total_errors = metric_number(data["Total"], "errorCount")
        if total_errors is not None and (not total_errors.is_integer() or int(total_errors) != jtl_error_count):
            raise ValueError("JMeter ramp JTL error count differs from the dashboard total")

        stage_metrics = []
        for index, ((start_ms, end_ms, from_target, target), samples) in enumerate(zip(intervals, samples_by_stage)):
            sample_count = len(samples)
            errors = sum(not sample["success"] for sample in samples)
            durations = sorted(sample["elapsed_ms"] for sample in samples)
            status_codes: dict[str, int] = {}
            for sample in samples:
                status_code = sample["response_code"]
                status_codes[status_code] = status_codes.get(status_code, 0) + 1

            duration_ms = end_ms - start_ms
            stage_metrics.append({
                "stage_index": index,
                "from_target": from_target,
                "target": target,
                "duration_seconds": duration_ms / 1000.0,
                "start_offset_ms": start_ms,
                "end_offset_ms": end_ms,
                "samples": sample_count,
                "successful_samples": sample_count - errors,
                "error_count": errors,
                "error_rate": errors / sample_count if sample_count else None,
                "throughput_tps": sample_count / (duration_ms / 1000.0),
                "status_codes": status_codes,
                "min_ms": durations[0] if durations else None,
                "avg_ms": math.fsum(durations) / sample_count if sample_count else None,
                "max_ms": durations[-1] if durations else None,
                "p50_ms": _nearest_rank(durations, 0.50),
                "p90_ms": _nearest_rank(durations, 0.90),
                "p95_ms": _nearest_rank(durations, 0.95),
                "p99_ms": _nearest_rank(durations, 0.99),
            })
        return stage_metrics

    def build_smoke_options(self, plan: PerfPlan) -> RunOptions:
        return RunOptions(
            timeout_seconds=60,
            is_smoke=True,
            smoke_vus=plan.smoke.vus,
            smoke_iterations=plan.smoke.iterations,
        )

    def rewrite_target_url(self, url: str) -> str:
        if not self._rewrite_localhost:
            return url
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if host.lower() not in {"localhost", "127.0.0.1", "::1"}:
            return url
        netloc = self._docker_host_alias
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        return parsed._replace(netloc=netloc).geturl()

    # -----------------------------------------------------------------------
    # Private helpers
    # -----------------------------------------------------------------------

    def _append_thread_group(self, lines: list[str], plan: PerfPlan, targets: list[Any], ramp_profile) -> None:
        wl = plan.workload
        vus = ramp_profile["max_vus"] if ramp_profile else (wl.virtual_users or 50)
        ramp = 0 if ramp_profile else max(1, wl.hold_seconds // 6) if wl.hold_seconds else 10
        duration = ramp_profile["duration_ms"] // 1000 if ramp_profile else (wl.hold_seconds or 60)
        lines.append(f'      <ThreadGroup guiclass="ThreadGroupGui" testclass="ThreadGroup" testname="Performance-journey" enabled="true">')
        lines.append('        <stringProp name="ThreadGroup.on_sample_error">continue</stringProp>')
        lines.append('        <elementProp name="ThreadGroup.main_controller" elementType="LoopController" guiclass="LoopControlPanel" testclass="LoopController" testname="Loop Controller" enabled="true">')
        lines.append('          <boolProp name="LoopController.continue_forever">false</boolProp>')
        lines.append('          <stringProp name="LoopController.loops">${__P(qa_perf.smoke_iterations,-1)}</stringProp>')
        lines.append('        </elementProp>')
        lines.append(f'        <stringProp name="ThreadGroup.num_threads">${{__P(qa_perf.smoke_vus,{vus})}}</stringProp>')
        lines.append(f'        <stringProp name="ThreadGroup.ramp_time">{ramp}</stringProp>')
        lines.append('        <stringProp name="ThreadGroup.scheduler">${__P(qa_perf.scheduler,true)}</stringProp>')
        lines.append(f'        <stringProp name="ThreadGroup.duration">${{__P(qa_perf.duration,{duration})}}</stringProp>')
        lines.append('        <stringProp name="ThreadGroup.delay"></stringProp>')
        lines.append('        <boolProp name="ThreadGroup.same_user_on_next_iteration">true</boolProp>')
        lines.append('      </ThreadGroup>')
        lines.append('      <hashTree>')
        if ramp_profile:
            self._append_ramp_iteration_controllers(lines, plan, targets, ramp_profile, indent="        ")
        else:
            self._append_thread_group_body(lines, plan, targets, indent="        ", ramp_profile=None)
        lines.append('      </hashTree>')

    def _append_ramp_iteration_controllers(self, lines, plan, targets, ramp_profile, *, indent: str) -> None:
        active = self._closed_ramp_active_expression(ramp_profile)
        inactive = self._closed_ramp_active_expression(ramp_profile, negate=True)
        body_indent = self._append_if_controller(lines, indent, "Active closed ramp users", f"${{__groovy({active})}}")
        self._append_thread_group_body(lines, plan, targets, indent=body_indent, ramp_profile=ramp_profile)
        lines.append(f'{indent}</hashTree>')

        idle_indent = self._append_if_controller(lines, indent, "Wait for inactive ramp users", f"${{__groovy({inactive})}}")
        lines.append(f'{idle_indent}<TestAction guiclass="TestActionGui" testclass="TestAction" testname="Inactive ramp user poll" enabled="true">')
        lines.append(f'{idle_indent}  <intProp name="ActionProcessor.action">1</intProp>')
        lines.append(f'{idle_indent}  <intProp name="ActionProcessor.target">0</intProp>')
        lines.append(f'{idle_indent}  <stringProp name="ActionProcessor.duration">25</stringProp>')
        lines.append(f'{idle_indent}</TestAction><hashTree/>')
        lines.append(f'{indent}</hashTree>')

    @staticmethod
    def _append_if_controller(lines, indent: str, name: str, condition: str) -> str:
        lines.append(f'{indent}<IfController guiclass="IfControllerPanel" testclass="IfController" testname="{_esc_xml(name)}" enabled="true">')
        lines.append(f'{indent}  <stringProp name="IfController.condition">{_esc_xml(condition)}</stringProp><boolProp name="IfController.useExpression">true</boolProp><boolProp name="IfController.evaluateAll">false</boolProp>')
        lines.append(f'{indent}</IfController>')
        lines.append(f'{indent}<hashTree>')
        return indent + "  "

    def _append_thread_group_body(self, lines, plan: PerfPlan, targets: list[Any], *, indent: str, ramp_profile) -> None:
        for dp in plan.data_params:
            safe_name = re.sub(r"[^a-zA-Z0-9_]", "_", dp.name)
            lines.append(f'{indent}<CSVDataSet guiclass="TestBeanGUI" testclass="CSVDataSet" testname="CSV Data - {safe_name}" enabled="true">')
            lines.append(f'{indent}  <stringProp name="filename">/work/data/{_esc_xml(dp.name)}.csv</stringProp><stringProp name="variableNames">{safe_name}</stringProp><boolProp name="ignoreFirstLine">true</boolProp><stringProp name="delimiter">,</stringProp><boolProp name="recycle">true</boolProp><boolProp name="stopThread">false</boolProp>')
            lines.append(f'{indent}</CSVDataSet><hashTree/>')
        if not ramp_profile and plan.workload.model == "open" and plan.workload.target_rate_rps:
            target_cph = plan.workload.target_rate_rps * 3600
            lines.append(f'{indent}<ConstantThroughputTimer guiclass="TestBeanGUI" testclass="ConstantThroughputTimer" testname="Throughput Timer" enabled="true">')
            lines.append(f'{indent}  <stringProp name="throughput">{target_cph}</stringProp><stringProp name="calcMode">1</stringProp>')
            lines.append(f'{indent}</ConstantThroughputTimer><hashTree/>')
        for i, target in enumerate(targets):
            dependencies = [b for b in correlation_bindings(plan) if b["destination"] == i]
            if dependencies:
                condition = '${__groovy(' + " && ".join(
                    f"vars.get('qa_header_{b['index']}') == 'true'" for b in dependencies) + ')}'
                sampler_indent = self._append_if_controller(lines, indent, f"Dependencies for target {i}", condition)
                self._append_sampler(lines, plan, target, i, indent=sampler_indent)
                lines.append(f'{indent}</hashTree>')
            else:
                self._append_sampler(lines, plan, target, i, indent=indent)

    @staticmethod
    def _closed_ramp_profile(plan: PerfPlan) -> dict[str, Any]:
        wl = plan.workload
        if wl.model != "closed" or wl.mode != "ramping_vus":
            raise ValueError("JMeter staged workload ramp_stages require a bounded closed ramping_vus plan")
        if not plan.targets:
            raise ValueError("JMeter closed ramp_stages require at least one request target")
        if wl.hold_seconds <= 0:
            raise ValueError("JMeter ramp stage duration must match a positive hold_seconds window")

        stages = wl.ramp_stages or build_default_ramp_stages(wl.virtual_users or 50, wl.hold_seconds)
        intervals = []
        elapsed_ms = 0
        previous_target = 0
        max_vus = 0
        for index, stage in enumerate(stages):
            if isinstance(stage.target, bool) or stage.target < 0:
                raise ValueError(f"JMeter ramp stage target {index} must be a non-negative integer")
            duration_ms = _duration_milliseconds(stage.duration, maximum_ms=wl.hold_seconds * 1000)
            max_vus = max(max_vus, stage.target)
            if duration_ms:
                intervals.append((elapsed_ms, elapsed_ms + duration_ms, previous_target, stage.target))
                elapsed_ms += duration_ms
            previous_target = stage.target

        if elapsed_ms <= 0 or elapsed_ms != wl.hold_seconds * 1000:
            raise ValueError("JMeter ramp stage durations must exactly match workload hold_seconds")
        if max_vus <= 0:
            raise ValueError("JMeter closed ramp_stages must request at least one virtual user")
        if max_vus > plan.limits.max_vus:
            raise ValueError(
                f"JMeter ramp virtual users {max_vus} exceed the plan limit {plan.limits.max_vus}"
            )
        return {"intervals": intervals, "duration_ms": elapsed_ms, "max_vus": max_vus}

    @staticmethod
    def _closed_ramp_active_expression(ramp_profile: dict[str, Any], *, negate: bool = False) -> str:
        intervals = ramp_profile["intervals"]
        duration_ms = ramp_profile["duration_ms"]
        parts = [
            "synchronized (props) {",
            "  if (props.getProperty('qa_perf.closed_ramp_start_nanos') == null) {",
            "    props.putAll(['qa_perf.closed_ramp_start_nanos': String.valueOf(System.nanoTime())])",
            "  }",
            "}",
            "def rampStartNanos = Long.parseLong(props.getProperty('qa_perf.closed_ramp_start_nanos'))",
            "def elapsedNanos = System.nanoTime() - rampStartNanos",
            "def elapsedMs = elapsedNanos < 0L ? 0L : elapsedNanos / 1000000L",
            "def threadNumber = org.apache.jmeter.threads.JMeterContextService.getContext().getThreadNum()",
        ]
        active_users = str(intervals[-1][3])
        for start_ms, end_ms, start_target, target in reversed(intervals):
            duration = end_ms - start_ms
            linear_users = (
                f"{start_target} + ({target} - {start_target}) * "
                f"((elapsedMs - {start_ms}L) / (double) {duration}L)"
            )
            active_users = f"(elapsedMs < {end_ms}L ? ({linear_users}) : {active_users})"
        parts.append(f"def activeUsers = {active_users}")
        stage_index = str(len(intervals) - 1)
        for index in range(len(intervals) - 2, -1, -1):
            stage_index = f"(elapsedMs < {intervals[index][1]}L ? {index} : {stage_index})"
        parts.append(f"def stageIndex = {stage_index}")
        active_condition = f"elapsedMs < {duration_ms}L && threadNumber < activeUsers"
        parts.append(f"def active = {active_condition}")
        if not negate:
            parts.append("if (active) vars.putAll(['qa_stage_index': String.valueOf(stageIndex)])")
        parts.append("!(active)" if negate else "active")
        return "\n".join(parts)

    def _append_sampler(self, lines: list[str], plan: PerfPlan, target: Any, index: int, *, indent: str) -> None:
        url = self.rewrite_target_url(target.url)
        parsed_url = urlparse(url)
        host = parsed_url.hostname or "localhost"
        port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
        protocol = parsed_url.scheme or "http"
        path = parsed_url.path or "/"
        if parsed_url.query:
            path = f"{path}?{parsed_url.query}"
        bindings = correlation_bindings(plan)
        destination_bindings = [b for b in bindings if b["destination"] == index]
        source_bindings = [b for b in bindings if b["source"] == index]
        sampler_name = _esc_xml(target.name or f"Sampler-{index}")
        lines.append(f'{indent}<HTTPSamplerProxy guiclass="HttpTestSampleGui" testclass="HTTPSamplerProxy" testname="{sampler_name}" enabled="true">')
        if target.body_template is None:
            lines.append(f'{indent}  <elementProp name="HTTPsampler.Arguments" elementType="Arguments" guiclass="HTTPArgumentsPanel" testclass="Arguments" testname="User Defined Variables" enabled="true"><collectionProp name="Arguments.arguments"/></elementProp>')
        else:
            lines.append(f'{indent}  <elementProp name="HTTPsampler.Arguments" elementType="Arguments"><collectionProp name="Arguments.arguments"><elementProp name="" elementType="HTTPArgument"><boolProp name="HTTPArgument.always_encode">false</boolProp><boolProp name="HTTPArgument.use_equals">false</boolProp><stringProp name="Argument.name"></stringProp><stringProp name="Argument.value"></stringProp><stringProp name="Argument.metadata"></stringProp></elementProp></collectionProp></elementProp>')
            lines.append(f'{indent}  <boolProp name="HTTPSampler.postBodyRaw">true</boolProp>')
        lines.append(f'{indent}  <stringProp name="HTTPSampler.domain">{_esc_xml(host)}</stringProp>')
        lines.append(f'{indent}  <stringProp name="HTTPSampler.port">{port}</stringProp>')
        lines.append(f'{indent}  <stringProp name="HTTPSampler.protocol">{_esc_xml(protocol)}</stringProp>')
        encoding = "UTF-8" if target.body_template is not None else ""
        lines.append(f'{indent}  <stringProp name="HTTPSampler.contentEncoding">{encoding}</stringProp>')
        lines.append(f'{indent}  <stringProp name="HTTPSampler.path">{_esc_xml(path)}</stringProp>')
        lines.append(f'{indent}  <stringProp name="HTTPSampler.method">{_esc_xml(target.method.upper())}</stringProp>')
        lines.append(f'{indent}  <boolProp name="HTTPSampler.follow_redirects">true</boolProp><boolProp name="HTTPSampler.auto_redirects">false</boolProp><boolProp name="HTTPSampler.use_keepalive">true</boolProp><boolProp name="HTTPSampler.DO_MULTIPART_POST">false</boolProp>')
        lines.append(f'{indent}  <stringProp name="HTTPSampler.embedded_url_re"></stringProp><stringProp name="HTTPSampler.connect_timeout"></stringProp><stringProp name="HTTPSampler.response_timeout"></stringProp>')
        lines.append(f'{indent}</HTTPSamplerProxy>')
        lines.append(f'{indent}<hashTree>')
        if target.body_template is not None:
            body = target.body_template if isinstance(target.body_template, str) else json.dumps(target.body_template, ensure_ascii=False)
            encoded = base64.b64encode(body.encode("utf-8")).decode("ascii")
            # Standard JSR223 + HTTPArgument APIs set data after JMeter's tree
            # compilation, preserving literal functions and XML control bytes.
            # Base64 transports data only; it is not evaluated as Groovy code.
            self._append_script_element(lines, indent, "JSR223PreProcessor", "Set literal request body",
                "sampler.getArguments().getArgument(0).setValue(new String("
                f"java.util.Base64.getDecoder().decode('{encoded}'), java.nio.charset.StandardCharsets.UTF_8))")
        if index == 0 and bindings:
            # Thread-local iteration identity is saved through standard JTL
            # sample_variables; no synthetic sampler distorts request metrics.
            reset = "vars.put('qa_iteration', String.valueOf(vars.getIteration())); "
            for binding in bindings:
                i = binding["index"]
                reset += f"vars.remove('qa_corr_{i}'); vars.remove('qa_value_{i}'); vars.remove('qa_extract_{i}'); vars.remove('qa_dependency_{i}'); vars.remove('qa_type_{i}'); vars.remove('qa_header_{i}'); "
            self._append_script_element(lines, indent, "JSR223PreProcessor", "Start correlation iteration", reset)
        if plan.workload.think_time_ms > 0:
            lines.append(f'{indent}  <ConstantTimer guiclass="ConstantTimerGui" testclass="ConstantTimer" testname="Think Time" enabled="true"><stringProp name="ConstantTimer.delay">{plan.workload.think_time_ms}</stringProp></ConstantTimer><hashTree/>')
        vus = plan.workload.virtual_users or 50
        if plan.workload.mode == "spike" or vus > 100:
            lines.append(f'{indent}  <SyncTimer guiclass="TestBeanGUI" testclass="SyncTimer" testname="Sync Timer" enabled="true"><intProp name="groupSize">{min(vus, 500)}</intProp><longProp name="timeoutInMs">10000</longProp></SyncTimer><hashTree/>')
        headers = dict(target.headers)
        for binding in destination_bindings:
            corr = binding["correlation"]
            headers[corr.into_header] = (corr.header_prefix or "") + '${qa_corr_' + str(binding["index"]) + '}'
        if headers:
            lines.append(f'{indent}  <HeaderManager guiclass="HeaderPanel" testclass="HeaderManager" testname="HTTP Header Manager" enabled="true"><collectionProp name="HeaderManager.headers">')
            for hk, hv in headers.items():
                lines.append(f'{indent}    <elementProp name="{_esc_xml(hk)}" elementType="Header"><stringProp name="Header.name">{_esc_xml(hk)}</stringProp><stringProp name="Header.value">{_esc_xml(hv)}</stringProp></elementProp>')
            lines.append(f'{indent}  </collectionProp></HeaderManager><hashTree/>')
        expected = plan.smoke.expect_status or []
        if expected:
            lines.append(f'{indent}  <ResponseAssertion guiclass="AssertionGui" testclass="ResponseAssertion" testname="Expected status" enabled="true">')
            lines.append(f'{indent}    <collectionProp name="Asserion.test_strings">')
            for n, status in enumerate(expected):
                lines.append(f'{indent}      <stringProp name="status{index}_{n}">{status}</stringProp>')
            test_type = 8 | (32 if len(expected) > 1 else 0)
            lines.append(f'{indent}    </collectionProp><stringProp name="Assertion.custom_message">Unexpected HTTP status</stringProp><stringProp name="Assertion.test_field">Assertion.response_code</stringProp><boolProp name="Assertion.assume_success">true</boolProp><intProp name="Assertion.test_type">{test_type}</intProp>')
            lines.append(f'{indent}  </ResponseAssertion><hashTree/>')
        if source_bindings:
            self._append_typed_extractions(lines, indent, source_bindings, expected)
        for binding in destination_bindings:
            self._append_script_element(lines, indent, "JSR223PreProcessor", f"Observe header binding {binding['index']}",
                f"vars.put('qa_dependency_{binding['index']}', "
                f"String.valueOf(vars.get('qa_header_{binding['index']}') == 'true'))")
        lines.append(f'{indent}</hashTree>')

    def _append_typed_extractions(self, lines, indent, bindings, expected):
        # JMeter's stock extractor flattens arrays and converts values to text.
        # Reuse its public JMESPath cache and bundled Jackson tree parser to
        # retain native types. Only scalar values may bind a request header.
        script = []
        for binding in bindings:
            i = binding["index"]
            script.append(f"vars.remove('qa_corr_{i}'); vars.remove('qa_value_{i}'); vars.put('qa_extract_{i}', 'false'); vars.put('qa_header_{i}', 'false'); vars.put('qa_type_{i}', 'invalid');")
        script += ["def mapper = vars.getObject('qa_json_mapper');",
            "if (mapper == null) { mapper = new com.fasterxml.jackson.databind.ObjectMapper(); mapper.configure(com.fasterxml.jackson.databind.DeserializationFeature.FAIL_ON_TRAILING_TOKENS, true); vars.putObject('qa_json_mapper', mapper); }",
            "def document;",
            "try { document = mapper.readTree(prev.getResponseDataAsString()); } catch (Exception error) { log.warn('qa_response_json_invalid error_type={}', error.getClass().getSimpleName()); return; }"]
        statuses = ", ".join(str(status) for status in expected)
        for binding in bindings:
            i, corr = binding["index"], binding["correlation"]
            path = base64.b64encode(corr.from_path.strip().encode("utf-8")).decode("ascii")
            script += ["try {",
                f"  def path = new String(java.util.Base64.getDecoder().decode('{path}'), java.nio.charset.StandardCharsets.UTF_8);",
                "  def value = org.apache.jmeter.extractor.json.jmespath.JMESPathCache.getInstance().get(path).search(document);",
                "  def type = value == null || value.isNull() || value.isMissingNode() ? 'null' : value.isTextual() ? 'string' : value.isNumber() ? 'number' : value.isBoolean() ? 'boolean' : value.isArray() ? 'array' : 'object';",
                f"  def available = [{statuses}].collect {{ String.valueOf(it) }}.contains(prev.getResponseCode()) && type != 'null' && !(type == 'string' && value.asText().isEmpty());",
                "  def header = available && ['string', 'number', 'boolean'].contains(type);",
                f"  vars.put('qa_type_{i}', type); vars.put('qa_extract_{i}', String.valueOf(available)); vars.put('qa_header_{i}', String.valueOf(header));",
                f"  if (available) vars.putObject('qa_value_{i}', value);",
                f"  if (header) vars.put('qa_corr_{i}', value.asText());",
                f"}} catch (Exception error) {{ log.warn('qa_response_selector_invalid correlation_index={i} error_type={{}}', error.getClass().getSimpleName()); }}"]
        self._append_script_element(lines, indent, "JSR223PostProcessor", "Extract typed response", "\n".join(script))

    @staticmethod
    def _append_script_element(lines, indent, kind, name, script):
        # JMeter's standard sample_variables stores type/boolean facts only. Values
        # used for request headers remain in the thread-local variable store.
        lines.append(f'{indent}  <{kind} guiclass="TestBeanGUI" testclass="{kind}" testname="{name}" enabled="true"><stringProp name="cacheKey">true</stringProp><stringProp name="filename"></stringProp><stringProp name="parameters"></stringProp><stringProp name="script">{_esc_xml(script)}</stringProp><stringProp name="scriptLanguage">groovy</stringProp></{kind}><hashTree/>')

def _esc_xml(text: str) -> str:
    """Escape a string for safe inclusion in XML attribute/text."""
    return (text
            .replace("&", "&amp;")
            .replace('"', "&quot;")
            .replace("'", "&apos;")
            .replace("<", "&lt;")
            .replace(">", "&gt;"))


def _duration_milliseconds(duration: str, *, maximum_ms: int) -> int:
    """Parse bounded stage durations at JMeter's millisecond clock precision."""
    match = re.fullmatch(r"(?P<amount>(?:\d+(?:\.\d*)?|\.\d+))(?P<unit>ns|us|ms|s|m|h)", duration.strip())
    if match is None:
        raise ValueError("JMeter ramp stage duration must use a supported compact duration such as 250ms or 2s")

    unit_ms = {
        "ns": Decimal("0.000001"),
        "us": Decimal("0.001"),
        "ms": Decimal("1"),
        "s": Decimal("1000"),
        "m": Decimal("60000"),
        "h": Decimal("3600000"),
    }
    amount = Decimal(match.group("amount"))
    milliseconds = amount * unit_ms[match.group("unit")]
    if amount <= 0 or milliseconds != milliseconds.to_integral_value():
        raise ValueError("JMeter ramp stage duration must be a positive whole number of milliseconds")
    duration_ms = int(milliseconds)
    if duration_ms > maximum_ms:
        raise ValueError("JMeter ramp stage duration cannot exceed workload hold_seconds")
    return duration_ms


def _nearest_rank(sorted_values: list[int], percentile: float) -> float | None:
    if not sorted_values:
        return None
    rank = math.ceil(percentile * len(sorted_values))
    return float(sorted_values[max(0, rank - 1)])
