from __future__ import annotations

from datetime import timedelta
import hashlib
from pathlib import Path

import pytest

from cloud_network_benchmark.contracts import IdentityContext
from cloud_network_benchmark.lifecycle_guest import GuestRequest, execute_request, package_tree_sha256
from cloud_network_benchmark.lifecycle_adapters import guest_duration
from f03_support import FakeClock, FakeProcesses, observation


def _request(repository_root, tmp_path):
    resolved = observation(repository_root, "acceptance")
    identity = IdentityContext(experiment_id=resolved.experiment_id, config_id=resolved.config_id,
        campaign_id="f09-guest", observation_id="f09-guest-aws-observation",
        run_id="f09-guest-aws", deployment_id="f09-guest-aws-deployment", provider="aws")
    package = tmp_path / "package"; package.mkdir(); (package / "sample.py").write_text("# staged\n")
    root = tmp_path / "result"; root.mkdir()
    clock = FakeClock()
    return GuestRequest(schema_version=2, identity=identity, observation=resolved,
        b_private_ipv4="10.20.30.40", output_root=root,
        effective_deadline_utc=clock.utc_now()+timedelta(seconds=400),
        safe_remaining_seconds=400, clock_uncertainty_seconds=1,
        source_revision="a"*40, expected_source_revision="a"*40,
        package_root=package, package_sha256=package_tree_sha256(package),
        shutdown_grace_seconds=1), clock


def test_guest_calls_existing_f03_runner_with_guest_clock_and_keeps_identity(repository_root, tmp_path):
    request, clock = _request(repository_root, tmp_path)
    processes = FakeProcesses(clock)
    result = execute_request(request, processes=processes, clock=clock)
    assert result.identity == request.identity
    assert result.outcome == "succeeded"
    assert result.executed_unit_ids == [unit.unit_id for unit in request.observation.measurement_units]
    assert all(process.request.action_type == "measurement" for process in processes.handles)
    assert result.package_sha256 == request.package_sha256


def test_transition_week_short_study_uses_existing_guest_observer_progress(monkeypatch, repository_root, tmp_path):
    from cloud_network_benchmark import lifecycle_guest
    resolved = observation(repository_root, "short_study")
    identity = IdentityContext(experiment_id=resolved.experiment_id, config_id=resolved.config_id,
        campaign_id="f09-week-observer", observation_id="f09-week-observer-aws-observation",
        run_id="f09-week-observer-aws", deployment_id="f09-week-observer-aws-deployment", provider="aws")
    package = tmp_path / "week-package"; package.mkdir(); (package / "sample.py").write_text("# staged\n")
    root = tmp_path / "week-result"; root.mkdir()
    clock = FakeClock()
    request = GuestRequest(schema_version=2, identity=identity, observation=resolved,
        b_private_ipv4="10.20.30.40", output_root=root,
        effective_deadline_utc=clock.utc_now()+timedelta(seconds=400),
        safe_remaining_seconds=400, clock_uncertainty_seconds=1,
        source_revision="a"*40, expected_source_revision="a"*40,
        package_root=package, package_sha256=package_tree_sha256(package),
        shutdown_grace_seconds=1, observer_progress_enabled=True)
    captured = {}
    class ProcessFactory:
        def __new__(cls, selected_clock, *, observer_callback, finalization_grace_seconds):
            captured["callback"] = observer_callback
            captured["grace"] = finalization_grace_seconds
            return FakeProcesses(selected_clock)
    monkeypatch.setattr(lifecycle_guest, "LocalMeasurementProcesses", ProcessFactory)
    outcome = execute_request(request, clock=clock)
    assert outcome.identity == request.identity
    assert captured["callback"].path == root / ".observer-progress.json"
    assert captured["grace"] == request.shutdown_grace_seconds


def test_guest_fails_closed_on_package_digest_or_revision_mismatch(repository_root, tmp_path):
    request, clock = _request(repository_root, tmp_path)
    processes = FakeProcesses(clock)
    bad = request.model_dump(mode="python") | {"package_sha256": "0"*64}
    with pytest.raises(ValueError, match="digest"):
        execute_request(GuestRequest.model_validate(bad), processes=processes, clock=clock)
    assert processes.handles == []
    with pytest.raises(ValueError, match="revision"):
        GuestRequest.model_validate(request.model_dump(mode="python") | {"source_revision": "b"*40})


def test_package_tree_digest_is_stable_and_rejects_symlinks(tmp_path):
    root = tmp_path / "pkg"; root.mkdir(); (root / "module.py").write_bytes(b"actual source")
    first = package_tree_sha256(root)
    assert first == hashlib.sha256((root / "module.py").read_bytes()).hexdigest() or len(first) == 64
    cache = root / "__pycache__"; cache.mkdir(); (cache / "module.cpython-311.pyc").write_bytes(b"runtime bytecode")
    assert package_tree_sha256(root) == first
    target = tmp_path / "target.py"; target.write_text("not package content")
    (root / "alias.py").symlink_to(target)
    with pytest.raises(ValueError, match="symlinks"):
        package_tree_sha256(root)


def test_guest_duration_uses_utc_and_subtracts_transport_and_clock_uncertainty():
    from datetime import datetime, timezone
    now = datetime(2026, 10, 23, tzinfo=timezone.utc)
    assert guest_duration(effective_deadline_utc=now+timedelta(seconds=100), guest_now_utc=now,
        controller_observed_remaining=120, transport_elapsed_seconds=10,
        clock_uncertainty_seconds=2) == 98
    with pytest.raises(TimeoutError):
        guest_duration(effective_deadline_utc=now+timedelta(seconds=5), guest_now_utc=now,
            controller_observed_remaining=5, transport_elapsed_seconds=4,
            clock_uncertainty_seconds=2)


