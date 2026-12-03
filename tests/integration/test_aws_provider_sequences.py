from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path
import pytest
from tests.unit.test_aws_provider import legacy_cleanup_read_reply

pytestmark = pytest.mark.usefixtures("isolated_legacy_saved_plan_boundary")

from cloud_network_benchmark.config import resolve_campaign
from cloud_network_benchmark.contracts.admission import ExpiryEvidence, ExpiryRequest, ReservationEvidence
from cloud_network_benchmark.contracts.common import CommandOutcome, Evidence, StringEvidence, StructuredEvidence
from cloud_network_benchmark.contracts.deployment import ProviderDeploymentInput
from cloud_network_benchmark.contracts.execution import CommandResult
from cloud_network_benchmark.providers.aws import AwsProviderDriver, AwsProviderError, AwsRuntimeSettings, EXPIRY_COST_PER_REGION, EXPIRY_INPUT_ID, EXPIRY_INPUT_SHA256


NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).parents[2]


class QueueRunner:
    def __init__(self, replies):
        self.replies = list(replies)
        self.actions = []

    def run(self, request):
        identity = legacy_cleanup_read_reply(request)
        if identity is not None:
            if hasattr(self,"actions"): self.actions.append(request.action_id)
            return identity
        self.actions.append(request.action_id)
        # Local provider-cache initialization has its own successful boundary;
        # it must not consume a queued cloud/apply failure response.
        if request.action_id.startswith("terraform-init-"):
            assert "init" in request.argv and "-backend=false" in request.argv
            exit_code, stdout, stderr = 0, "", ""
        else:
            exit_code, stdout, stderr = self.replies.pop(0)
        return CommandResult(
            action_id=request.action_id,
            outcome="succeeded" if exit_code == 0 else "failed",
            started_at=NOW,
            finished_at=NOW,
            duration_seconds=0,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
        )


class RegistrationRunner:
    def __init__(self, *, fail_london_start=False):
        self.actions = []
        self.fail_london_start = fail_london_start

    def run(self, request):
        identity = legacy_cleanup_read_reply(request)
        if identity is not None:
            if hasattr(self,"actions"): self.actions.append(request.action_id)
            return identity
        action = request.action_id
        self.actions.append(action)
        code, stdout = 0, "{}"
        if action.startswith("aws-safety-apply-"):
            state_arg = next((item for item in request.argv if item.startswith("-state=")), None)
            if state_arg:
                Path(state_arg.removeprefix("-state=")).write_text("fake-terraform-state")
        if action.startswith("aws-safety-output-"):
            region = action.removeprefix("aws-safety-output-")
            suffix = "fr" if region == "eu-central-1" else "uk"
            stdout = json.dumps({name: {"value": value} for name, value in {
                "document_name": f"expiry-{suffix}", "document_version": "1",
                "document_hash": "a" * 64,
                "role_arn": f"arn:aws:iam::123456789012:role/expiry-{suffix}",
            }.items()})
        elif action.startswith("aws-expiry-start-"):
            region = action.removeprefix("aws-expiry-start-")
            if self.fail_london_start and region == "eu-west-2":
                code, stdout = 1, ""
            else:
                stdout = json.dumps({"AutomationExecutionId": f"exec-{region}"})
        elif action.startswith("aws-expiry-confirm-") and "-cancel-" not in action:
            region = action.removeprefix("aws-expiry-confirm-")
            role_suffix = "fr" if region == "eu-central-1" else "uk"
            parameters = {
                "AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{role_suffix}"],
                "ExpiryTriggerUtc": ["2026-10-22T12:14:00Z"],
                "RunId": ["campaign-aws"], "DeploymentId": ["campaign-aws-deployment"], "Region": [region],
            }
            document_name = f"expiry-{role_suffix}"
            stdout = json.dumps({"AutomationExecution": {
                "AutomationExecutionId": f"exec-{region}",
                "DocumentName": document_name, "DocumentVersion": "1",
                "AutomationExecutionStatus": "InProgress", "CurrentAction": "aws:sleep",
                "CurrentStepName": "waitUntilExpiry", "Parameters": parameters,
                "StepExecutionsTruncated": False,
                "StepExecutions": [{"StepName": "waitUntilExpiry", "Action": "aws:sleep",
                    "StepStatus": "InProgress", "Inputs": {"Timestamp": parameters["ExpiryTriggerUtc"][0]}}],
            }})
        elif action.startswith(("aws-expiry-read-terminal-", "aws-expiry-confirm-cancel-")):
            region = action.removeprefix("aws-expiry-read-terminal-").removeprefix("aws-expiry-confirm-cancel-")
            role_suffix = "fr" if region == "eu-central-1" else "uk"
            parameters = {"AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{role_suffix}"],
                "ExpiryTriggerUtc": ["2026-10-22T12:14:00Z"], "RunId": ["campaign-aws"],
                "DeploymentId": ["campaign-aws-deployment"], "Region": [region]}
            stdout = json.dumps({"AutomationExecution": {"AutomationExecutionId": f"exec-{region}",
                "DocumentName": f"expiry-{role_suffix}", "DocumentVersion": "1", "Parameters": parameters,
                "StepExecutionsTruncated": False, "StepExecutions": [{"StepName": "waitUntilExpiry",
                    "Action": "aws:sleep", "StepStatus": "Cancelled",
                    "Inputs": {"Timestamp": parameters["ExpiryTriggerUtc"][0]}}],
                "AutomationExecutionStatus": "Cancelled"}})
        return CommandResult(
            action_id=action, outcome="succeeded" if code == 0 else "failed",
            started_at=NOW, finished_at=NOW, duration_seconds=0,
            exit_code=code, stdout=stdout, stderr="registration failed" if code else "",
        )


def make_inter_region_attempt(tmp_path, scenario="inter_region"):
    config_paths = {
        "same_zone": "exp-001-multi-provider.yaml",
        "cross_zone": "exp-002-cross-zone.yaml",
        "placement_optimization": "exp-003-placement-optimization.yaml",
        "inter_region": "exp-004-inter-region.yaml",
    }
    config, _ = resolve_campaign(ROOT / "configs/experiments" / config_paths[scenario], ROOT)
    observation = next(item for item in config.observations if item.provider == "aws")
    source_hash = "a" * 64
    observation = observation.model_copy(update={"admission": observation.admission.model_copy(update={"cost_input_sha256": StringEvidence(value=source_hash)})})
    reservation = ReservationEvidence(
        schema_version=2, campaign_id="campaign", reservation_id=Evidence[str](value="reservation-1"),
        state="reserved", reserved_cost_usd=Evidence[float](value=5.0),
        cap_started_at=Evidence[datetime](value=NOW), expires_at=Evidence[datetime](value=NOW + timedelta(seconds=1200)),
        cap_start_policy_id=StringEvidence(value="reservation-activation-before-provider-expiry"),
        source_path="tracking/run-register.csv", source_sha256=source_hash,
    )
    deployment = ProviderDeploymentInput.from_observation(
        observation, campaign_id="campaign", run_id="campaign-aws", bootstrap_template="cloud-init.yaml",
        terraform_directory="terraform/aws", child_result_path="results/raw/campaign-aws",
        config_sha256=config.config_source.sha256, implementation_git_commit=StringEvidence(value="b" * 40),
        design_git_commit=StringEvidence(value="c" * 40), reservation=Evidence[ReservationEvidence](value=reservation),
    )
    settings_values = dict(
        account_id="123456789012", controller_cidr="203.0.113.4/32",
        ami_ids={"eu-central-1": "ami-0123456789abcdef0", "eu-west-2": "ami-0abcdef0123456789",
            "eu-north-1": "ami-084df9e6ad4622caf"},
        public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fake-key",
        authentication_reference="private-ssh-key:attempt-only", private_state_root=tmp_path / "state",
        aws_cli="aws", terraform="terraform", cost_input_id=observation.admission.cost_input_id,
        cost_input_sha256=source_hash, cost_source_path=reservation.source_path,
        complete_workflow_cost_handoff=StructuredEvidence(value={
            "source_path": reservation.source_path, "source_sha256": reservation.source_sha256,
            "expiry_input_id": EXPIRY_INPUT_ID, "expiry_input_sha256": EXPIRY_INPUT_SHA256,
            "expiry_cost_allowance_per_region_usd": EXPIRY_COST_PER_REGION,
            "expiry_cost_regions": list(dict.fromkeys((deployment.vm_a.region, deployment.vm_b.region))),
            "expiry_cost_included_usd": round(EXPIRY_COST_PER_REGION * len(set((deployment.vm_a.region, deployment.vm_b.region))), 4),
        }),
        complete_workflow_remaining_seconds=120,
        post_registration_workflow_seconds=120,
        post_provision_workflow_seconds=100,
    )
    if observation.admission.requires_primary_review:
        settings_values["primary_review_decision"] = StructuredEvidence(value={"decision": "approved", "scenario": scenario,
            "source_path": "tracking/paid-admission-review.md", "source_sha256": "e" * 64, "reviewed_at": NOW.isoformat()})
    settings = AwsRuntimeSettings(**settings_values)
    return deployment, settings


