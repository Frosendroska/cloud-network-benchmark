from datetime import datetime, timedelta, timezone
import json
import time

import pytest

from cloud_network_benchmark.day_checkpoint import (
    DayCheckpointError, complete_jsonl_prefix, publish_checkpoint,
    reconstruct_checkpoint_chain, checkpoint_chain_state,
)


def test_receiver_prefix_keeps_only_complete_valid_records_and_resumes():
    first = b'{"event":"start"}\n{"event":"interval","n":1}\n{"event":"interval"'
    complete, offset, digest = complete_jsonl_prefix(first, maximum_bytes=4096)
    assert complete.endswith(b'"n":1}\n')
    second = first + b',"n":2}\n{"event":"interval"'
    delta, next_offset, next_digest = complete_jsonl_prefix(second, prior_offset=offset,
        prior_prefix_sha256=digest, maximum_bytes=4096)
    assert delta == b'{"event":"interval","n":2}\n'
    assert next_offset == len(second) - len(b'{"event":"interval"')
    assert next_digest != digest


@pytest.mark.parametrize("changed", [b'{"event":NaN}\n'])
def test_receiver_prefix_rejects_invalid_complete_line(changed):
    with pytest.raises(DayCheckpointError):
        complete_jsonl_prefix(changed, maximum_bytes=4096)


def test_receiver_prefix_rejects_source_rewrite_and_oversize():
    original = b'{"event":"start"}\n'
    with pytest.raises(DayCheckpointError, match="changed"):
        complete_jsonl_prefix(b'{"event":"other"}\n', prior_offset=len(original),
            prior_prefix_sha256="0" * 64, maximum_bytes=4096)
    with pytest.raises(DayCheckpointError, match="byte bound"):
        complete_jsonl_prefix(original, maximum_bytes=1)


def test_publish_checkpoint_is_atomic_immutable_and_preserves_older_checkpoints(tmp_path):
    now = datetime.now(timezone.utc)
    kwargs = dict(destination_root=tmp_path, identity={"run_id": "run-1", "deployment_id": "dep-1"},
        source_offsets={"receiver.jsonl": 18}, source_prefix_sha256={"receiver.jsonl": "a" * 64},
        files={"receiver.jsonl": b'{"event":"start"}\n'},
        command_provenance=[{"action_id": "iperf3-day", "argv": ["iperf3", "-t", "86400"]}],
        copy_started_at=now, copy_finished_at=now + timedelta(seconds=1), maximum_bytes=4096,
        maximum_duration_seconds=60, maximum_io_bytes_per_second=4096,
        cleanup_deadline_epoch=time.time() + 120,
        monotonic_started=10.0, monotonic_finished=11.0)
    first = publish_checkpoint(**kwargs)
    second = publish_checkpoint(**kwargs)
    assert first.is_dir() and second.is_dir() and first != second
    assert json.loads((first / "manifest.json").read_text())["identity"]["run_id"] == "run-1"
    assert (first / "receiver.jsonl").read_bytes() == kwargs["files"]["receiver.jsonl"]
    assert (first / "receiver.jsonl").stat().st_mode & 0o222 == 0
    assert {item.name for item in tmp_path.iterdir()} == {first.name, second.name}


def test_publish_checkpoint_refuses_elapsed_original_cleanup_cutoff(tmp_path):
    now = datetime.now(timezone.utc)
    with pytest.raises(DayCheckpointError, match="cleanup deadline"):
        publish_checkpoint(destination_root=tmp_path, identity={"run_id": "r"},
            source_offsets={"x.jsonl": 1}, source_prefix_sha256={"x.jsonl": "a" * 64},
            files={"x.jsonl": b"x"}, command_provenance=[{"action_id": "source"}],
            copy_started_at=now, copy_finished_at=now, maximum_bytes=10,
            maximum_duration_seconds=1, maximum_io_bytes_per_second=10,
            cleanup_deadline_epoch=0,
            monotonic_started=1, monotonic_finished=1)