def test_remote_pair_preparation_composes_bootstrap_readiness_and_guest_staging(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from cloud_network_benchmark import access
    from cloud_network_benchmark.lifecycle_adapters import prepare_remote_pair
    called = []
    monkeypatch.setattr(access, "prepare", lambda *a, **k: called.append("bootstrap") or
                        SimpleNamespace(succeeded=True))
    monkeypatch.setattr(access, "check_readiness", lambda *a, **k: called.append("readiness") or
                        SimpleNamespace(ready=True))
    monkeypatch.setattr("cloud_network_benchmark.lifecycle_adapters.stage_guest_runtime",
                        lambda *a, **k: called.append("guest") or SimpleNamespace(package_sha256="a"*64))
    outcome = prepare_remote_pair(object(), bootstrap_config=object(), readiness_config=object(),
        runner=object(), deadline=object(), source_root=tmp_path,
        source_revision="a"*40, remote_root="/tmp/cnb")
    assert outcome.stage == "prepare" and outcome.succeeded is True
    assert called == ["bootstrap", "readiness", "guest"]
    called.clear()
    monkeypatch.setattr(access, "check_readiness", lambda *a, **k: called.append("readiness") or
                        SimpleNamespace(ready=False))
    outcome = prepare_remote_pair(object(), bootstrap_config=object(), readiness_config=object(),
        runner=object(), deadline=object(), source_root=tmp_path,
        source_revision="a"*40, remote_root="/tmp/cnb")
    assert outcome.succeeded is False and called == ["bootstrap", "readiness"]


def test_failed_prepare_evidence_survives_lifecycle_boundary_as_bounded_manifest_projection(monkeypatch, tmp_path):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from cloud_network_benchmark import access
    from cloud_network_benchmark.lifecycle_adapters import prepare_remote_pair
    from cloud_network_benchmark.lifecycle_cli import _prepare_failure_projection
    from cloud_network_benchmark.orchestration import ProviderLifecycleResult, _call

    stamp = datetime(2026, 11, 26, tzinfo=timezone.utc)
    action = SimpleNamespace(action_id="azure-bootstrap-vm-b-install", action_type="ssh", role="vm_b",
        result={"outcome": "failed", "exit_code": 17, "started_at": stamp.isoformat(),
                "finished_at": stamp.isoformat(), "duration_seconds": 2.5,
                "stdout": "MUST NOT PERSIST", "stderr": "Permission denied while installing test package; token=do-not-persist"})
    failure = SimpleNamespace(category="bootstrap_command_failed",
        message="Permission denied while installing test package; token=do-not-persist", action_id=action.action_id,
        occurred_at=stamp, details={"stdout": "MUST NOT PERSIST",
            "stderr": "Permission denied while installing test package; token=do-not-persist"})
    bootstrap = SimpleNamespace(succeeded=False, actions=[action], failure=failure, builds=[])
    monkeypatch.setattr(access, "prepare", lambda *a, **k: bootstrap)
    outcome = prepare_remote_pair(object(), bootstrap_config=object(), readiness_config=object(),
        runner=object(), deadline=object(), source_root=tmp_path, source_revision="a"*40,
        remote_root="/var/tmp/cnb")
    result = ProviderLifecycleResult("azure")
    assert not _call("azure", "prepare", lambda: outcome, result)
    assert result.primary_failure == "azure prepare failed (adapter reported prepare unsuccessful)"

    projected = _prepare_failure_projection("acceptance-exp-003-azure", "azure", result.values["prepare"])
    assert projected["run_id"] == "acceptance-exp-003-azure"
    assert projected["provider"] == "azure" and projected["stage"] == "prepare"
    assert projected["failures"][0]["category"] == "bootstrap_command_failed"
    assert "[REDACTED]" in projected["failures"][0]["message"]
    assert "Permission denied" in projected["failures"][0]["diagnostic"]
    assert projected["failures"][0]["retained_diagnostic_sha256"]
    assert projected["failures"][0]["source_bytes"] > 0
    assert projected["failures"][0]["retained_bytes"] <= 512
    assert projected["commands"][0]["action_id"] == action.action_id
    assert projected["commands"][0]["exit_code"] == 17
    serialized = __import__("json").dumps(projected)
    assert "MUST NOT PERSIST" not in serialized and "do-not-persist" not in serialized


def test_failed_readiness_cause_and_referenced_command_survive_command_cap(monkeypatch, tmp_path):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from cloud_network_benchmark import access
    from cloud_network_benchmark.lifecycle_adapters import prepare_remote_pair
    from cloud_network_benchmark.lifecycle_cli import _prepare_failure_projection

    stamp = datetime(2026, 11, 26, tzinfo=timezone.utc)
    bootstrap = SimpleNamespace(succeeded=True, actions=[SimpleNamespace(action_id=f"bootstrap-{i}",
        action_type="ssh", role="vm_b", result={"outcome": "succeeded", "exit_code": 0,
        "started_at": stamp.isoformat(), "finished_at": stamp.isoformat(), "duration_seconds": 1})
        for i in range(40)])
    failed_action = SimpleNamespace(action_id="readiness-listener-vm-b", action_type="ssh", role="vm_b",
        result={"outcome": "failed", "exit_code": 255, "started_at": stamp.isoformat(),
            "finished_at": stamp.isoformat(), "duration_seconds": 2})
    failure = SimpleNamespace(category="readiness_predicate_failed", message="readiness predicate service-iperf3 was not observed",
        action_id=failed_action.action_id, occurred_at=stamp,
        details={"last_observation": {"predicate": "service-iperf3", "outcome": "failed",
            "healthy": False, "observation": "unit exited: Permission denied; token=readiness-secret",
            "remaining_seconds": 12}})
    readiness = SimpleNamespace(ready=False, actions=[failed_action], failure=failure)
    monkeypatch.setattr(access, "prepare", lambda *a, **k: bootstrap)
    monkeypatch.setattr(access, "check_readiness", lambda *a, **k: readiness)
    outcome = prepare_remote_pair(object(), bootstrap_config=object(), readiness_config=object(),
        runner=object(), deadline=object(), source_root=tmp_path, source_revision="a"*40,
        remote_root="/var/tmp/cnb")
    projected = _prepare_failure_projection("synthetic-run-azure", "azure", outcome)
    assert projected["commands_truncated"]
    assert projected["commands"][0]["action_id"] == failed_action.action_id
    assert projected["commands"][0]["exit_code"] == 255
    readiness_failure = next(row for row in projected["failures"] if row["component"] == "readiness")
    assert readiness_failure["category"] == "readiness_predicate_failed"
    assert readiness_failure["last_observation"]["predicate"] == "service-iperf3"
    assert "Permission denied" in readiness_failure["diagnostic"]
    assert "readiness-secret" not in __import__("json").dumps(projected)


@pytest.mark.parametrize(("source", "cause"), [
    ("Permission denied; Authorization: Bearer header-secret", "Permission denied"),
    ('bootstrap failed: {"token": "json-secret", "password": "two words secret"}', "bootstrap failed"),
    ("bootstrap failed: password='two words secret'", "bootstrap failed"),
    ("bootstrap failed: -----BEGIN PRIVATE KEY-----\nprivate-material\n-----END PRIVATE KEY-----", "bootstrap failed"),
])
def test_bounded_diagnostic_redacts_common_secret_shapes_without_losing_cause(source, cause):
    from cloud_network_benchmark.lifecycle_cli import _bounded_diagnostic
    redacted = _bounded_diagnostic(source)
    assert cause in redacted
    for secret in ("header-secret", "json-secret", "two words secret", "private-material"):
        assert secret not in redacted


def test_diagnostic_sizes_and_hash_describe_the_retained_redacted_text():
    from cloud_network_benchmark.lifecycle_cli import _safe_diagnostic_payload
    projected = _safe_diagnostic_payload("cause token=" + "x"*600)
    assert projected["diagnostic"] == "cause token=[REDACTED]"
    assert projected["source_bytes"] == len(("cause token=" + "x"*600).encode())
    assert projected["retained_bytes"] == len(projected["diagnostic"].encode())
    assert projected["sanitized_bytes"] == projected["retained_bytes"]
    assert not projected["diagnostic_truncated"]
    assert projected["retained_diagnostic_sha256"] == __import__("hashlib").sha256(
        projected["diagnostic"].encode()).hexdigest()


def test_diagnostic_scan_boundary_drops_incomplete_pem_material():
    from cloud_network_benchmark.lifecycle_cli import _safe_diagnostic_payload
    source = "ordinary diagnostic " + "x"*400 + "-----BEGIN PRIVATE KEY-----\n" + "dummy-private-key-material"*200
    projected = _safe_diagnostic_payload(source)
    assert projected["source_scan_truncated"]
    assert "dummy-private-key-material" not in (projected["diagnostic"] or "")
    assert "[REDACTED_KEY]" in (projected["diagnostic"] or "")


def test_truncated_exception_pem_drops_all_material_after_begin_marker():
    from types import SimpleNamespace
    from cloud_network_benchmark.lifecycle_cli import _prepare_failure_projection
    source = "bootstrap error: " + "x"*180 + "-----BEGIN PRIVATE KEY-----\ndummy-private-key-material"
    outcome = SimpleNamespace(stage="prepare", succeeded=False, evidence={
        "failure_type": "RuntimeError", "failure_message": source[:240]})
    projected = _prepare_failure_projection("run-azure", "azure", outcome)
    assert "bootstrap error" in projected["failure_message"]
    assert "dummy-private-key-material" not in projected["failure_message"]
    assert projected["failure_message"].endswith("[REDACTED_KEY]")


def test_remote_f03_handoff_uses_staged_module_and_validates_downloaded_identity(repository_root, tmp_path):
    import json
    from datetime import datetime, timezone
    from cloud_network_benchmark.lifecycle_adapters import GuestRuntimeEvidence, run_remote_f03
    from cloud_network_benchmark.lifecycle_guest import GuestOutcome
    from tests.fixtures.f02r.support import connection, deadline, result

    connected = connection(tmp_path)
    base, _clock = _request(repository_root, tmp_path)
    runtime_root = f"/var/lib/cnb/runtime/{connected.deployment_id}/runtime"
    source = repository_root / "src/cloud_network_benchmark"
    digest = package_tree_sha256(source)
    package_root = Path(runtime_root) / "source/cloud_network_benchmark"
    request = type(base).model_validate({**base.model_dump(mode="python"),
        "identity": connected.identity.model_dump(mode="python"),
        "observation": {**base.observation.model_dump(mode="python"), "provider": "aws"},
        "output_root": f"{runtime_root}/results", "package_root": str(package_root),
        "source_revision": "a"*40, "expected_source_revision": "a"*40,
        "package_sha256": digest})
    runtime = GuestRuntimeEvidence("a"*40, digest, "b"*64, runtime_root,
        "3.12.3", "2.14.0", "6.0.2", ())
    class Runner:
        def __init__(self, cancel_event): self.actions=[]; self.request_payload=None; self.outcome_payload=None; self.cancel_event=cancel_event
        def run(self, command):
            self.actions.append(command)
            if command.action_id.startswith("f09-guest-request-"):
                self.request_payload = json.loads(Path(command.argv[-2]).read_text())
            elif command.action_id.startswith("f09-guest-run-"):
                assert "cloud_network_benchmark.lifecycle_guest --request" in command.argv[-1]
                assert command.timeout_seconds == min(command.timeout_seconds,
                    deadline().overall_deadline_monotonic - 100)
                row = self.request_payload
                invocation = command.action_id.removeprefix("f09-guest-run-")
                self.outcome_payload = GuestOutcome(identity=row["identity"], outcome="succeeded",
                    executed_unit_ids=[item["unit_id"] for item in row["observation"]["measurement_units"]],
                    unexecuted_unit_ids=[], commands=[], timings=[], artifact_paths=[],
                    source_revision=row["source_revision"], package_sha256=row["package_sha256"],
                    guest_started_at=datetime.now(timezone.utc), guest_finished_at=datetime.now(timezone.utc)).model_dump_json()
                return result(command.action_id, json.dumps({"deployment_id": connected.deployment_id,
                    "invocation_id": invocation, "pid": 25001, "process_group": 25001,
                    "session_id": 25001, "boot_id": "synthetic-boot", "start_ticks": 12345}))
            elif command.action_id.startswith("f09-guest-status-"):
                # Cancellation racing with actual guest completion preserves
                # the authenticated terminal status and retrieves its output.
                self.cancel_event.set()
                return result(command.action_id, "exited 0")
            elif command.action_id.startswith("f09-guest-outcome-"):
                Path(command.argv[-1]).write_text(self.outcome_payload)
            return result(command.action_id)
    import threading
    cancel_event = threading.Event()
    runner=Runner(cancel_event)
    report=run_remote_f03(connected, request, runner=runner, runtime=runtime,
        deadline=deadline(), clock=lambda:100, cancel_event=cancel_event)
    assert report.failure and "raced with natural guest exit" in report.failure
    assert report.outcome.outcome == "succeeded" and report.outcome_source_bytes
    assert [item.action_type for item in report.actions] == ["ssh", "scp", "ssh", "ssh", "scp"]
    assert not any(item.action_id.startswith("f09-guest-cancel-") for item in report.actions)
    assert report.outcome.identity == request.identity
    from cloud_network_benchmark.orchestration import _typed_outcome
    assert _typed_outcome("aws", "measure", report)[0] is False


@pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="Linux /proc process identity is required")
def test_remote_f03_generated_status_poll_sees_live_owned_process_group_under_dash(
        repository_root, tmp_path):
    import json
    import os
    import signal
    import subprocess
    import threading
    import time
    from datetime import datetime, timedelta, timezone
    from cloud_network_benchmark.contracts.common import CommandOutcome
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.lifecycle_adapters import GuestRuntimeEvidence, run_remote_f03
    from cloud_network_benchmark.access import RemoteDeadline
    from tests.fixtures.f02r.support import connection, result

    connected = connection(tmp_path)
    base, _clock = _request(repository_root, tmp_path)
    runtime_root = f"/var/lib/cnb/runtime/{connected.deployment_id}/runtime"
    digest = package_tree_sha256(repository_root / "src/cloud_network_benchmark")
    request = type(base).model_validate({**base.model_dump(mode="python"),
        "identity": connected.identity.model_dump(mode="python"),
        "observation": {**base.observation.model_dump(mode="python"), "provider": "aws"},
        "output_root": f"{runtime_root}/results",
        "package_root": f"{runtime_root}/source/cloud_network_benchmark",
        "source_revision": "a" * 40, "expected_source_revision": "a" * 40,
        "package_sha256": digest})
    runtime = GuestRuntimeEvidence("a" * 40, digest, "b" * 64, runtime_root,
        "3.12.3", "2.14.0", "6.0.2", ())
    cancelled = threading.Event()
    worker = subprocess.Popen(["sh", "-c", "sleep 20 & wait"], start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        process_group = worker.pid
        stat = Path(f"/proc/{worker.pid}/stat").read_text()
        start_ticks = int(stat[stat.rfind(")") + 2:].split()[19])
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except BaseException:
        os.killpg(worker.pid, signal.SIGKILL)
        worker.wait(timeout=3)
        raise


    class Runner:
        def __init__(self):
            self.live_status = None
            self.legacy_status = None

        def run(self, command):
            if command.action_id.startswith("f09-guest-run-"):
                invocation = command.action_id.removeprefix("f09-guest-run-")
                return result(command.action_id, json.dumps({
                    "deployment_id": connected.deployment_id, "invocation_id": invocation,
                    "pid": worker.pid, "process_group": os.getpgid(worker.pid),
                    "session_id": os.getsid(worker.pid), "boot_id": boot_id,
                    "start_ticks": start_ticks}))
            if command.action_id.startswith("f09-guest-status-"):
                # Execute the actual poll command emitted by run_remote_f03
                # with the target's /bin/sh implementation and a live owned group.
                completed = subprocess.run(["/bin/dash", "-c", command.argv[-1]],
                    capture_output=True, text=True, check=False)
                legacy_script = command.argv[-1].replace("kill -0 -", "kill -0 -- -")
                legacy = subprocess.run(["/bin/dash", "-c", legacy_script],
                    capture_output=True, text=True, check=False)
                self.live_status = completed.stdout
                self.legacy_status = legacy.stdout
                cancelled.set()
                return result(command.action_id, completed.stdout,
                    success=completed.returncode == 0, stderr=completed.stderr)
            if command.action_id.startswith("f09-guest-cancel-"):
                return result(command.action_id, "process_group_stopped")
            if command.action_id.startswith("f09-guest-outcome-"):
                now = datetime.now(timezone.utc)
                return CommandResult(action_id=command.action_id,
                    outcome=CommandOutcome.FAILED, started_at=now, finished_at=now,
                    duration_seconds=0, exit_code=1, stdout="", stderr="outcome not staged")
            return result(command.action_id)

    try:
        runner = Runner()
        started_mono = time.monotonic()
        started_utc = datetime.now(timezone.utc)
        active_deadline = RemoteDeadline(
            readiness_deadline_monotonic=started_mono + 10,
            overall_deadline_monotonic=started_mono + 10,
            cleanup_reserve_seconds=2, cap_started_at=started_utc,
            cap_expires_at=started_utc + timedelta(seconds=10))
        report = run_remote_f03(connected, request, runner=runner, runtime=runtime,
            deadline=active_deadline, clock=time.monotonic, cancel_event=cancelled)
        assert runner.live_status is not None
        assert "CNB_STATUS=running" in runner.live_status
        assert "CNB_STATUS=absent" in runner.legacy_status
        assert report.failure and "process disappeared" not in report.failure
    finally:
        try:
            os.killpg(process_group, signal.SIGKILL)
        except ProcessLookupError:
            pass
        worker.wait(timeout=3)


@pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="Linux /proc process identity is required")
def test_remote_f03_runs_production_wrapper_to_authenticated_terminal_outcome(
        repository_root, tmp_path):
    """Run the emitted wrapper, real guest module, status poll, and scoped cleanup locally."""
    import json
    import os
    import shlex
    import shutil
    import subprocess
    import sys
    import time
    from datetime import datetime, timedelta, timezone
    from cloud_network_benchmark.access import RemoteDeadline
    from cloud_network_benchmark.lifecycle_adapters import (
        GuestRuntimeEvidence, _stop_remote_f03, run_remote_f03,
    )
    from cloud_network_benchmark.lifecycle_guest import GuestOutcome, GuestRequest
    from tests.fixtures.f02r.support import connection, result

    if shutil.which("setsid") is None or not Path("/bin/dash").is_file():
        pytest.skip("the production F03 wrapper requires setsid and dash")

    connected = connection(tmp_path)
    base, _clock = _request(repository_root, tmp_path)
    connected = connected.model_copy(update={
        "identity": base.identity, "run_id": base.identity.run_id,
        "deployment_id": base.identity.deployment_id,
    })
    remote_root = tmp_path / "guest-root"
    package_root = remote_root / "source" / "cloud_network_benchmark"
    package_root.parent.mkdir(parents=True)
    shutil.copytree(repository_root / "src/cloud_network_benchmark", package_root)
    python = remote_root / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    # Use a real executable shim: a symlink to a venv interpreter can retain
    # the wrong environment when the staged runtime tree is copied.
    python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
    python.chmod(0o755)
    digest = package_tree_sha256(package_root)
    request = GuestRequest.model_validate({**base.model_dump(mode="python"),
        "identity": connected.identity.model_dump(mode="python"),
        "observation": base.observation.model_dump(mode="python"),
        "output_root": str(remote_root / "results"), "package_root": str(package_root),
        "effective_deadline_utc": datetime.now(timezone.utc) + timedelta(seconds=35),
        "safe_remaining_seconds": 35,
        "source_revision": "a" * 40, "expected_source_revision": "a" * 40,
        "package_sha256": digest})
    runtime = GuestRuntimeEvidence("a" * 40, digest, "b" * 64,
        str(remote_root), "3.12.3", "2.14.0", "6.0.2", ())

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    # Trigger an authentic GuestOutcome failure from a local measurement
    # process; this tests closure and evidence without claiming a benchmark pass.
    (fake_bin / "sockperf").write_text(
        "#!/usr/bin/env python3\nimport sys, time\n"
        "print('Starting test...', flush=True)\ntime.sleep(.2)\nsys.exit(7)\n")
    (fake_bin / "iperf3").write_text(
        "#!/usr/bin/env python3\nimport json\n"
        "print(json.dumps({'start': {'test_start': {'omit': 5}}, "
        "'server_output_json': {'end': {'sum_received': {'seconds': 15, 'bytes': 1}}}}))\n")
    for binary in (fake_bin / "sockperf", fake_bin / "iperf3"):
        binary.chmod(0o755)
    local_env = os.environ | {"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
    request.output_root.mkdir(parents=True)

    class LocalGuestRunner:
        def __init__(self):
            self.commands = []
            self.status_stdout = []

        def run(self, command):
            self.commands.append(command)
            action = command.action_id
            if action.startswith("f09-guest-control-mkdir-"):
                completed = subprocess.run(["/bin/dash", "-c", command.argv[-1]],
                    capture_output=True, text=True, env=local_env, timeout=5)
                return result(action, completed.stdout, completed.returncode == 0, completed.stderr)
            if action.startswith("f09-guest-request-"):
                source = Path(command.argv[-2])
                destination = Path(command.argv[-1].split(":", 1)[1])
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
                return result(action)
            if (action.startswith("f09-guest-run-") or action.startswith("f09-guest-status-")
                    or action.startswith("f09-guest-cancel-")):
                completed = subprocess.run(["/bin/dash", "-c", command.argv[-1]],
                    capture_output=True, text=True, env=local_env, timeout=8)
                if action.startswith("f09-guest-status-"):
                    self.status_stdout.append(completed.stdout)
                return result(action, completed.stdout, completed.returncode == 0, completed.stderr)
            if action.startswith("f09-guest-outcome-"):
                source = Path(command.argv[-2].split(":", 1)[1])
                shutil.copyfile(source, Path(command.argv[-1]))
                return result(action)
            raise AssertionError(f"unexpected local guest command: {action}")

    runner = LocalGuestRunner()
    started_mono = time.monotonic()
    started_utc = datetime.now(timezone.utc)
    controller_deadline = RemoteDeadline(
        readiness_deadline_monotonic=started_mono + 40,
        overall_deadline_monotonic=started_mono + 40, cleanup_reserve_seconds=5,
        cap_started_at=started_utc, cap_expires_at=started_utc + timedelta(seconds=40))
    process_records = []
    try:
        report = run_remote_f03(connected, request, runner=runner, runtime=runtime,
            deadline=controller_deadline, clock=time.monotonic,
            on_process_record=process_records.append)
        assert report.failure is None, report.failure
        assert report.outcome is not None and report.outcome.outcome == "failed"
        assert report.outcome.identity == request.identity
        assert report.outcome_source_bytes
        outcome = GuestOutcome.model_validate_json(report.outcome_source_bytes)
        assert outcome.identity == request.identity and outcome.outcome == "failed"
        assert outcome.failures and outcome.commands
        assert outcome.commands[0]["result"]["exit_code"] == 7
        status_actions = [item for item in report.actions if "f09-guest-status-" in item.action_id]
        assert any("CNB_STATUS=running" in item.result["stdout"] for item in status_actions)
        assert status_actions[-1].result["stdout"].splitlines()[0].strip() == "CNB_STATUS=exited 0"
        assert any("f09-guest-outcome-" in item.action_id for item in report.actions)
        process_path = next(remote_root.glob("control/*.process.json"))
        process_record = json.loads(process_path.read_text(encoding="utf-8"))
        assert process_records == [process_record]
        assert process_record["pid"] == process_record["process_group"] == process_record["session_id"]
    finally:
        process_record = process_records[0] if process_records else None
        if process_record is None:
            process_files = list(remote_root.glob("control/*.process.json"))
            if process_files:
                process_record = json.loads(process_files[0].read_text(encoding="utf-8"))
        if process_record is not None:
            cleanup_actions = []
            cleanup_started = time.monotonic()
            cleanup_utc = datetime.now(timezone.utc)
            cleanup_deadline = RemoteDeadline(
                readiness_deadline_monotonic=cleanup_started + 10,
                overall_deadline_monotonic=cleanup_started + 10, cleanup_reserve_seconds=1,
                cap_started_at=cleanup_utc, cap_expires_at=cleanup_utc + timedelta(seconds=10))
            stopped = _stop_remote_f03(connected, process_record,
                process_record["invocation_id"],
                process_path=str(remote_root / "control" /
                    f"{process_record['invocation_id']}.process.json"),
                runner=runner, deadline=cleanup_deadline,
                clock=time.monotonic, actions=cleanup_actions)
            assert stopped == "process_group_stopped", cleanup_actions[-1].result


@pytest.mark.parametrize(("source_case", "verified_stop"), [
    ("partial", True), ("missing", True), ("malformed", True),
    ("wrong_identity", True), ("partial", False), ("nonzero_exit", True),
], ids=["partial-source", "missing-source", "malformed-source", "wrong-identity",
    "unverified-stop", "nonzero-terminal-status"])
def test_remote_f03_preserves_partial_outcome_only_after_verified_stop(
        repository_root, tmp_path, source_case, verified_stop):
    import json
    from datetime import datetime, timedelta, timezone
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.contracts.measurements import CommandEvidence, MeasurementTiming
    from cloud_network_benchmark.lifecycle_adapters import GuestRuntimeEvidence, run_remote_f03
    from cloud_network_benchmark.lifecycle_guest import GuestOutcome, package_tree_sha256
    from tests.fixtures.f02r.support import connection, deadline, result

    connected = connection(tmp_path)
    base, _clock = _request(repository_root, tmp_path)
    runtime_root = f"/var/lib/cnb/runtime/{connected.deployment_id}/runtime"
    digest = package_tree_sha256(repository_root / "src/cloud_network_benchmark")
    request = type(base).model_validate({**base.model_dump(mode="python"),
        "identity": connected.identity.model_dump(mode="python"),
        "observation": {**base.observation.model_dump(mode="python"), "provider": "aws"},
        "output_root": f"{runtime_root}/results",
        "package_root": f"{runtime_root}/source/cloud_network_benchmark",
        "source_revision": "a"*40, "expected_source_revision": "a"*40,
        "package_sha256": digest})
    runtime = GuestRuntimeEvidence("a"*40, digest, "b"*64, runtime_root,
        "3.12.3", "2.14.0", "6.0.2", ())
    unit = request.observation.measurement_units[0]
    started = datetime.now(timezone.utc)
    action_id = f"sockperf-{unit.unit_id}"
    command = CommandEvidence(schema_version=2,
        request={"action_id": action_id, "argv": ["sockperf", "ping-pong", "-t", "10"]},
        result={"outcome": "succeeded"}, producer="vm_a", deployment_id=connected.deployment_id,
        unit_id=unit.unit_id, binary_version={"value": "sockperf-1"},
        source_identity={"value": "synthetic partial guest source"},
        monotonic_started={"value": 10.0}, monotonic_finished={"value": 11.0},
        started_at={"value": started}, finished_at={"value": started + timedelta(seconds=1)})
    timing = MeasurementTiming(unit_id=unit.unit_id, deployment_id=connected.deployment_id,
        probe_test_started_at={"value": started}, tcp_started_at={"unavailable_reason": "idle unit"},
        measured_started_at={"value": started}, measured_finished_at={"value": started + timedelta(seconds=1)},
        monotonic_started={"value": 10.0}, monotonic_finished={"value": 11.0}, omitted_seconds=0,
        overlap_seconds={"unavailable_reason": "partial interruption fixture"})
    partial = GuestOutcome(identity=request.identity, outcome="failed",
        executed_unit_ids=[unit.unit_id],
        unexecuted_unit_ids=[item.unit_id for item in request.observation.measurement_units[1:]],
        commands=[command.model_dump(mode="json")], timings=[timing.model_dump(mode="json")],
        artifact_paths=[], failures=[{"category": "controller_interruption",
            "message": "interrupted after first completed unit", "occurred_at": started}],
        source_revision=runtime.source_revision, package_sha256=runtime.package_sha256,
        guest_started_at=started, guest_finished_at=started + timedelta(seconds=1))
    raw_partial = partial.model_dump_json().encode("utf-8")
    if source_case == "wrong_identity":
        changed = request.identity.model_copy(update={"run_id": "different-run"})
        raw_partial = partial.model_copy(update={"identity": changed}).model_dump_json().encode("utf-8")

    class Runner:
        def __init__(self, cancellation): self.requests = []; self.cancellation = cancellation
        def run(self, command):
            self.requests.append(command)
            if command.action_id.startswith("f09-guest-run-"):
                assert "setsid sh -c" in command.argv[-1]
                invocation = command.action_id.removeprefix("f09-guest-run-")
                return result(command.action_id, json.dumps({"deployment_id": connected.deployment_id,
                    "invocation_id": invocation, "pid": 25001, "process_group": 25001,
                    "session_id": 25001, "boot_id": "synthetic-boot", "start_ticks": 12345}))
            if command.action_id.startswith("f09-guest-status-"):
                if source_case == "nonzero_exit":
                    return result(command.action_id, "exited 1")
                self.cancellation.set()
                return result(command.action_id, "running")
            if command.action_id.startswith("f09-guest-cancel-"):
                assert "b64decode" in command.argv[-1]
                return result(command.action_id,
                    "process_group_stopped" if verified_stop else "cancellation_unverified")
            if command.action_id.startswith("f09-guest-outcome-"):
                if source_case == "missing":
                    now = datetime.now(timezone.utc)
                    return CommandResult(action_id=command.action_id, outcome="failed",
                        started_at=now, finished_at=now, duration_seconds=0, exit_code=1,
                        stdout="", stderr="outcome absent")
                Path(command.argv[-1]).write_bytes(b"not-json\n" if source_case == "malformed" else raw_partial)
            return result(command.action_id)

    import threading
    cancellation = threading.Event()
    runner = Runner(cancellation)
    report = run_remote_f03(connected, request, runner=runner, runtime=runtime,
        deadline=deadline(), clock=lambda:100, cancel_event=cancellation, sleep=lambda _seconds: None)
    if source_case == "nonzero_exit":
        assert "guest exited with status 1" in report.failure
    else:
        assert "controller cancellation" in report.failure
    if verified_stop:
        assert any(item.action_id.startswith("f09-guest-outcome-") for item in report.actions)
        if source_case in {"partial", "nonzero_exit"}:
            assert report.outcome is not None and report.outcome.outcome == "failed"
            assert report.outcome.executed_unit_ids == [unit.unit_id]
            assert report.outcome.commands and report.outcome.timings
            assert report.outcome_source_bytes == raw_partial
            assert "partial guest outcome retained" in report.failure
        else:
            assert report.outcome is None
            assert "partial guest outcome unavailable" in report.failure
            if source_case == "malformed":
                assert report.outcome_source_bytes == b"not-json\n"
            if source_case == "wrong_identity":
                assert report.outcome_source_bytes == raw_partial
    else:
        assert report.outcome is None and report.outcome_source_bytes is None
        assert "verified closure was not established" in report.failure
        assert not any(item.action_id.startswith("f09-guest-outcome-") for item in report.actions)
    action_names = [item.action_id.split("-")[2] for item in report.actions if item.action_id.startswith("f09-guest-")]
    assert action_names[:5] == ["control", "request", "run", "status", "cancel"]
    if verified_stop:
        assert action_names[-1] == "outcome"
    cancel = next(item for item in report.actions if item.action_id.startswith("f09-guest-cancel-"))
    assert cancel.result["stdout"] == ("process_group_stopped" if verified_stop else "cancellation_unverified")


def test_f03_scoped_stop_reaps_owned_session_when_original_leader_has_exited(tmp_path):
    """Exercise the production stop script against a real local session, offline."""
    import json
    import os
    import shlex
    import subprocess
    import sys
    from datetime import datetime, timezone
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.lifecycle_adapters import _stop_remote_f03
    from tests.fixtures.f02r.support import connection, deadline

    if not Path("/proc/self/stat").is_file():
        pytest.skip("the local test host has no Linux /proc process identity interface")
    connected = connection(tmp_path)
    # Hold the leader until its identity and a real child are observed. Avoid a
    # race between the original immediate exit and reading /proc/getpgid.
    leader = subprocess.Popen([sys.executable, "-c",
        "import os,sys,time\nchild=os.fork()\nif child:\n print(child,flush=True); sys.stdin.readline(); os._exit(0)\nelse: time.sleep(30)"],
        start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    child_pid = int(leader.stdout.readline())
    assert Path(f"/proc/{child_pid}/stat").is_file()
    pid = leader.pid
    stat_path = Path(f"/proc/{pid}/stat")
    import time
    for _ in range(100):
        try:
            stat_raw = stat_path.read_text()
            break
        except FileNotFoundError:
            time.sleep(.01)
    tail = stat_raw[stat_raw.rfind(")") + 2:].split()
    record = {"deployment_id": connected.deployment_id, "invocation_id": "owned-child-session",
        "pid": pid, "process_group": os.getpgid(pid), "session_id": os.getsid(pid),
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "start_ticks": int(tail[19])}
    process_path = tmp_path / "owned-child-session.process.json"
    process_path.write_text(json.dumps(record, sort_keys=True))
    leader.stdin.write("exit\n"); leader.stdin.flush(); leader.stdin.close()
    leader.wait(timeout=2)
    leader.stdout.close()
    assert not stat_path.exists(), "test precondition: session leader has exited"
    class LocalScopedRunner:
        def run(self, command):
            remote = shlex.split(command.argv[-1])
            assert remote[:2] == ["sh", "-c"]
            tokens = shlex.split(remote[2])
            assert tokens[:2] == ["python3", "-c"]
            completed = subprocess.run([sys.executable, "-c", tokens[2], *tokens[3:]],
                capture_output=True, text=True, timeout=8)
            now = datetime.now(timezone.utc)
            return CommandResult(action_id=command.action_id,
                outcome="succeeded" if completed.returncode == 0 else "failed",
                started_at=now, finished_at=now, duration_seconds=0,
                exit_code=completed.returncode, stdout=completed.stdout,
                stderr=completed.stderr)
    actions = []
    try:
        status = _stop_remote_f03(connected, record, record["invocation_id"],
            process_path=str(process_path), runner=LocalScopedRunner(), deadline=deadline(),
            clock=lambda:100, actions=actions)
        assert status == "process_group_stopped", actions[-1].result
        assert actions and "process_group_stopped" in actions[-1].result["stdout"]
        try:
            raw = Path(f"/proc/{child_pid}/stat").read_text()
        except FileNotFoundError:
            pass
        else:
            assert raw[raw.rfind(")") + 2:].split()[0] in {"Z", "X"}
    finally:
        try:
            os.killpg(pid, 9)
        except ProcessLookupError:
            pass


def test_f03_scoped_stop_refuses_reused_pid_start_ticks(tmp_path):
    import json
    import os
    import shlex
    import subprocess
    import sys
    from datetime import datetime, timezone
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.lifecycle_adapters import _stop_remote_f03
    from tests.fixtures.f02r.support import connection, deadline

    if not Path("/proc/self/stat").is_file():
        pytest.skip("the local test host has no Linux /proc process identity interface")
    connected = connection(tmp_path)
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"], start_new_session=True)
    raw = Path(f"/proc/{process.pid}/stat").read_text()
    tail = raw[raw.rfind(")") + 2:].split()
    record = {"deployment_id": connected.deployment_id, "invocation_id": "wrong-start-ticks",
        "pid": process.pid, "process_group": os.getpgid(process.pid), "session_id": os.getsid(process.pid),
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "start_ticks": int(tail[19]) + 1}
    process_path = tmp_path / "wrong-start-ticks.process.json"
    process_path.write_text(json.dumps(record, sort_keys=True))
    class LocalScopedRunner:
        def run(self, command):
            remote = shlex.split(command.argv[-1])
            assert remote[:2] == ["sh", "-c"]
            tokens = shlex.split(remote[2])
            completed = subprocess.run([sys.executable, "-c", tokens[2], *tokens[3:]],
                capture_output=True, text=True, timeout=3)
            now = datetime.now(timezone.utc)
            return CommandResult(action_id=command.action_id,
                outcome="succeeded" if completed.returncode == 0 else "failed",
                started_at=now, finished_at=now, duration_seconds=0,
                exit_code=completed.returncode, stdout=completed.stdout,
                stderr=completed.stderr)
    actions = []
    try:
        status = _stop_remote_f03(connected, record, record["invocation_id"],
            process_path=str(process_path), runner=LocalScopedRunner(), deadline=deadline(),
            clock=lambda:100, actions=actions)
        assert status == "cancellation_unverified"
        assert process.poll() is None, "mismatched start ticks must not signal a reused PID"
    finally:
        os.killpg(process.pid, 9)
        process.wait(timeout=3)


def test_guest_sigterm_bridge_raises_interrupt_and_restores_original_handler(
        repository_root, tmp_path, monkeypatch, capsys):
    import signal
    from cloud_network_benchmark import lifecycle_guest

    request, _clock = _request(repository_root, tmp_path)
    request_path = tmp_path / "request.json"
    request_path.write_text(request.model_dump_json())
    prior = signal.getsignal(signal.SIGTERM)
    def send_sigterm(_request):
        signal.raise_signal(signal.SIGTERM)
    monkeypatch.setattr(lifecycle_guest, "execute_request", send_sigterm)
    status = lifecycle_guest.main(["--request", str(request_path),
        "--outcome", str(tmp_path / "outcome.json")])
    assert status == 1
    assert "measurement interrupted" in capsys.readouterr().err
    assert signal.getsignal(signal.SIGTERM) == prior


def test_remote_f04_collector_is_started_and_stopped_by_exact_guest_process_identity(tmp_path):
    import json
    from datetime import datetime, timezone
    from cloud_network_benchmark.lifecycle_adapters import start_remote_diagnostics, stop_remote_diagnostics
    from tests.fixtures.f02r.support import connection, deadline, result
    from tests.integration.test_diagnostics_collection import seed

    connected = connection(tmp_path)
    metadata = seed("vm_b")
    metadata["deployment_id"] = connected.deployment_id
    context = {"deployment_id": connected.deployment_id, "vm_role": "vm_b", "provider": "aws",
        "interface": "eth0", "output_root": "/var/lib/cnb/work", "duration_seconds": 60,
        "metadata_seed": metadata}
    boot_id = "12345678-1234-1234-1234-123456789abc"

    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-diagnostics-start-"):
                import shlex
                assert "setsid python3" in request.argv[-1]
                assert "process_group" in request.argv[-1] and "/proc/sys/kernel/random/boot_id" in request.argv[-1]
                remote = shlex.split(request.argv[-1])
                shell_tokens = shlex.split(remote[2])
                code_index = next(index for index in range(len(shell_tokens) - 2)
                    if shell_tokens[index:index + 2] == ["python3", "-c"])
                python_code = shell_tokens[code_index + 2]
                compile(python_code, "remote-diagnostics-process-record", "exec")
                return result(request.action_id, json.dumps({"pid": 4321, "process_group": 4321,
                    "boot_id": boot_id, "start_ticks": 7654}))
            if request.action_id.startswith("f09-diagnostics-stop-"):
                assert "killpg" in request.argv[-1] and "SIGTERM" in request.argv[-1]
                assert "4321" in request.argv[-1] and boot_id in request.argv[-1]
                assert "pkill" not in request.argv[-1]
                import shlex
                import ast
                remote = shlex.split(request.argv[-1])
                python = shlex.split(remote[2])
                outer = ast.parse(python[2])
                compile(ast.literal_eval(outer.body[0].value.args[0]), "remote-diagnostics-stop", "exec")
                return result(request.action_id, json.dumps({"state":"stopped",
                    "closed_at_utc":datetime.now(timezone.utc).isoformat().replace("+00:00","Z")}))
            if request.action_id.startswith("f09-diagnostics-outcome-"):
                return result(request.action_id, json.dumps({"deployment_id":connected.deployment_id,
                    "vm_role":"vm_b", "state":"interrupted", "closed_paths":[
                        "/var/lib/cnb/work/metadata/vm_b.json",
                        "/var/lib/cnb/work/diagnostics/vm_b.jsonl",
                        "/var/lib/cnb/work/diagnostics/vm_b-clock.jsonl"]}))
            return result(request.action_id)

    runner = Runner()
    process = start_remote_diagnostics(connected, context, runner=runner,
        remote_root=f"/var/lib/cnb/control/{connected.deployment_id}", deadline=deadline(), clock=lambda:100)
    assert process.role == "vm_b" and process.pid == process.process_group == 4321
    assert process.boot_id == boot_id and process.start_ticks == 7654
    closure = stop_remote_diagnostics(connected, process, runner=runner,
        deadline=deadline(), clock=lambda:100)
    assert closure.state == "closed" and closure.closed_at is not None
    assert closure.outcome["state"] == "interrupted" and len(closure.outcome["closed_paths"]) == 3
    assert [item.action_id.split("-")[2] for item in runner.requests if item.action_id.startswith("f09-diagnostics-")] == [
        "mkdir", "helper", "context", "start", "stop", "outcome"]


def test_remote_f04_collector_start_failure_retains_bounded_failed_action(tmp_path):
    import json
    from cloud_network_benchmark.lifecycle_adapters import start_remote_diagnostics
    from cloud_network_benchmark.lifecycle_cli import _measurement_failure_projection
    from cloud_network_benchmark.lifecycle_remote import _measurement_failure_outcome
    from tests.fixtures.f02r.support import connection, deadline, result
    from tests.integration.test_diagnostics_collection import seed

    connected = connection(tmp_path)
    metadata = seed("vm_b")
    metadata["deployment_id"] = connected.deployment_id
    context = {"deployment_id": connected.deployment_id, "vm_role": "vm_b", "provider": "aws",
        "interface": "eth0", "output_root": "/var/lib/cnb/work", "duration_seconds": 60,
        "metadata_seed": metadata}

    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-diagnostics-start-"):
                return result(request.action_id, success=False,
                    stderr="SyntaxError: collector start failed; AWS_SESSION_TOKEN=synthetic-secret")
            return result(request.action_id)

    runner = Runner()
    try:
        start_remote_diagnostics(connected, context, runner=runner,
            remote_root=f"/var/lib/cnb/control/{connected.deployment_id}", deadline=deadline(), clock=lambda:100)
    except RuntimeError as exc:
        stage = _measurement_failure_outcome(exc)
    else:
        raise AssertionError("failed production collector start must remain a failed measurement")

    projection = _measurement_failure_projection("synthetic-run-aws", "aws", stage)
    serialized = json.dumps(projection)
    assert len(runner.requests) == 4
    assert stage.succeeded is False
    assert projection["commands"][0]["action_id"].startswith("f09-diagnostics-start-")
    assert projection["commands"][0]["exit_code"] == 1
    assert "SyntaxError" in projection["commands"][0]["diagnostic"]
    assert "synthetic-secret" not in serialized
    assert connected.vm_b.host not in serialized
    assert "StrictHostKeyChecking" not in serialized


def test_vm_b_listener_closure_stops_selected_systemd_units_and_observes_closed_logs(tmp_path):
    from cloud_network_benchmark.lifecycle_adapters import stop_vm_b_listeners
    from tests.fixtures.f02r.support import connection, deadline, result

    connected = connection(tmp_path)
    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-listener-exit-"):
                return result(request.action_id,
                    "LoadState=loaded\nActiveState=inactive\nMainPID=0\n"
                    "InactiveEnterTimestamp=Fri 2026-10-23 10:11:00 UTC\n")
            return result(request.action_id)
    runner = Runner()
    closure = stop_vm_b_listeners(connected, runner=runner, deadline=deadline(), clock=lambda:100)
    assert closure.closed and closure.closed_at is not None
    assert set(closure.observations) == {"sockperf", "iperf3"}
    stops = [item.argv[-1] for item in runner.requests if "systemctl stop" in item.argv[-1]]
    assert len(stops) == 2
    assert all(connected.deployment_id in item for item in stops)
    assert all("pkill" not in item for item in stops)


def test_vm_b_listener_closure_fails_closed_when_unit_is_still_active(tmp_path):
    from cloud_network_benchmark.lifecycle_adapters import stop_vm_b_listeners
    from tests.fixtures.f02r.support import connection, deadline, result
    connected = connection(tmp_path)
    class Runner:
        def run(self, request):
            if request.action_id.startswith("f09-listener-exit-"):
                return result(request.action_id,
                    "LoadState=loaded\nActiveState=active\nMainPID=4321\n"
                    "InactiveEnterTimestamp=n/a\n")
            return result(request.action_id)
    closure = stop_vm_b_listeners(connected, runner=Runner(), deadline=deadline(), clock=lambda:100)
    assert not closure.closed and closure.closed_at is None
    assert len(closure.failures) == 2


def test_vm_b_listener_terminal_states_require_exact_saved_process_absence(tmp_path):
    import json
    import os
    import subprocess
    import sys
    from datetime import datetime, timezone
    from pathlib import Path
    import pytest
    from cloud_network_benchmark.bootstrap import ListenerObservation
    from cloud_network_benchmark.lifecycle_adapters import stop_vm_b_listeners
    from tests.fixtures.f02r.support import connection, deadline, result

    if not Path("/proc/sys/kernel/random/boot_id").is_file():
        pytest.skip("listener process identity regression requires Linux /proc")
    connected = connection(tmp_path)
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    processes = {}
    saved = []
    for tool, port in (("sockperf", 11111), ("iperf3", 5201)):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        processes[tool] = process
        stat = Path(f"/proc/{process.pid}/stat").read_text()
        start_ticks = int(stat[stat.rfind(")") + 2:].split()[19])
        saved.append(ListenerObservation(role="vm_b", tool=tool, address=connected.private_ipv4_b,
            protocol="udp" if tool == "sockperf" else "tcp", port=port,
            unit=f"cnb-{connected.deployment_id}-{tool}", binary_path=f"/var/lib/cnb/install/bin/{tool}",
            stdout_path=f"/var/lib/cnb/work/server-logs/{tool}.log",
            stderr_path=f"/var/lib/cnb/work/server-logs/{tool}.err",
            allowed_source=f"{connected.private_ipv4_a}/32", state="active", pid=process.pid,
            boot_id=boot_id, start_ticks=start_ticks))

    class Runner:
        def __init__(self, absence_payloads=None):
            self.requests = []
            self.absence_payloads = absence_payloads or {}
        def run(self, request):
            self.requests.append(request)
            aid = request.action_id
            if aid.startswith("f09-listener-stop-"):
                tool = aid.rsplit("-", 1)[-1]
                if processes[tool].poll() is None:
                    processes[tool].terminate()
                    processes[tool].wait(timeout=3)
                return result(aid)
            if aid.startswith("f09-listener-exit-"):
                if aid.endswith("-sockperf"):
                    return result(aid, "LoadState=not-found\nActiveState=inactive\nMainPID=0\nInactiveEnterTimestamp= \n")
                return result(aid, "LoadState=loaded\nActiveState=failed\nMainPID=0\nInactiveEnterTimestamp=Fri 2026-11-27 12:18:04 UTC\n")
            if aid.startswith("f09-listener-closure-clock-"):
                return result(aid, datetime.now(timezone.utc).isoformat() + "\n")
            if aid.startswith("f09-listener-process-absence-"):
                tool = aid.rsplit("-", 1)[-1]
                if tool in self.absence_payloads:
                    return result(aid, json.dumps(self.absence_payloads[tool]))
                import shlex
                remote = shlex.split(request.argv[-1])
                observed = subprocess.run([sys.executable, *remote[1:]], capture_output=True,
                    text=True, timeout=3)
                return result(aid, observed.stdout, success=observed.returncode == 0,
                    stderr=observed.stderr)
            raise AssertionError(f"unexpected listener command {aid}")

    try:
        runner = Runner()
        closure = stop_vm_b_listeners(connected, runner=runner, deadline=deadline(),
            expected_listeners=saved, clock=lambda: 100)
        assert closure.closed and not closure.failures
        assert closure.observations["sockperf"]["closure_timestamp_basis"] == "authenticated_guest_utc_after_saved_process_and_unit_cgroup_absence"
        assert closure.observations["iperf3"]["ActiveState"] == "failed"
        assert {row.action_id for row in closure.actions if "process-absence" in row.action_id} == {
            f"f09-listener-process-absence-{connected.deployment_id}-sockperf",
            f"f09-listener-process-absence-{connected.deployment_id}-iperf3"}
        for request in runner.requests:
            if request.action_id.startswith("f09-listener-process-absence-"):
                import shlex
                remote = shlex.split(request.argv[-1])
                assert remote[:2] == ["python3", "-c"]
                compile(remote[2], "production-listener-absence-check", "exec")
        for tool in ("sockperf", "iperf3"):
            absence = next(row for row in closure.actions
                if row.action_id == f"f09-listener-process-absence-{connected.deployment_id}-{tool}")
            checked_at = datetime.fromisoformat(absence.result["finished_at"].replace("Z", "+00:00"))
            closed_at = datetime.fromisoformat(closure.observations[tool]["closed_at_utc"])
            assert closed_at >= checked_at and closed_at.microsecond > 0
        missing_identity = stop_vm_b_listeners(connected, runner=Runner(), deadline=deadline(),
            expected_listeners=(), clock=lambda: 100)
        assert not missing_identity.closed
        assert any("identity is unavailable" in reason for reason in missing_identity.failures)
        for state, observed_boot, observed_start in (
                ("present", boot_id, saved[0].start_ticks),
                ("pid_reused", boot_id, saved[0].start_ticks + 1),
                ("boot_mismatch", "0" * 36, None)):
            payloads = {tool: {"state": state, "boot_id": observed_boot,
                "pid": saved[index].pid, "start_ticks": observed_start,
                "binary_path": saved[index].binary_path, "cgroup_state": "empty"}
                for index, tool in enumerate(("sockperf", "iperf3"))}
            rejected = stop_vm_b_listeners(connected, runner=Runner(payloads), deadline=deadline(),
                expected_listeners=saved, clock=lambda: 100)
            assert not rejected.closed, state
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)


def test_remote_workspace_inventory_is_hash_bound_bounded_and_symlink_failing(tmp_path):
    import ast
    import hashlib
    import json
    import shlex
    from cloud_network_benchmark.lifecycle_adapters import inventory_remote_workspace
    from tests.fixtures.f02r.support import connection, deadline, result
    connected = connection(tmp_path)
    rows = [{"path":"measurements/unit/native.log", "size_bytes":7,
        "sha256":hashlib.sha256(b"native\n").hexdigest()}]
    class Runner:
        def __init__(self, payload): self.payload=payload; self.requests=[]
        def run(self, request):
            self.requests.append(request)
            python = shlex.split(shlex.split(request.argv[-1])[2])
            outer = ast.parse(python[2])
            compile(ast.literal_eval(outer.body[0].value.args[0]), "remote-inventory", "exec")
            return result(request.action_id, json.dumps({"files":self.payload}))
    runner = Runner(rows)
    inventory = inventory_remote_workspace(connected, role="vm_a", workspace="/var/lib/cnb/work",
        runner=runner, deadline=deadline(), clock=lambda:100)
    assert inventory.failures == () and inventory.files == tuple(rows)
    assert inventory.files[0]["sha256"] == hashlib.sha256(b"native\n").hexdigest()
    malformed = Runner([{**rows[0], "sha256":"bad"}])
    rejected = inventory_remote_workspace(connected, role="vm_a", workspace="/var/lib/cnb/work",
        runner=malformed, deadline=deadline(), clock=lambda:100)
    assert rejected.files == () and rejected.failures


def test_remote_inventory_scopes_real_venv_workspace_to_declared_artifacts(tmp_path):
    import hashlib
    import json
    import subprocess
    import sys
    from datetime import datetime, timezone
    from cloud_network_benchmark.contracts.artifacts import ArtifactInput
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.lifecycle_adapters import inventory_remote_workspace
    from tests.fixtures.f02r.support import connection, deadline

    connected = connection(tmp_path)
    workspace = tmp_path / "guest-workspace"
    native = workspace / "measurements" / "unit-1" / "sockperf.stdout.log"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"native result\n")
    venv = workspace / "runtime" / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)],
        check=True, capture_output=True, text=True)
    assert any(path.is_symlink() for path in venv.rglob("*"))
    expected = {"path": "measurements/unit-1/sockperf.stdout.log",
        "size_bytes": len(native.read_bytes()), "sha256": hashlib.sha256(native.read_bytes()).hexdigest()}

    class LocalProductionCommandRunner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            completed = subprocess.run(["sh", "-c", request.argv[-1]],
                capture_output=True, text=True, timeout=request.timeout_seconds)
            now = datetime.now(timezone.utc)
            return CommandResult(action_id=request.action_id,
                outcome="succeeded" if completed.returncode == 0 else "failed",
                started_at=now, finished_at=now, duration_seconds=0,
                exit_code=completed.returncode, stdout=completed.stdout, stderr=completed.stderr)

    declarations = [ArtifactInput(artifact_id="unit-1-sockperf-stdout",
        path=expected["path"], kind="sockperf-log", producer="vm_a", unit_id="unit-1",
        expectation="required")]
    runner = LocalProductionCommandRunner()
    scoped = inventory_remote_workspace(connected, role="vm_a", workspace=str(workspace),
        runner=runner, deadline=deadline(), clock=lambda:100, declarations=declarations)
    assert scoped.failures == () and scoped.files == (expected,)
    assert "runtime/venv" not in json.dumps(scoped.files)
    assert runner.requests[0].action_id.startswith("f09-inventory-")

    # The legacy full-tree contract remains strict and exposes the actual venv links.
    full_scan = inventory_remote_workspace(connected, role="vm_a", workspace=str(workspace),
        runner=runner, deadline=deadline(), clock=lambda:100)
    assert full_scan.files == () and full_scan.failures

    outside = tmp_path / "foreign-native.log"
    outside.write_text("foreign", encoding="utf-8")
    escaped = workspace / "measurements" / "unit-1" / "unexpected.log"
    escaped.symlink_to(outside)
    symlink_declaration = ArtifactInput(artifact_id="unit-1-unexpected",
        path="measurements/unit-1/unexpected.log", kind="native", producer="vm_a",
        unit_id="unit-1", expectation="optional")
    rejected = inventory_remote_workspace(connected, role="vm_a", workspace=str(workspace),
        runner=runner, deadline=deadline(), clock=lambda:100, declarations=[symlink_declaration])
    assert rejected.files == () and rejected.failures


