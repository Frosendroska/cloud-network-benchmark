from __future__ import annotations

import hashlib
import json
import re
import shlex
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from cloud_network_benchmark.day_checkpoint import reconstruct_checkpoint_chain
from cloud_network_benchmark.day_checkpoint_runtime import DayCheckpointCoordinator
from cloud_network_benchmark.lifecycle_remote import acquire_day_checkpoint_sources
from tests.fixtures.f02r.support import connection, deadline, result


def test_actual_bounded_acquisition_fake_transport_checkpoint_loss_and_native_replay(tmp_path):
    connected = connection(tmp_path)
    workspace = "/var/lib/cnb/work"
    chunk = "probe-chunk-000001"
    csv_path = f"{workspace}/measurements/day/probes/{chunk}.csv"
    chunk_obs = f"{workspace}/measurements/day/probes/{chunk}.acquisition.stderr"
    client_path = f"{workspace}/measurements/day/iperf3-client.jsonl"
    client_obs = f"{workspace}/measurements/day/iperf3-acquisition.stderr"
    server_path = f"{workspace}/server-logs/iperf3-server.jsonl"
    server_obs = f"{workspace}/server-logs/iperf3-server.err"
    client_start = {"event": "start", "data": {"cookie": "session-cookie-01",
        "test_start": {"protocol": "TCP", "num_streams": 1, "duration": 86400,
            "omit": 0, "reverse": False}}}
    server_start = {"event": "start", "data": client_start["data"]}
    receiver_interval = {"event": "interval", "data": {"streams": [{"sender": False,
        "start": 0.0, "end": 1.0, "seconds": 1.0, "bytes": 5000}]}}
    remote = {
        csv_path: b"Packet,Tx Time,Rx Time,Latency\n1,0.000000,0.001000,1000.0\n",
        chunk_obs: b"CNB_ACQ_V1 {\"format\":1,\"record_kind\":\"probe_window\"}\n",
        client_path: (json.dumps(client_start, separators=(",", ":")) + "\n").encode(),
        client_obs: b"CNB_ACQ_V1 {\"format\":1,\"record_kind\":\"clock_anchor\"}\n",
        server_path: ((json.dumps(server_start, separators=(",", ":")) + "\n")
            + (json.dumps(receiver_interval, separators=(",", ":")) + "\n")).encode(),
        server_obs: b"CNB_ACQ_V1 {\"format\":1,\"record_kind\":\"clock_anchor\"}\n",
        f"{workspace}/diagnostics/vm_a-clock.jsonl": b'{"event":"clock"}\n',
        f"{workspace}/diagnostics/vm_b-clock.jsonl": b'{"event":"clock"}\n',
    }

    class FakeClock:
        def __init__(self):
            self.tick = 100.0
        def monotonic(self):
            self.tick += 0.001
            return self.tick

    class FakeAuthenticatedRunner:
        def __init__(self):
            self.snapshot_number = 0
            self.last_source = None
            self.copy_actions = []
            self.truncate_snapshot = False
        def run(self, request):
            action_id = request.action_id
            command = request.argv[-1]
            if action_id.startswith("day-checkpoint-observe-"):
                path = next((item for item in remote if f"-f {item} " in command), None)
                assert path is not None, command
                self.last_source = path
                return result(action_id, f"{len(remote[path])} {hashlib.sha256(remote[path]).hexdigest()}\n")
            if action_id.startswith("day-checkpoint-snapshot-clean-"):
                source = shlex.split(command)[-1]
                remote.pop(source, None)
                return result(action_id)
            if action_id.startswith("day-checkpoint-snapshot-"):
                args = shlex.split(command)
                source, tempdir, raw_offset, prior_hash, max_source, _max_delta, first, jsonl = args[3:]
                original = remote[source]
                offset = int(raw_offset)
                end = (original.find(b"\n") + 1 if first == "1"
                    else original.rfind(b"\n") + 1)
                if end == offset:
                    return result(action_id, json.dumps({"empty": True,
                        "source_read_bytes": len(original)}))
                prefix, delta = original[:end], original[offset:end]
                self.snapshot_number += 1
                snapshot_path = f"{tempdir}/{self.snapshot_number:032x}.jsonl"
                remote[snapshot_path] = delta[:-1] if self.truncate_snapshot else delta
                metadata = {"empty": False, "path": snapshot_path, "size": len(delta),
                    "sha256": hashlib.sha256(delta).hexdigest(), "offset": end,
                    "prefix_sha256": hashlib.sha256(prefix).hexdigest(),
                    "source_read_bytes": len(original)}
                return result(action_id, json.dumps(metadata, separators=(",", ":")))
            raise AssertionError(f"unexpected fake authenticated command {action_id}")
        def run_bounded_copy(self, request, destination, maximum_payload_bytes):
            command = request.argv[-1]
            source = next(item for item in remote if item in command)
            data = remote[source]
            assert len(data) <= maximum_payload_bytes
            Path(destination).write_bytes(data)
            self.copy_actions.append(request.action_id)
            return result(request.action_id)

    clock = FakeClock()
    runner = FakeAuthenticatedRunner()
    listener = SimpleNamespace(tool="iperf3", stdout_path=server_path, stderr_path=server_obs)
    listener_action = SimpleNamespace(action_id="f02r-vm_b-listener-iperf3",
        model_dump=lambda **_: {"action_id": "f02r-vm_b-listener-iperf3",
            "request": {"action_id": "f02r-vm_b-listener-iperf3"},
            "result": {"action_id": "f02r-vm_b-listener-iperf3", "outcome": "succeeded"}})
    bootstrap = SimpleNamespace(listeners=[listener], actions=[listener_action])
    journal = [
        {"kind": "producer", "action_id": f"sockperf-{chunk}", "unit_id": chunk,
         "path": f"measurements/day/probes/{chunk}.csv", "argv": ["sockperf", "under-load"],
         "state": "succeeded"},
        {"kind": "tcp_client", "action_id": "iperf3-diagnostic-day", "unit_id": "diagnostic-day",
         "path": "measurements/day/iperf3-client.jsonl", "argv": ["iperf3", "-c", "10.0.0.2", "-t", "86400"],
         "state": "running"},
    ]
    progress = {"sockperf_chunks": [{"unit_id": chunk,
        "path": f"measurements/day/probes/{chunk}.csv", "state": "completed",
        "output_state": "complete"}], "tcp_client": {"action_id": "iperf3-diagnostic-day",
        "path": "measurements/day/iperf3-client.jsonl"}, "command_journal": journal}
    source = acquire_day_checkpoint_sources(identity={"run_id": connected.run_id,
        "deployment_id": connected.deployment_id, "provider": connected.provider},
        progress=progress, deadline=deadline(), context={"connection": connected,
            "bootstrap": bootstrap, "runner": runner, "clock": clock,
            "workspace": workspace}, offsets={}, prefix_hashes={}, maximum_source_bytes=4_000_000,
        maximum_checkpoint_bytes=2_000_000, maximum_transfer_seconds=60)
    expected_relative = {f"vm_a/measurements/day/probes/{chunk}.csv",
        f"vm_a/measurements/day/iperf3-client.jsonl",
        "vm_b/server-logs/iperf3-server.jsonl"}
    assert expected_relative <= set(source["files"])
    assert runner.copy_actions
    assert source["source_offsets"]["vm_b/server-logs/iperf3-server.jsonl"] == len(remote[server_path])

    # The real acquisition boundary must reject a receiver prefix from a
    # different session, even though both files are individually valid JSONL.
    remote[server_path] = remote[server_path].replace(
        b"session-cookie-01", b"other-session-cookie")
    with pytest.raises(ValueError, match="do not bind one native iperf session"):
        acquire_day_checkpoint_sources(identity={"run_id": connected.run_id,
            "deployment_id": connected.deployment_id, "provider": connected.provider},
            progress=progress, deadline=deadline(), context={"connection": connected,
                "bootstrap": bootstrap, "runner": FakeAuthenticatedRunner(), "clock": FakeClock(),
                "workspace": workspace}, offsets={}, prefix_hashes={}, maximum_source_bytes=4_000_000,
            maximum_checkpoint_bytes=2_000_000, maximum_transfer_seconds=60)

    checkpoint_root = tmp_path / "halle"
    checkpoint_root.mkdir()
    now = datetime.now(timezone.utc)
    coordinator = DayCheckpointCoordinator({"enabled": True, "destination_root": checkpoint_root,
        "cadence_seconds": 60, "maximum_checkpoint_bytes": 2_000_000,
        "maximum_source_bytes": 4_000_000, "maximum_transfer_seconds": 60,
        "maximum_io_bytes_per_second": 2_000_000, "maximum_attempts": 110}, monotonic=clock.monotonic,
        utc_now=lambda: now, acquire=lambda **_: source)
    identity = {"run_id": connected.run_id, "deployment_id": connected.deployment_id,
        "provider": connected.provider}
    checkpoint = coordinator(identity=identity,
        progress={"command_journal": [{"unit_id": "diagnostic-day"}]},
        deadline=SimpleNamespace(remaining=lambda _clock, cleanup=False: 100,
            cap_expires_at=now.replace(year=now.year + 1), cleanup_reserve_seconds=10))
    # A partially written guest snapshot must be rejected against its sealed
    # receipt, while the earlier atomic prefix remains recoverable.
    published_prefix = reconstruct_checkpoint_chain(checkpoint_root, identity=identity)
    runner.truncate_snapshot = True
    with pytest.raises(ValueError, match="staged snapshot differs from its sealed"):
        acquire_day_checkpoint_sources(identity=identity, progress=progress,
            deadline=deadline(), context={"connection": connected, "bootstrap": bootstrap,
                "runner": runner, "clock": clock, "workspace": workspace},
            offsets={}, prefix_hashes={}, maximum_source_bytes=4_000_000,
            maximum_checkpoint_bytes=2_000_000, maximum_transfer_seconds=60)
    assert not any(path.startswith(f"{workspace}/.cnb-day-checkpoint-tmp/")
        for path in remote)
    assert reconstruct_checkpoint_chain(checkpoint_root, identity=identity) == published_prefix

    # Simulate both guest source trees disappearing after atomic publication.
    for path in tuple(remote):
        if path.startswith(workspace):
            remote.pop(path)
    recovered = reconstruct_checkpoint_chain(checkpoint_root, identity=identity)
    assert recovered["vm_b/server-logs/iperf3-server.jsonl"] == source["files"]["vm_b/server-logs/iperf3-server.jsonl"]
    recovered_server = tmp_path / "recovered-server.jsonl"
    recovered_server.write_bytes(recovered["vm_b/server-logs/iperf3-server.jsonl"])
    from cloud_network_benchmark.native import SourceRef, parse_iperf3
    parsed = parse_iperf3(recovered_server, format="jsonl", source=SourceRef(
        artifact_id="iperf3_server_log", path="server-logs/iperf3-server.jsonl",
        sha256=hashlib.sha256(recovered_server.read_bytes()).hexdigest()))
    assert parsed.receiver_intervals and parsed.receiver_intervals[0].bytes == 5000
