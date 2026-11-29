"""Direct regression for the synthetic recoverable cloud-init response."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

from tests.support.reduced_guest_archive_transport import ReducedGuestArchiveTransport


def test_azure_vm_b_cloud_init_warning_response_preserves_status_and_exit():
    transport = ReducedGuestArchiveTransport()
    state = {"lock": threading.Lock(), "results": []}
    transport.azure_recoverable_cloud_init = state
    request = SimpleNamespace(action_id="f02r-vm_b-cloud-init",
        argv=["ssh", "ubuntu@example", "cloud-init status --wait --format json"],
        action_type="ssh")

    result = transport.run(request)

    status = json.loads(result.stdout)
    warning = "synthetic Azure VM_B recoverable warning"
    assert result.outcome == "failed" and result.exit_code == 2
    assert status["status"] == "done" and status["extended_status"] == "degraded done"
    assert status["recoverable_errors"] == {"modules-final": [warning]}
    assert status["modules-final"]["recoverable_errors"] == {"modules-final": [warning]}
    assert state["results"] == [{"action_id": request.action_id, "outcome": "failed",
        "exit_code": 2, "stdout": result.stdout}]