def test_stage_guest_runtime_uses_trusted_scp_and_verifies_digest_revision_and_dependencies(
        repository_root, tmp_path):
    import json
    import tarfile
    from cloud_network_benchmark.lifecycle_adapters import stage_guest_runtime
    from tests.fixtures.f02r.support import connection, deadline, result

    connected = connection(tmp_path)
    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-runtime-mkdir-"):
                return result(request.action_id)
            if request.action_type == "scp":
                archive = Path(request.argv[-2])
                with tarfile.open(archive, "r:gz") as tar:
                    names = tar.getnames()
                    assert "runtime-source-revision.txt" in names
                    assert "source/cloud_network_benchmark/lifecycle_guest.py" in names
                    assert tar.extractfile("runtime-source-revision.txt").read() == b"a" * 40 + b"\n"
                assert request.argv[-1].endswith("/runtime-source.tar.gz")
                return result(request.action_id)
            assert request.action_type == "ssh"
            assert "sha256sum" in request.argv[-1] and "python3 -m venv" in request.argv[-1]
            assert "-m pip install" in request.argv[-1]
            assert "pydantic>=2.13.5,<3" in request.argv[-1] and "PyYAML>=6.0,<7" in request.argv[-1]
            return result(request.action_id, json.dumps({"python":"3.11.13", "pydantic":"2.14.0", "yaml":"6.0.2"}))
    runner = Runner()
    evidence = stage_guest_runtime(connected, source_root=repository_root, source_revision="a" * 40,
        remote_root=f"/var/lib/cnb/runtime/{connected.deployment_id}", runner=runner,
        deadline=deadline(), clock=lambda:100)
    assert evidence.source_revision == "a" * 40
    assert evidence.python_version == "3.11.13" and evidence.pydantic_version == "2.14.0"
    assert evidence.yaml_version == "6.0.2" and len(evidence.archive_sha256) == 64
    assert [request.action_type for request in runner.requests] == ["ssh", "scp", "ssh"]
    assert "mkdir -p" in runner.requests[0].argv[-1]
    assert all(request.redactions for request in runner.requests)


