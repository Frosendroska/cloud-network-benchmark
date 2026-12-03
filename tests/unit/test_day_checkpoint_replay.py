from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from cloud_network_benchmark.contracts.artifacts import ArtifactRecord, SealedPrefixReceipt
from cloud_network_benchmark.contracts.common import Evidence, StringEvidence
from cloud_network_benchmark.contracts.measurements import CommandEvidence
from cloud_network_benchmark.day_checkpoint import publish_checkpoint
from cloud_network_benchmark.day_checkpoint_replay import (_record_hash,
    project_checkpoint_sources, verify_materialized_prefix)


def test_sealed_prefix_receipt_preserves_full_artifact_record_and_rejects_tampering(tmp_path):
    complete = b'Packet,Tx Time,Rx Time,Latency\n1,0.000000,0.001000,1000.0\n'
    full_source = complete + b"unfinished-final-row"
    path = "measurements/day/probes/probe-chunk-000001.csv"
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_bytes(complete)
    record = ArtifactRecord(artifact_id="day-probe-csv-probe-chunk-000001", path=path,
        kind="sockperf-csv", producer="vm_a", unit_id="probe-chunk-000001",
        deployment_id="run-aws-deployment", closed=True,
        size_bytes=Evidence[int](value=len(full_source)),
        sha256=StringEvidence(value=hashlib.sha256(full_source).hexdigest()),
        retrieval_state="verified")
    now = datetime.now(timezone.utc)
    receipt = SealedPrefixReceipt(schema_version=1, checkpoint_id="a" * 32,
        checkpoint_sequence=1, run_id="run-aws", deployment_id=record.deployment_id,
        provider="aws", artifact_id=record.artifact_id, path=record.path,
        kind=record.kind, producer="vm_a", source_role="vm_a", unit_id=record.unit_id,
        artifact_record_sha256=_record_hash(record), source_path="/var/lib/cnb/work/" + path,
        source_offset=len(complete), source_prefix_sha256=hashlib.sha256(complete).hexdigest(),
        copied_size_bytes=len(complete), copied_sha256=hashlib.sha256(complete).hexdigest(),
        command_action_ids=["sockperf-probe-chunk-000001"], copy_started_at=now,
        copy_finished_at=now)
    command = SimpleNamespace(request={"action_id": "sockperf-probe-chunk-000001"},
        result={"action_id": "sockperf-probe-chunk-000001"})
    identity = {"run_id": "run-aws", "deployment_id": record.deployment_id, "provider": "aws"}

    with pytest.raises(ValueError, match="materialized artifact size"):
        record.verify_materialized_file(tmp_path)
    verify_materialized_prefix(record, receipt, tmp_path, commands=[command], identity=identity)
    assert record.size_bytes.value == len(full_source)
    assert record.sha256.value == hashlib.sha256(full_source).hexdigest()

    changed = tmp_path / path
    changed.write_bytes(complete + b"\n")
    with pytest.raises(ValueError, match="projected bytes"):
        verify_materialized_prefix(record, receipt, tmp_path, commands=[command], identity=identity)

    altered_record = record.model_copy(update={"unit_id": "probe-chunk-000002"})
    with pytest.raises(ValueError, match="unchanged source artifact"):
        verify_materialized_prefix(altered_record, receipt, tmp_path, commands=[command], identity=identity)


