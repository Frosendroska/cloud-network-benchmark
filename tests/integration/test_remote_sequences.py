from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).parents[1]))
from fixtures.f02r.support import BootstrapRunner,bootstrap_config,cloud_init_status_output,connection,deadline,result
from cloud_network_benchmark.bootstrap import run_bootstrap
from cloud_network_benchmark.contracts.common import CommandOutcome
from cloud_network_benchmark.contracts.execution import CommandResult
from datetime import datetime, timezone


def test_failed_cloud_init_stops_before_other_vm(tmp_path):
    c=connection(tmp_path); runner=BootstrapRunner(fail_action="f02r-vm_a-cloud-init")
    outcome=run_bootstrap(c,bootstrap_config(),runner,deadline=deadline(),clock=lambda:100)
    assert not outcome.succeeded and outcome.failure.category=="cloud_init_failed"
    assert len(outcome.actions)==1
    assert not any("vm_b" in item.action_id for item in outcome.actions)


def test_preparation_deadline_is_consumed_cumulatively(tmp_path):
    c=connection(tmp_path); calls=[]
    class Slow:
        def run(self,request):
            calls.append(request)
            from fixtures.f02r.support import BootstrapRunner
            return BootstrapRunner().run(request)
    clock=lambda:200
    outcome=run_bootstrap(c,bootstrap_config(),Slow(),deadline=deadline(),clock=clock)
    assert not outcome.succeeded and outcome.failure.category=="readiness_deadline_exhausted"
    assert calls==[]


def _gcp_connection(tmp_path):
    c = connection(tmp_path)
    identity = c.identity.model_copy(update={"provider": "gcp", "run_id": "campaign-gcp"})
    return c.model_copy(update={"provider": "gcp", "run_id": "campaign-gcp", "identity": identity})


class _CloudInitPropagationRunner:
    """Use the real bootstrap sequence; synthesize only the SSH boundary."""
    def __init__(self, *, first_stderr="", clock=None, always_denial=False):
        self.requests = []
        self.clock = clock
        self.first_stderr = first_stderr
        self.always_denial = always_denial
        self.cloud_init_calls = 0
        self.delegate = BootstrapRunner()

    def run(self, request):
        self.requests.append(request)
        if "cloud-init" not in request.action_id:
            return self.delegate.run(request)
        self.cloud_init_calls += 1
        now = datetime.now(timezone.utc)
        if self.cloud_init_calls == 1 or self.always_denial:
            # Model the documented SSH transport response for the just-created GCP VM.
            stderr = self.first_stderr
            if not stderr:
                stderr = "ubuntu@10.0.0.1: Permission denied (publickey)."
            result = CommandResult(action_id=request.action_id, outcome=CommandOutcome.FAILED,
                started_at=now, finished_at=now, duration_seconds=0, exit_code=255,
                stdout="", stderr=stderr)
            if self.clock is not None:
                self.clock.advance(2)
            return result
        return CommandResult(action_id=request.action_id, outcome=CommandOutcome.SUCCEEDED,
            started_at=now, finished_at=now, duration_seconds=0, exit_code=0,
            stdout=cloud_init_status_output(), stderr="")


def test_gcp_cloud_init_retries_only_exact_pinned_key_denial(tmp_path):
    c = _gcp_connection(tmp_path)
    runner = _CloudInitPropagationRunner()
    outcome = run_bootstrap(c, bootstrap_config(), runner, deadline=deadline(), clock=lambda: 100)
    assert outcome.succeeded
    attempts = [request for request in runner.requests if request.action_id.startswith("f02r-vm_a-cloud-init")]
    assert len(attempts) == 2
    assert attempts[0].action_id == "f02r-vm_a-cloud-init"
    assert attempts[1].action_id == "f02r-vm_a-cloud-init-retry-02"
    assert attempts[0].argv == attempts[1].argv
    assert "StrictHostKeyChecking=yes" in attempts[0].argv
    assert "IdentitiesOnly=yes" in attempts[0].argv
    assert "PasswordAuthentication=no" in attempts[0].argv
    evidence = [item for item in outcome.actions if item.action_id.startswith("f02r-vm_a-cloud-init")]
    assert len(evidence) == 2
    assert all(item.result["exit_code"] in (0, 255) for item in evidence)


def test_gcp_cloud_init_does_not_retry_other_ssh_errors(tmp_path):
    c = _gcp_connection(tmp_path)
    runner = _CloudInitPropagationRunner(first_stderr="Host key verification failed.")
    outcome = run_bootstrap(c, bootstrap_config(), runner, deadline=deadline(), clock=lambda: 100)
    assert not outcome.succeeded
    assert outcome.failure.category == "cloud_init_failed"
    assert runner.cloud_init_calls == 1


def test_gcp_cloud_init_exact_denial_stops_at_existing_readiness_deadline(tmp_path):
    c = _gcp_connection(tmp_path)
    class Clock:
        value = 100.0
        def __call__(self):
            return self.value
        def advance(self, seconds):
            self.value += seconds
    clock = Clock()
    runner = _CloudInitPropagationRunner(clock=clock, always_denial=True)
    outcome = run_bootstrap(c, bootstrap_config(), runner, deadline=deadline(), clock=clock)
    assert not outcome.succeeded
    assert outcome.failure.category == "readiness_deadline_exhausted"
    attempts = [request for request in runner.requests if request.action_id.startswith("f02r-vm_a-cloud-init")]
    assert len(attempts) == 50
    assert len({request.action_id for request in attempts}) == len(attempts)
    assert all(request.timeout_seconds <= 10 for request in attempts)