def test_stage_guest_runtime_fails_closed_when_transfer_or_readiness_budget_fails(repository_root, tmp_path):
    from cloud_network_benchmark.lifecycle_adapters import stage_guest_runtime
    from tests.fixtures.f02r.support import connection, deadline, result

    connected = connection(tmp_path)
    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-runtime-mkdir-"):
                return result(request.action_id)
            return result(request.action_id, success=False, stderr="synthetic failure")
    runner = Runner()
    with pytest.raises(RuntimeError, match="archive transfer"):
        stage_guest_runtime(connected, source_root=repository_root, source_revision="a" * 40,
            remote_root=f"/var/lib/cnb/runtime/{connected.deployment_id}", runner=runner,
            deadline=deadline(), clock=lambda:100)
    assert len(runner.requests) == 2
    runner = Runner()
    with pytest.raises(TimeoutError, match="readiness remainder"):
        stage_guest_runtime(connected, source_root=repository_root, source_revision="a" * 40,
            remote_root=f"/var/lib/cnb/runtime/{connected.deployment_id}", runner=runner,
            deadline=deadline(), clock=lambda:200)
    assert runner.requests == []


def test_staged_runtime_import_execution_does_not_mutate_immutable_package_digest(tmp_path):
    import importlib.util
    import json
    import tarfile
    from cloud_network_benchmark.lifecycle_adapters import stage_guest_runtime
    from tests.fixtures.f02r.support import connection, deadline, result

    source_root = tmp_path / "source"
    package = source_root / "src" / "cloud_network_benchmark"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def answer():\n    return 42\n")
    source_digest = package_tree_sha256(package)
    remote = tmp_path / "remote"
    connection_root = tmp_path / "connection"
    connection_root.mkdir()
    connected = connection(connection_root)

    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-runtime-mkdir-"):
                remote.mkdir(parents=True, exist_ok=True)
                return result(request.action_id)
            if request.action_type == "scp":
                archive_path = Path(request.argv[-2])
                runtime_root = remote / "runtime"
                runtime_root.mkdir(parents=True, exist_ok=True)
                with tarfile.open(archive_path, "r:gz") as archive:
                    archive.extractall(runtime_root)
                return result(request.action_id)
            source = remote / "runtime" / "source"
            spec = importlib.util.spec_from_file_location("f09_staged_package", source / "cloud_network_benchmark" / "__init__.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            assert module.answer() == 42
            return result(request.action_id, json.dumps({"python":"3.11.13", "pydantic":"2.14.0", "yaml":"6.0.2"}))

    stage_guest_runtime(connected, source_root=source_root, source_revision="a" * 40,
        remote_root="/var/lib/cnb/runtime/test", runner=Runner(), deadline=deadline(), clock=lambda:100)
    assert package_tree_sha256(package) == source_digest


@pytest.mark.parametrize("role", ["vm_a", "vm_b"])
def test_standalone_diagnostics_run_only_for_explicit_guest_role(tmp_path, role):
    from tests.integration.test_diagnostics_collection import FakeClock, seed, snapshot
    from cloud_network_benchmark.lifecycle_guest import run_local_diagnostics
    output = tmp_path / role; output.mkdir()
    context = {"deployment_id":"RUN-deployment", "vm_role":role, "provider":"aws", "interface":"eth0",
        "output_root":str(output), "duration_seconds":1, "metadata_seed":seed(role)}
    outcome = run_local_diagnostics(context, expected_deployment_id="RUN-deployment", expected_role=role,
        root=Path(__file__).parents[1] / "fixtures/f04", clock=FakeClock(),
        run_command=lambda *_:{"returncode":1,"stdout":"","stderr":"fixture"},
        snapshot_reader=lambda *_:snapshot(0), stop_requested=lambda:False)
    assert outcome["vm_role"] == role and outcome["state"] == "completed"
    assert (output / f"diagnostics/{role}.jsonl").is_file()
    with pytest.raises(ValueError, match="does not match"):
        run_local_diagnostics(context, expected_deployment_id="another-run", expected_role=role,
            root=Path(__file__).parents[1] / "fixtures/f04", clock=FakeClock(),
            run_command=lambda *_:{"returncode":1,"stdout":"","stderr":"fixture"},
            snapshot_reader=lambda *_:snapshot(0), stop_requested=lambda:False)


@pytest.mark.parametrize("case,expected,signals", [
    ("term", "process_group_stopped", [15]),
    ("kill", "process_group_stopped", [15, 9]),
    ("orphan", "process_group_stopped", [15]),
    ("zombie", "process_group_stopped", []),
    ("reused", "cancellation_unverified", []),
    ("boot", "cancellation_unverified", []),
    ("record", "cancellation_unverified", []),
    ("session", "cancellation_unverified", []),
    ("older_member", "cancellation_unverified", []),
    ("reused_during_term", "cancellation_unverified", [15]),
    ("never_exits", "cancellation_unverified", [15, 9]),
])
def test_f03_scoped_stop_payload_identity_zombies_and_bounded_escalation(
        tmp_path, monkeypatch, case, expected, signals):
    """Execute the exact shipped Python/argv with synthetic /proc on every OS."""
    import builtins
    import contextlib
    import io
    import json
    import os
    import shlex
    import sys
    import time
    from datetime import datetime, timezone
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.lifecycle_adapters import _stop_remote_f03
    from tests.fixtures.f02r.support import connection, deadline

    connected = connection(tmp_path)
    record = {"deployment_id": connected.deployment_id, "invocation_id": "payload-test",
              "pid": 100, "process_group": 100, "session_id": 100,
              "boot_id": "test-boot", "start_ticks": 200}
    process_path = tmp_path / "process.json"
    process_path.write_text(json.dumps(record | ({"invocation_id": "other"} if case == "record" else {})))
    # PID, PGID, SID, start ticks, state. A child may remain after its leader exits.
    members = {100: [100, 100, 200, "S"], 101: [100, 100, 201, "S"]}
    if case == "orphan":
        del members[100]
    if case == "zombie":
        for row in members.values(): row[3] = "Z"
    if case == "reused": members[100][2] += 1
    if case == "session": members[101][1] = 99
    if case == "older_member": members[101][2] = 199
    observed_signals = []
    elapsed = [0.0]
    original_open, original_listdir = builtins.open, os.listdir

    def proc_open(path, *args, **kwargs):
        path = str(path)
        if path == "/proc/sys/kernel/random/boot_id":
            return io.StringIO("other-boot" if case == "boot" else "test-boot")
        if path.startswith("/proc/") and path.endswith("/stat"):
            pid = int(path.split("/")[2])
            pgid, sid, ticks, state = members[pid]
            tail = [state, "1", str(pgid), str(sid), *(["0"] * 15), str(ticks)]
            return io.StringIO(f"{pid} (synthetic name) " + " ".join(tail))
        return original_open(path, *args, **kwargs)

    def killpg(group, sig):
        assert group == 100
        observed_signals.append(int(sig))
        if case == "reused_during_term":
            members[100][2] += 1
        elif case != "never_exits" and (int(sig) == 9 or case != "kill"):
            for row in members.values(): row[3] = "Z"

    class PayloadRunner:
        def run(self, command):
            remote = shlex.split(command.argv[-1])
            assert remote[:2] == ["sh", "-c"]
            tokens = shlex.split(remote[2])
            assert tokens[:2] == ["python3", "-c"]
            stdout = io.StringIO()
            with monkeypatch.context() as patch, contextlib.redirect_stdout(stdout):
                patch.setattr(sys, "argv", ["-c", *tokens[3:]])
                patch.setattr(builtins, "open", proc_open)
                patch.setattr(os, "listdir", lambda path: list(map(str, members)) if path == "/proc" else original_listdir(path))
                patch.setattr(os, "killpg", killpg)
                patch.setattr(time, "monotonic", lambda: elapsed[0])
                patch.setattr(time, "sleep", lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))
                error = ""
                try:
                    exec(tokens[2], {})
                    code = 0
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) else 1
                    error = str(exc.code)
            now = datetime.now(timezone.utc)
            return CommandResult(action_id=command.action_id,
                outcome="succeeded" if code == 0 else "failed", started_at=now,
                finished_at=now + timedelta(seconds=elapsed[0]), duration_seconds=elapsed[0], exit_code=code,
                stdout=stdout.getvalue(), stderr=error)

    actions = []
    assert _stop_remote_f03(connected, record, record["invocation_id"],
        process_path=str(process_path), runner=PayloadRunner(), deadline=deadline(),
        clock=lambda: 100, actions=actions) == expected, json.dumps(actions[-1].result)
    assert observed_signals == signals, json.dumps(actions[-1].result)
    assert elapsed[0] <= 5.0