def terminal_automation(execution_id, document_name, parameters, status="Cancelled", outputs=None, *, sleep_status=None, stop_status=None, stop_payload=None):
    sleep_status = sleep_status or ("Success" if status == "Success" else status if status in {"Failed", "TimedOut"} else "Cancelled")
    if stop_status is None:
        stop_status = "Success" if status == "Success" else "Failed" if status in {"Failed", "TimedOut"} and sleep_status == "Success" else "Pending" if sleep_status == "Success" else None
    steps = [{"StepName": "waitUntilExpiry", "Action": "aws:sleep", "StepStatus": sleep_status,
        "Inputs": {"Timestamp": parameters["ExpiryTriggerUtc"][0]}}]
    if stop_status is not None:
        steps.append({"StepName": "discoverAndStopOwnedInstances", "Action": "aws:executeScript", "StepStatus": stop_status,
            "Inputs": {"InputPayload": json.dumps({"run_id": parameters["RunId"][0], "deployment_id": parameters["DeploymentId"][0], "region": parameters["Region"][0]})},
            "Outputs": {"OutputPayload": [json.dumps(stop_payload or {"run_id": parameters["RunId"][0], "deployment_id": parameters["DeploymentId"][0],
                "discovery_seconds": 300, "action_timeout_seconds": 330, "instances_seen": {"i-one": "stopping"},
                "stop_requests": ["i-one"], "errors": [], "owned_instance_count_anomaly": False,
                "unresolved_instance_ids": ["i-one"], "complete_deletion": False})]}})
    execution = {
        "AutomationExecutionId": execution_id, "DocumentName": document_name, "DocumentVersion": "1",
        "Parameters": parameters, "StepExecutionsTruncated": False,
        "StepExecutions": steps,
        "AutomationExecutionStatus": status, "Outputs": outputs,
    }
    if status == "InProgress":
        execution["CurrentStepName"] = "discoverAndStopOwnedInstances" if sleep_status == "Success" else "waitUntilExpiry"
        execution["CurrentAction"] = "aws:executeScript" if sleep_status == "Success" else "aws:sleep"
    return {"AutomationExecution": execution}


def test_expiry_start_uses_one_request_and_returns_execution_identity(tmp_path):
    runner = QueueRunner([(0, '{"AutomationExecutionId":"exec-1"}', "")])
    driver = AwsProviderDriver(runner, SimpleNamespace(aws_cli="aws", registration_timeout_seconds=90,
        authentication_reference="fake-ref", workflow_profile=None, plan_review_timeout_seconds=0, command_timeout_seconds=90), clock=lambda: NOW)
    result = driver._start_or_recover_automation(
        "eu-central-1",
        {"document_name": "cnb-expiry", "document_version": "1"},
        {"RunId": ["campaign-aws"], "DeploymentId": ["campaign-aws-deployment"]},
        "stable-token",
    )
    assert result == "exec-1"
    assert runner.actions == ["aws-expiry-start-eu-central-1"]


@pytest.mark.parametrize("arn", [
    "arn:aws:iam::123456789012:policy/team/ExpiryBoundary",
    "arn:aws:iam::123456789012:policy/ExpiryBoundary",
])
def test_expiry_permissions_boundary_readback_requires_exact_arn(tmp_path, arn):
    deployment, settings = make_inter_region_attempt(tmp_path)
    settings = settings.model_copy(update={"expiry_role_permissions_boundary_arn": arn})
    runner = QueueRunner([(0, json.dumps({"Role": {"RoleName": "cnb-expiry-test",
        "PermissionsBoundary": {"PermissionsBoundaryArn": arn}}}), "")])
    AwsProviderDriver(runner, settings, clock=lambda: NOW)._verify_expiry_role_boundary("cnb-expiry-test")
    assert runner.actions == ["aws-get-role---role-name"]


@pytest.mark.parametrize("body", [
    {"Role": {}},
    {"Role": {"RoleName": "cnb-expiry-test",
        "PermissionsBoundary": {"PermissionsBoundaryArn": "arn:aws:iam::123456789012:policy/Other"}}},
])
def test_expiry_permissions_boundary_readback_rejects_missing_or_wrong_arn(tmp_path, body):
    deployment, settings = make_inter_region_attempt(tmp_path)
    boundary = "arn:aws:iam::123456789012:policy/team/ExpiryBoundary"
    settings = settings.model_copy(update={"expiry_role_permissions_boundary_arn": boundary})
    runner = QueueRunner([(0, json.dumps(body), "")])
    with pytest.raises(AwsProviderError, match="permissions boundary readback"):
        AwsProviderDriver(runner, settings, clock=lambda: NOW)._verify_expiry_role_boundary("cnb-expiry-test")


def test_expiry_permissions_boundary_is_optional_for_legacy_settings(tmp_path):
    _, settings = make_inter_region_attempt(tmp_path)
    assert settings.expiry_role_permissions_boundary_arn is None


def test_legacy_safety_inputs_without_boundary_remain_valid_when_option_is_configured(tmp_path):
    deployment, settings = make_inter_region_attempt(tmp_path)
    settings = settings.model_copy(update={
        "expiry_role_permissions_boundary_arn": "arn:aws:iam::123456789012:policy/team/ExpiryBoundary"})
    driver = AwsProviderDriver(QueueRunner([]), settings, clock=lambda: NOW)
    attempt = driver._attempt_dir(deployment)
    namespace = attempt.parent.parent.name
    variables = {"account_id": settings.account_id, "region": "eu-central-1",
        "run_id": deployment.run_id, "deployment_id": deployment.deployment_id,
        "resource_namespace": namespace}
    (attempt / "safety-eu-central-1.tfvars.json").write_text(json.dumps(variables))
    safety = driver._prospective_safety(deployment, "eu-central-1", attempt, {})
    assert safety["role_arn"].startswith(f"arn:aws:iam::{settings.account_id}:role/cnb-expiry-")


@pytest.mark.parametrize("arn", [
    "arn:aws:iam::999999999999:policy/team/ExpiryBoundary",
    "arn:aws:iam::123456789012:role/team/ExpiryBoundary",
    "arn:aws:iam::123456789012:policy/team//ExpiryBoundary",
    "arn:aws-us-gov:iam::123456789012:policy/team/ExpiryBoundary",
])
def test_expiry_permissions_boundary_settings_reject_invalid_arn_or_account(tmp_path, arn):
    _, settings = make_inter_region_attempt(tmp_path)
    with pytest.raises(ValueError, match="boundary"):
        AwsRuntimeSettings.model_validate({**settings.model_dump(), "expiry_role_permissions_boundary_arn": arn})


