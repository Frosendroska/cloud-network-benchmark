from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

import pytest

from cloud_network_benchmark.acquisition import iter_source_windows
from cloud_network_benchmark.contracts import ArtifactInput, ArtifactRecord, Evidence, StringEvidence, VmRole
from cloud_network_benchmark.contracts.measurements import ClockMapping, CommandEvidence
from cloud_network_benchmark.lifecycle_bundle import bind_retrieved_acquisition_sources
from cloud_network_benchmark.measurement import run_measurement
from cloud_network_benchmark.native import NativeParse
from cloud_network_benchmark.validation import _command_findings, _coverage
from tests.integration.test_acquisition_producer import _build, _build_records, _command
from tests.f03_support import FakeClock, FakeProcesses, context, observation
from tests.unit.test_validation import make_input


@pytest.mark.parametrize(
    ("mode", "probe_seconds", "expected_complete", "clock_error_ms", "termination_seconds"),
    [("acceptance", 15, False, 100, None), ("acceptance", 20, True, 100, None),
     ("short_study", 65, False, 100, None), ("short_study", 70, True, 100, None),
     ("acceptance", 20, False, 100, 15), ("acceptance", 20, False, None, None)],
)
def test_idle_projection_requires_full_native_filter_envelope(
        repository_root, tmp_path, mode, probe_seconds, expected_complete,
        clock_error_ms, termination_seconds):
    """Replay producer-shaped source through binding, acquisition and coverage."""
    value = make_input(repository_root, mode_override=mode)
    unit = value.measurement_units[0]
    assert str(unit.phase) == "idle_latency"
    invocation = f"sockperf-{unit.unit_id}"
    anchor = datetime(2026, 10, 21, tzinfo=timezone.utc)
    anchor_ns = int(anchor.timestamp() * 1_000_000_000)
    mono_ns = 1_000_000_000
    termination_ns = mono_ns + (termination_seconds or probe_seconds) * 1_000_000_000
    row = {
        "format": 1, "tool": "sockperf", "semantics_id": "sockperf-3.10-enabled-v1",
        "invocation_id": invocation, "pid": 42, "boot_id": "12345678-1234-1234-1234-123456789abc",
        "clock": "CLOCK_MONOTONIC", "record_kind": "probe_window",
        "sender_enabled_ns": mono_ns, "receiver_enabled_ns": mono_ns + 100_000_000,
        "termination_ns": termination_ns, "native_filter_start_ns": mono_ns + 5_000_000_000,
        # This source shape has 100 ms receiver-enable skew and a 5 ms early
        # final filter boundary, producing the observed 105 ms shortfall.
        "native_filter_end_ns": termination_ns - 5_000_000, "termination_reason": "timer",
    }
    anchor_row = {
        "format": 1, "tool": "sockperf", "semantics_id": "sockperf-3.10-enabled-v1",
        "invocation_id": invocation, "pid": 42, "boot_id": row["boot_id"],
        "clock": "CLOCK_MONOTONIC", "record_kind": "clock_anchor",
        "mono_before_ns": mono_ns, "realtime_ns": anchor_ns,
        "mono_after_ns": mono_ns + 1_000,
    }
    log_bytes = b"sockperf native diagnostic\n" + b"".join(
        b"CNB_ACQ_V1 " + json.dumps(item, separators=(",", ":")).encode() + b"\n"
        for item in (anchor_row, row))
    native_bytes = b"synthetic native Sockperf CSV bytes\n"
    unit_root = tmp_path / "measurements" / unit.unit_id
    unit_root.mkdir(parents=True)
    log_path = unit_root / "sockperf-acquisition.stderr"
    native_path = unit_root / "sockperf.csv"
    log_path.write_bytes(log_bytes)
    native_path.write_bytes(native_bytes)

    declarations = [value.artifacts[f"{unit.unit_id}-sockperf-observation"],
                    value.artifacts[f"{unit.unit_id}-sockperf"]]
    records = []
    for declaration, path, payload in (
            (declarations[0], log_path, log_bytes), (declarations[1], native_path, native_bytes)):
        records.append(ArtifactRecord(artifact_id=declaration.artifact_id, path=declaration.path,
            kind=declaration.kind, producer=declaration.producer, unit_id=unit.unit_id,
            deployment_id=value.identity.deployment_id, closed=True,
            size_bytes=Evidence(value=len(payload)),
            sha256=StringEvidence(value=hashlib.sha256(payload).hexdigest()), retrieval_state="verified"))

    builds = [_build("sockperf", VmRole.VM_A, "vm-a-sockperf-build")]
    build_records = _build_records(tmp_path, value.identity.deployment_id, builds)
    records.extend(build_records)
    simple_command = _command(invocation, VmRole.VM_A, unit.unit_id, value.identity.deployment_id)
    command = CommandEvidence(schema_version=2, request=simple_command.request,
        result={"action_id": invocation, "outcome": "succeeded"}, producer=VmRole.VM_A,
        deployment_id=value.identity.deployment_id, unit_id=unit.unit_id,
        binary_version=StringEvidence(value="sockperf 3.10"), source_identity=StringEvidence(value="fixture"),
        monotonic_started=Evidence(value=1), monotonic_finished=Evidence(value=probe_seconds + 1))
    error = (Evidence(value=clock_error_ms) if clock_error_ms is not None
             else Evidence(unavailable_reason="source clock bound unavailable"))
    mapping = ClockMapping(vm_role=VmRole.VM_A, monotonic_seconds=1, utc_timestamp=anchor,
        estimated_error_ms=error, synchronization_source=StringEvidence(value="synthetic bounded source clock"))
    artifacts = dict(value.artifacts)
    for build, record in zip(builds, build_records):
        artifacts[record.artifact_id] = ArtifactInput(artifact_id=record.artifact_id, path=record.path,
            kind="build-identity", producer=build.role, unit_id=None, expectation="required")
    # Replay the legacy producer's exact enabled+5s timing choice. The new
    # projection replaces it only when native filter and clock bounds contain
    # the full nominal interval.
    legacy_start = anchor + timedelta(seconds=6.1 - 1)
    timings = [timing.model_copy(update={
        "measured_started_at": Evidence(value=legacy_start),
        "measured_finished_at": Evidence(value=legacy_start + timedelta(seconds=unit.measured_seconds)),
    }) if timing.unit_id == unit.unit_id else timing for timing in value.timings]
    value = type(value).model_validate({**value.model_dump(mode="python"), "commands": [command],
        "artifacts": artifacts, "timings": timings})
    bound, sources, unavailable = bind_retrieved_acquisition_sources(value=value, child_root=tmp_path,
        source_artifact_records=records, build_evidence=builds, receiver_command_evidence=[],
        clock_mappings=[mapping])
    assert len(sources) == 1
    source = sources[0]
    windows = list(iter_source_windows(tmp_path, source, records, [command], builds, [mapping]))
    assert len(windows) == 1
    window = windows[0]
    projected = bound.timings[0]
    interval = ("sockperf",
        mapping.utc_timestamp.timestamp() + window.start_earliest_ns / 1e9 - mapping.monotonic_seconds,
        mapping.utc_timestamp.timestamp() + window.end_latest_ns / 1e9 - mapping.monotonic_seconds)
    coverage = _coverage(bound, unit, NativeParse(), None, {unit.unit_id: ([interval], [])})

    if expected_complete:
        assert not unavailable
        assert projected.measured_started_at.value is not None
        assert projected.measured_finished_at.value is not None
        assert (projected.measured_finished_at.value - projected.measured_started_at.value).total_seconds() == unit.measured_seconds
        assert projected.measured_started_at.value.timestamp() >= (
            mapping.utc_timestamp.timestamp() + (row["native_filter_start_ns"] + 100_000_000) / 1e9 - 1)
        assert projected.measured_finished_at.value.timestamp() <= (
            mapping.utc_timestamp.timestamp() + (row["native_filter_end_ns"] - 100_000_000) / 1e9 - 1)
        assert coverage["active_probe_seconds"]["value"] == pytest.approx(unit.measured_seconds)
        assert coverage["complete"] is True
    else:
        if clock_error_ms is None:
            assert any("no bounded clock mapping" in reason for reason in unavailable.values())
        else:
            assert any("cannot contain the full nominal measured window" in reason for reason in unavailable.values())
        assert projected.measured_started_at.value == legacy_start
        assert coverage["complete"] is False
        if termination_seconds is None and clock_error_ms is not None:
            assert coverage["active_probe_seconds"]["value"] == pytest.approx(unit.measured_seconds - .105)


@pytest.mark.parametrize("mode", ["acceptance", "short_study"])
def test_real_producer_commands_match_validator_duration_contract(mode, repository_root, tmp_path):
    """The reviewed validator accepts real 20/70-second Sockperf commands."""
    campaign = observation(repository_root, mode)
    clock = FakeClock()
    produced = run_measurement(campaign, context(campaign, tmp_path),
        processes=FakeProcesses(clock), clock=clock)
    assert produced.outcome == "succeeded"
    value = make_input(repository_root, mode_override=mode)
    findings = _command_findings(value.model_copy(update={"commands": list(produced.command_evidence)}))
    idle_id = next(unit.unit_id for unit in value.measurement_units if str(unit.phase) == "idle_latency")
    duration_findings = [item for item in findings if item.code == "command.duration"]
    assert not duration_findings
    idle_command = next(command for command in produced.command_evidence
        if command.unit_id == idle_id and command.producer == VmRole.VM_A
        and "under-load" in command.request["argv"])
    assert idle_command.request["argv"][idle_command.request["argv"].index("-t") + 1] == (
        "20" if mode == "acceptance" else "70")