def test_f03_poll_loop_survives_bounded_day_checkpoint_failure_and_keeps_prior_replay(
        repository_root, tmp_path):
    """A failed optional checkpoint records missingness without changing F03's outcome."""
    import json
    import hashlib
    from datetime import datetime, timezone
    from pathlib import Path
    from types import SimpleNamespace
    from cloud_network_benchmark.day_checkpoint import reconstruct_checkpoint_chain
    from cloud_network_benchmark.day_checkpoint_runtime import build_day_checkpoint_callback
    from cloud_network_benchmark.lifecycle_adapters import GuestRuntimeEvidence, run_remote_f03
    from cloud_network_benchmark.lifecycle_guest import GuestOutcome, GuestRequest, package_tree_sha256
    from cloud_network_benchmark.native import SourceRef, parse_iperf3, parse_sockperf
    from tests.f03_support import observation
    from tests.fixtures.f02r.support import connection, deadline, result

    connected = connection(tmp_path)
    day_observation = observation(repository_root, "diagnostic_day")
    identity = connected.identity.model_copy(update={"experiment_id": day_observation.experiment_id,
        "config_id": day_observation.config_id, "observation_id": "checkpoint-f03-observation"})
    runtime_root = f"/var/lib/cnb/runtime/{connected.deployment_id}/runtime"
    package_root = Path(runtime_root) / "source/cloud_network_benchmark"
    package_digest = package_tree_sha256(repository_root / "src/cloud_network_benchmark")
    request = GuestRequest(schema_version=2, identity=identity, observation=day_observation,
        b_private_ipv4="10.0.0.2", output_root=Path(runtime_root) / "results",
        effective_deadline_utc=deadline().cap_expires_at, safe_remaining_seconds=240,
        clock_uncertainty_seconds=1, source_revision="a" * 40, expected_source_revision="a" * 40,
        package_root=package_root, package_sha256=package_digest, shutdown_grace_seconds=1)
    runtime = GuestRuntimeEvidence("a" * 40, package_digest, "b" * 64, runtime_root,
        "3.13", "2.1", "6.0", ())

    native_root = repository_root / "tests/fixtures/f08/native"
    source_root = tmp_path / "guest-source"
    csv_source = source_root / "measurements/day/probes/probe-chunk-000001.csv"
    receiver_source = source_root / "server-logs/iperf3-server.jsonl"
    csv_source.parent.mkdir(parents=True)
    receiver_source.parent.mkdir(parents=True)
    csv_bytes = (native_root / "sockperf.csv").read_bytes()
    receiver_bytes = (native_root / "iperf3.jsonl").read_bytes()
    csv_source.write_bytes(csv_bytes)
    receiver_source.write_bytes(receiver_bytes)
    checkpoint_root = tmp_path / "halle-offline"
    checkpoint_root.mkdir()
    calls = [0]
    fake_tick = [10.0]

    def monotonic():
        fake_tick[0] += 0.1
        return fake_tick[0]

    def acquire(**_kwargs):
        calls[0] += 1
        if calls[0] > 1:
            # Model bounded transfer failure after guest-side data has vanished.
            assert not csv_source.exists() and not receiver_source.exists()
            raise OSError("simulated checkpoint transfer timeout at configured bound")
        files = {"vm_a/measurements/day/probes/probe-chunk-000001.csv": csv_source.read_bytes(),
            "vm_b/server-logs/iperf3-server.jsonl": receiver_source.read_bytes()}
        offsets = {key: len(data) for key, data in files.items()}
        hashes = {key: hashlib.sha256(data).hexdigest() for key, data in files.items()}
        return {"files": files, "source_offsets": offsets, "source_prefix_sha256": hashes,
            "command_provenance": [{"kind": "source_snapshot", "role": key.split("/", 1)[0],
                "path": "/var/lib/cnb/work/" + key.split("/", 1)[1], "source_offset": offsets[key],
                "source_prefix_sha256": hashes[key], "action_ids": ["offline-copy"]}
                for key in files], "source_read_bytes": sum(offsets.values())}

    settings = {"enabled": True, "destination_root": checkpoint_root, "cadence_seconds": 0.01,
        "maximum_checkpoint_bytes": 2_000_000, "maximum_source_bytes": 4_000_000,
        "maximum_transfer_seconds": 10, "maximum_io_bytes_per_second": 2_000_000, "maximum_attempts": 110}
    checkpoint_callback = build_day_checkpoint_callback(settings, acquire=acquire,
        monotonic=monotonic, utc_now=lambda: datetime.now(timezone.utc))
    progress = {"deployment_id": connected.deployment_id, "producer": None,
        "sockperf_chunks": [{"path": "measurements/day/probes/probe-chunk-000001.csv",
            "state": "completed", "output_state": "complete", "unit_id": "probe-chunk-000001",
            "phase": "idle", "streams": 1, "trial_index": 1, "parent_unit_id": "diagnostic-day"}],
        "tcp_client": None, "iperf3_outputs": [], "command_journal": [{
            "kind": "tcp_client", "action_id": "iperf3-diagnostic-day", "unit_id": "diagnostic-day",
            "path": "measurements/day/iperf3-client.jsonl", "argv": ["iperf3", "-c", "10.0.0.2", "-t", "86400"],
            "boot_id": "12345678-1234-1234-1234-123456789abc", "start_ticks": 12345,
            "started_at": datetime.now(timezone.utc).isoformat(), "started_monotonic": 1.0,
            "timeout_seconds": 86400.0, "requested_seconds": 86400, "streaming_output": True,
            "state": "running", "exit_code": None, "finished_at": None, "finished_monotonic": None}]}
    deployment = SimpleNamespace(provider="aws", run_id=connected.run_id,
        deployment_id=connected.deployment_id)
    pair = SimpleNamespace(deployment_id=connected.deployment_id)
    bootstrap = SimpleNamespace(listeners=[])
    diagnostics = {}
    callback = lambda current: checkpoint_callback(deployment, pair, connected, bootstrap,
        diagnostics, current, deadline())

    # Publish one useful checkpoint before loss, then remove both fake guest sources.
    published = callback(progress)
    assert published is not None and published.is_dir()
    csv_source.unlink(); receiver_source.unlink()

    class Runner:
        def __init__(self):
            self.polls = 0
            self.request_payload = None
            self.outcome_payload = None
        def run(self, command):
            action = command.action_id
            if action.startswith("f09-guest-request-"):
                self.request_payload = json.loads(Path(command.argv[-2]).read_text())
            elif action.startswith("f09-guest-run-"):
                invocation = action.removeprefix("f09-guest-run-")
                return result(action, json.dumps({"deployment_id": connected.deployment_id,
                    "invocation_id": invocation, "pid": 25001, "process_group": 25001,
                    "session_id": 25001, "boot_id": "synthetic-boot", "start_ticks": 12345}))
            elif action.startswith("f09-guest-status-"):
                self.polls += 1
                status = "CNB_STATUS=running" if self.polls == 1 else "CNB_STATUS=exited 0"
                return result(action, status + "\nCNB_OBSERVER_PROGRESS="
                    + json.dumps(progress, separators=(",", ":")))
            elif action.startswith("f09-guest-outcome-"):
                started = datetime.now(timezone.utc)
                outcome = GuestOutcome(identity=identity, outcome="succeeded",
                    executed_unit_ids=[unit.unit_id for unit in day_observation.measurement_units],
                    unexecuted_unit_ids=[], commands=[], timings=[], artifact_paths=[],
                    source_revision=request.source_revision, package_sha256=request.package_sha256,
                    guest_started_at=started, guest_finished_at=started)
                Path(command.argv[-1]).write_text(outcome.model_dump_json())
            return result(action)

    report = run_remote_f03(connected, request, runner=Runner(), runtime=runtime,
        deadline=deadline(), clock=lambda: 100, sleep=lambda _seconds: None,
        on_day_checkpoint=callback)
    assert report.failure is None and report.outcome is not None
    assert report.outcome.outcome == "succeeded"
    assert report.outcome.executed_unit_ids == [unit.unit_id for unit in day_observation.measurement_units]
    assert calls[0] >= 2
    failures = list((checkpoint_root / ".day-checkpoint-attempts").glob("*.json"))
    assert failures
    assert all(json.loads(path.read_text())["checkpoint_published"] is False for path in failures)

    identity_map = {"run_id": connected.run_id, "deployment_id": connected.deployment_id,
        "provider": connected.provider}
    recovered = reconstruct_checkpoint_chain(checkpoint_root, identity=identity_map)
    assert recovered["vm_a/measurements/day/probes/probe-chunk-000001.csv"] == csv_bytes
    assert recovered["vm_b/server-logs/iperf3-server.jsonl"] == receiver_bytes
    assert "vm_a/measurements/day/iperf3-client.jsonl" not in recovered
    recovered_csv = tmp_path / "recovered-probe.csv"
    recovered_csv.write_bytes(recovered["vm_a/measurements/day/probes/probe-chunk-000001.csv"])
    parsed_rtt = parse_sockperf(recovered_csv, None, source=SourceRef("day-probe", recovered_csv.name,
        hashlib.sha256(csv_bytes).hexdigest(), "probe-chunk-000001", connected.deployment_id, "vm_a"))
    assert parsed_rtt.samples
    recovered_receiver = tmp_path / "recovered-receiver.jsonl"
    recovered_receiver.write_bytes(recovered["vm_b/server-logs/iperf3-server.jsonl"])
    parsed_tcp = parse_iperf3(recovered_receiver, format="jsonl", source=SourceRef("iperf3_server_log",
        recovered_receiver.name, hashlib.sha256(receiver_bytes).hexdigest(), None,
        connected.deployment_id, "vm_b"))
    assert parsed_tcp.receiver_intervals