def test_project_checkpoint_attaches_receipt_and_validation_keeps_artifact_record(repository_root, tmp_path):
    from tests.contract.test_day_artifact_identity import DAY, CHUNK_A, UNITS, _input
    from cloud_network_benchmark.contracts.common import StringEvidence
    from cloud_network_benchmark.contracts.artifacts import ArtifactRecord
    from cloud_network_benchmark.validation import _validate_artifacts

    source_root = tmp_path / "lost-source"
    source_root.mkdir()
    prefix = b"Packet,Tx Time,Rx Time,Latency\n1,0.000000,0.001000,1000.0\n"
    full = prefix + b"partial-tail"
    relative = "measurements/day/probes/probe-chunk-000001.csv"
    original_file = source_root / relative
    original_file.parent.mkdir(parents=True)
    original_file.write_bytes(full)
    record = ArtifactRecord(artifact_id="day-probe-csv-probe-chunk-000001",
        path=relative, kind="sockperf-csv", producer="vm_a", unit_id=CHUNK_A.unit_id,
        deployment_id="campaign-aws-deployment", closed=True,
        size_bytes=Evidence[int](value=len(full)),
        sha256=StringEvidence(value=hashlib.sha256(full).hexdigest()), retrieval_state="verified")
    command = CommandEvidence(schema_version=2,
        request={"action_id": f"sockperf-{CHUNK_A.unit_id}", "argv": ["sockperf", "under-load"]},
        result={"action_id": f"sockperf-{CHUNK_A.unit_id}", "outcome": "succeeded"},
        producer="vm_a", deployment_id=record.deployment_id, unit_id=CHUNK_A.unit_id,
        binary_version={"value": "sockperf-3.10"}, source_identity={"value": "synthetic-src"},
        monotonic_started={"value": 1.0}, monotonic_finished={"value": 2.0})
    value = _input([record]).model_copy(update={"child_result_root": str(source_root),
        "commands": [command]})
    identity = {"run_id": value.identity.run_id, "deployment_id": value.identity.deployment_id,
        "provider": str(value.provider)}
    checkpoint_root = tmp_path / "checkpoints"
    checkpoint_root.mkdir()
    now = datetime.now(timezone.utc)
    cp = publish_checkpoint(destination_root=checkpoint_root, identity=identity,
        source_offsets={f"vm_a/{relative}": len(prefix)},
        source_prefix_sha256={f"vm_a/{relative}": hashlib.sha256(prefix).hexdigest()},
        files={f"vm_a/{relative}": prefix}, command_provenance=[
            {"kind": "source_snapshot", "role": "vm_a", "path": "/var/lib/cnb/work/" + relative,
             "source_offset": len(prefix), "source_prefix_sha256": hashlib.sha256(prefix).hexdigest(),
             "action_ids": ["snapshot"]},
            {"kind": "command", "record": command.model_dump(mode="json")}],
        copy_started_at=now, copy_finished_at=now, maximum_bytes=4096,
        maximum_duration_seconds=10, maximum_io_bytes_per_second=4096,
        cleanup_deadline_epoch=time.time() + 60, monotonic_started=1, monotonic_finished=2)
    replay_root = tmp_path / "replay"
    replay, receipts = project_checkpoint_sources(checkpoint_root, value, replay_root)

    assert len(receipts) == 1 and replay.sealed_prefix_receipts == list(receipts)
    assert replay.artifact_records[0].model_dump() == record.model_dump()
    assert (replay_root / relative).read_bytes() == prefix
    findings, _records, _provenance = _validate_artifacts(replay)
    assert not any(item.code in {"artifact.integrity", "artifact.sealed_prefix_invalid"}
        and item.artifact_id == record.artifact_id for item in findings)