def test_lost_expiry_start_recovers_only_one_exact_inprogress_match(tmp_path):
    params = {"RunId": ["campaign-aws"], "DeploymentId": ["campaign-aws-deployment"]}
    execution = {
        "DocumentName": "cnb-expiry",
        "DocumentVersion": "1",
        "AutomationExecutionStatus": "InProgress",
        "AutomationExecutionId": "exec-1",
        "CurrentAction": "aws:sleep",
        "CurrentStepName": "waitUntilExpiry",
        "Parameters": params,
        "StepExecutionsTruncated": False,
        "StepExecutions": [{"StepName": "waitUntilExpiry", "Action": "aws:sleep", "StepStatus": "InProgress", "Inputs": {"Timestamp": "2026-10-22T12:14:00Z"}}],
    }
    described = {"AutomationExecutionMetadataList": [{"AutomationExecutionId": "exec-1", "DocumentName": "cnb-expiry"}]}
    runner = QueueRunner([
        (1, "", "response lost"),
        (0, json.dumps(described), ""),
        (0, json.dumps({"AutomationExecution": {**execution, "AutomationExecutionId": "exec-1", "Parameters": {**params, "AutomationAssumeRole": ["arn:aws:iam::123456789012:role/expiry"], "ExpiryTriggerUtc": ["2026-10-22T12:14:00Z"], "Region": ["eu-central-1"]}}}), ""),
    ])
    driver = AwsProviderDriver(runner, SimpleNamespace(aws_cli="aws", registration_timeout_seconds=90,
        authentication_reference="fake-ref", workflow_profile=None, plan_review_timeout_seconds=0, command_timeout_seconds=90), clock=lambda: NOW)
    recovered = driver._start_or_recover_automation(
        "eu-central-1",
        {"document_name": "cnb-expiry", "document_version": "1", "role_arn": "arn:aws:iam::123456789012:role/expiry"},
        {**params, "AutomationAssumeRole": ["arn:aws:iam::123456789012:role/expiry"], "ExpiryTriggerUtc": ["2026-10-22T12:14:00Z"], "Region": ["eu-central-1"]},
        "stable-token",
    )
    assert recovered == "exec-1"
    assert runner.actions == [
        "aws-expiry-start-eu-central-1",
        "aws-expiry-recover-eu-central-1",
        "aws-expiry-recover-read-eu-central-1",
    ]


def test_lost_expiry_start_with_duplicate_recovery_matches_fails_closed():
    params = {"RunId": ["campaign-aws"], "DeploymentId": ["campaign-aws-deployment"]}
    runner = QueueRunner([
        (1, "", "lost"),
        (0, json.dumps({"AutomationExecutionMetadataList": [{"AutomationExecutionId": "one", "DocumentName": "cnb-expiry"}, {"AutomationExecutionId": "two", "DocumentName": "cnb-expiry"}]}), ""),
        (0, "{}", ""),
        (0, "{}", ""),
    ])
    driver = AwsProviderDriver(runner, SimpleNamespace(aws_cli="aws", registration_timeout_seconds=90,
        authentication_reference="fake-ref", workflow_profile=None, plan_review_timeout_seconds=0, command_timeout_seconds=90), clock=lambda: NOW)
    assert driver._start_or_recover_automation(
        "eu-central-1", {"document_name": "expiry", "document_version": "1", "role_arn":"arn:aws:iam::123456789012:role/expiry"}, params, "token"
    ) is None


def test_s4_registration_confirms_both_regions_before_reporting_registered(tmp_path):
    deployment, settings = make_inter_region_attempt(tmp_path)
    runner = RegistrationRunner()
    settle_calls = []
    settings = settings.model_copy(update={"iam_settle_seconds": 30})
    deadline_during_settle = []
    def settle(seconds):
        journal = driver._load_journal(driver._attempt_dir(deployment), deployment)
        assert set(journal["safety"]) == {"eu-central-1", "eu-west-2"}
        deadline_during_settle.append(driver._registration_deadline)
        settle_calls.append(seconds)
    driver = AwsProviderDriver(runner, settings, clock=lambda: NOW,
        sleeper=settle)
    reservation = deployment.reservation.value
    regions = driver._regions(deployment)
    request = ExpiryRequest(
        schema_version=2, run_id=deployment.run_id, deployment_id=deployment.deployment_id,
        provider="aws", action="stop",
        expires_at=Evidence[datetime](value=reservation.expires_at.value - timedelta(seconds=360)),
        reservation_id=reservation.reservation_id,
        resource_namespace=f"cnb-{deployment.run_id}-{deployment.deployment_id}",
        target_selector=driver._target_selector(deployment, regions),
    )
    evidence = driver.register_expiry(deployment, request)
    assert evidence.state == "registered"
    assert settle_calls == [30]
    assert deadline_during_settle == [driver._registration_deadline]
    assert {action for action in runner.actions if action.startswith("aws-expiry-confirm-")} == {
        "aws-expiry-confirm-eu-central-1", "aws-expiry-confirm-eu-west-2",
    }
    assert max(index for index, action in enumerate(runner.actions) if action.startswith("aws-safety-output-")) < min(
        index for index, action in enumerate(runner.actions) if action.startswith("aws-expiry-start-")
    )
    assert "aws-pair-apply" not in runner.actions


def test_exact_30_second_iam_settle_is_one_bounded_wait_before_single_start(tmp_path):
    deployment, settings = make_inter_region_attempt(tmp_path, scenario="same_zone")
    settings = settings.model_copy(update={"iam_settle_seconds": 30, "registration_timeout_seconds": 90})
    runner = RegistrationRunner()
    waits = []
    driver = AwsProviderDriver(runner, settings, clock=lambda: NOW, sleeper=waits.append)
    reservation = deployment.reservation.value
    regions = driver._regions(deployment)
    request = ExpiryRequest(schema_version=2, run_id=deployment.run_id,
        deployment_id=deployment.deployment_id, provider="aws", action="stop",
        expires_at=Evidence[datetime](value=reservation.expires_at.value - timedelta(seconds=360)),
        reservation_id=reservation.reservation_id,
        resource_namespace=f"cnb-{deployment.run_id}-{deployment.deployment_id}",
        target_selector=driver._target_selector(deployment, regions))

    evidence = driver.register_expiry(deployment, request)

    assert evidence.state == "registered"
    assert waits == [30]
    starts = [action for action in runner.actions if action.startswith("aws-expiry-start-")]
    assert starts == [f"aws-expiry-start-{regions[0]}"]
    assert driver._registration_deadline is not None
    assert "aws-pair-apply" not in runner.actions


def test_iam_settle_option_is_read_by_both_production_factories():
    import inspect
    from cloud_network_benchmark import lifecycle_runtime

    first = inspect.getsource(lifecycle_runtime.build_aws_provider_workflows)
    second = inspect.getsource(lifecycle_runtime.build_provider_workflows)
    assert "iam_settle_seconds=options.get(\"iam_settle_seconds\", 0)" in first
    assert "iam_settle_seconds=config.get(\"iam_settle_seconds\", 0)" in second


def test_iam_settle_that_cannot_fit_registration_deadline_never_starts(tmp_path):
    deployment, settings = make_inter_region_attempt(tmp_path)
    runner = RegistrationRunner()
    settings = settings.model_copy(update={"iam_settle_seconds": 2, "registration_timeout_seconds": 1})
    driver = AwsProviderDriver(runner, settings, clock=lambda: NOW, sleeper=lambda _seconds: pytest.fail("must not sleep"))
    reservation = deployment.reservation.value
    regions = driver._regions(deployment)
    request = ExpiryRequest(schema_version=2, run_id=deployment.run_id,
        deployment_id=deployment.deployment_id, provider="aws", action="stop",
        expires_at=Evidence[datetime](value=reservation.expires_at.value - timedelta(seconds=360)),
        reservation_id=reservation.reservation_id,
        resource_namespace=f"cnb-{deployment.run_id}-{deployment.deployment_id}",
        target_selector=driver._target_selector(deployment, regions))

    result = driver.register_expiry(deployment, request)

    assert result.state == "failed"
    assert not any(action.startswith("aws-expiry-start-") for action in runner.actions)