@pytest.mark.parametrize(("source_case", "verified_stop"), [
    ("partial", True), ("missing", True), ("malformed", True),
    ("wrong_identity", True), ("partial", False), ("nonzero_exit", True),
], ids=["partial-source", "missing-source", "malformed-source", "wrong-identity",
    "unverified-stop", "nonzero-terminal-status"])
def test_remote_f03_preserves_partial_outcome_only_after_verified_stop(
        repository_root, tmp_path, source_case, verified_stop):
    import json
    from datetime import datetime, timedelta, timezone
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.contracts.measurements import CommandEvidence, MeasurementTiming
    from cloud_network_benchmark.lifecycle_adapters import GuestRuntimeEvidence, run_remote_f03
    from cloud_network_benchmark.lifecycle_guest import GuestOutcome, package_tree_sha256
    from tests.fixtures.f02r.support import connection, deadline, result

    connected = connection(tmp_path)
    base, _clock = _request(repository_root, tmp_path)
    runtime_root = f"/var/lib/cnb/runtime/{connected.deployment_id}/runtime"
    digest = package_tree_sha256(repository_root / "src/cloud_network_benchmark")
    request = type(base).model_validate({**base.model_dump(mode="python"),
        "identity": connected.identity.model_dump(mode="python"),
        "observation": {**base.observation.model_dump(mode="python"), "provider": "aws"},
        "output_root": f"{runtime_root}/results",
        "package_root": f"{runtime_root}/source/cloud_network_benchmark",
        "source_revision": "a"*40, "expected_source_revision": "a"*40,
        "package_sha256": digest})
    runtime = GuestRuntimeEvidence("a"*40, digest, "b"*64, runtime_root,
        "3.12.3", "2.14.0", "6.0.2", ())
    unit = request.observation.measurement_units[0]
    started = datetime.now(timezone.utc)
    action_id = f"sockperf-{unit.unit_id}"
    command = CommandEvidence(schema_version=2,
        request={"action_id": action_id, "argv": ["sockperf", "ping-pong", "-t", "10"]},
        result={"outcome": "succeeded"}, producer="vm_a", deployment_id=connected.deployment_id,
        unit_id=unit.unit_id, binary_version={"value": "sockperf-1"},
        source_identity={"value": "synthetic partial guest source"},
        monotonic_started={"value": 10.0}, monotonic_finished={"value": 11.0},
        started_at={"value": started}, finished_at={"value": started + timedelta(seconds=1)})
    timing = MeasurementTiming(unit_id=unit.unit_id, deployment_id=connected.deployment_id,
        probe_test_started_at={"value": started}, tcp_started_at={"unavailable_reason": "idle unit"},
        measured_started_at={"value": started}, measured_finished_at={"value": started + timedelta(seconds=1)},
        monotonic_started={"value": 10.0}, monotonic_finished={"value": 11.0}, omitted_seconds=0,
        overlap_seconds={"unavailable_reason": "partial interruption fixture"})
    partial = GuestOutcome(identity=request.identity, outcome="failed",
        executed_unit_ids=[unit.unit_id],
        unexecuted_unit_ids=[item.unit_id for item in request.observation.measurement_units[1:]],
        commands=[command.model_dump(mode="json")], timings=[timing.model_dump(mode="json")],
        artifact_paths=[], failures=[{"category": "controller_interruption",
            "message": "interrupted after first completed unit", "occurred_at": started}],
        source_revision=runtime.source_revision, package_sha256=runtime.package_sha256,
        guest_started_at=started, guest_finished_at=started + timedelta(seconds=1))
    raw_partial = partial.model_dump_json().encode("utf-8")
    if source_case == "wrong_identity":
        changed = request.identity.model_copy(update={"run_id": "different-run"})
        raw_partial = partial.model_copy(update={"identity": changed}).model_dump_json().encode("utf-8")

    class Runner:
        def __init__(self, cancellation): self.requests = []; self.cancellation = cancellation
        def run(self, command):
            self.requests.append(command)
            if command.action_id.startswith("f09-guest-run-"):
                assert "setsid sh -c" in command.argv[-1]
                invocation = command.action_id.removeprefix("f09-guest-run-")
                return result(command.action_id, json.dumps({"deployment_id": connected.deployment_id,
                    "invocation_id": invocation, "pid": 25001, "process_group": 25001,
                    "session_id": 25001, "boot_id": "synthetic-boot", "start_ticks": 12345}))
            if command.action_id.startswith("f09-guest-status-"):
                if source_case == "nonzero_exit":
                    return result(command.action_id, "exited 1")
                self.cancellation.set()
                return result(command.action_id, "running")
            if command.action_id.startswith("f09-guest-cancel-"):
                assert "b64decode" in command.argv[-1]
                return result(command.action_id,
                    "process_group_stopped" if verified_stop else "cancellation_unverified")
            if command.action_id.startswith("f09-guest-outcome-"):
                if source_case == "missing":
                    now = datetime.now(timezone.utc)
                    return CommandResult(action_id=command.action_id, outcome="failed",
                        started_at=now, finished_at=now, duration_seconds=0, exit_code=1,
                        stdout="", stderr="outcome absent")
                Path(command.argv[-1]).write_bytes(b"not-json\n" if source_case == "malformed" else raw_partial)
            return result(command.action_id)

    import threading
    cancellation = threading.Event()
    runner = Runner(cancellation)
    report = run_remote_f03(connected, request, runner=runner, runtime=runtime,
        deadline=deadline(), clock=lambda:100, cancel_event=cancellation, sleep=lambda _seconds: None)
    if source_case == "nonzero_exit":
        assert "guest exited with status 1" in report.failure
    else:
        assert "controller cancellation" in report.failure
    if verified_stop:
        assert any(item.action_id.startswith("f09-guest-outcome-") for item in report.actions)
        if source_case in {"partial", "nonzero_exit"}:
            assert report.outcome is not None and report.outcome.outcome == "failed"
            assert report.outcome.executed_unit_ids == [unit.unit_id]
            assert report.outcome.commands and report.outcome.timings
            assert report.outcome_source_bytes == raw_partial
            assert "partial guest outcome retained" in report.failure
        else:
            assert report.outcome is None
            assert "partial guest outcome unavailable" in report.failure
            if source_case == "malformed":
                assert report.outcome_source_bytes == b"not-json\n"
            if source_case == "wrong_identity":
                assert report.outcome_source_bytes == raw_partial
    else:
        assert report.outcome is None and report.outcome_source_bytes is None
        assert "verified closure was not established" in report.failure
        assert not any(item.action_id.startswith("f09-guest-outcome-") for item in report.actions)
    action_names = [item.action_id.split("-")[2] for item in report.actions if item.action_id.startswith("f09-guest-")]
    assert action_names[:5] == ["control", "request", "run", "status", "cancel"]
    if verified_stop:
        assert action_names[-1] == "outcome"
    cancel = next(item for item in report.actions if item.action_id.startswith("f09-guest-cancel-"))
    assert cancel.result["stdout"] == ("process_group_stopped" if verified_stop else "cancellation_unverified")


