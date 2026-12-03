"""Regression for a transient listener unit disappearing before close."""

from __future__ import annotations

import pytest


@pytest.mark.parametrize("stop_failure_kind", ["unit_not_loaded", "permission_denied"])
def test_unloaded_transient_unit_still_requires_saved_process_absence_and_closure_clock(
        tmp_path, stop_failure_kind):
    import subprocess
    import sys
    from datetime import datetime, timezone
    from pathlib import Path

    if not Path("/proc/sys/kernel/random/boot_id").is_file():
        pytest.skip("transient listener closure reproducer requires Linux /proc")

    from cloud_network_benchmark.bootstrap import ListenerObservation
    from cloud_network_benchmark.contracts.common import CommandOutcome
    from cloud_network_benchmark.contracts.execution import CommandResult
    from cloud_network_benchmark.lifecycle_adapters import stop_vm_b_listeners
    from tests.fixtures.f02r.support import connection, deadline, result

    connected = connection(tmp_path)
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    listeners = []
    processes = {}
    for tool, port in (("sockperf", 11111), ("iperf3", 5201)):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        processes[tool] = process
        stat = Path(f"/proc/{process.pid}/stat").read_text()
        start_ticks = int(stat[stat.rfind(")") + 2:].split()[19])
        listeners.append(ListenerObservation(role="vm_b", tool=tool,
            address=connected.private_ipv4_b,
            protocol="udp" if tool == "sockperf" else "tcp", port=port,
            unit=f"cnb-{connected.deployment_id}-{tool}",
            binary_path=f"/var/lib/cnb/install/bin/{tool}",
            stdout_path=f"/var/lib/cnb/work/server-logs/{tool}.log",
            stderr_path=f"/var/lib/cnb/work/server-logs/{tool}.err",
            allowed_source=f"{connected.private_ipv4_a}/32", state="active",
            pid=process.pid, boot_id=boot_id, start_ticks=start_ticks))

    # Model the collector having already exited and been reaped before close;
    # retain its original F02 identity for the production absence check.
    processes["sockperf"].terminate()
    processes["sockperf"].wait(timeout=3)

    class Runner:
        def __init__(self):
            self.requests = []

        def run(self, request):
            self.requests.append(request)
            action_id = request.action_id
            if action_id.startswith("f09-listener-stop-") and action_id.endswith("-sockperf"):
                now = datetime.now(timezone.utc)
                unit = f"cnb-{connected.deployment_id}-sockperf.service"
                diagnostic = (f"Failed to stop {unit}: Unit {unit} not loaded.\n"
                    if stop_failure_kind == "unit_not_loaded"
                    else f"Failed to stop {unit}: Access denied\n")
                return CommandResult(action_id=action_id, outcome=CommandOutcome.FAILED,
                    started_at=now, finished_at=now, duration_seconds=0, exit_code=5,
                    stdout="", stderr=diagnostic)
            if action_id.startswith("f09-listener-stop-") and action_id.endswith("-iperf3"):
                processes["iperf3"].terminate()
                processes["iperf3"].wait(timeout=3)
                return result(action_id)
            if action_id.startswith("f09-listener-exit-") and action_id.endswith("-sockperf"):
                return result(action_id,
                    "LoadState=not-found\nActiveState=inactive\nMainPID=0\n"
                    "InactiveEnterTimestamp= \nControlGroup=\n")
            if action_id.startswith("f09-listener-exit-"):
                return result(action_id,
                    "LoadState=loaded\nActiveState=inactive\nMainPID=0\n"
                    "InactiveEnterTimestamp=Fri 2026-11-27 12:18:04 UTC\n"
                    f"ControlGroup=/system.slice/cnb-{connected.deployment_id}-iperf3.service\n")
            if action_id.startswith("f09-listener-process-absence-"):
                import shlex

                remote = shlex.split(request.argv[-1])
                observed = subprocess.run([sys.executable, *remote[1:]],
                    capture_output=True, text=True, timeout=3)
                return result(action_id, observed.stdout,
                    success=observed.returncode == 0, stderr=observed.stderr)
            if action_id.startswith("f09-listener-closure-clock-"):
                return result(action_id, datetime.now(timezone.utc).isoformat() + "\n")
            return result(action_id)

    runner = Runner()
    try:
        closure = stop_vm_b_listeners(connected, runner=runner, deadline=deadline(),
            expected_listeners=listeners, clock=lambda: 100)
        assert closure.observations["sockperf"]["LoadState"] == "not-found"
        absence_action = f"f09-listener-process-absence-{connected.deployment_id}-sockperf"
        if stop_failure_kind == "unit_not_loaded":
            assert closure.closed and closure.closed_at is not None
            assert closure.failures == ()
            assert any(action.action_id == absence_action for action in closure.actions)
            assert closure.observations["sockperf"]["closure_timestamp_basis"] == (
                "authenticated_guest_utc_after_saved_process_and_unit_cgroup_absence")
        else:
            assert not closure.closed and closure.closed_at is None
            assert "sockperf listener stop command failed" in closure.failures
            assert not any(action.action_id == absence_action for action in closure.actions)
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=3)