def test_s4_uncertain_second_region_registration_keeps_pair_launch_blocked(tmp_path):
    deployment, settings = make_inter_region_attempt(tmp_path)
    runner = RegistrationRunner(fail_london_start=True)
    driver = AwsProviderDriver(runner, settings, clock=lambda: NOW)
    reservation = deployment.reservation.value
    regions = driver._regions(deployment)
    request = ExpiryRequest(
        schema_version=2, run_id=deployment.run_id, deployment_id=deployment.deployment_id,
        provider="aws", action="stop",
        expires_at=Evidence[datetime](value=reservation.expires_at.value - timedelta(seconds=360)),
        reservation_id=reservation.reservation_id,
        resource_namespace=f"cnb-{deployment.run_id}-{deployment.deployment_id}",
        target_selector=driver._target_selector(deployment, regions),
    )
    failed = driver.register_expiry(deployment, request)
    assert failed.state == "failed"
    failed_deployment = deployment.model_copy(update={"expiry": Evidence[ExpiryEvidence](value=failed)})
    try:
        driver.provision(failed_deployment)
    except Exception as exc:
        assert "expiry evidence" in str(exc)
    else:
        raise AssertionError("failed S4 expiry evidence must block pair creation")
    assert "aws-expiry-confirm-eu-west-2" not in runner.actions
    assert "aws-pair-apply" not in runner.actions
    assert "aws-safety-rollback-eu-central-1" in runner.actions, driver._load_journal(driver._attempt_dir(deployment), deployment).get("unused_protection_cleanup_errors")
    assert "aws-safety-rollback-eu-west-2" not in runner.actions


@pytest.mark.parametrize("apply_outcome", [CommandOutcome.TIMED_OUT, CommandOutcome.FAILED, CommandOutcome.INTERRUPTED])
def test_pair_apply_failure_attempts_destroy_and_preserves_primary_failure(tmp_path, apply_outcome):
    deployment, settings = make_inter_region_attempt(tmp_path)
    # Timeout is represented distinctly from an ordinary non-zero exit.
    class TimeoutRunner:
        def __init__(self):
            self.actions = []

        def run(self, request):
            identity = legacy_cleanup_read_reply(request)
            if identity is not None:
                if hasattr(self,"actions"): self.actions.append(request.action_id)
                return identity
            self.actions.append(request.action_id)
            outcome = apply_outcome if request.action_id == "aws-pair-apply" else CommandOutcome.SUCCEEDED
            if "expiry-read-terminal" in request.action_id or "expiry-confirm-cancel" in request.action_id:
                region = request.action_id.removeprefix("aws-expiry-read-terminal-").removeprefix("aws-expiry-confirm-cancel-")
                parameters = {"AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{region}"],
                    "ExpiryTriggerUtc": ["2026-10-22T12:14:00Z"], "RunId": [deployment.run_id],
                    "DeploymentId": [deployment.deployment_id], "Region": [region]}
                stdout = json.dumps(terminal_automation(f"exec-{region}", f"expiry-{region}", parameters))
            else:
                stdout = ""
            if "aws-expiry-document-absence" in request.action_id:
                outcome = CommandOutcome.FAILED
                stderr = "An error occurred (InvalidDocument)"
            elif "aws-expiry-role-absence" in request.action_id:
                outcome = CommandOutcome.FAILED
                stderr = "An error occurred (NoSuchEntity)"
            else:
                stderr = "apply failed" if outcome != CommandOutcome.SUCCEEDED else ""
            return CommandResult(action_id=request.action_id, outcome=outcome, started_at=NOW,
                finished_at=NOW, duration_seconds=0, exit_code=1 if outcome == CommandOutcome.FAILED else None if outcome != CommandOutcome.SUCCEEDED else 0,
                stdout=stdout, stderr=stderr)

    runner = TimeoutRunner()
    driver = AwsProviderDriver(runner, settings, clock=lambda: NOW)
    expiry = ExpiryEvidence(
        schema_version=2, run_id=deployment.run_id, deployment_id=deployment.deployment_id,
        provider="aws", action="stop", state="registered",
        registration_id=Evidence[str](value="aws-ssm:campaign-aws-deployment"),
        registered_at=Evidence[datetime](value=NOW - timedelta(seconds=1)),
        expires_at=Evidence[datetime](value=NOW + timedelta(seconds=840)),
        target_selector=driver._target_selector(deployment, ["eu-central-1", "eu-west-2"]),
        provider_metadata=StructuredEvidence(value={"regional_execution_ids": {"eu-central-1": "exec-eu-central-1", "eu-west-2": "exec-eu-west-2"}}),
    )
    deployment = deployment.model_copy(update={"expiry": Evidence[ExpiryEvidence](value=expiry)})
    attempt = driver._attempt_dir(deployment)
    driver._save_journal(attempt, {
        "schema_version": 1, "run_id": deployment.run_id, "deployment_id": deployment.deployment_id,
        "registered": True, "regions": ["eu-central-1", "eu-west-2"], "registered_regions": ["eu-central-1", "eu-west-2"],
        "executions": {"eu-central-1": "exec-eu-central-1", "eu-west-2": "exec-eu-west-2"}, "safety": {region: {"document_name": f"expiry-{region}", "document_version": "1", "role_arn": f"arn:aws:iam::123456789012:role/expiry-{region}"} for region in ("eu-central-1", "eu-west-2")}, "expiry_evidence": expiry.model_dump(mode="json"),
        "regional_parameters": {region: {"AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{region}"], "ExpiryTriggerUtc": ["2026-10-22T12:14:00Z"], "RunId": [deployment.run_id], "DeploymentId": [deployment.deployment_id], "Region": [region]} for region in ("eu-central-1", "eu-west-2")},
        "reservation_id": deployment.reservation.value.reservation_id.value,
        "cap_started_at": deployment.reservation.value.cap_started_at.value.isoformat(), "cap_expires_at": deployment.reservation.value.expires_at.value.isoformat(), "expiry_trigger": expiry.expires_at.value.isoformat(),
    })
    driver._confirm_automation = lambda *_args: {}
    driver._inventory_region = lambda _deployment, _region, _failures: {"complete": True, "remaining": {}, "resources": {}}
    try:
        driver.provision(deployment)
    except Exception as exc:
        assert "apply failed" in str(exc)
    else:
        raise AssertionError("timed-out apply must preserve its primary failure")
    assert runner.actions[:4] == ["terraform-init-aws-pair-apply", "aws-pair-apply", "aws-get-caller-identity---output", "aws-pair-destroy"]
    assert {action for action in runner.actions if action.startswith("aws-expiry-read-terminal-")} == {"aws-expiry-read-terminal-eu-central-1", "aws-expiry-read-terminal-eu-west-2"}
    journal = driver._load_journal(attempt, deployment)
    assert journal["primary_failure"]["category"] == "terraform_apply"
    assert journal["cleanup_state"] == "succeeded"