def test_f03_scoped_stop_reaps_owned_session_when_original_leader_has_exited(tmp_path):
    """Exercise the production stop script against a real local session, offline."""
    import json
    import os
    import shlex
    import subprocess
    import sys
    from datetime import datetime, timezone
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.lifecycle_adapters import _stop_remote_f03
    from tests.fixtures.f02r.support import connection, deadline

    if not Path("/proc/self/stat").is_file():
        pytest.skip("the local test host has no Linux /proc process identity interface")
    connected = connection(tmp_path)
    # Hold the leader until its identity and a real child are observed. Avoid a
    # race between the original immediate exit and reading /proc/getpgid.
    leader = subprocess.Popen([sys.executable, "-c",
        "import os,sys,time\nchild=os.fork()\nif child:\n print(child,flush=True); sys.stdin.readline(); os._exit(0)\nelse: time.sleep(30)"],
        start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    child_pid = int(leader.stdout.readline())
    assert Path(f"/proc/{child_pid}/stat").is_file()
    pid = leader.pid
    stat_path = Path(f"/proc/{pid}/stat")
    import time
    for _ in range(100):
        try:
            stat_raw = stat_path.read_text()
            break
        except FileNotFoundError:
            time.sleep(.01)
    tail = stat_raw[stat_raw.rfind(")") + 2:].split()
    record = {"deployment_id": connected.deployment_id, "invocation_id": "owned-child-session",
        "pid": pid, "process_group": os.getpgid(pid), "session_id": os.getsid(pid),
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "start_ticks": int(tail[19])}
    process_path = tmp_path / "owned-child-session.process.json"
    process_path.write_text(json.dumps(record, sort_keys=True))
    leader.stdin.write("exit\n"); leader.stdin.flush(); leader.stdin.close()
    leader.wait(timeout=2)
    leader.stdout.close()
    assert not stat_path.exists(), "test precondition: session leader has exited"
    class LocalScopedRunner:
        def run(self, command):
            remote = shlex.split(command.argv[-1])
            assert remote[:2] == ["sh", "-c"]
            tokens = shlex.split(remote[2])
            assert tokens[:2] == ["python3", "-c"]
            completed = subprocess.run([sys.executable, "-c", tokens[2], *tokens[3:]],
                capture_output=True, text=True, timeout=8)
            now = datetime.now(timezone.utc)
            return CommandResult(action_id=command.action_id,
                outcome="succeeded" if completed.returncode == 0 else "failed",
                started_at=now, finished_at=now, duration_seconds=0,
                exit_code=completed.returncode, stdout=completed.stdout,
                stderr=completed.stderr)
    actions = []
    try:
        status = _stop_remote_f03(connected, record, record["invocation_id"],
            process_path=str(process_path), runner=LocalScopedRunner(), deadline=deadline(),
            clock=lambda:100, actions=actions)
        assert status == "process_group_stopped", actions[-1].result
        assert actions and "process_group_stopped" in actions[-1].result["stdout"]
        try:
            raw = Path(f"/proc/{child_pid}/stat").read_text()
        except FileNotFoundError:
            pass
        else:
            assert raw[raw.rfind(")") + 2:].split()[0] in {"Z", "X"}
    finally:
        try:
            os.killpg(pid, 9)
        except ProcessLookupError:
            pass


def test_f03_scoped_stop_refuses_reused_pid_start_ticks(tmp_path):
    import json
    import os
    import shlex
    import subprocess
    import sys
    from datetime import datetime, timezone
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.lifecycle_adapters import _stop_remote_f03
    from tests.fixtures.f02r.support import connection, deadline

    if not Path("/proc/self/stat").is_file():
        pytest.skip("the local test host has no Linux /proc process identity interface")
    connected = connection(tmp_path)
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"], start_new_session=True)
    raw = Path(f"/proc/{process.pid}/stat").read_text()
    tail = raw[raw.rfind(")") + 2:].split()
    record = {"deployment_id": connected.deployment_id, "invocation_id": "wrong-start-ticks",
        "pid": process.pid, "process_group": os.getpgid(process.pid), "session_id": os.getsid(process.pid),
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "start_ticks": int(tail[19]) + 1}
    process_path = tmp_path / "wrong-start-ticks.process.json"
    process_path.write_text(json.dumps(record, sort_keys=True))
    class LocalScopedRunner:
        def run(self, command):
            remote = shlex.split(command.argv[-1])
            assert remote[:2] == ["sh", "-c"]
            tokens = shlex.split(remote[2])
            completed = subprocess.run([sys.executable, "-c", tokens[2], *tokens[3:]],
                capture_output=True, text=True, timeout=3)
            now = datetime.now(timezone.utc)
            return CommandResult(action_id=command.action_id,
                outcome="succeeded" if completed.returncode == 0 else "failed",
                started_at=now, finished_at=now, duration_seconds=0,
                exit_code=completed.returncode, stdout=completed.stdout,
                stderr=completed.stderr)
    actions = []
    try:
        status = _stop_remote_f03(connected, record, record["invocation_id"],
            process_path=str(process_path), runner=LocalScopedRunner(), deadline=deadline(),
            clock=lambda:100, actions=actions)
        assert status == "cancellation_unverified"
        assert process.poll() is None, "mismatched start ticks must not signal a reused PID"
    finally:
        os.killpg(process.pid, 9)
        process.wait(timeout=3)


def test_guest_sigterm_bridge_raises_interrupt_and_restores_original_handler(
        repository_root, tmp_path, monkeypatch, capsys):
    import signal
    from cloud_network_benchmark import lifecycle_guest

    request, _clock = _request(repository_root, tmp_path)
    request_path = tmp_path / "request.json"
    request_path.write_text(request.model_dump_json())
    prior = signal.getsignal(signal.SIGTERM)
    def send_sigterm(_request):
        signal.raise_signal(signal.SIGTERM)
    monkeypatch.setattr(lifecycle_guest, "execute_request", send_sigterm)
    status = lifecycle_guest.main(["--request", str(request_path),
        "--outcome", str(tmp_path / "outcome.json")])
    assert status == 1
    assert "measurement interrupted" in capsys.readouterr().err
    assert signal.getsignal(signal.SIGTERM) == prior


def test_remote_f04_collector_is_started_and_stopped_by_exact_guest_process_identity(tmp_path):
    import json
    from datetime import datetime, timezone
    from cloud_network_benchmark.lifecycle_adapters import start_remote_diagnostics, stop_remote_diagnostics
    from tests.fixtures.f02r.support import connection, deadline, result
    from tests.integration.test_diagnostics_collection import seed

    connected = connection(tmp_path)
    metadata = seed("vm_b")
    metadata["deployment_id"] = connected.deployment_id
    context = {"deployment_id": connected.deployment_id, "vm_role": "vm_b", "provider": "aws",
        "interface": "eth0", "output_root": "/var/lib/cnb/work", "duration_seconds": 60,
        "metadata_seed": metadata}
    boot_id = "12345678-1234-1234-1234-123456789abc"

    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-diagnostics-start-"):
                import shlex
                assert "setsid python3" in request.argv[-1]
                assert "process_group" in request.argv[-1] and "/proc/sys/kernel/random/boot_id" in request.argv[-1]
                remote = shlex.split(request.argv[-1])
                shell_tokens = shlex.split(remote[2])
                code_index = next(index for index in range(len(shell_tokens) - 2)
                    if shell_tokens[index:index + 2] == ["python3", "-c"])
                python_code = shell_tokens[code_index + 2]
                compile(python_code, "remote-diagnostics-process-record", "exec")

                return result(request.action_id, json.dumps({"pid": 4321, "process_group": 4321,
                    "boot_id": boot_id, "start_ticks": 7654}))
            if request.action_id.startswith("f09-diagnostics-stop-"):
                assert "killpg" in request.argv[-1] and "SIGTERM" in request.argv[-1]
                assert "4321" in request.argv[-1] and boot_id in request.argv[-1]
                assert "pkill" not in request.argv[-1]
                import shlex
                import ast
                remote = shlex.split(request.argv[-1])
                python = shlex.split(remote[2])
                outer = ast.parse(python[2])
                compile(ast.literal_eval(outer.body[0].value.args[0]), "remote-diagnostics-stop", "exec")
                return result(request.action_id, json.dumps({"state":"stopped",
                    "closed_at_utc":datetime.now(timezone.utc).isoformat().replace("+00:00","Z")}))
            if request.action_id.startswith("f09-diagnostics-outcome-"):
                return result(request.action_id, json.dumps({"deployment_id":connected.deployment_id,
                    "vm_role":"vm_b", "state":"interrupted", "closed_paths":[
                        "/var/lib/cnb/work/metadata/vm_b.json",
                        "/var/lib/cnb/work/diagnostics/vm_b.jsonl",
                        "/var/lib/cnb/work/diagnostics/vm_b-clock.jsonl"]}))
            return result(request.action_id)

    runner = Runner()
    process = start_remote_diagnostics(connected, context, runner=runner,
        remote_root=f"/var/lib/cnb/control/{connected.deployment_id}", deadline=deadline(), clock=lambda:100)
    assert process.role == "vm_b" and process.pid == process.process_group == 4321
    assert process.boot_id == boot_id and process.start_ticks == 7654
    closure = stop_remote_diagnostics(connected, process, runner=runner,
        deadline=deadline(), clock=lambda:100)
    assert closure.state == "closed" and closure.closed_at is not None
    assert closure.outcome["state"] == "interrupted" and len(closure.outcome["closed_paths"]) == 3
    assert [item.action_id.split("-")[2] for item in runner.requests if item.action_id.startswith("f09-diagnostics-")] == [
        "mkdir", "helper", "context", "start", "stop", "outcome"]


def test_remote_f04_collector_start_failure_retains_bounded_failed_action(tmp_path):
    import json
    from cloud_network_benchmark.lifecycle_adapters import start_remote_diagnostics
    from cloud_network_benchmark.lifecycle_cli import _measurement_failure_projection
    from cloud_network_benchmark.lifecycle_remote import _measurement_failure_outcome
    from tests.fixtures.f02r.support import connection, deadline, result
    from tests.integration.test_diagnostics_collection import seed

    connected = connection(tmp_path)
    metadata = seed("vm_b")
    metadata["deployment_id"] = connected.deployment_id
    context = {"deployment_id": connected.deployment_id, "vm_role": "vm_b", "provider": "aws",
        "interface": "eth0", "output_root": "/var/lib/cnb/work", "duration_seconds": 60,
        "metadata_seed": metadata}

    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-diagnostics-start-"):
                return result(request.action_id, success=False,
                    stderr="SyntaxError: collector start failed; AWS_SESSION_TOKEN=synthetic-secret")
            return result(request.action_id)

    runner = Runner()
    try:
        start_remote_diagnostics(connected, context, runner=runner,
            remote_root=f"/var/lib/cnb/control/{connected.deployment_id}", deadline=deadline(), clock=lambda:100)
    except RuntimeError as exc:
        stage = _measurement_failure_outcome(exc)
    else:
        raise AssertionError("failed production collector start must remain a failed measurement")

    projection = _measurement_failure_projection("synthetic-run-aws", "aws", stage)
    serialized = json.dumps(projection)
    assert len(runner.requests) == 4
    assert stage.succeeded is False
    assert projection["commands"][0]["action_id"].startswith("f09-diagnostics-start-")
    assert projection["commands"][0]["exit_code"] == 1
    assert "SyntaxError" in projection["commands"][0]["diagnostic"]
    assert "synthetic-secret" not in serialized
    assert connected.vm_b.host not in serialized
    assert "StrictHostKeyChecking" not in serialized


def test_vm_b_listener_closure_stops_selected_systemd_units_and_observes_closed_logs(tmp_path):
    from cloud_network_benchmark.lifecycle_adapters import stop_vm_b_listeners
    from tests.fixtures.f02r.support import connection, deadline, result

    connected = connection(tmp_path)
    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-listener-exit-"):
                return result(request.action_id,
                    "LoadState=loaded\nActiveState=inactive\nMainPID=0\n"
                    "InactiveEnterTimestamp=Fri 2026-10-23 10:11:00 UTC\n")
            return result(request.action_id)
    runner = Runner()
    closure = stop_vm_b_listeners(connected, runner=runner, deadline=deadline(), clock=lambda:100)
    assert closure.closed and closure.closed_at is not None
    assert set(closure.observations) == {"sockperf", "iperf3"}
    stops = [item.argv[-1] for item in runner.requests if "systemctl stop" in item.argv[-1]]
    assert len(stops) == 2
    assert all(connected.deployment_id in item for item in stops)
    assert all("pkill" not in item for item in stops)


def test_vm_b_listener_closure_fails_closed_when_unit_is_still_active(tmp_path):
    from cloud_network_benchmark.lifecycle_adapters import stop_vm_b_listeners
    from tests.fixtures.f02r.support import connection, deadline, result
    connected = connection(tmp_path)
    class Runner:
        def run(self, request):
            if request.action_id.startswith("f09-listener-exit-"):
                return result(request.action_id,
                    "LoadState=loaded\nActiveState=active\nMainPID=4321\n"
                    "InactiveEnterTimestamp=n/a\n")
            return result(request.action_id)
    closure = stop_vm_b_listeners(connected, runner=Runner(), deadline=deadline(), clock=lambda:100)
    assert not closure.closed and closure.closed_at is None
    assert len(closure.failures) == 2


def test_vm_b_listener_terminal_states_require_exact_saved_process_absence(tmp_path):
    import json
    import os
    import subprocess
    import sys
    from datetime import datetime, timezone
    from pathlib import Path
    import pytest
    from cloud_network_benchmark.bootstrap import ListenerObservation
    from cloud_network_benchmark.lifecycle_adapters import stop_vm_b_listeners
    from tests.fixtures.f02r.support import connection, deadline, result

    if not Path("/proc/sys/kernel/random/boot_id").is_file():
        pytest.skip("listener process identity regression requires Linux /proc")
    connected = connection(tmp_path)
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    processes = {}
    saved = []
    for tool, port in (("sockperf", 11111), ("iperf3", 5201)):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        processes[tool] = process
        stat = Path(f"/proc/{process.pid}/stat").read_text()
        start_ticks = int(stat[stat.rfind(")") + 2:].split()[19])
        saved.append(ListenerObservation(role="vm_b", tool=tool, address=connected.private_ipv4_b,
            protocol="udp" if tool == "sockperf" else "tcp", port=port,
            unit=f"cnb-{connected.deployment_id}-{tool}", binary_path=f"/var/lib/cnb/install/bin/{tool}",
            stdout_path=f"/var/lib/cnb/work/server-logs/{tool}.log",
            stderr_path=f"/var/lib/cnb/work/server-logs/{tool}.err",
            allowed_source=f"{connected.private_ipv4_a}/32", state="active", pid=process.pid,
            boot_id=boot_id, start_ticks=start_ticks))

    class Runner:
        def __init__(self, absence_payloads=None):
            self.requests = []
            self.absence_payloads = absence_payloads or {}
        def run(self, request):
            self.requests.append(request)
            aid = request.action_id
            if aid.startswith("f09-listener-stop-"):
                tool = aid.rsplit("-", 1)[-1]
                if processes[tool].poll() is None:
                    processes[tool].terminate()
                    processes[tool].wait(timeout=3)
                return result(aid)
            if aid.startswith("f09-listener-exit-"):
                if aid.endswith("-sockperf"):
                    return result(aid, "LoadState=not-found\nActiveState=inactive\nMainPID=0\nInactiveEnterTimestamp= \n")
                return result(aid, "LoadState=loaded\nActiveState=failed\nMainPID=0\nInactiveEnterTimestamp=Fri 2026-11-27 12:18:04 UTC\n")
            if aid.startswith("f09-listener-closure-clock-"):
                return result(aid, datetime.now(timezone.utc).isoformat() + "\n")
            if aid.startswith("f09-listener-process-absence-"):
                tool = aid.rsplit("-", 1)[-1]
                if tool in self.absence_payloads:
                    return result(aid, json.dumps(self.absence_payloads[tool]))
                import shlex
                remote = shlex.split(request.argv[-1])
                observed = subprocess.run([sys.executable, *remote[1:]], capture_output=True,
                    text=True, timeout=3)
                return result(aid, observed.stdout, success=observed.returncode == 0,
                    stderr=observed.stderr)
            raise AssertionError(f"unexpected listener command {aid}")

    try:
        runner = Runner()
        closure = stop_vm_b_listeners(connected, runner=runner, deadline=deadline(),
            expected_listeners=saved, clock=lambda: 100)
        assert closure.closed and not closure.failures
        assert closure.observations["sockperf"]["closure_timestamp_basis"] == "authenticated_guest_utc_after_saved_process_and_unit_cgroup_absence"
        assert closure.observations["iperf3"]["ActiveState"] == "failed"
        assert {row.action_id for row in closure.actions if "process-absence" in row.action_id} == {
            f"f09-listener-process-absence-{connected.deployment_id}-sockperf",
            f"f09-listener-process-absence-{connected.deployment_id}-iperf3"}
        for request in runner.requests:
            if request.action_id.startswith("f09-listener-process-absence-"):
                import shlex
                remote = shlex.split(request.argv[-1])
                assert remote[:2] == ["python3", "-c"]
                compile(remote[2], "production-listener-absence-check", "exec")
        for tool in ("sockperf", "iperf3"):
            absence = next(row for row in closure.actions
                if row.action_id == f"f09-listener-process-absence-{connected.deployment_id}-{tool}")
            checked_at = datetime.fromisoformat(absence.result["finished_at"].replace("Z", "+00:00"))
            closed_at = datetime.fromisoformat(closure.observations[tool]["closed_at_utc"])
            assert closed_at >= checked_at and closed_at.microsecond > 0
        missing_identity = stop_vm_b_listeners(connected, runner=Runner(), deadline=deadline(),
            expected_listeners=(), clock=lambda: 100)
        assert not missing_identity.closed
        assert any("identity is unavailable" in reason for reason in missing_identity.failures)
        for state, observed_boot, observed_start in (
                ("present", boot_id, saved[0].start_ticks),
                ("pid_reused", boot_id, saved[0].start_ticks + 1),
                ("boot_mismatch", "0" * 36, None)):
            payloads = {tool: {"state": state, "boot_id": observed_boot,
                "pid": saved[index].pid, "start_ticks": observed_start,
                "binary_path": saved[index].binary_path, "cgroup_state": "empty"}
                for index, tool in enumerate(("sockperf", "iperf3"))}
            rejected = stop_vm_b_listeners(connected, runner=Runner(payloads), deadline=deadline(),
                expected_listeners=saved, clock=lambda: 100)
            assert not rejected.closed, state
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)


def test_remote_workspace_inventory_is_hash_bound_bounded_and_symlink_failing(tmp_path):
    import ast
    import hashlib
    import json
    import shlex
    from cloud_network_benchmark.lifecycle_adapters import inventory_remote_workspace
    from tests.fixtures.f02r.support import connection, deadline, result
    connected = connection(tmp_path)
    rows = [{"path":"measurements/unit/native.log", "size_bytes":7,
        "sha256":hashlib.sha256(b"native\n").hexdigest()}]
    class Runner:
        def __init__(self, payload): self.payload=payload; self.requests=[]
        def run(self, request):
            self.requests.append(request)
            python = shlex.split(shlex.split(request.argv[-1])[2])
            outer = ast.parse(python[2])
            compile(ast.literal_eval(outer.body[0].value.args[0]), "remote-inventory", "exec")
            return result(request.action_id, json.dumps({"files":self.payload}))
    runner = Runner(rows)
    inventory = inventory_remote_workspace(connected, role="vm_a", workspace="/var/lib/cnb/work",
        runner=runner, deadline=deadline(), clock=lambda:100)
    assert inventory.failures == () and inventory.files == tuple(rows)
    assert inventory.files[0]["sha256"] == hashlib.sha256(b"native\n").hexdigest()
    malformed = Runner([{**rows[0], "sha256":"bad"}])
    rejected = inventory_remote_workspace(connected, role="vm_a", workspace="/var/lib/cnb/work",
        runner=malformed, deadline=deadline(), clock=lambda:100)
    assert rejected.files == () and rejected.failures


