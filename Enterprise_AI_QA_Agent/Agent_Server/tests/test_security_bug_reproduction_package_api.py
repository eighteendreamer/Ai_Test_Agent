"""Reusable, non-network security evidence fixture for schema tests."""
from __future__ import annotations

from src.modes.security_testing_mode.campaign_state import (
    EvidenceArtifact,
    FindingRecord,
    SecurityCampaign,
    VerificationAttempt,
)


def _verified_header_campaign(campaign_id: str) -> SecurityCampaign:
    target = "http://127.0.0.1:18080/headers"
    finding_id = f"finding-{campaign_id}"
    attempt_id = f"attempt-{campaign_id}"
    evidence_id = f"evidence-{campaign_id}"
    finding = FindingRecord(
        finding_id=finding_id,
        title="Missing X-Frame-Options response header",
        category="missing_control",
        surface_type="http",
        severity="low",
        confidence="confirmed",
        affected_target=target,
        description="Missing security header: x-frame-options",
        evidence_summary="The response omitted the X-Frame-Options header.",
        reproduction_steps=["Send a GET request to the owned endpoint."],
        recommendation="Configure the X-Frame-Options response header.",
        verification_level="confirmed",
        evidence_ids=[evidence_id],
        is_baseline_check=True,
    )
    attempt = VerificationAttempt(
        attempt_id=attempt_id,
        task_id=f"task-{campaign_id}",
        profile_key="http_headers_probe",
        target=target,
        status="succeeded",
        exit_code=0,
        stdout_summary="X-Frame-Options header was absent.",
        finding_ids=[finding_id],
        evidence_ids=[evidence_id],
        completed_at="2026-01-01T00:00:00+00:00",
    )
    return SecurityCampaign(
        campaign_id=campaign_id,
        target_fingerprint="fixture-response-headers",
        findings=[finding],
        verification_attempts=[attempt],
        evidence=[EvidenceArtifact(
            artifact_id=evidence_id,
            artifact_type="output",
            source_task_id=attempt.task_id,
            finding_id=finding_id,
            content="redacted response headers",
        )],
    )