@pytest.mark.parametrize("output_outcome", [CommandOutcome.FAILED, CommandOutcome.TIMED_OUT, CommandOutcome.INTERRUPTED, CommandOutcome.SUCCEEDED])
def test_terraform_output_failure_attempts_destroy_and_retains_output_failure(tmp_path, output_outcome):
    deployment, settings = make_inter_region_attempt(tmp_path)

    class OutputFailureRunner:
        def __init__(self):
            self.actions = []

        def run(self, request):
            identity = legacy_cleanup_read_reply(request)
            if identity is not None:
                if hasattr(self,"actions"): self.actions.append(request.action_id)
                return identity
            self.actions.append(request.action_id)
            if request.action_id == "aws-pair-apply":
                state = next(item.removeprefix("-state=") for item in request.argv if item.startswith("-state="))
                Path(state).write_text("fake-terraform-state")
            if request.action_id == "aws-pair-output":
                return CommandResult(action_id=request.action_id, outcome=output_outcome, started_at=NOW,
                    finished_at=NOW, duration_seconds=0,
                    exit_code=1 if output_outcome == CommandOutcome.FAILED else None if output_outcome != CommandOutcome.SUCCEEDED else 0,
                    stdout="{}", stderr="output failed")
            if "expiry-read-terminal" in request.action_id or "expiry-confirm-cancel" in request.action_id:
                region = request.action_id.removeprefix("aws-expiry-read-terminal-").removeprefix("aws-expiry-confirm-cancel-")
                parameters = {"AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{region}"],
                    "ExpiryTriggerUtc": ["2026-10-22T12:14:00Z"], "RunId": [deployment.run_id],
                    "DeploymentId": [deployment.deployment_id], "Region": [region]}
                stdout = json.dumps(terminal_automation(f"exec-{region}", f"expiry-{region}", parameters))
            else:
                stdout = ""
            if "aws-expiry-document-absence" in request.action_id:
                return CommandResult(action_id=request.action_id, outcome="failed", started_at=NOW, finished_at=NOW, duration_seconds=0, exit_code=254, stdout="", stderr="An error occurred (InvalidDocument)")
            if "aws-expiry-role-absence" in request.action_id:
                return CommandResult(action_id=request.action_id, outcome="failed", started_at=NOW, finished_at=NOW, duration_seconds=0, exit_code=254, stdout="", stderr="An error occurred (NoSuchEntity)")
            return CommandResult(action_id=request.action_id, outcome="succeeded", started_at=NOW,
                finished_at=NOW, duration_seconds=0, exit_code=0, stdout=stdout, stderr="")

    runner = OutputFailureRunner()
    driver = AwsProviderDriver(runner, settings, clock=lambda: NOW)
    expiry = ExpiryEvidence(
        schema_version=2, run_id=deployment.run_id, deployment_id=deployment.deployment_id,
        provider="aws", action="stop", state="registered",
        registration_id=Evidence[str](value="aws-ssm:campaign-aws-deployment"),
        registered_at=Evidence[datetime](value=NOW - timedelta(seconds=1)),
        expires_at=Evidence[datetime](value=NOW + timedelta(seconds=840)),
        target_selector=driver._target_selector(deployment, ["eu-central-1", "eu-west-2"]),
        provider_metadata=StructuredEvidence(value={"regional_execution_ids": {"eu-central-1": "exec-eu-central-1", "eu-west-2": "exec-eu-west-2"}}),
    )
    deployment = deployment.model_copy(update={"expiry": Evidence[ExpiryEvidence](value=expiry)})
    attempt = driver._attempt_dir(deployment)
    driver._save_journal(attempt, {
        "schema_version": 1, "run_id": deployment.run_id, "deployment_id": deployment.deployment_id,
        "registered": True, "regions": ["eu-central-1", "eu-west-2"],
        "registered_regions": ["eu-central-1", "eu-west-2"], "executions": {"eu-central-1": "exec-eu-central-1", "eu-west-2": "exec-eu-west-2"}, "safety": {region: {"document_name": f"expiry-{region}", "document_version": "1", "role_arn": f"arn:aws:iam::123456789012:role/expiry-{region}"} for region in ("eu-central-1", "eu-west-2")},
        "regional_parameters": {region: {"AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{region}"], "ExpiryTriggerUtc": ["2026-10-22T12:14:00Z"], "RunId": [deployment.run_id], "DeploymentId": [deployment.deployment_id], "Region": [region]} for region in ("eu-central-1", "eu-west-2")},
        "expiry_evidence": expiry.model_dump(mode="json"),
        "reservation_id": deployment.reservation.value.reservation_id.value,
        "cap_started_at": deployment.reservation.value.cap_started_at.value.isoformat(), "cap_expires_at": deployment.reservation.value.expires_at.value.isoformat(), "expiry_trigger": expiry.expires_at.value.isoformat(),
    })
    driver._confirm_automation = lambda *_args: {}
    driver._inventory_region = lambda _deployment, _region, _failures: {"complete": True, "remaining": {}, "resources": {}}
    try:
        driver.provision(deployment)
    except Exception as exc:
        if output_outcome == CommandOutcome.SUCCEEDED:
            assert "missing deployment.value" in str(exc)
        else:
            assert "AWS pair Terraform output failed" in str(exc)
    else:
        raise AssertionError("missing output must fail the attempt")
    assert runner.actions[:5] == ["terraform-init-aws-pair-apply", "aws-pair-apply", "aws-pair-output", "aws-get-caller-identity---output", "aws-pair-destroy"]
    assert {action for action in runner.actions if action.startswith("aws-expiry-read-terminal-")} == {"aws-expiry-read-terminal-eu-central-1", "aws-expiry-read-terminal-eu-west-2"}
    journal = driver._load_journal(attempt, deployment)
    assert journal["primary_failure"]["category"] == ("output_invalid" if output_outcome == CommandOutcome.SUCCEEDED else "terraform_output")
    assert journal["cleanup_state"] == "succeeded"