def test_projected_client_start_and_receiver_prefix_keep_cookie_and_incomplete_status(tmp_path):
    from tests.contract.test_day_artifact_identity import DAY, CHUNK_A, UNITS, _input
    from cloud_network_benchmark.contracts.artifacts import ArtifactRecord
    from cloud_network_benchmark.contracts.campaign import PhaseConfiguration
    from cloud_network_benchmark.contracts.common import Evidence, StringEvidence
    from cloud_network_benchmark.validation import _validate_artifacts
    from cloud_network_benchmark.contracts.measurements import CommandEvidence
    from cloud_network_benchmark.day_checkpoint import publish_checkpoint
    from cloud_network_benchmark.day_checkpoint_replay import project_checkpoint_sources
    import json

    root = tmp_path / "guest-loss"
    root.mkdir()
    cookie = "session-cookie-01"
    start = {"event": "start", "data": {"cookie": cookie,
        "test_start": {"protocol": "TCP", "num_streams": 1, "duration": 86400,
            "omit": 0, "reverse": False}}}
    client_prefix = (json.dumps(start, separators=(",", ":")) + "\n").encode()
    client_full = client_prefix + b'{"event":"interval"'
    receiver_interval = {"event": "interval", "data": {"streams": [{"sender": False,
        "start": 0, "end": 1, "seconds": 1, "bytes": 5000}]}}
    receiver_prefix = ((json.dumps(start, separators=(",", ":")) + "\n")
        + (json.dumps(receiver_interval, separators=(",", ":")) + "\n")).encode()
    receiver_full = receiver_prefix + b'{"event":"interval"'
    client_path = "measurements/day/iperf3-client.jsonl"
    receiver_path = "server-logs/iperf3-server.jsonl"
    client_target, receiver_target = root / client_path, root / receiver_path
    client_target.parent.mkdir(parents=True); receiver_target.parent.mkdir(parents=True)
    client_target.write_bytes(client_full); receiver_target.write_bytes(receiver_full)
    client_record = ArtifactRecord(artifact_id="day-iperf3-client", path=client_path,
        kind="iperf3-client-jsonl", producer="vm_a", unit_id=DAY.unit_id,
        deployment_id="campaign-aws-deployment", closed=True,
        size_bytes=Evidence[int](value=len(client_full)),
        sha256=StringEvidence(value=hashlib.sha256(client_full).hexdigest()), retrieval_state="verified")
    receiver_record = ArtifactRecord(artifact_id="iperf3_server_log", path=receiver_path,
        kind="iperf3-server-jsonl", producer="vm_b", unit_id=None,
        deployment_id="campaign-aws-deployment", closed=True,
        size_bytes=Evidence[int](value=len(receiver_full)),
        sha256=StringEvidence(value=hashlib.sha256(receiver_full).hexdigest()), retrieval_state="verified")
    client_command = CommandEvidence(schema_version=2,
        request={"action_id": f"iperf3-{DAY.unit_id}", "argv": ["iperf3", "-c", "10.0.0.2", "-t", "86400"]},
        result={"action_id": f"iperf3-{DAY.unit_id}", "outcome": "failed"},
        producer="vm_a", deployment_id=client_record.deployment_id, unit_id=DAY.unit_id,
        binary_version={"value": "iperf3-3.17.1"}, source_identity={"value": "iperf-source"},
        monotonic_started={"value": 10.0}, monotonic_finished={"value": 20.0})
    listener_command = CommandEvidence(schema_version=2,
        request={"action_id": "f02r-vm_b-listener-iperf3", "argv": ["sudo", "systemd-run", "iperf3"]},
        result={"action_id": "f02r-vm_b-listener-iperf3", "outcome": "succeeded"},
        producer="vm_b", deployment_id=client_record.deployment_id, unit_id=DAY.unit_id,
        binary_version={"value": "iperf3-3.17.1"}, source_identity={"value": "iperf-source"},
        monotonic_started={"unavailable_reason": "persistent listener start is F02 bootstrap evidence"},
        monotonic_finished={"unavailable_reason": "persistent listener start is F02 bootstrap evidence"})
    value = _input([client_record, receiver_record]).model_copy(update={
        "child_result_root": str(root), "commands": [client_command, listener_command]})
    identity = {"run_id": value.identity.run_id, "deployment_id": value.identity.deployment_id,
        "provider": str(value.provider)}
    cp_root = tmp_path / "sealed"
    cp_root.mkdir()
    now = datetime.now(timezone.utc)
    file_map = {f"vm_a/{client_path}": client_prefix, f"vm_b/{receiver_path}": receiver_prefix}
    offsets = {key: len(data) for key, data in file_map.items()}
    hashes = {key: hashlib.sha256(data).hexdigest() for key, data in file_map.items()}
    provenance = [
        {"kind": "source_snapshot", "role": "vm_a", "path": "/var/lib/cnb/work/" + client_path,
         "source_offset": offsets[f"vm_a/{client_path}"], "source_prefix_sha256": hashes[f"vm_a/{client_path}"], "action_ids": ["copy-a"]},
        {"kind": "source_snapshot", "role": "vm_b", "path": "/var/lib/cnb/work/" + receiver_path,
         "source_offset": offsets[f"vm_b/{receiver_path}"], "source_prefix_sha256": hashes[f"vm_b/{receiver_path}"], "action_ids": ["copy-b"]},
        {"kind": "command", "record": client_command.model_dump(mode="json")},
        {"kind": "command", "record": listener_command.model_dump(mode="json")},
    ]
    publish_checkpoint(destination_root=cp_root, identity=identity, source_offsets=offsets,
        source_prefix_sha256=hashes, files=file_map, command_provenance=provenance,
        copy_started_at=now, copy_finished_at=now, maximum_bytes=4096,
        maximum_duration_seconds=10, maximum_io_bytes_per_second=4096,
        cleanup_deadline_epoch=time.time() + 60, monotonic_started=1, monotonic_finished=2)

    replay, receipts = project_checkpoint_sources(cp_root, value, tmp_path / "replayed")
    assert len(receipts) == 2
    assert replay.artifact_records == value.artifact_records
    assert (Path(replay.child_result_root) / client_path).read_bytes() == client_prefix
    assert (Path(replay.child_result_root) / receiver_path).read_bytes() == receiver_prefix
    from cloud_network_benchmark.acquisition import _native_iperf_metadata
    metadata = _native_iperf_metadata(Path(replay.child_result_root) / client_path, cookie,
        Path(replay.child_result_root) / receiver_path)
    assert metadata and metadata["cookie"] == cookie and metadata["client_complete"] is False
    assert metadata["receiver_complete"] is False
    findings, _records, _provenance = _validate_artifacts(replay)
    projected_ids = {client_record.artifact_id, receiver_record.artifact_id}
    assert not any(item.artifact_id in projected_ids and item.code in {
        "artifact.integrity", "artifact.unverified", "artifact.sealed_prefix_invalid"}
        for item in findings)
    from cloud_network_benchmark.native import SourceRef, parse_iperf3
    receiver_file = Path(replay.child_result_root) / receiver_path
    parsed_receiver = parse_iperf3(receiver_file, format="jsonl", source=SourceRef(
        artifact_id=receiver_record.artifact_id, path=receiver_path,
        sha256=hashlib.sha256(receiver_file.read_bytes()).hexdigest()))
    assert parsed_receiver.receiver_intervals and parsed_receiver.receiver_intervals[0].bytes == 5000
