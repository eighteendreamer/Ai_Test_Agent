"""Score a frozen review capture against separately supplied adjudication.

References: run_test_quality_gate.py's immutable run directories and partial
results; local llm-testing-course evaluation/versioning and trajectory lessons.
No upstream counterpart (checked: those sources, ReviewReportSkeleton and
FrameworkCognitiveResult): this finite review catalogue needs its own scoring
input. This offline tool neither authenticates reviewers/captures nor grants
application, Runner, recovery, or release permissions. It never calls a model.
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from src.schemas.framework_cognitive_result import FrameworkCognitiveResult


ROOT = Path(__file__).resolve().parents[1]
SHA256 = r"^[0-9a-f]{64}$"
COUNTS = ("true_positive", "false_positive", "false_negative", "duplicates", "valid_out_of_catalog", "invalid_evidence")


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    @field_validator("schema_version", mode="before", check_fields=False)
    @classmethod
    def integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Scoring schema_version requires an explicit integer version")
        return value


class SourceFile(InputModel):
    repository_path: str
    sha256: str = Field(pattern=SHA256)


class KnownIssue(InputModel):
    issue_id: str = Field(min_length=1)
    diagnosis: str = Field(min_length=1)
    evidence_refs: list[str] = Field(min_length=1)
    regression_test: str = Field(min_length=1)


class ReviewCase(InputModel):
    case_id: str = Field(min_length=1)
    source_revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    provenance: str = Field(min_length=1)
    files: dict[str, SourceFile] = Field(min_length=1)
    issues: list[KnownIssue]

    @property
    def source_manifest(self) -> dict[str, str]:
        return {key: source.sha256 for key, source in self.files.items()}


class Dataset(InputModel):
    schema_version: Literal[1]
    dataset_id: str = Field(min_length=1)
    scope: Literal["historical_regression_pair"]
    rubric_version: str = Field(min_length=1)
    policy: Literal["all_catalogued_issues_no_false_positives_valid_evidence"]
    cases: list[ReviewCase] = Field(min_length=2, max_length=2)

    @field_validator("cases")
    @classmethod
    def historical_pair(cls, cases):
        first, second = cases
        if first.case_id == second.case_id:
            raise ValueError("Duplicate dataset case identity")
        if first.source_revision == second.source_revision:
            raise ValueError("Historical regression pair requires two source revisions")
        if not any(case.issues for case in cases):
            raise ValueError("Historical regression pair has no catalogued issue")
        return cases


class Configuration(InputModel):
    model_key: str = Field(min_length=1)
    model_config_sha256: str = Field(pattern=SHA256)
    prompt_sha256: str = Field(pattern=SHA256)
    skills_sha256: str = Field(pattern=SHA256)
    tools_sha256: str = Field(pattern=SHA256)
    runtime_version: str = Field(min_length=1)
    environment_sha256: str = Field(pattern=SHA256)
    capture_kind: Literal["local_synthetic", "external_capture"]


class Measurements(InputModel):
    model_calls: int | None = Field(default=None, ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    elapsed_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class AllowedIncrease(InputModel):
    model_calls: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    elapsed_seconds: float = Field(ge=0, allow_inf_nan=False)


class ComparisonPolicy(InputModel):
    schema_version: Literal[1]
    baseline_report_sha256: str = Field(pattern=SHA256)
    max_increase: AllowedIncrease


class CaptureOrigin(InputModel):
    """Stable source identities; neither a signature nor recovery authority."""
    schema_version: Literal[1]
    scope: Literal["committed_review_observation"]
    session_id: str
    turn_id: str
    project_id: str
    root_task_id: str
    result_task_id: str
    commit_task_id: str
    snapshot_id: str
    binding_sha256: str = Field(pattern=SHA256)
    graph_input_sha256: str = Field(pattern=SHA256)
    result_asset_sha256: str = Field(pattern=SHA256)
    application_commit_sha256: str = Field(pattern=SHA256)
    model_calls_sha256: str = Field(pattern=SHA256)
    tool_trace_sha256: str = Field(pattern=SHA256)
    source_manifest_sha256: str = Field(pattern=SHA256)
    elapsed_scope: Literal["persisted_execution_envelope"]
    environment_source: Literal["benchmark_pre_run_declaration"]


class Capture(InputModel):
    schema_version: Literal[1]
    case_id: str
    dataset_sha256: str = Field(pattern=SHA256)
    result: FrameworkCognitiveResult
    configuration: Configuration
    measurements: Measurements
    origin: CaptureOrigin | None = None


class FindingJudgement(InputModel):
    statement: str = Field(min_length=1)
    evidence_refs: list[str]
    outcome: Literal["matched_issue", "false_positive", "valid_out_of_catalog"]
    issue_id: str | None

    @field_validator("statement")
    @classmethod
    def statement_must_contain_text(cls, value):
        if not value.strip():
            raise ValueError("Finding statement must contain non-whitespace text")
        return value


class Adjudication(InputModel):
    schema_version: Literal[1]
    capture_sha256: str = Field(pattern=SHA256)
    reviewer_id: str = Field(min_length=1)
    rubric_version: str
    all_findings_reviewed: Literal[True]
    findings: list[FindingJudgement]

    @field_validator("reviewer_id")
    @classmethod
    def reviewer_id_must_contain_text(cls, value):
        if not value.strip():
            raise ValueError("Adjudication reviewer_id must contain non-whitespace text")
        return value

    @field_validator("all_findings_reviewed", mode="before")
    @classmethod
    def reviewed_flag_must_be_strict_true(cls, value):
        if type(value) is not bool or value is not True:
            raise ValueError("all_findings_reviewed requires strict true")
        return value


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _decode_input(raw: str | bytes):
    # Preserve field uniqueness before schema validation or canonical hashing.
    def unique_fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON field in review quality input")
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=unique_fields)


def load_dataset(path: Path) -> dict:
    value = _decode_input(path.read_text(encoding="utf-8"))
    Dataset.model_validate(value)
    return value


def relative_path(value: str) -> bool:
    path = PurePosixPath(value)
    return bool(value) and not path.is_absolute() and not any(part in (".", "..") for part in value.split("/")) \
        and "\\" not in value and ":" not in value


def read_sources(case: dict, project_root: Path) -> dict[str, str]:
    selected = ReviewCase.model_validate(case)
    sources = {}
    for path, source in selected.files.items():
        if not relative_path(path) or not relative_path(source.repository_path):
            raise ValueError("Frozen source path is outside the declared relative scope")
        result = subprocess.run(["git", "show", f"{selected.source_revision}:{source.repository_path}"],
            cwd=project_root, capture_output=True, check=True)
        if hashlib.sha256(result.stdout).hexdigest() != source.sha256:
            raise ValueError("Frozen source digest differs from the declared revision")
        sources[path] = result.stdout.decode("utf-8")
    return sources


def location(reference: str, sources: dict[str, str]):
    match = re.fullmatch(r"([^:\r\n]+):([1-9][0-9]*)(?:-([1-9][0-9]*))?", reference)
    if match is None:
        return None
    path, first, last = match.groups()
    start, end = int(first), int(last or first)
    if not relative_path(path) or path not in sources or not 1 <= start <= end <= len(sources[path].splitlines()):
        return None
    return path, start, end


def evaluate(dataset: dict, captures: list[dict], adjudications: list[dict], project_root: Path) -> dict:
    selected = Dataset.model_validate(dataset)
    case_ids = [case.case_id for case in selected.cases]
    parsed_captures = TypeAdapter(list[Capture]).validate_python(captures, strict=True)
    parsed_judgements = TypeAdapter(list[Adjudication]).validate_python(adjudications, strict=True)
    captured = {}
    for raw, capture in zip(captures, parsed_captures):
        if capture.case_id not in case_ids or capture.dataset_sha256 != digest(dataset):
            raise ValueError("Capture dataset binding differs from the frozen catalogue")
        if capture.case_id in captured:
            raise ValueError("Duplicate capture for one case; preserve it in a new evaluation run")
        captured[capture.case_id] = (capture, digest(raw))
    known_capture_hashes = {item[1] for item in captured.values()}
    judged = {}
    for raw, judgement in zip(adjudications, parsed_judgements):
        if judgement.capture_sha256 not in known_capture_hashes or judgement.rubric_version != selected.rubric_version:
            raise ValueError("Adjudication binding differs from the captured run or rubric")
        if judgement.capture_sha256 in judged:
            raise ValueError("Duplicate adjudication for one capture")
        judged[judgement.capture_sha256] = (judgement, digest(raw))

    reports = []
    for raw_case, case in zip(dataset["cases"], selected.cases):
        sources = read_sources(raw_case, project_root)
        issues = {issue.issue_id: issue for issue in case.issues}
        if len(issues) != len(case.issues):
            raise ValueError("Duplicate known issue identity")
        expected_locations = {key: [location(ref, sources) for ref in issue.evidence_refs] for key, issue in issues.items()}
        if any(None in refs for refs in expected_locations.values()):
            raise ValueError("Known issue evidence does not match its frozen source")
        counts = dict.fromkeys(COUNTS, 0)
        report = {"case_id": case.case_id, "source_revision": case.source_revision,
            "source_sha256": case.source_manifest,
            "expected_issues": len(issues), "counts": counts, "precision": None, "recall": None}
        if case.case_id not in captured:
            reports.append({**report, "status": "not_run"})
            continue
        capture, capture_hash = captured[case.case_id]
        measurements = capture.measurements.model_dump()
        report.update(capture_sha256=capture_hash, configuration=capture.configuration.model_dump(), measurements=measurements)
        if capture.origin is not None:
            if capture.origin.source_manifest_sha256 != digest(case.source_manifest):
                raise ValueError("Capture source manifest differs from the frozen case")
            report["origin"] = capture.origin.model_dump()
        references = set(capture.result.evidence_refs)
        invalid = {ref for ref in references if location(ref, sources) is None}
        if capture_hash not in judged:
            counts["invalid_evidence"] = len(invalid)
            reports.append({**report, "status": "failed" if invalid else "pending_adjudication"})
            continue
        judgement, judgement_hash = judged[capture_hash]
        report["adjudication_sha256"] = judgement_hash
        found = set()
        for index, finding in enumerate(judgement.findings):
            if finding.statement not in capture.result.summary:
                raise ValueError("Adjudication statement is absent from the captured output")
            if not set(finding.evidence_refs) <= references:
                raise ValueError("Adjudication evidence is absent from the captured output")
            if finding.outcome == "matched_issue":
                if finding.issue_id not in issues:
                    raise ValueError("Adjudication names an unknown issue")
                counts["duplicates"] += finding.issue_id in found
                found.add(finding.issue_id)
                if not finding.evidence_refs:
                    invalid.add(f"missing_finding_evidence_{index}")
                for ref in finding.evidence_refs:
                    actual = location(ref, sources)
                    # A legitimate context range may surround the anchor line.
                    # Require overlap, without inventing an exact-line format.
                    if actual is None or not any(actual[0] == expected[0] and actual[1] <= expected[2] and expected[1] <= actual[2]
                        for expected in expected_locations[finding.issue_id]):
                        invalid.add(ref)
            else:
                if finding.issue_id is not None:
                    raise ValueError("Unmatched judgement cannot claim a catalogued issue")
                counts[finding.outcome] += 1
        counts.update(true_positive=len(found), false_negative=len(issues.keys() - found), invalid_evidence=len(invalid))
        denominator = counts["true_positive"] + counts["false_positive"] + counts["duplicates"]
        report["precision"] = counts["true_positive"] / denominator if denominator else None
        report["recall"] = len(found) / len(issues) if issues else None
        failed = any(counts[key] for key in ("false_positive", "false_negative", "duplicates", "invalid_evidence"))
        partial = counts["valid_out_of_catalog"] > 0 or any(value is None for value in measurements.values())
        reports.append({**report, "status": "failed" if failed else "partial" if partial else "passed"})
    # Prompt content and local endpoint fingerprints can vary by case.
    # Compare only declarations that describe the entire historical pair.
    configs = [capture.configuration for capture, _ in captured.values()]
    inconsistent = [field for field in ("capture_kind", "environment_sha256", "model_key", "runtime_version")
        if len({getattr(config, field) for config in configs}) > 1]
    status = "failed" if any(case["status"] == "failed" for case in reports) else (
        "passed" if not inconsistent and all(case["status"] == "passed" for case in reports) else "partial")
    return {"schema_version": 1, "dataset_id": selected.dataset_id, "dataset_sha256": digest(dataset),
        "scope": selected.scope, "status": status, "release_ready": False,
        "score_basis": "supplied_adjudication_bound_to_capture", "capture_authentication": "not_performed",
        "capture_kinds": sorted({config.capture_kind for config in configs}),
        **({"inconsistent_pair_fields": inconsistent} if inconsistent else {}),
        "counts": {key: sum(case["counts"][key] for case in reports) for key in COUNTS}, "cases": reports}


def read_baseline(path: Path, policy: ComparisonPolicy, dataset: dict) -> tuple[bytes, dict]:
    """Recompute the pinned score from this run's archived inputs before comparing it."""
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != policy.baseline_report_sha256:
        raise ValueError("Baseline report digest differs from the frozen policy")
    report = _decode_input(raw)
    if not isinstance(report, dict) or report.get("dataset_sha256") != digest(dataset):
        raise ValueError("Baseline must use the same frozen catalogue and rubric")
    originals = {name: _decode_input((path.parent / name).read_bytes())
        for name in ("dataset.json", "captures.json", "adjudications.json")}
    if (digest(originals["dataset.json"]) != report["dataset_sha256"]
            or {name: digest(value) for name, value in originals.items()} != report.get("input_artifacts")):
        raise ValueError("Baseline input artifacts differ from the archived score")
    score = evaluate(originals["dataset.json"], originals["captures.json"], originals["adjudications.json"], ROOT)
    # A previous comparison has a separate overall status. Only its independently
    # reproducible quality score and observations are the next run's baseline.
    archived = {key: report.get(key) for key in score}
    archived["status"] = report.get("quality_status", report.get("status"))
    if (digest(archived) != digest(score) or not isinstance(report.get("run_id"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", report["run_id"])
            or not isinstance(report.get("scorer_source_sha256"), str)
            or not re.fullmatch(SHA256, report["scorer_source_sha256"])):
        raise ValueError("Baseline score cannot be reproduced from the frozen inputs")
    return raw, report


def compare_runs(baseline: dict, candidate: dict, policy: ComparisonPolicy) -> dict:
    """Both inputs have been scored in the same frozen catalogue order."""
    cases = []
    limits = policy.max_increase.model_dump()
    for before, after in zip(baseline["cases"], candidate["cases"], strict=True):
        delta = {}
        for field in limits:
            old, new = (case.get("measurements", {}).get(field) for case in (before, after))
            if old is None or new is None:
                delta[field] = None
            elif field == "elapsed_seconds":
                delta[field] = float(Decimal(str(new)) - Decimal(str(old)))
            else:
                delta[field] = new - old
        exceeded = [key for key, limit in limits.items() if delta[key] is not None and delta[key] > limit]
        judged = all("adjudication_sha256" in case for case in (before, after))
        configs = [case.get("configuration") for case in (before, after)]
        traces = [case.get("origin", {}).get("tool_trace_sha256") for case in (before, after)]
        changes = sorted(key for key in configs[0] if configs[0][key] != configs[1][key]) if all(configs) else None
        cases.append({"case_id": after["case_id"], "baseline_status": before["status"],
            "candidate_status": after["status"], "measurement_delta": delta, "exceeded": exceeded,
            "configuration_changes": changes, "tool_trace_changed": traces[0] != traces[1] if all(traces) else None,
            "count_delta": {key: after["counts"][key] - before["counts"][key] for key in COUNTS} if judged else None})
    missing = bool(baseline.get("inconsistent_pair_fields")) or any(
        case["count_delta"] is None or None in case["measurement_delta"].values()
        or "capture_kind" in (case["configuration_changes"] or []) for case in cases)
    status = "failed" if candidate["status"] == "failed" or any(case["exceeded"] for case in cases) else (
        "partial" if missing or candidate["status"] != "passed" else "passed")
    return {"status": status, "baseline_run_id": baseline["run_id"],
        "baseline_report_sha256": policy.baseline_report_sha256,
        "captures": {"baseline": sum("capture_sha256" in case for case in baseline["cases"]),
            "candidate": sum("capture_sha256" in case for case in candidate["cases"]), "total_cases": len(cases)},
        "cases": cases}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--captures", type=Path, required=True)
    parser.add_argument("--adjudications", type=Path)
    parser.add_argument("--baseline-report", type=Path)
    parser.add_argument("--comparison-policy", type=Path)
    parser.add_argument("--output-root", type=Path, default=ROOT / "artifacts/review-quality")
    args = parser.parse_args()
    if bool(args.baseline_report) != bool(args.comparison_policy):
        parser.error("--baseline-report and --comparison-policy must be supplied together")
    folder = args.output_root / uuid4().hex
    folder.mkdir(parents=True)
    path = folder / "report.json"
    identity = {"run_id": folder.name, "scorer_source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    path.write_text(json.dumps({**identity, "status": "running", "release_ready": False}), encoding="utf-8")
    try:
        dataset = load_dataset(args.dataset)
        captures = _decode_input(args.captures.read_text(encoding="utf-8"))
        adjudications = _decode_input(args.adjudications.read_text(encoding="utf-8")) if args.adjudications else []
        report = evaluate(dataset, captures, adjudications, ROOT)
        # Keep validated input originals with this run. Replacing a caller's
        # input file later must not change the evidence for an earlier score.
        originals = {"dataset.json": dataset, "captures.json": captures, "adjudications.json": adjudications}
        for name, value in originals.items():
            (folder / name).write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        report["input_artifacts"] = {name: digest(value) for name, value in originals.items()}
        if args.baseline_report:
            policy_bytes = args.comparison_policy.read_bytes()
            policy_input = _decode_input(policy_bytes)
            policy = ComparisonPolicy.model_validate(policy_input)
            raw, baseline = read_baseline(args.baseline_report, policy, dataset)
            comparison = compare_runs(baseline, report, policy)
            comparison["policy_sha256"] = digest(policy_input)
            (folder / "baseline-report.json").write_bytes(raw)
            (folder / "comparison-policy.json").write_bytes(policy_bytes)
            report.update(quality_status=report["status"], comparison=comparison, status=comparison["status"])
    except subprocess.CalledProcessError as exc:
        # Retain both streams for the exact failed Git lookup without copying
        # them (or source/model text) into the summary JSON or terminal output.
        (folder / "command.stdout").write_bytes(exc.stdout or b"")
        (folder / "command.stderr").write_bytes(exc.stderr or b"")
        report = {"status": "failed", "release_ready": False, "error_type": type(exc).__name__,
            "operation": "git_show", "returncode": exc.returncode}
    except (ValueError, OSError) as exc:
        report = {"status": "failed", "release_ready": False, "error_type": type(exc).__name__,
            "operation": "evaluate_review_quality"}
    report.update(identity)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    print(json.dumps({"report": str(path), "status": report["status"], "release_ready": False}))
    return {"passed": 0, "failed": 1, "partial": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