@pytest.mark.parametrize("scenario", ["same_zone", "cross_zone", "placement_optimization", "inter_region"])
@pytest.mark.parametrize("profiled", [True, False], ids=["profiled", "short-study"])
def test_scenario_apply_output_materializes_exact_roles_and_private_state(tmp_path, scenario, profiled, monkeypatch):
    import cloud_network_benchmark.providers.aws as aws_module

    mono = [10000.0]
    monkeypatch.setattr(aws_module, "time", SimpleNamespace(monotonic=lambda: mono[0]))
    deployment, settings = make_inter_region_attempt(tmp_path, scenario)
    original_reservation = deployment.reservation.value.model_copy(update={
        "expires_at": Evidence[datetime](value=NOW + timedelta(seconds=4000))})
    deployment = deployment.model_copy(update={
        "reservation": Evidence[ReservationEvidence](value=original_reservation)})
    settings = settings.model_copy(update={
        "complete_workflow_remaining_seconds": 3535,
        "workflow_profile": "cloud_acceptance_v1" if profiled else None,
        "workflow_cap_started_monotonic": mono[0] - 1.0 if profiled else None,
        "registration_allowance_seconds": 900,
        "provision_allowance_seconds": 900,
        "post_registration_workflow_seconds": 2635,
        "post_provision_workflow_seconds": 1735,
    })
    sequence = []

    class SuccessRunner:
        def __init__(self):
            self.actions = []
            self.console_reads = {}
            self.console_timeouts = []

        def run(self, request):
            identity = legacy_cleanup_read_reply(request)
            if identity is not None:
                if hasattr(self,"actions"): self.actions.append(request.action_id)
                return identity
            self.actions.append(request.action_id)
            sequence.append(request.action_id)
            if request.action_id == "aws-pair-apply":
                state = next(item.removeprefix("-state=") for item in request.argv if item.startswith("-state="))
                Path(state).write_text("fake-terraform-state")
                stdout = ""
            elif request.action_id == "aws-pair-output":
                a_region, a_zone = deployment.vm_a.region, deployment.vm_a.zone
                a_zone_id = f"test-{a_region}-{a_zone.split('-')[-1]}"
                a_ip = "10.62.1.10" if a_region == "eu-north-1" else "10.60.1.10"
                if scenario == "cross_zone":
                    b_region, b_zone, b_zone_id, b_ip = "eu-central-1", "eu-central-1b", "test-euc1-az1", "10.60.2.10"
                elif scenario == "inter_region":
                    b_region, b_zone, b_zone_id, b_ip = "eu-west-2", "eu-west-2a", "test-euw2-az1", "10.61.1.10"
                else:
                    b_region, b_zone = deployment.vm_b.region, deployment.vm_b.zone
                    b_zone_id = f"test-{b_region}-{b_zone.split('-')[-1]}"
                    b_ip = "10.62.1.11" if b_region == "eu-north-1" else "10.60.1.11"
                placement_group = f"cnb-{deployment.run_id}-{deployment.deployment_id}-cluster" if scenario == "placement_optimization" else None
                roles = {
                    "vm_a": {"instance_id": "i-vm-a", "private_ipv4": a_ip, "public_ipv4": "8.8.8.8",
                        "region": a_region, "zone": a_zone, "zone_id": a_zone_id,
                        "image_id": settings.ami_ids[a_region], "image_owner_id": "099720109477",
                        "architecture": "x86_64", "shape": "m7i.xlarge", "boot_volume_id": "vol-a",
                        "placement_group": placement_group,
                        "placement_group_strategy": "cluster" if placement_group else None},
                    "vm_b": {"instance_id": "i-vm-b", "private_ipv4": b_ip, "public_ipv4": "1.1.1.1",
                        "region": b_region, "zone": b_zone, "zone_id": b_zone_id,
                        "image_id": settings.ami_ids[b_region], "image_owner_id": "099720109477",
                        "architecture": "x86_64", "shape": "m7i.xlarge", "boot_volume_id": "vol-b",
                        "placement_group": placement_group,
                        "placement_group_strategy": "cluster" if placement_group else None},
                }
                stdout = json.dumps({"deployment": {"value": {"vms": roles, "network": {"peering_id": "pcx-fake"}, "placement": {"strategy": None}}}})
            elif request.action_id == "aws-get-console-output---instance-id":
                self.console_timeouts.append(request.timeout_seconds)
                instance_id = request.argv[request.argv.index("--instance-id") + 1]
                count = self.console_reads.get(instance_id, 0)
                self.console_reads[instance_id] = count + 1
                if scenario == "same_zone" and instance_id == "i-vm-a" and count == 0:
                    output = ""
                else:
                    boot_id = ("f429b8b5-1b1f-4b54-8a42-cbfdd46f9b2a" if instance_id == "i-vm-a"
                               else "a429b8b5-1b1f-4b54-8a42-cbfdd46f9b2a")
                    output = (f"CNB_HOSTKEY_BOOT_ID={boot_id}\n"
                              "CNB_ED25519_HOST_FINGERPRINT=SHA256:abc123\n")
                stdout = json.dumps({"InstanceId": instance_id, "Output": output,
                    "Timestamp": (NOW + timedelta(seconds=2)).isoformat().replace("+00:00", "Z")})
            elif request.argv[0] == "ssh-keyscan":
                stdout = "8.8.8.8 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeHostKey\n"
            elif request.argv[0] == "ssh-keygen":
                stdout = "256 SHA256:abc123 host (ED25519)\n"
            else:
                stdout = ""
            return CommandResult(action_id=request.action_id, outcome="succeeded", started_at=NOW,
                finished_at=NOW + timedelta(seconds=1), duration_seconds=1, exit_code=0, stdout=stdout, stderr="")

    runner = SuccessRunner()
    driver = AwsProviderDriver(runner, settings, clock=lambda: NOW)
    regions = driver._regions(deployment)
    expiry = ExpiryEvidence(
        schema_version=2, run_id=deployment.run_id, deployment_id=deployment.deployment_id,
        provider="aws", action="stop", state="registered",
        registration_id=Evidence[str](value="aws-ssm:campaign-aws-deployment"),
        registered_at=Evidence[datetime](value=NOW - timedelta(seconds=1)),
        expires_at=Evidence[datetime](value=NOW + timedelta(seconds=4000)),
        target_selector=driver._target_selector(deployment, regions),
        provider_metadata=StructuredEvidence(value={"regional_execution_ids": {region: f"exec-{region}" for region in regions}}),
    )
    deployment = deployment.model_copy(update={"expiry": Evidence[ExpiryEvidence](value=expiry)})
    attempt = driver._attempt_dir(deployment)
    driver._save_journal(attempt, {
        "schema_version": 1, "run_id": deployment.run_id, "deployment_id": deployment.deployment_id,
        "registered": True, "regions": regions,
        "registered_regions": regions,
        "executions": {region: f"exec-{region}" for region in regions},
        "safety": {region: {"document_name": f"expiry-{region}", "document_version": "1",
            "role_arn": f"arn:aws:iam::123456789012:role/expiry-{region}"} for region in regions},
        "regional_parameters": {region: {"AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{region}"], "ExpiryTriggerUtc": ["2026-10-22T12:14:00Z"], "RunId": [deployment.run_id], "DeploymentId": [deployment.deployment_id], "Region": [region]} for region in regions},
        "expiry_evidence": expiry.model_dump(mode="json"),
        "reservation_id": deployment.reservation.value.reservation_id.value,
        "cap_started_at": deployment.reservation.value.cap_started_at.value.isoformat(), "cap_expires_at": deployment.reservation.value.expires_at.value.isoformat(), "expiry_trigger": expiry.expires_at.value.isoformat(),
    })
    driver._confirm_automation = lambda region, *_args: sequence.append(f"expiry-confirm-{region}")
    driver.sleeper = lambda seconds: mono.__setitem__(0, mono[0] + seconds)
    driver._verify_observed_instance = lambda expected, *_args: {
        **expected, "launch_time": (NOW - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")}
    result = driver.provision(deployment)
    assert runner.actions[:3] == ["terraform-init-aws-pair-apply", "aws-pair-apply", "aws-pair-output"]
    console_actions = [action for action in runner.actions
        if action == "aws-get-console-output---instance-id"]
    assert len(console_actions) == (3 if scenario == "same_zone" else 2)
    assert all(0 < timeout <= 120 for timeout in runner.console_timeouts)
    if scenario == "same_zone":
        assert runner.console_reads == {"i-vm-a": 2, "i-vm-b": 1}
    assert driver._identity_pair_deadline is not None
    assert driver._identity_precreate_deadline is not None
    assert driver._identity_pair_deadline <= driver._identity_precreate_deadline
    if not profiled:
        assert driver._identity_pair_deadline == driver._identity_precreate_deadline
    assert sequence[:len(regions)] == [f"expiry-confirm-{region}" for region in regions]
    assert sequence.index("aws-pair-apply") > len(regions) - 1
    assert str(result.scenario) == scenario
    assert result.vm_a.region == deployment.vm_a.region
    assert result.vm_b.region == deployment.vm_b.region
    assert result.vm_a.private_ipv4 == ("10.62.1.10" if deployment.vm_a.region == "eu-north-1" else "10.60.1.10")
    expected_b_ip = ("10.60.2.10" if scenario == "cross_zone" else "10.61.1.10" if scenario == "inter_region"
                     else "10.62.1.11" if deployment.vm_b.region == "eu-north-1" else "10.60.1.11")
    assert result.vm_b.private_ipv4 == expected_b_ip
    assert result.vm_a.physical_zone_id.value == f"test-{deployment.vm_a.region}-{deployment.vm_a.zone.split('-')[-1]}"
    expected_b_zone_id = ("test-euc1-az1" if scenario == "cross_zone" else
                          "test-euw2-az1" if scenario == "inter_region" else
                          f"test-{deployment.vm_b.region}-{deployment.vm_b.zone.split('-')[-1]}")
    assert result.vm_b.physical_zone_id.value == expected_b_zone_id
    assert result.documented_network_limit.value["baseline_gbit_per_second"] == 1.562
    assert (attempt / "pair.tfstate").stat().st_mode & 0o777 == 0o600
    assert (attempt / "pair.tfvars.json").stat().st_mode & 0o777 == 0o600
    tfvars = (attempt / "pair.tfvars.json").read_text()
    assert settings.public_key in tfvars
    assert "PRIVATE KEY" not in tfvars


def test_cleanup_keeps_safety_support_when_execution_cancellation_is_unverified(tmp_path):
    deployment, settings = make_inter_region_attempt(tmp_path)

    class CleanupRunner:
        def __init__(self):
            self.actions = []

        def run(self, request):
            identity = legacy_cleanup_read_reply(request)
            if identity is not None:
                if hasattr(self,"actions"): self.actions.append(request.action_id)
                return identity
            self.actions.append(request.action_id)
            return CommandResult(action_id=request.action_id, outcome="succeeded", started_at=NOW,
                finished_at=NOW, duration_seconds=0, exit_code=0, stdout="", stderr="")

    runner = CleanupRunner()
    driver = AwsProviderDriver(runner, settings, clock=lambda: NOW)
    attempt = driver._attempt_dir(deployment)
    (attempt / "pair.tfvars.json").write_text("{}")
    expiry = ExpiryEvidence(
        schema_version=2, run_id=deployment.run_id, deployment_id=deployment.deployment_id,
        provider="aws", action="stop", state="registered",
        registration_id=Evidence[str](value="aws-ssm:campaign-aws-deployment"),
        registered_at=Evidence[datetime](value=NOW - timedelta(seconds=1)),
        expires_at=Evidence[datetime](value=NOW + timedelta(seconds=840)),
        target_selector="account=123456789012;regions=eu-central-1,eu-west-2;tags=attempt",
        provider_metadata=StructuredEvidence(value={"regional_execution_ids": {"eu-central-1": "exec-fr"}}),
    )
    driver._save_journal(attempt, {
        "schema_version": 1, "run_id": deployment.run_id, "deployment_id": deployment.deployment_id,
        "creation_may_have_started": True, "pair_state_path": str(attempt / "pair.tfstate"),
        "regions": ["eu-central-1", "eu-west-2"], "executions": {"eu-central-1": "exec-fr"},
        "safety": {"eu-central-1": {"document_name": "expiry", "role_arn": "arn:aws:iam::123456789012:role/expiry"}},
        "expiry_evidence": expiry.model_dump(mode="json"),
    })
    driver._inventory_region = lambda _deployment, _region, _failures: {"complete": True, "remaining": {}, "resources": {}}
    driver._cancel_or_confirm_terminal = lambda *_args: (_ for _ in ()).throw(RuntimeError("cancel readback denied"))
    result = driver.cleanup(deployment)
    assert result.cleanup_state == "failed"
    assert result.cleanup_failure.category == "aws_provider"
    assert "aws-pair-destroy" in runner.actions
    assert not any(action.startswith("aws-safety-destroy-") for action in runner.actions)


def test_cleanup_reports_destroy_failure_and_retries_idempotently(tmp_path):
    deployment, settings = make_inter_region_attempt(tmp_path)

    class RetryCleanupRunner:
        def __init__(self):
            self.actions = []
            self.destroy_attempts = 0

        def run(self, request):
            identity = legacy_cleanup_read_reply(request)
            if identity is not None:
                if hasattr(self,"actions"): self.actions.append(request.action_id)
                return identity
            self.actions.append(request.action_id)
            if request.action_id == "aws-pair-destroy":
                self.destroy_attempts += 1
                if self.destroy_attempts == 1:
                    return CommandResult(action_id=request.action_id, outcome="failed", started_at=NOW,
                        finished_at=NOW, duration_seconds=0, exit_code=1, stdout="", stderr="destroy failed")
            return CommandResult(action_id=request.action_id, outcome="succeeded", started_at=NOW,
                finished_at=NOW, duration_seconds=0, exit_code=0, stdout="", stderr="")

    runner = RetryCleanupRunner()
    driver = AwsProviderDriver(runner, settings, clock=lambda: NOW)
    attempt = driver._attempt_dir(deployment)
    (attempt / "pair.tfvars.json").write_text("{}")
    driver._save_journal(attempt, {
        "schema_version": 1, "run_id": deployment.run_id, "deployment_id": deployment.deployment_id,
        "creation_may_have_started": True, "pair_state_path": str(attempt / "pair.tfstate"),
        "regions": ["eu-central-1", "eu-west-2"], "executions": {}, "safety": {},
    })
    driver._inventory_region = lambda _deployment, _region, _failures: {"complete": True, "remaining": {}, "resources": {}}
    failed = driver.cleanup(deployment)
    assert failed.cleanup_state == "failed"
    assert failed.cleanup_failure.category == "terraform_destroy"
    retried = driver.cleanup(deployment)
    assert retried.cleanup_state == "succeeded", retried.model_dump(mode="json")
    assert runner.destroy_attempts == 2


@pytest.mark.parametrize("terminal,expiry_state,sleep_status,stop_status", [
    ("Cancelled", "cancelled", None, None), ("Success", "triggered", None, None),
    ("Failed", "failed", None, None), ("TimedOut", "failed", None, None),
    ("Failed", "failed", "Success", "Failed"), ("TimedOut", "failed", "Success", "TimedOut"),
])
def test_cleanup_records_terminal_state_and_action_outputs(tmp_path, terminal, expiry_state, sleep_status, stop_status):
    deployment, settings = make_inter_region_attempt(tmp_path, scenario="same_zone")

    class TerminalRunner:
        def run(self, request):
            identity = legacy_cleanup_read_reply(request)
            if identity is not None:
                if hasattr(self,"actions"): self.actions.append(request.action_id)
                return identity
            if request.action_id.startswith("aws-expiry-read-terminal-"):
                output = terminal_automation("exec-one", "expiry", parameters, status=terminal,
                    sleep_status=sleep_status, stop_status=stop_status)
            else:
                output = {}
            return CommandResult(action_id=request.action_id, outcome="succeeded", started_at=NOW,
                finished_at=NOW, duration_seconds=0, exit_code=0, stdout=json.dumps(output), stderr="")

    driver = AwsProviderDriver(TerminalRunner(), settings, clock=lambda: NOW)
    regions = driver._regions(deployment)
    parameters = {"AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{regions[0]}"], "ExpiryTriggerUtc": ["2026-10-22T12:10:00Z"],
        "RunId": [deployment.run_id], "DeploymentId": [deployment.deployment_id], "Region": [regions[0]]}
    attempt = driver._attempt_dir(deployment)
    (attempt / "pair.tfvars.json").write_text("{}")
    regions = driver._regions(deployment)
    expiry = ExpiryEvidence(schema_version=2, run_id=deployment.run_id, deployment_id=deployment.deployment_id,
        provider="aws", action="stop", state="registered",
        registration_id=Evidence[str](value=f"aws-ssm:{deployment.deployment_id}"),
        registered_at=Evidence[datetime](value=NOW - timedelta(seconds=1)),
        expires_at=Evidence[datetime](value=NOW + timedelta(seconds=600)),
        target_selector=driver._target_selector(deployment, regions),
        provider_metadata=StructuredEvidence(value={"regional_execution_ids": {regions[0]: "exec-one"}}))
    driver._save_journal(attempt, {"schema_version": 1, "run_id": deployment.run_id,
        "deployment_id": deployment.deployment_id, "creation_may_have_started": True,
        "pair_state_path": str(attempt / "pair.tfstate"), "regions": regions,
        "executions": {regions[0]: "exec-one"}, "safety": {regions[0]: {"document_name": "expiry", "document_version": "1", "role_arn":"arn:aws:iam::123456789012:role/expiry"}},
        "regional_parameters": {regions[0]: parameters},
        "expiry_evidence": expiry.model_dump(mode="json")})
    driver._inventory_region = lambda *_args: {"complete": True, "remaining": {}, "resources": {}}
    driver._verify_safety_absent = lambda *_args: True
    result = driver.cleanup(deployment)
    assert result.cleanup_state == "succeeded", result.model_dump(mode="json")
    assert result.expiry.value.state == expiry_state
    assert result.expiry.value.provider_metadata.value["regional_outcomes"][regions[0]]["state"] == terminal
    outcome = result.expiry.value.provider_metadata.value["regional_outcomes"][regions[0]]
    if terminal == "Success":
        assert outcome["stop_payload"]["stop_requests"] == ["i-one"]
    else:
        assert outcome["stop_payload"] is None
    assert outcome["steps"][0]["StepName"] == "waitUntilExpiry"
    if terminal == "Success":
        assert outcome["steps"][1]["Action"] == "aws:executeScript"


def test_cleanup_cancels_active_stop_step_after_sleep_completed(tmp_path):
    deployment, settings = make_inter_region_attempt(tmp_path, scenario="same_zone")
    driver = AwsProviderDriver(runner := RegistrationRunner(), settings, clock=lambda: NOW)
    region = driver._regions(deployment)[0]
    parameters = {"AutomationAssumeRole": ["arn:aws:iam::123456789012:role/expiry"],
        "ExpiryTriggerUtc": ["2026-10-22T12:10:00Z"], "RunId": [deployment.run_id],
        "DeploymentId": [deployment.deployment_id], "Region": [region]}
    active = terminal_automation("exec-one", "expiry", parameters, status="InProgress",
        sleep_status="Success", stop_status="InProgress")

    class ActiveStopRunner:
        def __init__(self):
            self.actions = []

        def run(self, request):
            identity = legacy_cleanup_read_reply(request)
            if identity is not None:
                if hasattr(self,"actions"): self.actions.append(request.action_id)
                return identity
            self.actions.append(request.action_id)
            if request.action_id == f"aws-expiry-read-terminal-{region}":
                output = active
            elif request.action_id == f"aws-expiry-confirm-cancel-{region}":
                output = terminal_automation("exec-one", "expiry", parameters, status="Cancelled",
                    sleep_status="Success", stop_status="Cancelled")
            else:
                output = {}
            return CommandResult(action_id=request.action_id, outcome="succeeded", started_at=NOW,
                finished_at=NOW, duration_seconds=0, exit_code=0, stdout=json.dumps(output), stderr="")

    runner = ActiveStopRunner()
    driver = AwsProviderDriver(runner, settings, clock=lambda: NOW)
    regions = [region]
    attempt = driver._attempt_dir(deployment)
    (attempt / "pair.tfvars.json").write_text("{}")
    expiry = ExpiryEvidence(schema_version=2, run_id=deployment.run_id, deployment_id=deployment.deployment_id,
        provider="aws", action="stop", state="registered",
        registration_id=Evidence[str](value=f"aws-ssm:{deployment.deployment_id}"),
        registered_at=Evidence[datetime](value=NOW - timedelta(seconds=1)),
        expires_at=Evidence[datetime](value=NOW + timedelta(seconds=600)),
        target_selector=driver._target_selector(deployment, regions),
        provider_metadata=StructuredEvidence(value={"regional_execution_ids": {region: "exec-one"}}))
    driver._save_journal(attempt, {"schema_version": 1, "run_id": deployment.run_id,
        "deployment_id": deployment.deployment_id, "creation_may_have_started": True,
        "pair_state_path": str(attempt / "pair.tfstate"), "regions": regions,
        "executions": {region: "exec-one"}, "safety": {region: {"document_name": "expiry", "document_version": "1", "role_arn":"arn:aws:iam::123456789012:role/expiry"}},
        "regional_parameters": {region: parameters}, "expiry_evidence": expiry.model_dump(mode="json")})
    driver._inventory_region = lambda *_args: {"complete": True, "remaining": {}, "resources": {}}
    driver._verify_safety_absent = lambda *_args: True
    result = driver.cleanup(deployment)
    assert result.cleanup_state == "succeeded", result.model_dump(mode="json")
    assert result.expiry.value.state == "cancelled"
    assert f"aws-expiry-cancel-{region}" in runner.actions
    assert result.expiry.value.provider_metadata.value["regional_outcomes"][region]["steps"][1]["StepStatus"] == "Cancelled"


@pytest.mark.parametrize("statuses,expected", [
    ({"eu-central-1": "Success", "eu-west-2": "Cancelled"}, "triggered"),
    ({"eu-central-1": "Success", "eu-west-2": "Failed"}, "failed"),
    ({"eu-central-1": "Cancelled", "eu-west-2": "Failed"}, "failed"),
])
def test_cleanup_preserves_mixed_s4_expiry_outcomes_truthfully(tmp_path, statuses, expected):
    deployment, settings = make_inter_region_attempt(tmp_path)
    driver = AwsProviderDriver(object(), settings, clock=lambda: NOW)
    regions = driver._regions(deployment)
    trigger = "2026-10-22T12:14:00Z"
    parameters = {
        region: {"AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{region}"],
            "ExpiryTriggerUtc": [trigger], "RunId": [deployment.run_id],
            "DeploymentId": [deployment.deployment_id], "Region": [region]}
        for region in regions
    }

    class MixedRunner:
        def run(self, request):
            identity = legacy_cleanup_read_reply(request)
            if identity is not None:
                if hasattr(self,"actions"): self.actions.append(request.action_id)
                return identity
            region = next((item for item in regions if request.action_id.endswith(item)), regions[0])
            if request.action_id.startswith("aws-expiry-read-terminal-"):
                return CommandResult(action_id=request.action_id, outcome="succeeded", started_at=NOW,
                    finished_at=NOW, duration_seconds=0, exit_code=0,
                    stdout=json.dumps(terminal_automation(f"exec-{region}", f"expiry-{region}",
                        parameters[region], status=statuses[region])), stderr="")
            return CommandResult(action_id=request.action_id, outcome="succeeded", started_at=NOW,
                finished_at=NOW, duration_seconds=0, exit_code=0, stdout="{}", stderr="")

    driver.runner = MixedRunner()
    attempt = driver._attempt_dir(deployment)
    (attempt / "pair.tfvars.json").write_text("{}")
    expiry = ExpiryEvidence(schema_version=2, run_id=deployment.run_id, deployment_id=deployment.deployment_id,
        provider="aws", action="stop", state="registered",
        registration_id=Evidence[str](value=f"aws-ssm:{deployment.deployment_id}"),
        registered_at=Evidence[datetime](value=NOW - timedelta(seconds=1)),
        expires_at=Evidence[datetime](value=NOW + timedelta(seconds=840)),
        target_selector=driver._target_selector(deployment, regions),
        provider_metadata=StructuredEvidence(value={"regional_execution_ids": {region: f"exec-{region}" for region in regions}}))
    safety = {region: {"document_name": f"expiry-{region}", "document_version": "1", "role_arn":f"arn:aws:iam::123456789012:role/expiry-{region}"} for region in regions}
    driver._save_journal(attempt, {"schema_version": 1, "run_id": deployment.run_id,
        "deployment_id": deployment.deployment_id, "creation_may_have_started": True,
        "pair_state_path": str(attempt / "pair.tfstate"), "regions": regions,
        "executions": {region: f"exec-{region}" for region in regions}, "safety": safety,
        "regional_parameters": parameters, "expiry_evidence": expiry.model_dump(mode="json")})
    driver._inventory_region = lambda *_args: {"complete": True, "remaining": {}, "resources": {}}
    driver._verify_safety_absent = lambda *_args: True
    result = driver.cleanup(deployment)
    assert result.cleanup_state == "succeeded", result.model_dump(mode="json")
    assert result.expiry.value.state == expected
    assert (result.expiry.value.failure is not None) == (expected == "failed")
    observed = result.expiry.value.provider_metadata.value["regional_outcomes"]
    for region in regions:
        assert observed[region]["state"] == statuses[region]


