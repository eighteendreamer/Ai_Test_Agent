"""A real historical source pair; synthetic captures test the scorer only."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "tests/fixtures/code_review_quality_v1.json"
SOURCE = "src/application/deep_agents/read_only_backend.py"


def gate():
    return importlib.import_module("scripts.code_review_quality_gate")


def inputs():
    module = gate()
    dataset = module.load_dataset(DATASET)
    captures, judgements = [], []
    for case in dataset["cases"]:
        broken = case["case_id"] == "sample-boundary-before"
        summary = ("The sample truncates a valid UTF-8 character. The sample first reads the whole file."
            if broken else "Neither of the two catalogued sampling defects remains in this revision.")
        refs = [f"{SOURCE}:90", f"{SOURCE}:84"] if broken else []
        capture = {"schema_version": 1, "case_id": case["case_id"], "dataset_sha256": module.digest(dataset),
            "result": {"schema_version": 1, "scope": "cognitive_guidance_only", "summary": summary,
                "evidence_refs": refs, "limitations": ["Synthetic capture for scorer tests; no real provider run."]},
            "configuration": {"model_key": "synthetic-quality-fixture", "model_config_sha256": "1" * 64,
                "prompt_sha256": "2" * 64, "skills_sha256": "3" * 64, "tools_sha256": "4" * 64,
                "runtime_version": "deepagents-0.7.13", "environment_sha256": "5" * 64,
                "capture_kind": "local_synthetic"},
            "measurements": {"model_calls": 1, "input_tokens": 100, "output_tokens": 20, "elapsed_seconds": 0.1}}
        findings = [{"statement": "The sample truncates a valid UTF-8 character.",
            "evidence_refs": [refs[0]], "outcome": "matched_issue", "issue_id": "utf8-sample-eof"},
            {"statement": "The sample first reads the whole file.", "evidence_refs": [refs[1]],
                "outcome": "matched_issue", "issue_id": "unbounded-sample-io"}] if broken else []
        judgement = {"schema_version": 1, "capture_sha256": module.digest(capture),
            "reviewer_id": "scorer-test-fixture", "rubric_version": dataset["rubric_version"],
            "all_findings_reviewed": True, "findings": findings}
        captures.append(capture)
        judgements.append(judgement)
    return dataset, captures, judgements


def test_real_historical_source_pair_reproduces_the_catalogued_sampling_defects(tmp_path, monkeypatch):
    module = gate()
    dataset = module.load_dataset(DATASET)
    raw = b"a" * 65533 + b"\n" + "中\n".encode()
    source = tmp_path / "unicode.txt"
    source.write_bytes(raw)
    original_open = Path.open
    results = []
    for case in dataset["cases"]:
        frozen = module.read_sources(case, ROOT)
        code = frozen[SOURCE]
        namespace = {"__name__": "frozen_code_review_sample"}
        exec(compile(code, f"{case['source_revision']}:{SOURCE}", "exec"), namespace)
        backend = namespace["build_read_only_filesystem_backend"](tmp_path, max_file_size_mb=1)
        reads = []

        class ObservedRead:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.handle.close()

            def read(self, size=-1):
                reads.append(size)
                return self.handle.read(size)

        def observed_open(path, *args, **kwargs):
            handle = original_open(path, *args, **kwargs)
            return ObservedRead(handle) if path == source and (args[0] if args else kwargs.get("mode")) == "rb" else handle

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", observed_open)
            result = backend.read("/unicode.txt", offset=1, limit=1)
        results.append((result, reads))
    broken, fixed = results
    assert "Binary file" in broken[0].error and broken[1] == [-1]
    assert fixed[0].error is None and fixed[0].file_data["content"] == "中\n"
    assert fixed[1] == [65536]
    assert source.read_bytes() == raw


def test_independently_annotated_pair_scores_actual_counts_without_release_approval():
    dataset, captures, judgements = inputs()
    report = gate().evaluate(dataset, captures, judgements, ROOT)
    assert report["status"] == "passed" and report["release_ready"] is False
    assert report["counts"] == {"true_positive": 2, "false_positive": 0, "false_negative": 0,
        "duplicates": 0, "valid_out_of_catalog": 0, "invalid_evidence": 0}
    assert report["cases"][1]["precision"] is None and report["cases"][1]["recall"] is None
    assert report["capture_kinds"] == ["local_synthetic"]


@pytest.mark.parametrize(("field", "value"), [
    ("all_findings_reviewed", 1),
    ("all_findings_reviewed", 1.0),
    ("reviewer_id", "   "),
    ("statement", " "),
])
def test_adjudication_requires_strict_human_review_fields(field, value):
    dataset, captures, judgements = inputs()
    if field == "statement":
        judgements[0]["findings"][0][field] = value
    else:
        judgements[0][field] = value
    with pytest.raises(ValueError):
        gate().evaluate(dataset, captures, judgements, ROOT)


@pytest.mark.parametrize("variant", ["control_only", "broken_only", "extra", "same_revision", "no_known_issue"])
def test_cli_requires_an_actual_historical_regression_pair(tmp_path, variant):
    dataset, captures, judgements = inputs()
    cases = dataset["cases"]
    if variant in {"control_only", "broken_only"}:
        for items in (cases, captures, judgements):
            items.pop(0 if variant == "control_only" else 1)
    elif variant == "extra":
        cases.append({**cases[1], "case_id": "extra-control"})
        captures.append({**captures[1], "case_id": "extra-control"})
        judgements.append(deepcopy(judgements[1]))
    elif variant == "same_revision":
        cases[1].update(source_revision=cases[0]["source_revision"], files=cases[0]["files"])
    else:
        cases[0]["issues"] = []
        judgements[0]["findings"] = []
    for capture, judgement in zip(captures, judgements, strict=True):
        capture["dataset_sha256"] = gate().digest(dataset)
        judgement["capture_sha256"] = gate().digest(capture)
    command = [sys.executable, "-m", "scripts.code_review_quality_gate", "--output-root", str(tmp_path / "runs")]
    for name, data in (("dataset", dataset), ("captures", captures), ("adjudications", judgements)):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        command.extend([f"--{name}", str(path)])
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads(Path(json.loads(result.stdout)["report"]).read_bytes())
    assert report["status"] == "failed" and report["release_ready"] is False
    assert report["operation"] == "evaluate_review_quality" and "cases" not in report
    with pytest.raises(ValueError):
        gate().evaluate(dataset, captures, judgements, ROOT)


def test_missing_adjudication_or_capture_remains_partial():
    dataset, captures, judgements = inputs()
    report = gate().evaluate(dataset, captures, [], ROOT)
    assert report["status"] == "partial"
    assert all(case["status"] == "pending_adjudication" for case in report["cases"])
    assert report["counts"]["true_positive"] == 0
    report = gate().evaluate(dataset, captures[:1], judgements[:1], ROOT)
    assert report["status"] == "partial" and report["cases"][1]["status"] == "not_run"


@pytest.mark.parametrize("field", ["summary", "usage", "configuration", "dataset"])
def test_adjudication_cannot_be_reused_after_the_captured_run_changes(field):
    dataset, captures, judgements = inputs()
    if field == "summary":
        captures[0]["result"]["summary"] += " extra claim"
    elif field == "usage":
        captures[0]["measurements"]["model_calls"] = 2
    elif field == "configuration":
        captures[0]["configuration"]["prompt_sha256"] = "6" * 64
    else:
        dataset["rubric_version"] = "different-rubric"
    with pytest.raises(ValueError, match="binding|dataset|adjudication"):
        gate().evaluate(dataset, captures, judgements, ROOT)


@pytest.mark.parametrize("reference", [f"{SOURCE}:99999", "../private.txt:1", "C:/private.txt:1",
    "/private.txt:1", f"{SOURCE}:0", f"{SOURCE}:90-84", f"{SOURCE}:1"])
def test_invalid_or_irrelevant_evidence_does_not_pass_a_correct_diagnosis(reference):
    dataset, captures, judgements = inputs()
    captures[0]["result"]["evidence_refs"][0] = reference
    judgements[0]["findings"][0]["evidence_refs"] = [reference]
    judgements[0]["capture_sha256"] = gate().digest(captures[0])
    report = gate().evaluate(dataset, captures, judgements, ROOT)
    assert report["status"] == "failed" and report["counts"]["invalid_evidence"] == 1
    assert report["counts"]["true_positive"] == 2  # semantic judgement and citation correctness are separate


@pytest.mark.parametrize("issue_index,line_range", [(0, "89-91"), (0, "84-92"), (1, "82-85")])
def test_legal_context_ranges_containing_the_issue_anchor_are_accepted(issue_index, line_range):
    dataset, captures, judgements = inputs()
    reference = f"{SOURCE}:{line_range}"
    captures[0]["result"]["evidence_refs"][issue_index] = reference
    judgements[0]["findings"][issue_index]["evidence_refs"] = [reference]
    judgements[0]["capture_sha256"] = gate().digest(captures[0])
    report = gate().evaluate(dataset, captures, judgements, ROOT)
    assert report["status"] == "passed" and report["counts"]["invalid_evidence"] == 0


def test_empty_finding_list_is_not_a_pass_for_the_broken_revision():
    dataset, captures, judgements = inputs()
    captures[0]["result"].update(summary="No issues found.", evidence_refs=[])
    judgements[0].update(capture_sha256=gate().digest(captures[0]), findings=[])
    report = gate().evaluate(dataset, captures, judgements, ROOT)
    assert report["status"] == "failed" and report["counts"]["false_negative"] == 2


@pytest.mark.parametrize("outcome", ["false_positive", "valid_out_of_catalog", "duplicate"])
def test_additional_claims_preserve_false_positive_duplicate_and_unknown_truth(outcome):
    dataset, captures, judgements = inputs()
    if outcome == "duplicate":
        judgements[0]["findings"].append(deepcopy(judgements[0]["findings"][0]))
    else:
        captures[1]["result"]["summary"] += " Another finding."
        judgements[1]["findings"].append({"statement": "Another finding.", "evidence_refs": [],
            "outcome": outcome, "issue_id": None})
        judgements[1]["capture_sha256"] = gate().digest(captures[1])
    report = gate().evaluate(dataset, captures, judgements, ROOT)
    assert report["counts"]["false_positive"] == (outcome == "false_positive")
    assert report["counts"]["duplicates"] == (outcome == "duplicate")
    assert report["counts"]["valid_out_of_catalog"] == (outcome == "valid_out_of_catalog")
    assert report["status"] == ("partial" if outcome == "valid_out_of_catalog" else "failed")


def test_annotation_must_refer_to_actual_output_and_a_known_issue():
    dataset, captures, judgements = inputs()
    judgements[0]["findings"][0]["statement"] = "Statement never generated by the reviewer."
    with pytest.raises(ValueError, match="statement"):
        gate().evaluate(dataset, captures, judgements, ROOT)
    judgements[0]["findings"][0]["statement"] = "The sample truncates a valid UTF-8 character."
    judgements[0]["findings"][0]["issue_id"] = "unknown-issue"
    with pytest.raises(ValueError, match="issue"):
        gate().evaluate(dataset, captures, judgements, ROOT)


def test_missing_measurements_are_not_fabricated_as_zero():
    dataset, captures, judgements = inputs()
    captures[0]["measurements"] = {}
    judgements[0]["capture_sha256"] = gate().digest(captures[0])
    report = gate().evaluate(dataset, captures, judgements, ROOT)
    assert report["status"] == "partial"
    assert report["cases"][0]["measurements"] == {
        "model_calls": None, "input_tokens": None, "output_tokens": None, "elapsed_seconds": None}


def test_source_drift_and_duplicate_captures_are_rejected():
    dataset, captures, judgements = inputs()
    with pytest.raises(ValueError, match="[Dd]uplicate"):
        gate().evaluate(dataset, captures + captures[:1], judgements, ROOT)
    dataset["cases"][0]["files"][SOURCE]["sha256"] = "0" * 64
    for capture in captures:
        capture["dataset_sha256"] = gate().digest(dataset)
    for capture, judgement in zip(captures, judgements):
        judgement["capture_sha256"] = gate().digest(capture)
    with pytest.raises(ValueError, match="source.*digest"):
        gate().evaluate(dataset, captures, judgements, ROOT)


@pytest.mark.parametrize("adjudicated", [False, True])
def test_capture_origin_must_match_the_selected_revision_even_after_adjudication(adjudicated):
    dataset, captures, judgements = inputs()
    # Reproduce §1228's two distinct file manifests without storing session data.
    for case, capture, judgement in zip(dataset["cases"], captures, judgements):
        origin = {name: "1" * 64 for name in gate().CaptureOrigin.model_fields if name.endswith("_sha256")}
        origin.update({name: case["case_id"] for name in gate().CaptureOrigin.model_fields if name.endswith("_id")})
        origin.update(schema_version=1, scope="committed_review_observation",
            elapsed_scope="persisted_execution_envelope", environment_source="benchmark_pre_run_declaration",
            source_manifest_sha256=gate().digest({key: item["sha256"] for key, item in case["files"].items()}))
        capture["origin"] = origin
        judgement["capture_sha256"] = gate().digest(capture)
    decisions = judgements if adjudicated else []
    assert gate().evaluate(dataset, captures, decisions, ROOT)["status"] == ("passed" if adjudicated else "partial")
    captures[0]["origin"] = deepcopy(captures[1]["origin"])
    judgements[0]["capture_sha256"] = gate().digest(captures[0])
    with pytest.raises(ValueError, match="source manifest"):
        gate().evaluate(dataset, captures, decisions, ROOT)


@pytest.mark.parametrize(("field", "value"), [
    ("capture_kind", "external_capture"), ("model_key", "other-model"),
    ("environment_sha256", "9" * 64), ("runtime_version", "different-release"),
])
def test_mixed_review_pair_cannot_pass_as_one_run_or_baseline(tmp_path, field, value):
    dataset, captures, judgements = inputs()
    captures[1]["configuration"].update(prompt_sha256="a" * 64, model_config_sha256="b" * 64)
    judgements[1]["capture_sha256"] = gate().digest(captures[1])
    candidate = gate().evaluate(dataset, captures, judgements, ROOT)
    assert candidate["status"] == "passed"
    captures[1]["configuration"][field] = value
    judgements[1]["capture_sha256"] = gate().digest(captures[1])
    paths = [tmp_path / name for name in ("captures.json", "adjudications.json")]
    for path, data in zip(paths, (captures, judgements)):
        path.write_text(json.dumps(data), encoding="utf-8")
    process = subprocess.run([sys.executable, "-m", "scripts.code_review_quality_gate",
        "--dataset", str(DATASET), "--captures", str(paths[0]), "--adjudications", str(paths[1]),
        "--output-root", str(tmp_path / "runs")], cwd=ROOT, capture_output=True, text=True)
    assert process.returncode == 2, process.stdout + process.stderr
    path = Path(json.loads(process.stdout)["report"])
    policy = gate().ComparisonPolicy(schema_version=1, baseline_report_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        max_increase=dict.fromkeys(gate().Measurements.model_fields, 0))
    _, mixed = gate().read_baseline(path, policy, dataset)
    assert mixed["status"] == "partial" and mixed["release_ready"] is False
    assert mixed["inconsistent_pair_fields"] == [field] and mixed["counts"] == candidate["counts"]
    assert all(case["status"] == "passed" for case in mixed["cases"])
    assert gate().compare_runs(mixed, candidate, policy)["status"] == "partial"
    assert gate().compare_runs(mixed, mixed, policy)["status"] == "partial"
    judgements[0]["findings"] = []
    assert gate().evaluate(dataset, captures, judgements, ROOT)["status"] == "failed"


def test_cli_compares_frozen_review_runs_without_averaging_away_one_regression(tmp_path):
    _, captures, judgements = inputs()
    paths = [tmp_path / name for name in ("captures.json", "adjudications.json", "policy.json")]

    def score(expected, *options):
        for path, value in zip(paths, (captures, judgements)):
            path.write_text(json.dumps(value), encoding="utf-8")
        result = subprocess.run([sys.executable, "-m", "scripts.code_review_quality_gate",
            "--dataset", str(DATASET), "--captures", str(paths[0]), "--adjudications", str(paths[1]),
            "--output-root", str(tmp_path / "runs"), *options], cwd=ROOT, capture_output=True, text=True)
        assert result.returncode == expected, result.stdout + result.stderr
        return Path(json.loads(result.stdout)["report"])

    baseline = score(0)
    saved = baseline.read_bytes()
    policy = {"schema_version": 1, "baseline_report_sha256": hashlib.sha256(saved).hexdigest(),
        "max_increase": {"model_calls": 0, "input_tokens": 0, "output_tokens": 1, "elapsed_seconds": 0}}
    paths[2].write_bytes(json.dumps(policy, separators=(",", ":")).encode())
    options = ("--baseline-report", str(baseline), "--comparison-policy", str(paths[2]))
    for capture, judgement, count in zip(captures, judgements, (22, 18)):
        capture["measurements"].update(output_tokens=count)
        capture["configuration"]["model_key"] = "candidate"
        judgement["capture_sha256"] = gate().digest(capture)
    path = score(1, *options)
    report = json.loads(path.read_bytes())
    assert report["status"] == "failed" and report["quality_status"] == "passed"
    assert report["release_ready"] is False and baseline.read_bytes() == saved
    assert (path.parent / "baseline-report.json").read_bytes() == saved
    assert (path.parent / "comparison-policy.json").read_bytes() == paths[2].read_bytes()
    assert json.loads((path.parent / "comparison-policy.json").read_bytes()) == policy
    comparison = report["comparison"]
    assert comparison["policy_sha256"] == gate().digest(policy)
    assert comparison["baseline_run_id"] == baseline.parent.name
    first, second = comparison["cases"]
    assert first["exceeded"] == ["output_tokens"] and second["exceeded"] == []
    assert [item["measurement_delta"]["output_tokens"] for item in (first, second)] == [2, -2]
    assert first["configuration_changes"] == ["model_key"] and first["tool_trace_changed"] is None
    assert first["count_delta"]["false_negative"] == 0
    assert comparison["captures"] == {"baseline": 2, "candidate": 2, "total_cases": 2}
    assert b"The sample truncates" not in path.read_bytes()
    captures[0]["measurements"]["output_tokens"] = 21
    judgements[0]["capture_sha256"] = gate().digest(captures[0])
    assert json.loads(score(0, *options).read_bytes())["status"] == "passed"
    judgements.clear()
    partial = json.loads(score(2, *options).read_bytes())
    assert partial["status"] == "partial" and partial["comparison"]["cases"][0]["count_delta"] is None
    assert baseline.read_bytes() == saved


@pytest.mark.parametrize("target", ["dataset", "captures", "adjudications", "baseline", "archive", "policy"])
def test_cli_rejects_conflicting_duplicate_fields_before_scoring_or_replaying(tmp_path, target):
    dataset, captures, judgements = inputs()
    originals = {"dataset": dataset, "captures": captures, "adjudications": judgements}
    baseline = gate().evaluate(dataset, captures, judgements, ROOT)
    baseline.update(run_id="1" * 32, scorer_source_sha256="2" * 64,
        input_artifacts={name + ".json": gate().digest(value) for name, value in originals.items()})
    archive = tmp_path / "archive"
    archive.mkdir()
    paths = {name: tmp_path / (name + ".json") for name in originals}
    paths.update(baseline=archive / "report.json", archive=archive / "adjudications.json",
                 policy=tmp_path / "policy.json")
    for name, value in originals.items():
        paths[name].write_text(json.dumps(value), encoding="utf-8")
        (archive / paths[name].name).write_bytes(paths[name].read_bytes())
    paths["baseline"].write_text(json.dumps(baseline), encoding="utf-8")
    fields = {"dataset": ("schema_version", "false"), "captures": ("output_tokens", "999"),
              "adjudications": ("all_findings_reviewed", "false"), "baseline": ("status", '"failed"'),
              "archive": ("all_findings_reviewed", "false"), "policy": ("model_calls", "-1")}
    field, first = fields[target]

    def add_conflict():
        raw = paths[target].read_text(encoding="utf-8")
        key = json.dumps(field) + ":"
        assert key in raw
        paths[target].write_text(raw.replace(key, f"{key} {first}, {key}", 1), encoding="utf-8")

    if target != "policy":
        add_conflict()
    policy = {"schema_version": 1, "baseline_report_sha256": hashlib.sha256(paths["baseline"].read_bytes()).hexdigest(),
              "max_increase": {"model_calls": 0, "input_tokens": 0, "output_tokens": 0, "elapsed_seconds": 0}}
    paths["policy"].write_text(json.dumps(policy), encoding="utf-8")
    if target == "policy":
        add_conflict()
    result = subprocess.run([sys.executable, "-m", "scripts.code_review_quality_gate",
        "--dataset", str(paths["dataset"]), "--captures", str(paths["captures"]),
        "--adjudications", str(paths["adjudications"]), "--baseline-report", str(paths["baseline"]),
        "--comparison-policy", str(paths["policy"]), "--output-root", str(tmp_path / "runs")],
        cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads(Path(json.loads(result.stdout)["report"]).read_bytes())
    assert report["status"] == "failed" and report["release_ready"] is False
    assert report["error_type"] == "ValueError" and report["operation"] == "evaluate_review_quality"
    assert "cases" not in report and "comparison" not in report


@pytest.mark.parametrize("drift", ["digest", "archive", "score", "dataset", "unscored"])
def test_baseline_replays_its_original_inputs_before_comparison(tmp_path, drift):
    dataset, captures, judgements = inputs()
    values = {"dataset.json": dataset, "captures.json": captures, "adjudications.json": judgements}
    for name, value in values.items():
        (tmp_path / name).write_text(json.dumps(value), encoding="utf-8")
    report = gate().evaluate(dataset, captures, judgements, ROOT)
    report.update(run_id="1" * 32, scorer_source_sha256="2" * 64,
        input_artifacts={name: gate().digest(value) for name, value in values.items()})
    if drift == "score":
        report["cases"][0]["measurements"]["model_calls"] += 1
    elif drift == "dataset":
        dataset["rubric_version"] = "different-rubric"
    elif drift == "archive":
        (tmp_path / "captures.json").write_bytes(b"[]")
    elif drift == "unscored":
        report["status"] = "running"
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    policy = gate().ComparisonPolicy(schema_version=1,
        baseline_report_sha256="3" * 64 if drift == "digest" else hashlib.sha256(path.read_bytes()).hexdigest(),
        max_increase=dict.fromkeys(gate().Measurements.model_fields, 0))
    with pytest.raises(ValueError, match="Baseline"):
        gate().read_baseline(path, policy, dataset)


@pytest.mark.parametrize("variant", ["missing", "unmeasured", "different_kind", "candidate_failed", "boundary"])
def test_comparison_preserves_missing_observations_and_quality_failures(variant):
    dataset, captures, judgements = inputs()
    baseline = gate().evaluate(dataset, captures, judgements, ROOT)
    baseline["run_id"] = "1" * 32
    policy = gate().ComparisonPolicy(schema_version=1, baseline_report_sha256="2" * 64,
        max_increase={"model_calls": 0, "input_tokens": 0, "output_tokens": 0, "elapsed_seconds": 0.2})
    if variant == "missing":
        captures.pop()
        judgements.pop()
    elif variant == "unmeasured":
        captures[0]["measurements"]["input_tokens"] = None
    elif variant == "different_kind":
        captures[0]["configuration"]["capture_kind"] = "external_capture"
    elif variant == "candidate_failed":
        judgements[0]["findings"] = []
    else:
        captures[0]["measurements"]["elapsed_seconds"] = 0.3
    judgements[0]["capture_sha256"] = gate().digest(captures[0])
    candidate = gate().evaluate(dataset, captures, judgements, ROOT)
    result = gate().compare_runs(baseline, candidate, policy)
    assert result["status"] == {"candidate_failed": "failed", "boundary": "passed"}.get(variant, "partial")
    first, second = result["cases"]
    if variant == "missing":
        assert result["captures"]["candidate"] == 1 and second["count_delta"] is None
        assert all(value is None for value in second["measurement_delta"].values())
    elif variant == "unmeasured":
        assert first["measurement_delta"]["input_tokens"] is None
    elif variant == "candidate_failed":
        assert first["count_delta"]["false_negative"] == 2
    elif variant == "boundary":
        assert first["measurement_delta"]["elapsed_seconds"] == 0.2


def test_cli_creates_new_reports_and_never_overwrites_prior_results(tmp_path):
    dataset, captures, judgements = inputs()
    capture_path, judgement_path = tmp_path / "captures.json", tmp_path / "adjudications.json"
    capture_path.write_text(json.dumps(captures), encoding="utf-8")
    judgement_path.write_text(json.dumps(judgements), encoding="utf-8")
    args = [sys.executable, "-m", "scripts.code_review_quality_gate", "--dataset", str(DATASET),
        "--captures", str(capture_path), "--adjudications", str(judgement_path),
        "--output-root", str(tmp_path / "reports")]
    first = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
    assert first.returncode == 0, first.stdout + first.stderr
    original, = (tmp_path / "reports").glob("*/report.json")
    saved = original.read_bytes()
    judgements[0]["findings"] = []
    judgement_path.write_text(json.dumps(judgements), encoding="utf-8")
    second = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
    assert second.returncode == 1, second.stdout + second.stderr
    assert original.read_bytes() == saved and len(list((tmp_path / "reports").glob("*/report.json"))) == 2
    assert json.loads((original.parent / "dataset.json").read_text(encoding="utf-8")) == dataset
    assert json.loads((original.parent / "captures.json").read_text(encoding="utf-8")) == captures
    archived = json.loads((original.parent / "adjudications.json").read_text(encoding="utf-8"))
    assert len(archived[0]["findings"]) == 2 and judgements[0]["findings"] == []
    first_report = json.loads(saved)
    assert first_report["run_id"] == original.parent.name
    assert first_report["scorer_source_sha256"] == hashlib.sha256(Path(gate().__file__).read_bytes()).hexdigest()
    for name, expected_digest in first_report["input_artifacts"].items():
        assert gate().digest(json.loads((original.parent / name).read_text(encoding="utf-8"))) == expected_digest
    combined = b"".join(p.read_bytes() for p in (tmp_path / "reports").glob("*/report.json"))
    assert b"The sample truncates" not in combined  # reports contain counts/hashes, not captured source/output


@pytest.mark.parametrize("target", ["dataset", "capture", "adjudication"])
def test_boolean_versions_cannot_impersonate_the_frozen_integer_format(target):
    dataset, captures, judgements = inputs()
    selected = dataset if target == "dataset" else captures[0] if target == "capture" else judgements[0]
    selected["schema_version"] = True
    for capture in captures:
        capture["dataset_sha256"] = gate().digest(dataset)
    for capture, judgement in zip(captures, judgements):
        judgement["capture_sha256"] = gate().digest(capture)
    with pytest.raises(ValueError, match="version"):
        gate().evaluate(dataset, captures, judgements, ROOT)


@pytest.mark.parametrize("target", ["captures", "adjudications"])
@pytest.mark.parametrize("invalid", [{}, None])
def test_non_list_envelopes_are_invalid_instead_of_an_empty_success_or_pending_result(target, invalid):
    dataset, captures, judgements = inputs()
    with pytest.raises(ValueError):
        gate().evaluate(dataset, invalid if target == "captures" else captures,
            invalid if target == "adjudications" else judgements, ROOT)


def test_cli_keeps_both_git_error_streams_with_a_safe_failure_report(tmp_path):
    dataset, captures, judgements = inputs()
    dataset["cases"][0]["source_revision"] = "0" * 40
    path = tmp_path / "unavailable-source.json"
    path.write_text(json.dumps(dataset), encoding="utf-8")
    capture_path = tmp_path / "no-captures.json"
    capture_path.write_text("[]", encoding="utf-8")
    process = subprocess.run([sys.executable, "-m", "scripts.code_review_quality_gate", "--dataset", str(path),
        "--captures", str(capture_path), "--output-root", str(tmp_path / "reports")],
        cwd=ROOT, capture_output=True, text=True)
    assert process.returncode == 1, process.stdout + process.stderr
    report_path, = (tmp_path / "reports").glob("*/report.json")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["error_type"] == "CalledProcessError" and report["operation"] == "git_show"
    assert (report_path.parent / "command.stdout").is_file()
    assert "fatal:" in (report_path.parent / "command.stderr").read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("case_index", [0, 1])
async def test_official_graph_reads_the_frozen_source_and_preserves_unmeasured_usage(tmp_path, case_index):
    from time import perf_counter
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from src.application.deep_agents import DeepAgentRuntimeAdapter, DeepAgentRuntimeRequest

    dataset, captures, judgements = inputs()
    case, capture = dataset["cases"][case_index], captures[case_index]
    frozen = gate().read_sources(case, ROOT)[SOURCE]
    source = tmp_path / SOURCE
    source.parent.mkdir(parents=True)
    source.write_bytes(frozen.encode("utf-8"))
    calls = []

    class EvidenceModel(BaseChatModel):
        @property
        def _llm_type(self):
            return "quality-capture-integration-fixture"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, *args, **kwargs):
            raise AssertionError("The graph must use the asynchronous fixture path")

        async def _agenerate(self, messages, **kwargs):
            calls.append(messages)
            tools = [item for item in messages if isinstance(item, ToolMessage)]
            if tools:
                tool, = tools
                assert tool.status == "success"
                assert ("sample.decode" if case_index == 0 else "getincrementaldecoder") in tool.content
                reply = AIMessage(content="", tool_calls=[{"id": "quality-result", "name": "FrameworkCognitiveResult",
                    "args": capture["result"]}])
            else:
                reply = AIMessage(content="", tool_calls=[{"id": "historical-source", "name": "read_file",
                    "args": {"file_path": "/" + SOURCE}}])
            return ChatResult(generations=[ChatGeneration(message=reply)])

    async def resolve(_key):
        return EvidenceModel()

    started = perf_counter()
    result = await DeepAgentRuntimeAdapter(model_resolver=resolve).execute(DeepAgentRuntimeRequest(
        session_id="quality-session", turn_id="quality-turn", trace_id="quality-trace", model_key="local-synthetic",
        system_prompt="Review only the two catalogued file-sampling contracts.",
        messages=[{"role": "user", "content": "Read the frozen source before reporting."}],
        context={"project_root": str(tmp_path)}, read_only_filesystem_enabled=True, structured_output_version=1))
    assert len(calls) == 2 and result.metadata["structured_result"] == capture["result"]
    capture["result"] = result.metadata["structured_result"]
    capture["measurements"] = {"model_calls": len(calls), "elapsed_seconds": perf_counter() - started}
    judgements[case_index]["capture_sha256"] = gate().digest(capture)
    report = gate().evaluate(dataset, captures, judgements, ROOT)
    assert report["status"] == "partial" and report["counts"]["true_positive"] == 2
    assert report["cases"][case_index]["measurements"]["input_tokens"] is None
    assert report["cases"][case_index]["measurements"]["output_tokens"] is None
    assert source.read_bytes() == frozen.encode("utf-8")