def test_remote_inventory_scopes_real_venv_workspace_to_declared_artifacts(tmp_path):
    import hashlib
    import json
    import subprocess
    import sys
    from datetime import datetime, timezone
    from cloud_network_benchmark.contracts.artifacts import ArtifactInput
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.lifecycle_adapters import inventory_remote_workspace
    from tests.fixtures.f02r.support import connection, deadline

    connected = connection(tmp_path)
    workspace = tmp_path / "guest-workspace"
    native = workspace / "measurements" / "unit-1" / "sockperf.stdout.log"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"native result\n")
    venv = workspace / "runtime" / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)],
        check=True, capture_output=True, text=True)
    assert any(path.is_symlink() for path in venv.rglob("*"))
    expected = {"path": "measurements/unit-1/sockperf.stdout.log",
        "size_bytes": len(native.read_bytes()), "sha256": hashlib.sha256(native.read_bytes()).hexdigest()}

    class LocalProductionCommandRunner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            completed = subprocess.run(["sh", "-c", request.argv[-1]],
                capture_output=True, text=True, timeout=request.timeout_seconds)
            now = datetime.now(timezone.utc)
            return CommandResult(action_id=request.action_id,
                outcome="succeeded" if completed.returncode == 0 else "failed",
                started_at=now, finished_at=now, duration_seconds=0,
                exit_code=completed.returncode, stdout=completed.stdout, stderr=completed.stderr)

    declarations = [ArtifactInput(artifact_id="unit-1-sockperf-stdout",
        path=expected["path"], kind="sockperf-log", producer="vm_a", unit_id="unit-1",
        expectation="required")]
    runner = LocalProductionCommandRunner()
    scoped = inventory_remote_workspace(connected, role="vm_a", workspace=str(workspace),
        runner=runner, deadline=deadline(), clock=lambda:100, declarations=declarations)
    assert scoped.failures == () and scoped.files == (expected,)
    assert "runtime/venv" not in json.dumps(scoped.files)
    assert runner.requests[0].action_id.startswith("f09-inventory-")

    # The legacy full-tree contract remains strict and exposes the actual venv links.
    full_scan = inventory_remote_workspace(connected, role="vm_a", workspace=str(workspace),
        runner=runner, deadline=deadline(), clock=lambda:100)
    assert full_scan.files == () and full_scan.failures

    outside = tmp_path / "foreign-native.log"
    outside.write_text("foreign", encoding="utf-8")
    escaped = workspace / "measurements" / "unit-1" / "unexpected.log"
    escaped.symlink_to(outside)
    symlink_declaration = ArtifactInput(artifact_id="unit-1-unexpected",
        path="measurements/unit-1/unexpected.log", kind="native", producer="vm_a",
        unit_id="unit-1", expectation="optional")
    rejected = inventory_remote_workspace(connected, role="vm_a", workspace=str(workspace),
        runner=runner, deadline=deadline(), clock=lambda:100, declarations=[symlink_declaration])
    assert rejected.files == () and rejected.failures


def test_stage_guest_runtime_uses_trusted_scp_and_verifies_digest_revision_and_dependencies(
        repository_root, tmp_path):
    import json
    import tarfile
    from cloud_network_benchmark.lifecycle_adapters import stage_guest_runtime
    from tests.fixtures.f02r.support import connection, deadline, result

    connected = connection(tmp_path)
    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-runtime-mkdir-"):
                return result(request.action_id)
            if request.action_type == "scp":
                archive = Path(request.argv[-2])
                with tarfile.open(archive, "r:gz") as tar:
                    names = tar.getnames()
                    assert "runtime-source-revision.txt" in names
                    assert "source/cloud_network_benchmark/lifecycle_guest.py" in names
                    assert tar.extractfile("runtime-source-revision.txt").read() == b"a" * 40 + b"\n"
                assert request.argv[-1].endswith("/runtime-source.tar.gz")
                return result(request.action_id)
            assert request.action_type == "ssh"
            assert "sha256sum" in request.argv[-1] and "python3 -m venv" in request.argv[-1]
            assert "-m pip install" in request.argv[-1]
            assert "pydantic>=2.13.5,<3" in request.argv[-1] and "PyYAML>=6.0,<7" in request.argv[-1]
            return result(request.action_id, json.dumps({"python":"3.11.13", "pydantic":"2.14.0", "yaml":"6.0.2"}))
    runner = Runner()
    evidence = stage_guest_runtime(connected, source_root=repository_root, source_revision="a" * 40,
        remote_root=f"/var/lib/cnb/runtime/{connected.deployment_id}", runner=runner,
        deadline=deadline(), clock=lambda:100)
    assert evidence.source_revision == "a" * 40
    assert evidence.python_version == "3.11.13" and evidence.pydantic_version == "2.14.0"
    assert evidence.yaml_version == "6.0.2" and len(evidence.archive_sha256) == 64
    assert [request.action_type for request in runner.requests] == ["ssh", "scp", "ssh"]
    assert "mkdir -p" in runner.requests[0].argv[-1]
    assert all(request.redactions for request in runner.requests)


def test_stage_guest_runtime_fails_closed_when_transfer_or_readiness_budget_fails(repository_root, tmp_path):
    from cloud_network_benchmark.lifecycle_adapters import stage_guest_runtime
    from tests.fixtures.f02r.support import connection, deadline, result

    connected = connection(tmp_path)
    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-runtime-mkdir-"):
                return result(request.action_id)
            return result(request.action_id, success=False, stderr="synthetic failure")
    runner = Runner()
    with pytest.raises(RuntimeError, match="archive transfer"):
        stage_guest_runtime(connected, source_root=repository_root, source_revision="a" * 40,
            remote_root=f"/var/lib/cnb/runtime/{connected.deployment_id}", runner=runner,
            deadline=deadline(), clock=lambda:100)
    assert len(runner.requests) == 2
    runner = Runner()
    with pytest.raises(TimeoutError, match="readiness remainder"):
        stage_guest_runtime(connected, source_root=repository_root, source_revision="a" * 40,
            remote_root=f"/var/lib/cnb/runtime/{connected.deployment_id}", runner=runner,
            deadline=deadline(), clock=lambda:200)
    assert runner.requests == []


def test_staged_runtime_import_execution_does_not_mutate_immutable_package_digest(tmp_path):
    import importlib.util
    import json
    import tarfile
    from cloud_network_benchmark.lifecycle_adapters import stage_guest_runtime
    from tests.fixtures.f02r.support import connection, deadline, result

    source_root = tmp_path / "source"
    package = source_root / "src" / "cloud_network_benchmark"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def answer():\n    return 42\n")
    source_digest = package_tree_sha256(package)
    remote = tmp_path / "remote"
    connection_root = tmp_path / "connection"
    connection_root.mkdir()
    connected = connection(connection_root)

    class Runner:
        def __init__(self): self.requests = []
        def run(self, request):
            self.requests.append(request)
            if request.action_id.startswith("f09-runtime-mkdir-"):
                remote.mkdir(parents=True, exist_ok=True)
                return result(request.action_id)
            if request.action_type == "scp":
                archive_path = Path(request.argv[-2])
                runtime_root = remote / "runtime"
                runtime_root.mkdir(parents=True, exist_ok=True)
                with tarfile.open(archive_path, "r:gz") as archive:
                    archive.extractall(runtime_root)
                return result(request.action_id)
            source = remote / "runtime" / "source"
            spec = importlib.util.spec_from_file_location("f09_staged_package", source / "cloud_network_benchmark" / "__init__.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            assert module.answer() == 42
            return result(request.action_id, json.dumps({"python":"3.11.13", "pydantic":"2.14.0", "yaml":"6.0.2"}))

    stage_guest_runtime(connected, source_root=source_root, source_revision="a" * 40,
        remote_root="/var/lib/cnb/runtime/test", runner=Runner(), deadline=deadline(), clock=lambda:100)
    assert package_tree_sha256(package) == source_digest


@pytest.mark.parametrize("role", ["vm_a", "vm_b"])
def test_standalone_diagnostics_run_only_for_explicit_guest_role(tmp_path, role):
    from tests.integration.test_diagnostics_collection import FakeClock, seed, snapshot
    from cloud_network_benchmark.lifecycle_guest import run_local_diagnostics
    output = tmp_path / role; output.mkdir()
    context = {"deployment_id":"RUN-deployment", "vm_role":role, "provider":"aws", "interface":"eth0",
        "output_root":str(output), "duration_seconds":1, "metadata_seed":seed(role)}
    outcome = run_local_diagnostics(context, expected_deployment_id="RUN-deployment", expected_role=role,
        root=Path(__file__).parents[1] / "fixtures/f04", clock=FakeClock(),
        run_command=lambda *_:{"returncode":1,"stdout":"","stderr":"fixture"},
        snapshot_reader=lambda *_:snapshot(0), stop_requested=lambda:False)
    assert outcome["vm_role"] == role and outcome["state"] == "completed"
    assert (output / f"diagnostics/{role}.jsonl").is_file()
    with pytest.raises(ValueError, match="does not match"):
        run_local_diagnostics(context, expected_deployment_id="another-run", expected_role=role,
            root=Path(__file__).parents[1] / "fixtures/f04", clock=FakeClock(),
            run_command=lambda *_:{"returncode":1,"stdout":"","stderr":"fixture"},
            snapshot_reader=lambda *_:snapshot(0), stop_requested=lambda:False)


@pytest.mark.parametrize("case,expected,signals", [
    ("term", "process_group_stopped", [15]),
    ("kill", "process_group_stopped", [15, 9]),
    ("orphan", "process_group_stopped", [15]),
    ("zombie", "process_group_stopped", []),
    ("reused", "cancellation_unverified", []),
    ("boot", "cancellation_unverified", []),
    ("record", "cancellation_unverified", []),
    ("session", "cancellation_unverified", []),
    ("older_member", "cancellation_unverified", []),
    ("reused_during_term", "cancellation_unverified", [15]),
    ("never_exits", "cancellation_unverified", [15, 9]),
])
def test_f03_scoped_stop_payload_identity_zombies_and_bounded_escalation(
        tmp_path, monkeypatch, case, expected, signals):
    """Execute the exact shipped Python/argv with synthetic /proc on every OS."""
    import builtins
    import contextlib
    import io
    import json
    import os
    import shlex
    import sys
    import time
    from datetime import datetime, timezone
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.lifecycle_adapters import _stop_remote_f03
    from tests.fixtures.f02r.support import connection, deadline

    connected = connection(tmp_path)
    record = {"deployment_id": connected.deployment_id, "invocation_id": "payload-test",
              "pid": 100, "process_group": 100, "session_id": 100,
              "boot_id": "test-boot", "start_ticks": 200}
    process_path = tmp_path / "process.json"
    process_path.write_text(json.dumps(record | ({"invocation_id": "other"} if case == "record" else {})))
    # PID, PGID, SID, start ticks, state. A child may remain after its leader exits.
    members = {100: [100, 100, 200, "S"], 101: [100, 100, 201, "S"]}
    if case == "orphan":
        del members[100]
    if case == "zombie":
        for row in members.values(): row[3] = "Z"
    if case == "reused": members[100][2] += 1
    if case == "session": members[101][1] = 99
    if case == "older_member": members[101][2] = 199
    observed_signals = []
    elapsed = [0.0]
    original_open, original_listdir = builtins.open, os.listdir

    def proc_open(path, *args, **kwargs):
        path = str(path)
        if path == "/proc/sys/kernel/random/boot_id":
            return io.StringIO("other-boot" if case == "boot" else "test-boot")
        if path.startswith("/proc/") and path.endswith("/stat"):
            pid = int(path.split("/")[2])
            pgid, sid, ticks, state = members[pid]
            tail = [state, "1", str(pgid), str(sid), *(["0"] * 15), str(ticks)]
            return io.StringIO(f"{pid} (synthetic name) " + " ".join(tail))
        return original_open(path, *args, **kwargs)

    def killpg(group, sig):
        assert group == 100
        observed_signals.append(int(sig))
        if case == "reused_during_term":
            members[100][2] += 1
        elif case != "never_exits" and (int(sig) == 9 or case != "kill"):
            for row in members.values(): row[3] = "Z"

    class PayloadRunner:
        def run(self, command):
            remote = shlex.split(command.argv[-1])
            assert remote[:2] == ["sh", "-c"]
            tokens = shlex.split(remote[2])
            assert tokens[:2] == ["python3", "-c"]
            stdout = io.StringIO()
            with monkeypatch.context() as patch, contextlib.redirect_stdout(stdout):
                patch.setattr(sys, "argv", ["-c", *tokens[3:]])
                patch.setattr(builtins, "open", proc_open)
                patch.setattr(os, "listdir", lambda path: list(map(str, members)) if path == "/proc" else original_listdir(path))
                patch.setattr(os, "killpg", killpg)
                patch.setattr(time, "monotonic", lambda: elapsed[0])
                patch.setattr(time, "sleep", lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))
                error = ""
                try:
                    exec(tokens[2], {})
                    code = 0
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) else 1
                    error = str(exc.code)
            now = datetime.now(timezone.utc)
            return CommandResult(action_id=command.action_id,
                outcome="succeeded" if code == 0 else "failed", started_at=now,
                finished_at=now + timedelta(seconds=elapsed[0]), duration_seconds=elapsed[0], exit_code=code,
                stdout=stdout.getvalue(), stderr=error)

    actions = []
    assert _stop_remote_f03(connected, record, record["invocation_id"],
        process_path=str(process_path), runner=PayloadRunner(), deadline=deadline(),
        clock=lambda: 100, actions=actions) == expected, json.dumps(actions[-1].result)
    assert observed_signals == signals, json.dumps(actions[-1].result)
    assert elapsed[0] <= 5.0


def test_day27_guest_free_space_preflight_fails_closed_on_low_or_malformed_df():
    from datetime import datetime, timezone
    import pytest
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.lifecycle_remote import _parse_day_guest_free_bytes

    now = datetime.now(timezone.utc)
    def result(stdout, *, outcome="succeeded", exit_code=0):
        return CommandResult(action_id="synthetic-day-free", outcome=outcome,
            started_at=now, finished_at=now, duration_seconds=0,
            exit_code=exit_code, stdout=stdout, stderr="")
    floor = 17_381_195_776
    assert _parse_day_guest_free_bytes(result(f"Avail\n{floor}\n"),
        minimum_free_bytes=floor) == floor
    for bad in (result("Avail\n100\n"),
                result("Avail\nnot-a-number\n"),
                result("Filesystem\n" + str(floor) + "\n"),
                result("Avail\n" + str(floor) + "\nextra\n"),
                result("Avail\n" + str(floor) + "\n", outcome="failed", exit_code=1)):
        with pytest.raises(ValueError):
            _parse_day_guest_free_bytes(bad, minimum_free_bytes=floor)