@pytest.mark.parametrize("tamper", [False, True])
def test_provision_revalidates_registered_evidence_and_time_after_readback(tmp_path, tamper):
    deployment, settings = make_inter_region_attempt(tmp_path, scenario="same_zone")
    runner = RegistrationRunner()
    driver_clock = [NOW]
    driver = AwsProviderDriver(runner, settings, clock=lambda: driver_clock[0])
    region = driver._regions(deployment)[0]
    expires = NOW + timedelta(seconds=840)
    expiry = ExpiryEvidence(schema_version=2, run_id=deployment.run_id, deployment_id=deployment.deployment_id,
        provider="aws", action="stop", state="registered",
        registration_id=Evidence[str](value=f"aws-ssm:{deployment.deployment_id}"),
        registered_at=Evidence[datetime](value=NOW - timedelta(seconds=1)),
        expires_at=Evidence[datetime](value=expires),
        target_selector=driver._target_selector(deployment, [region]),
        provider_metadata=StructuredEvidence(value={"regional_execution_ids": {region: f"exec-{region}"}}))
    deployment = deployment.model_copy(update={"expiry": Evidence[ExpiryEvidence](value=expiry)})
    attempt = driver._attempt_dir(deployment)
    safety = {region: {"document_name": f"expiry-{region}", "document_version": "1", "role_arn": f"arn:aws:iam::123456789012:role/expiry-{region}"}}
    driver._save_journal(attempt, {"schema_version": 1, "run_id": deployment.run_id, "deployment_id": deployment.deployment_id,
        "registered": True, "regions": [region], "registered_regions": [region],
        "executions": {region: f"exec-{region}"}, "safety": safety,
        "reservation_id": deployment.reservation.value.reservation_id.value,
        "cap_started_at": deployment.reservation.value.cap_started_at.value.isoformat(),
        "cap_expires_at": deployment.reservation.value.expires_at.value.isoformat(), "expiry_trigger": expires.isoformat(),
        "expiry_evidence": expiry.model_dump(mode="json")})
    driver._confirm_automation = lambda *_args: (driver_clock.__setitem__(0, expires) if not tamper else None) or {}
    if tamper:
        deployment = deployment.model_copy(update={"expiry": Evidence[ExpiryEvidence](value=expiry.model_copy(update={"target_selector": "other-attempt"}))})
    with pytest.raises(AwsProviderError, match="differs|no longer fits"):
        driver.provision(deployment)
    assert not any(action == "aws-pair-apply" for action in runner.actions)