def test_reconstruct_checkpoint_chain_verifies_offsets_and_digests(tmp_path):
    now = datetime.now(timezone.utc)
    identity = {"run_id": "chain-run", "deployment_id": "chain-deployment"}
    payloads = (b'{"event":"start"}\n', b'{"event":"interval"}\n')
    previous = None
    for sequence, addition in enumerate(payloads, 1):
        cumulative = b"".join(payloads[:sequence])
        path = "vm_b/iperf3-server.jsonl"
        checkpoint = publish_checkpoint(destination_root=tmp_path, identity=identity,
            source_offsets={path: len(cumulative)},
            source_prefix_sha256={path: __import__("hashlib").sha256(cumulative).hexdigest()},
            files={path: addition},
            command_provenance=[{"action_id": "iperf3-diagnostic-day"}],
            sequence=sequence, previous_checkpoint_id=previous,
            copy_started_at=now, copy_finished_at=now + timedelta(seconds=1),
            maximum_bytes=4096, maximum_duration_seconds=60,
            maximum_io_bytes_per_second=4096, cleanup_deadline_epoch=time.time() + 120,
            monotonic_started=float(sequence), monotonic_finished=float(sequence) + 1)
        previous = checkpoint.name
    assert reconstruct_checkpoint_chain(tmp_path, identity=identity) == {
        "vm_b/iperf3-server.jsonl": b"".join(payloads)}
    state = checkpoint_chain_state(tmp_path, identity=identity)
    assert state["sequence"] == 2 and state["checkpoint_id"] == previous
    assert state["offsets"][path] == len(b"".join(payloads))
    assert state["hashes"][path] == __import__("hashlib").sha256(b"".join(payloads)).hexdigest()


def test_failed_checkpoint_acquisition_keeps_prior_published_checkpoint(tmp_path):
    from types import SimpleNamespace
    from cloud_network_benchmark.day_checkpoint_runtime import DayCheckpointCoordinator

    now = datetime.now(timezone.utc)
    identity = {"run_id": "retained-run", "deployment_id": "retained-deployment", "provider": "aws"}
    original = b'{"event":"start"}\n'
    first = publish_checkpoint(destination_root=tmp_path, identity=identity,
        source_offsets={"vm_b/server.jsonl": len(original)},
        source_prefix_sha256={"vm_b/server.jsonl": __import__("hashlib").sha256(original).hexdigest()},
        files={"vm_b/server.jsonl": original},
        command_provenance=[{"action_id": "iperf3-day"}], copy_started_at=now,
        copy_finished_at=now + timedelta(seconds=1), maximum_bytes=4096,
        maximum_duration_seconds=60, maximum_io_bytes_per_second=4096,
        cleanup_deadline_epoch=time.time() + 120, monotonic_started=1.0, monotonic_finished=2.0)
    tick = [10.0]
    def monotonic():
        tick[0] += 0.1
        return tick[0]
    def failed_acquire(**_kwargs):
        raise OSError("simulated bounded copy interruption")
    coordinator = DayCheckpointCoordinator({"enabled": True, "destination_root": tmp_path,
        "cadence_seconds": 60, "maximum_checkpoint_bytes": 4096,
        "maximum_source_bytes": 4096, "maximum_transfer_seconds": 10,
        "maximum_io_bytes_per_second": 4096, "maximum_attempts": 110}, monotonic=monotonic,
        utc_now=lambda: now, acquire=failed_acquire)
    deadline = SimpleNamespace(remaining=lambda _clock, cleanup=False: 20.0,
        cap_expires_at=now + timedelta(minutes=5), cleanup_reserve_seconds=30)
    with pytest.raises(OSError, match="simulated bounded copy interruption"):
        coordinator(identity=identity, progress={"command_journal": [{"unit_id": "diagnostic-day"}]},
            deadline=deadline)
    assert first.is_dir()
    assert reconstruct_checkpoint_chain(tmp_path, identity=identity)["vm_b/server.jsonl"] == original
    assert {path.name for path in tmp_path.iterdir() if path.is_dir()
        and not path.name.startswith(".")} == {first.name}
