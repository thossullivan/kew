"""Flight Recorder proof-bundle projection tests."""

from __future__ import annotations

from kew.flight.evidence import (
    ArtifactDiff,
    ArtifactFile,
    FlightEvent,
    FlightTimeline,
)
from kew.service.runs import _proof_bundle_dto


def _timeline(*events: FlightEvent) -> FlightTimeline:
    return FlightTimeline(
        run_id="run-1",
        attempt_number=1,
        item_id="42",
        issue_num=42,
        source_tracker="github",
        source_id="42",
        sealed=True,
        through_seq=1,
        chain_head="a" * 64,
        chain_verified=True,
        artifact_node_id="artifact:1",
        runner_telemetry="structured",
        events=events,
        gaps=(),
        availability=(),
    )


def _diff(*paths: str) -> ArtifactDiff:
    return ArtifactDiff(
        node_id="artifact:1",
        run_id="run-1",
        attempt_number=1,
        base_sha="a" * 40,
        tree_sha="b" * 40,
        package_digest="sha256:" + "c" * 64,
        receipt_digest="sha256:" + "e" * 64,
        verification="verified",
        availability=(),
        text="",
        files=tuple(
            ArtifactFile(
                path=p,
                change="changed",
                mode="100644",
                digest="d" * 64,
                byte_length=10,
                text="",
                text_availability="available",
                detail="",
            )
            for p in paths
        ),
    )


def test_proof_bundle_none_when_no_sealed_diff() -> None:
    assert _proof_bundle_dto(None, None, _timeline()) is None


def test_proof_bundle_escalates_formal_spec_path_to_critical() -> None:
    dto = _proof_bundle_dto(_diff("specs/Budget.lean"), None, _timeline())
    assert dto is not None
    assert dto.tier == "critical"
    assert dto.merge_mode == "human_required"
    assert dto.eligible_for_auto_merge is False
    assert any("formal_spec" in r for r in dto.escalation_reasons)


def test_proof_bundle_marks_routine_eligible_when_host_attested_proofs_present() -> (
    None
):
    events = (
        FlightEvent(
            seq=1,
            timestamp="2026-12-22T12:00:00+00:00",
            kind="verify_completed",
            origin="evidence",
            producer_kind="host",
            producer_name="kew",
            producer_version="2.1",
            attested_by_host=True,
            sealed=True,
            facts={"passed": True},
        ),
        FlightEvent(
            seq=2,
            timestamp="2026-12-22T12:05:00+00:00",
            kind="adversarial_review_verdict",
            origin="attestation",
            producer_kind="host",
            producer_name="kew",
            producer_version="2.1",
            attested_by_host=True,
            sealed=True,
            facts={"verdict": "READY"},
        ),
    )
    dto = _proof_bundle_dto(
        _diff("kew/src/kew/wait_metrics.py"), None, _timeline(*events)
    )
    assert dto is not None
    assert dto.tier == "routine"
    assert dto.missing_proofs == []
    assert dto.eligible_for_auto_merge is True
