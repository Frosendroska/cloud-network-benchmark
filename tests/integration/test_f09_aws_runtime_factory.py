"""Exercise the default F09 AWS factory with only fake command boundaries."""
from __future__ import annotations

import hashlib
import base64
import gzip
import json
import re
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
import yaml

from cloud_network_benchmark.admission import load_cost_inputs
from cloud_network_benchmark.config import resolve_campaign
from cloud_network_benchmark.contracts.common import Provider
from cloud_network_benchmark.contracts.execution import BOUNDED_COPY_EOF_MARKER, CommandResult
from cloud_network_benchmark.lifecycle_runtime import build_runtime
from cloud_network_benchmark.orchestration import run_lifecycle

pytestmark = pytest.mark.usefixtures('isolated_legacy_saved_plan_boundary', 'isolated_legacy_provider_financial_boundary')

ROOT = Path(__file__).parents[2]
NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self):
        self.elapsed = 0.0

    def utc_now(self):
        return NOW + timedelta(seconds=self.elapsed)

    def monotonic(self):
        return 100.0 + self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds


class FakeAwsRunner:
    """Replies locally to every command; no process or cloud is contacted."""
    def __init__(self):
        self.actions = []
        self.requests = []
        self.run_id = ""
        self.deployment_id = ""
        self.expiry_request = None
        self.region = "eu-central-1"
        self.zone = "eu-central-1a"
        self.image_id = "ami-0123456789abcdef0"
        self.pair_variables = None
        self.complete_cleanup = False
        self.destroyed = False
        self.private_a, self.private_b = "10.60.1.10", "10.60.1.11"
        self.public_a, self.public_b = "8.8.8.8", "1.1.1.1"

    def run(self, request):
        action = request.action_id
        self.actions.append(action)
        self.requests.append(request)
        stdout = "{}"
        exit_code, stderr = 0, ""
        if self.complete_cleanup and action == "aws-pair-destroy":
            self.destroyed = True
        if self.complete_cleanup and action.startswith("aws-describe-") and "--filters" in request.argv:
            collections = {
                "instances": "Reservations", "volumes": "Volumes", "network-interfaces": "NetworkInterfaces",
                "security-groups": "SecurityGroups", "subnets": "Subnets", "route-tables": "RouteTables",
                "internet-gateways": "InternetGateways", "vpcs": "Vpcs",
                "vpc-peering-connections": "VpcPeeringConnections", "placement-groups": "PlacementGroups",
                "key-pairs": "KeyPairs", "addresses": "Addresses",
            }
            operation = request.argv[2]
            stdout = json.dumps({collections[operation.removeprefix("describe-")]: []})
        elif self.complete_cleanup and self.destroyed and action.startswith("aws-describe-") and any(
                token in request.argv for token in ("--instance-ids", "--volume-ids", "--network-interface-ids")):
            exit_code = 1
            code = ("InvalidInstanceID.NotFound" if "--instance-ids" in request.argv else
                "InvalidVolume.NotFound" if "--volume-ids" in request.argv else "InvalidNetworkInterfaceID.NotFound")
            stderr = f"An error occurred ({code}) when calling Describe"
        elif self.complete_cleanup and action.startswith("aws-expiry-read-terminal-"):
            region = action.removeprefix("aws-expiry-read-terminal-")
            trigger = (self.expiry_request.expires_at.value.strftime("%Y-%m-%dT%H:%M:%SZ")
                if self.expiry_request is not None else "2026-10-22T12:14:00Z")
            parameters = {"AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{region}"],
                "ExpiryTriggerUtc": [trigger], "RunId": [self.run_id],
                "DeploymentId": [self.deployment_id], "Region": [region]}
            stdout = json.dumps({"AutomationExecution": {"AutomationExecutionId": f"exec-{region}",
                "DocumentName": f"expiry-{region}", "DocumentVersion": "1",
                "AutomationExecutionStatus": "InProgress", "CurrentAction": "aws:sleep",
                "CurrentStepName": "waitUntilExpiry", "Parameters": parameters,
                "StepExecutionsTruncated": False, "StepExecutions": [{"StepName": "waitUntilExpiry",
                    "Action": "aws:sleep", "StepStatus": "InProgress", "Inputs": {"Timestamp": trigger}}]}})
        elif self.complete_cleanup and action.startswith("aws-expiry-confirm-cancel-"):
            region = action.removeprefix("aws-expiry-confirm-cancel-")
            trigger = (self.expiry_request.expires_at.value.strftime("%Y-%m-%dT%H:%M:%SZ")
                if self.expiry_request is not None else "2026-10-22T12:14:00Z")
            parameters = {"AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{region}"],
                "ExpiryTriggerUtc": [trigger], "RunId": [self.run_id],
                "DeploymentId": [self.deployment_id], "Region": [region]}
            stdout = json.dumps({"AutomationExecution": {"AutomationExecutionId": f"exec-{region}",
                "DocumentName": f"expiry-{region}", "DocumentVersion": "1", "Parameters": parameters,
                "StepExecutionsTruncated": False, "StepExecutions": [{"StepName": "waitUntilExpiry",
                    "Action": "aws:sleep", "StepStatus": "Cancelled", "Inputs": {"Timestamp": trigger}}],
                "AutomationExecutionStatus": "Cancelled"}})
        elif self.complete_cleanup and action.startswith(("aws-expiry-document-absence-", "aws-expiry-role-absence-")):
            exit_code = 1
            code = "InvalidDocument" if "document" in action else "NoSuchEntity"
            stderr = f"An error occurred ({code}) when calling Describe"
        if self.complete_cleanup and action.startswith("aws-describe-") and (
                self.destroyed or "--filters" in request.argv):
            return CommandResult(action_id=action, outcome="succeeded" if exit_code == 0 else "failed",
                started_at=NOW, finished_at=NOW, duration_seconds=0, exit_code=exit_code,
                stdout=stdout, stderr=stderr)
        if self.complete_cleanup and action.startswith(("aws-expiry-read-terminal-",
                "aws-expiry-confirm-cancel-", "aws-expiry-document-absence-", "aws-expiry-role-absence-")):
            return CommandResult(action_id=action, outcome="succeeded" if exit_code == 0 else "failed",
                started_at=NOW, finished_at=NOW, duration_seconds=0, exit_code=exit_code,
                stdout=stdout, stderr=stderr)
        if action == "aws-pair-apply":
            variables_path = next(Path(value.removeprefix("-var-file=")) for value in request.argv if value.startswith("-var-file="))
            self.pair_variables = json.loads(variables_path.read_text(encoding="utf-8"))
        if action.startswith("aws-safety-apply-"):
            state = next(value.removeprefix("-state=") for value in request.argv if value.startswith("-state="))
            Path(state).write_text("fake-state")
        if action.startswith("aws-safety-output-"):
            region = action.removeprefix("aws-safety-output-")
            stdout = json.dumps({key: {"value": value} for key, value in {
                "document_name": f"expiry-{region}", "document_version": "1",
                "document_hash": "a" * 64,
                "role_arn": f"arn:aws:iam::123456789012:role/expiry-{region}",
            }.items()})
        elif action == "aws-pair-output":
            stdout = json.dumps({"deployment": {"value": {"vms": {
                "vm_a": {"instance_id": "i-vm-a", "private_ipv4": self.private_a, "public_ipv4": self.public_a,
                    "region": self.region, "zone": self.zone, "zone_id": "use1-az2",
                    "image_id": self.image_id, "image_owner_id": "099720109477",
                    "architecture": "x86_64", "shape": "m7i.xlarge", "boot_volume_id": "vol-a",
                    "placement_group": None, "placement_group_strategy": None},
                "vm_b": {"instance_id": "i-vm-b", "private_ipv4": self.private_b, "public_ipv4": self.public_b,
                    "region": self.region, "zone": self.zone, "zone_id": "use1-az2",
                    "image_id": self.image_id, "image_owner_id": "099720109477",
                    "architecture": "x86_64", "shape": "m7i.xlarge", "boot_volume_id": "vol-b",
                    "placement_group": None, "placement_group_strategy": None}},
                "network": {}, "placement": {}}}})
        elif action.startswith("aws-get-caller-identity"):
            stdout = json.dumps({"Account": "123456789012"})
        elif action.startswith("aws-describe-instances"):
            instance_id = request.argv[request.argv.index("--instance-ids") + 1]
            role = "vm_a" if instance_id == "i-vm-a" else "vm_b"
            private_ip = self.private_a if role == "vm_a" else self.private_b
            public_ip = self.public_a if role == "vm_a" else self.public_b
            stdout = json.dumps({"Reservations": [{"Instances": [{"InstanceId": instance_id,
                "State": {"Name": "running"}, "Tags": [{"Key": "cnb_run_id", "Value": self.run_id},
                    {"Key": "cnb_deployment_id", "Value": self.deployment_id}, {"Key": "cnb_role", "Value": role}],
                "InstanceType": "m7i.xlarge", "ImageId": self.image_id,
                "PrivateIpAddress": private_ip, "PublicIpAddress": public_ip,
                "Placement": {"AvailabilityZone": self.zone, "GroupName": None},
                "NetworkInterfaces": [{"InterfaceType": "interface"}],
                "BlockDeviceMappings": [{"Ebs": {"VolumeId": "vol-a" if role == "vm_a" else "vol-b",
                    "DeleteOnTermination": True}}], "LaunchTime": "2026-10-22T11:50:00Z"}]}]})
        elif action.startswith("aws-describe-instance-topology"):
            stdout = json.dumps({"Instances": [{"ZoneId": "use1-az2"}]})
        elif action.startswith("aws-describe-images"):
            stdout = json.dumps({"Images": [{"ImageId": self.image_id, "OwnerId": "099720109477",
                "Architecture": "x86_64", "VirtualizationType": "hvm", "RootDeviceType": "ebs",
                "State": "available", "Name": "ubuntu-noble-24.04-amd64-server-20261001", "EnaSupport": True}]})
        elif action.startswith("aws-describe-volumes"):
            stdout = json.dumps({"Volumes": [{"VolumeId": "vol-a", "Size": 32, "VolumeType": "gp3"}]})
        elif action.startswith("aws-describe-instance-types"):
            stdout = json.dumps({"InstanceTypes": [{"InstanceType": "m7i.xlarge",
                "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
                "VCpuInfo": {"DefaultVCpus": 4}, "MemoryInfo": {"SizeInMiB": 16384}}]})
        elif action.startswith("aws-get-console-output"):
            instance_id = request.argv[request.argv.index("--instance-id") + 1]
            stdout = json.dumps({"InstanceId": instance_id, "Timestamp": "2026-10-22T11:51:00Z",
                "Output": "CNB_HOSTKEY_BOOT_ID=12345678-1234-4234-8234-123456789abc\nCNB_ED25519_HOST_FINGERPRINT=SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAA\n"})
        elif action.startswith("aws-host-keyscan-"):
            stdout = "fake-host ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n"
        elif action.startswith("aws-host-key-fingerprint-"):
            stdout = "256 SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAA fake-host (ED25519)\n"
        elif action.startswith("aws-expiry-start-"):
            region = action.removeprefix("aws-expiry-start-")
            stdout = json.dumps({"AutomationExecutionId": f"exec-{region}"})
        elif action.startswith("aws-expiry-confirm-"):
            region = action.removeprefix("aws-expiry-confirm-")
            trigger = (self.expiry_request.expires_at.value.strftime("%Y-%m-%dT%H:%M:%SZ")
                if self.expiry_request is not None else "2026-10-22T12:14:00Z")
            parameters = {"AutomationAssumeRole": [f"arn:aws:iam::123456789012:role/expiry-{region}"],
                "ExpiryTriggerUtc": [trigger], "RunId": [self.run_id],
                "DeploymentId": [self.deployment_id], "Region": [region]}
            stdout = json.dumps({"AutomationExecution": {"AutomationExecutionId": f"exec-{region}",
                "DocumentName": f"expiry-{region}", "DocumentVersion": "1",
                "AutomationExecutionStatus": "InProgress", "CurrentAction": "aws:sleep",
                "CurrentStepName": "waitUntilExpiry", "Parameters": parameters,
                "StepExecutionsTruncated": False, "StepExecutions": [{"StepName": "waitUntilExpiry",
                    "Action": "aws:sleep", "StepStatus": "InProgress",
                    "Inputs": {"Timestamp": trigger}}]}})
        result = CommandResult(action_id=action, outcome="succeeded" if exit_code == 0 else "failed", started_at=NOW,
            finished_at=NOW, duration_seconds=0, exit_code=exit_code, stdout=stdout, stderr=stderr)
        return result


def test_actual_aws_hooks_cleanup_after_partial_protection_failure_fake_only(tmp_path):
    """An owned safety output failure still leaves a trusted cleanup scope."""
    from tests.unit.test_aws_provider import make_deployment, make_request, make_settings
    from cloud_network_benchmark.lifecycle_adapters import RemoteStages, aws_hooks
    from cloud_network_benchmark.orchestration import LifecycleContext, _typed_outcome, execute_provider_workflows
    from cloud_network_benchmark.providers.aws import AwsProviderDriver

    class PartialSupportRunner(FakeAwsRunner):
        def run(self, request):
            if request.action_id.startswith("aws-safety-output-"):
                self.actions.append(request.action_id)
                self.requests.append(request)
                return CommandResult(action_id=request.action_id, outcome="failed", started_at=NOW,
                    finished_at=NOW, duration_seconds=0, exit_code=1, stdout="",
                    stderr="synthetic output failure after owned support apply")
            return super().run(request)

    deployment = make_deployment()
    clock, runner = FakeClock(), PartialSupportRunner()
    runner.complete_cleanup = True
    runner.run_id, runner.deployment_id = deployment.run_id, deployment.deployment_id
    driver = AwsProviderDriver(runner, make_settings(tmp_path, deployment), clock=clock.utc_now)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("claim, creation, and measurement must not run")

    stages = RemoteStages(prepare=forbidden, stabilize=forbidden, measure=forbidden,
        close=forbidden, retrieve=forbidden, claim=forbidden)
    hooks = aws_hooks(driver, deployment, make_request(driver, deployment), stages=stages)
    expected = {"account_id": "123456789012", "regions": ["eu-central-1"],
        "run_id": deployment.run_id, "deployment_id": deployment.deployment_id}
    # Before protection runs, the immutable hook inputs already bind the scope.
    assert hooks.aws_cleanup_identity() == expected

    result = execute_provider_workflows({"aws": hooks},
        context=LifecycleContext("offline-partial-protection", 100, 1300, 1200), clock=clock)
    provider = result.provider_results["aws"]
    cleanup = provider.values["cleanup"]
    assert provider.values["protect"].state == "failed"
    assert getattr(cleanup.cleanup_state, "value", cleanup.cleanup_state) == "succeeded"
    assert provider.cleanup_state == "succeeded"
    assert provider.primary_failure and "protect" in provider.primary_failure
    assert "aws-pair-apply" not in runner.actions
    assert not any(action.startswith(("f02r-", "aws-host-key")) for action in runner.actions)

    # The hook refuses an expected identity if the original request is foreign;
    # neither failed nor absent protection evidence can supply that identity.
    foreign_request = make_request(driver, deployment).model_copy(update={
        "target_selector": "account=999999999999;regions=eu-central-1;tags=cnb_run_id:foreign&cnb_deployment_id:foreign-deployment"})
    foreign_hooks = aws_hooks(driver, deployment, foreign_request, stages=stages)
    assert foreign_hooks.aws_cleanup_identity() is None
    assert not _typed_outcome("aws", "cleanup", cleanup,
        expected_cleanup_identity=foreign_hooks.aws_cleanup_identity(),
        cleanup_window=(NOW, NOW))[0]
    assert not _typed_outcome("aws", "cleanup", cleanup,
        expected_cleanup_identity=None, cleanup_window=(NOW, NOW))[0]


class FakePreparedAwsRunner(FakeAwsRunner):
    """The real F02/F09 adapters run over source-shaped fake command responses."""
    def __init__(self):
        super().__init__()
        from tests.fixtures.f02r.support import BootstrapRunner
        self.bootstrap_runner = BootstrapRunner()
        self.prepared = None
        self.remote_files = {"vm_a": {}, "vm_b": {}}
        self.uploads = {}
        self.current_elapsed = 0
        self.guest_request = None
        self.guest_outcome = None
        self.guest_exception = None
        self.partial_after_first_unit = False
        self.native_root = None
        self.workspace_roots = {}
        self.diagnostics_contexts = {}
        self.diagnostics_outcomes = {}
        self.inventory_roles = {}
        self.full_native = False

    def _now(self):
        clock = getattr(self, "clock", None)
        return clock.utc_now() if clock is not None else NOW

    def run_bounded_copy(self, request, destination, maximum_payload_bytes):
        """Model a charged SSH copy from one fake VM, including remote excess detection."""
        assert request.action_type == "ssh"
        assert request.action_id.startswith("f02r-retrieve-")
        assert request.argv[0] == "ssh" and request.argv[1] == "-T"
        assert type(maximum_payload_bytes) is int and maximum_payload_bytes >= 0
        role_by_host = {self.public_a: "vm_a", self.public_b: "vm_b"}
        role = role_by_host[request.argv[-2].rsplit("@", 1)[-1]]
        remote_argv = shlex.split(request.argv[-1])
        assert remote_argv[:2] == ["sh", "-c"] and len(remote_argv) == 3
        script = remote_argv[2]
        compressed = "gzip -n -c " in script
        if compressed:
            source_match = re.search(r"gzip -n -c (.*?) >", script)
            assert source_match is not None, script
            assert "CNB_ARCHIVE %s %s\\n" in script
            assert "CNB_IDENTITY" in script
            source_tokens = shlex.split(source_match.group(1))
        else:
            match = re.search(
                r"exec 3< (.*?) \|\| exit 1; dd bs=65536 count=(\d+) iflag=count_bytes status=none <&3 \|\| exit 1;",
                script,
            )
            assert match is not None, script
            assert int(match.group(2)) == maximum_payload_bytes
            assert "os.read(3, 1)" in script
            source_tokens = shlex.split(match.group(1))
        assert BOUNDED_COPY_EOF_MARKER in script
        assert len(source_tokens) == 1
        relative = PurePosixPath(source_tokens[0]).relative_to("/var/lib/cnb/work")
        root = self.workspace_roots[role]
        source = root / relative
        assert source.resolve().is_relative_to(root.resolve())
        assert source.is_file() and not source.is_symlink()
        self.actions.append(request.action_id)
        source_bytes = source.read_bytes()
        if compressed:
            archive = gzip.compress(source_bytes, mtime=0)
            if len(archive) <= maximum_payload_bytes:
                with Path(destination).open("xb") as local:
                    local.write(archive)
                within_cap = len(source_bytes) <= maximum_payload_bytes
                proof = f"CNB_ARCHIVE {len(archive)} {hashlib.sha256(archive).hexdigest()}\n"
            else:
                with Path(destination).open("xb") as local:
                    local.write(source_bytes[:maximum_payload_bytes])
                within_cap = len(source_bytes) <= maximum_payload_bytes
                proof = f"CNB_IDENTITY {len(source_bytes)} {hashlib.sha256(source_bytes).hexdigest()}\n"
        else:
            with Path(destination).open("xb") as local:
                local.write(source_bytes[:maximum_payload_bytes])
            within_cap = len(source_bytes) <= maximum_payload_bytes
            proof = ""
        return CommandResult(action_id=request.action_id,
            outcome="succeeded" if within_cap else "failed", started_at=self._now(),
            finished_at=self._now(), duration_seconds=0,
            exit_code=0 if within_cap else 1, stdout="",
            stderr=(proof + BOUNDED_COPY_EOF_MARKER + "\n") if within_cap
                else "remote source exceeds charged payload cap")

    def run(self, request):
        from tests.fixtures.f02r.support import nft_listing
        action = request.action_id
        if self.full_native and not hasattr(self, "native_base_time"):
            self.native_base_time = self._now()
        if action.startswith("f02r-ready-"):
            self.actions.append(action)
            name = action.removeprefix("f02r-ready-").rsplit("-", 1)[0]
            tool = name.removeprefix("service-").removeprefix("socket-").removeprefix("unit-config-").removeprefix("process-")
            if name.startswith("cloud-init"):
                assert shlex.split(request.argv[-1]) == ["cloud-init", "status", "--wait", "--format", "json"]
                from tests.fixtures.f02r.support import cloud_init_status_output
                stdout = cloud_init_status_output()
            elif name == "private-icmp":
                stdout = f"64 bytes from {self.private_b}"
            elif name in {"private-tcp", "ssh-vm-a", "ssh-vm-b"}:
                stdout = ""
            elif name.startswith("service-"):
                port, pid = (11111, 20) if tool == "sockperf" else (5201, 21)
                args = f"server -i {self.private_b} -p {port}" if tool == "sockperf" else f"-s -B {self.private_b} -p 5201 --json-stream --forceflush"
                stdout = (f"LoadState=loaded\nActiveState=active\nMainPID={pid}\n"
                    f"ExecStart={{ path=/var/lib/cnb/install/bin/{tool}; argv[]=/var/lib/cnb/install/bin/{tool} {args}; }}\n"
                    "StandardOutput=append\nStandardError=append\nRestart=no\n")
                if self.full_native and tool == "iperf3":
                    stdout += "Environment=CNB_ACQUISITION_ID=f02r-vm_b-listener-iperf3\n"
            elif name.startswith("unit-config-"):
                stdout = f"[Service]\nStandardOutput=append:/var/lib/cnb/work/server-logs/{'sockperf.log' if tool == 'sockperf' else 'iperf3-server.jsonl'}\nStandardError=append:/var/lib/cnb/work/server-logs/{'sockperf.err' if tool == 'sockperf' else 'iperf3-server.err'}\n"
                if self.full_native and tool == "iperf3":
                    stdout += "Environment=CNB_ACQUISITION_ID=f02r-vm_b-listener-iperf3\n"
            elif name.startswith("process-"):
                if self.full_native:
                    from tests.integration.test_acquisition_producer import _build
                    from cloud_network_benchmark.contracts.common import VmRole
                    binary_hash = _build(tool, VmRole.VM_B, f"f02r-vm_b-{tool}-build").binary_sha256
                else:
                    binary_hash = "c" * 64
                stdout = f"/var/lib/cnb/install/bin/{tool}\n{binary_hash} /proc/{20 if tool == 'sockperf' else 21}/exe"
            elif name == "socket-sockperf":
                stdout = f'UNCONN 0 0 {self.private_b}:11111 0.0.0.0:* users:(("sockperf",pid=20,fd=3))'
            elif name == "socket-iperf3":
                stdout = f'LISTEN 0 4096 {self.private_b}:5201 0.0.0.0:* users:(("iperf3",pid=21,fd=3))'
            elif name == "guest-acl":
                stdout = nft_listing(self.deployment_id).replace("10.0.0.1", self.private_a).replace("10.0.0.2", self.private_b)
            else:
                stdout = "authenticated"
            if name.startswith("service-"):
                requested = request.argv[-1].split("--property=",1)[1].split(",") if "--property=" in request.argv[-1] else []
                stdout = "\n".join(line for line in stdout.splitlines() if line.split("=",1)[0] in requested or line == "[Service]")
            return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=0, stdout=stdout, stderr="")
        if action.startswith("f02r-") and not action.startswith(("f02r-retrieve-observe-", "f02r-retrieve-")):
            self.actions.append(action)
            if action.endswith("-cloud-init"):
                assert shlex.split(request.argv[-1]) == ["cloud-init", "status", "--wait", "--format", "json"]
            if self.full_native and action == "f02r-vm_b-listener-config-iperf3":
                value = self.bootstrap_runner.run(request)
                stdout = value.stdout + "Environment=CNB_ACQUISITION_ID=f02r-vm_b-listener-iperf3\n"
                return value.model_copy(update={"stdout": stdout})
            if self.full_native and action == "f02r-vm_b-listener-verify-iperf3":
                stdout = ("LoadState=loaded\nActiveState=active\nMainPID=21\n"
                    f"ExecStart={{ path=/var/lib/cnb/install/bin/iperf3; argv[]=/var/lib/cnb/install/bin/iperf3 -s -B {self.private_b} -p 5201 --json-stream --forceflush; }}\n"
                    "StandardOutput=append\nStandardError=append\nRestart=no\n"
                    "Environment=CNB_ACQUISITION_ID=f02r-vm_b-listener-iperf3")
                return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                    finished_at=self._now(), duration_seconds=0, exit_code=0, stdout=stdout, stderr="")
            if self.full_native and action in {"f02r-vm_b-listener-process-sockperf",
                    "f02r-vm_b-listener-process-iperf3"}:
                tool = action.rsplit("-", 1)[-1]
                from tests.integration.test_acquisition_producer import _build
                from cloud_network_benchmark.contracts.common import VmRole
                observed = _build(tool, VmRole.VM_B, f"f02r-vm_b-{tool}-build")
                stdout = f"/var/lib/cnb/install/bin/{tool}\n{observed.binary_sha256} /proc/{20 if tool == 'sockperf' else 21}/exe"
                return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                    finished_at=self._now(), duration_seconds=0, exit_code=0, stdout=stdout, stderr="")
            match = re.fullmatch(r"f02r-(vm_[ab])-(sockperf|iperf3)-(\d+)", action)
            if self.full_native and match:
                role, tool, index_text = match.groups()
                index = int(index_text)
                from tests.integration.test_acquisition_producer import _build
                from cloud_network_benchmark.contracts.common import VmRole
                observed = _build(tool, VmRole(role), f"f02r-{role}-{tool}-build")
                binary_version = ("sockperf, version 3.10\nLinux synthetic-host 6.8.0\nCompiler: gcc 13.2.0"
                    if tool == "sockperf" else observed.binary_version)
                archive_path = f"/var/lib/cnb/work/{tool}.tar.gz"
                binary_path = f"/var/lib/cnb/install/bin/{tool}"
                build_configuration = (f"CC=${{CC:-cc}}; compiler={observed.compiler_version}; "
                    "./configure --prefix=/var/lib/cnb/install; make -j2")
                identity = "\n".join(("CNB_BUILD_V1", f"tool={tool}",
                    f"source_reference={observed.source_reference}", f"source_sha256={observed.source_sha256}",
                    f"upstream_commit={observed.upstream_commit}", f"patch_path={observed.patch_path}",
                    f"patch_sha256={observed.patch_sha256}",
                    "compiler_version_b64=" + base64.b64encode(observed.compiler_version.encode()).decode(),
                    "build_configuration_b64=" + base64.b64encode(build_configuration.encode()).decode(),
                    f"binary_path={binary_path}",
                    "binary_version_b64=" + base64.b64encode(binary_version.encode()).decode(),
                    f"binary_sha256={observed.binary_sha256}", "observation_capability=CNB_ACQ_V1",
                    f"observation_semantics={observed.observation_semantics}",
                    f"capabilities={','.join(observed.capabilities)}", ""))
                if index == 2:
                    stdout = f"{observed.source_sha256} {archive_path}"
                elif index == 5:
                    stdout = observed.compiler_version
                elif index == 6:
                    stdout = binary_version
                elif index == 7:
                    stdout = f"{observed.binary_sha256} {binary_path}"
                elif any("CNB_BUILD_V1" in token for token in request.argv):
                    stdout = identity
                elif any("printf CNB_ACQ_V1" in token for token in request.argv):
                    stdout = "CNB_ACQ_V1"
                elif index >= 8:
                    if tool == "sockperf":
                        stdout = ("Usage: sockperf [options]\nserver under-load -i -p -m --mps "
                            "--reply-every --full-rtt --no-rdtsc --full-log -t" if index == 8 else
                            "Usage: sockperf server -i -p" if index == 9 else
                            "Usage: sockperf under-load -i -p -m --mps --reply-every --full-rtt --no-rdtsc --full-log -t")
                    else:
                        stdout = "Usage: iperf3 [options]\n-s -c -B -p -P -t -O -i -l -C cubic -Z -J --get-server-output --json-stream --forceflush"
                else:
                    stdout = "ok"
                return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                    finished_at=self._now(), duration_seconds=0, exit_code=0, stdout=stdout, stderr="")
            value = self.bootstrap_runner.run(request)
            stdout = value.stdout.replace("10.0.0.1", self.private_a).replace("10.0.0.2", self.private_b)
            if action.endswith("acl-inspect"):
                stdout = stdout.replace("chain cnb_campaign_aws_deployment", f"chain {request.argv[-1].split()[-1]}")
            value = value.model_copy(update={"stdout": stdout})
            return value
        if action.startswith("f09-runtime-"):
            self.actions.append(action)
            if request.action_type == "scp":
                return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                    finished_at=self._now(), duration_seconds=0, exit_code=0, stdout="", stderr="")
            if "runtime-verify" in action:
                return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                    finished_at=self._now(), duration_seconds=0, exit_code=0,
                    stdout=json.dumps({"python":"3.11.0","pydantic":"2.10.0","yaml":"6.0.2"}), stderr="")
            return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=0, stdout="", stderr="")
        if action.startswith("f09-guest-request-"):
            self.actions.append(action)
            local_source = next(Path(value) for value in request.argv
                if value.endswith("request.json") and Path(value).is_file())
            self.guest_request = local_source.read_text(encoding="utf-8")
            return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=0, stdout="", stderr="")
        if action.startswith("f09-guest-run-"):
            self.actions.append(action)
            from cloud_network_benchmark.lifecycle_guest import GuestRequest, execute_request
            from tests.f03_support import FakeClock as GuestClock, FakeProcesses
            from tests.integration.test_acquisition_producer import _fixture_processes
            class NativeFixtureProcesses(FakeProcesses):
                """Run the actual F03 driver while returning captured F08 grammar bytes."""
                def start(self, request, *, stdout_path, stderr_path):
                    if interrupt_unit and interrupt_unit in request.action_id:
                        raise KeyboardInterrupt("synthetic controller cancellation after a completed unit")
                    handle = super().start(request, stdout_path=stdout_path, stderr_path=stderr_path)
                    executable = Path(request.argv[0]).name
                    fixture_root = ROOT / "tests/fixtures/f08/native"
                    if executable == "sockperf":
                        native = Path(request.argv[request.argv.index("--full-log") + 1])
                        native.write_bytes((fixture_root / "sockperf.csv").read_bytes())
                    elif executable == "iperf3":
                        stdout_path.write_bytes((fixture_root / "iperf3.json").read_bytes())
                    return handle
            guest_clock = GuestClock()
            native_base_time = getattr(self, "native_base_time", self._now())
            self.native_base_time = native_base_time
            guest_clock.utc_adjustment = native_base_time - guest_clock.origin
            guest_request = GuestRequest.model_validate_json(self.guest_request).model_copy(update={
                "output_root": self.native_root,
                "package_root": ROOT / "src/cloud_network_benchmark"})
            original_units = list(guest_request.observation.measurement_units)
            interrupt_unit = (original_units[1].unit_id
                if self.partial_after_first_unit and len(original_units) > 1 else None)
            self.native_root.mkdir(parents=True, exist_ok=True)
            try:
                if self.full_native:
                    processes = _fixture_processes(guest_clock)
                    original_start = processes.start
                    def source_observed_start(native_request, *, stdout_path, stderr_path):
                        if interrupt_unit and interrupt_unit in native_request.action_id:
                            raise KeyboardInterrupt("synthetic controller cancellation after a completed unit")
                        handle = original_start(native_request, stdout_path=stdout_path, stderr_path=stderr_path)
                        executable = Path(native_request.argv[0]).name
                        if executable == "sockperf":
                            duration = int(native_request.argv[native_request.argv.index("-t") + 1])
                            base_ns = int(handle.started_monotonic * 1_000_000_000)
                            timer_start_ns = base_ns + 1_100_000_000
                            late_tail = .1 if getattr(self, "late_tail", False) else 0.0
                            termination_ns = timer_start_ns + int((duration + late_tail) * 1_000_000_000)
                            # The pinned client starts its -t timer after
                            # Starting test / receiver readiness, not at process spawn.
                            # The positive case models observed delayed signal delivery;
                            # the punctual case preserves the honest short-tail failure.
                            handle.finishes += 1.1 + late_tail
                            rows = []
                            for line in stderr_path.read_text(encoding="utf-8").splitlines():
                                if not line.startswith("CNB_ACQ_V1 "):
                                    continue
                                record = json.loads(line[len("CNB_ACQ_V1 "):])
                                if record.get("record_kind") == "clock_anchor":
                                    realtime_ns = int((native_base_time.timestamp() + base_ns / 1_000_000_000 - 1000)
                                        * 1_000_000_000)
                                    record.update(mono_before_ns=base_ns, realtime_ns=realtime_ns,
                                        mono_after_ns=base_ns + 1000)
                                elif record.get("record_kind") == "probe_window":
                                    record.update(sender_enabled_ns=base_ns + 1_000_000_000,
                                        receiver_enabled_ns=timer_start_ns,
                                        termination_ns=termination_ns,
                                        native_filter_start_ns=timer_start_ns + 400_000_000,
                                        native_filter_end_ns=termination_ns - 50_000_000)
                                if record["record_kind"] == "receiver_interval" and record["omitted"]:
                                    record["interval_end_us"] = base_ns // 1000 + 4_000_000
                                rows.append("CNB_ACQ_V1 " + json.dumps(record, separators=(",", ":")))
                            stderr_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
                            csv_path = Path(native_request.argv[native_request.argv.index("--full-log") + 1])
                            sample_start = handle.started_monotonic + 1.5
                            sample_end = handle.started_monotonic + 1.1 + duration + late_tail - .05 - .00001
                            csv_path.write_text("sockperf: test output\n------------------------------\n"
                                "packet, txTime(sec), rxTime(sec), rtt(usec)\n"
                                f"0, {sample_start:.6f}, {sample_start + .000001:.6f}, 1.000\n"
                                f"1, {sample_end:.6f}, {sample_end + .000001:.6f}, 1.000\n"
                                "------------------------------\n"
                                f"[Total Run] RunTime={duration + late_tail:.3f} sec; Warm up time=5000 msec; SentMessages={int((duration + late_tail) * 1000)}; ReceivedMessages=2\n"
                                f"[Valid Duration] RunTime={duration + late_tail - .45:.3f} sec; SentMessages={int((duration + late_tail - .45) * 1000)}; ReceivedMessages=2\n",
                                encoding="utf-8")
                            if getattr(self, "native_fault", None) == "invalid_native":
                                csv_path.write_text("this is not a Sockperf CSV\n", encoding="utf-8")
                        elif executable == "iperf3":
                            duration = int(native_request.argv[native_request.argv.index("-t") + 1])
                            streams = int(native_request.argv[native_request.argv.index("-P") + 1])
                            cookie = native_request.action_id
                            settings = {"protocol": "TCP", "num_streams": streams, "omit": 5,
                                "duration": duration, "interval": 1, "blksize": 131072, "reverse": False}
                            connected = [{"socket": 17 + i, "local_host": guest_request.b_private_ipv4,
                                "local_port": 5201, "remote_host": self.private_a, "remote_port": 50100 + i}
                                for i in range(streams)]
                            rows = []
                            for i in range(streams):
                                rows.extend([{"socket": 17 + i, "start": 0, "end": 4, "seconds": 4,
                                    "bytes": 250, "omitted": True, "sender": False},
                                    {"socket": 17 + i, "start": 0, "end": duration, "seconds": duration,
                                    "bytes": 125000000 // streams, "omitted": False, "sender": False}])
                            receiver = {"start": {"cookie": cookie, "test_start": settings, "connected": connected},
                                "intervals": [{"streams": [row for row in rows if row["omitted"]]},
                                    {"streams": [row for row in rows if not row["omitted"]]}],
                                "end": {"sum_received": {"bytes": 125000000, "seconds": duration}}}
                            client = {"start": {"cookie": cookie, "test_start": settings},
                                "server_output_json": receiver,
                                "end": {"sum_received": {"bytes": 125000000, "seconds": duration}}}
                            stdout_path.write_text(json.dumps(client), encoding="utf-8")
                        return handle
                    processes.start = source_observed_start
                else:
                    processes = NativeFixtureProcesses(guest_clock)
                outcome = execute_request(guest_request, processes=processes, clock=guest_clock)
            except Exception as exc:
                self.guest_exception = f"{type(exc).__name__}: {exc}"
                raise
            self.guest_outcome = outcome.model_dump_json()
            if self.full_native:
                self._write_source_observed_receiver_logs(outcome)
            invocation = action.removeprefix("f09-guest-run-")
            record = {"deployment_id": self.deployment_id, "invocation_id": invocation,
                "pid": 25001, "process_group": 25001, "session_id": 25001,
                "boot_id": "synthetic-boot", "start_ticks": 12345}
            return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=0,
                stdout=json.dumps(record), stderr="")
        if action.startswith("f09-guest-status-"):
            self.actions.append(action)
            return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=0,
                stdout="exited 0\n", stderr="")
        if action.startswith("f09-guest-cancel-"):
            self.actions.append(action)
            assert "b64decode" in request.argv[-1]
            return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=0,
                stdout=("process_group_stopped\n" if getattr(self, "cancel_verified", True)
                    else "cancellation_unverified\n"), stderr="")
        if action.startswith("f09-guest-outcome-"):
            self.actions.append(action)
            if self.guest_outcome is not None:
                Path(request.argv[-1]).write_text(self.guest_outcome, encoding="utf-8")
            return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=0, stdout="", stderr="")
        if action.startswith("f09-diagnostics-context-"):
            self.actions.append(action)
            source = next(Path(value) for value in request.argv
                if value.endswith("context.json") and Path(value).is_file())
            invocation = action.removeprefix("f09-diagnostics-context-")
            self.diagnostics_contexts[invocation] = json.loads(source.read_text(encoding="utf-8"))
            return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=0, stdout="", stderr="")
        if action.startswith("f09-diagnostics-start-"):
            self.actions.append(action)
            invocation = action.removeprefix("f09-diagnostics-start-")
            context = self.diagnostics_contexts[invocation]
            role, root = context["vm_role"], self.workspace_roots[context["vm_role"]]
            if role == "vm_b":
                logs = root / "server-logs"
                logs.mkdir(parents=True, exist_ok=True)
                (logs / "sockperf.log").write_text("Sockperf listener captured by offline source fixture\n", encoding="utf-8")
                (logs / "iperf3-server.jsonl").write_text(json.dumps({"event":"server_listening","data":{}})+"\n", encoding="utf-8")
                (logs / "iperf3-server.err").write_text("No server stderr bytes in offline fixture.\n", encoding="utf-8")
            from cloud_network_benchmark.contracts.measurements import VmMetadata, DiagnosticSample, ClockMapping
            metadata_path = root / "metadata" / f"{role}.json"
            metadata_path.parent.mkdir(parents=True, exist_ok=True)
            metadata_seed = dict(context["metadata_seed"])
            supplied_builds = metadata_seed.get("source_builds", {}).get("value", {})
            metadata_seed["tool_versions"] = {"value": {tool: {
                "version": {"value": build["binary_version"]},
                "binary_sha256": {"value": build["binary_sha256"]}}
                for tool, build in supplied_builds.items()}}
            metadata_seed["source_builds"] = {"value": {tool: {
                "supplied": build,
                "current_binary_sha256": {"value": build["binary_sha256"]},
                "matches_bootstrap_binary": {"value": True},
                "matches_bootstrap_version": {"value": True}}
                for tool, build in supplied_builds.items()}}
            metadata_path.write_text(VmMetadata.model_validate(metadata_seed).model_dump_json()+"\n", encoding="utf-8")
            diag_path = root / "diagnostics" / f"{role}.jsonl"
            diag_path.parent.mkdir(parents=True, exist_ok=True)
            sample = DiagnosticSample(schema_version=2, deployment_id=context["deployment_id"], vm_role=role,
                sampled_at=self._now(), monotonic_seconds=1, interval_seconds=1,
                cpu_total_percent={"value":5}, cpu_max_core_percent={"value":10}, cpu_steal_percent={"value":0},
                tcp_retransmissions={"value":0}, interface_rx_drops={"value":0}, interface_tx_drops={"value":0},
                interface_rx_errors={"value":0}, interface_tx_errors={"value":0}, rx_bytes={"value":1000}, tx_bytes={"value":1000})
            diag_path.write_text(sample.model_dump_json()+"\n", encoding="utf-8")
            mapping = ClockMapping(vm_role=role, monotonic_seconds=(1000 + (self._now() - self.native_base_time).total_seconds()) if self.full_native else 1, utc_timestamp=self._now(),
                estimated_error_ms={"value":1}, synchronization_source={"value":"synthetic chrony fixture"})
            (root / "diagnostics" / f"{role}-clock.jsonl").write_text(mapping.model_dump_json()+"\n", encoding="utf-8")
            output_root = context["output_root"]
            self.diagnostics_outcomes[invocation] = {"deployment_id":context["deployment_id"],"vm_role":role,
                "state":"interrupted","closed_paths":[f"{output_root}/metadata/{role}.json",
                    f"{output_root}/diagnostics/{role}.jsonl",f"{output_root}/diagnostics/{role}-clock.jsonl"]}
            stdout = json.dumps({"pid":501,"process_group":501,
                "boot_id":"12345678-1234-4234-8234-123456789abc","start_ticks":1234})
            return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=0, stdout=stdout, stderr="")
        if action.startswith("f09-diagnostics-stop-"):
            self.actions.append(action)
            closed_at = self._now() + timedelta(seconds=getattr(self, "protocol_elapsed", 60) + 300)
            return CommandResult(action_id=action,outcome="succeeded",started_at=closed_at,finished_at=closed_at,
                duration_seconds=0,exit_code=0,stdout=json.dumps({"state":"stopped","closed_at_utc":closed_at.isoformat()}),stderr="")
        if action.startswith("f09-diagnostics-outcome-"):
            self.actions.append(action)
            invocation = action.removeprefix("f09-diagnostics-outcome-")
            return CommandResult(action_id=action,outcome="succeeded",started_at=self._now(),finished_at=self._now(),
                duration_seconds=0,exit_code=0,stdout=json.dumps(self.diagnostics_outcomes[invocation]),stderr="")
        if action.startswith("f09-listener-exit-"):
            self.actions.append(action)
            stamp = (self._now() + timedelta(seconds=getattr(self, "protocol_elapsed", 60) + 300)).strftime("%a %Y-%m-%d %H:%M:%S UTC")
            stdout = f"LoadState=loaded\nActiveState=inactive\nMainPID=0\nInactiveEnterTimestamp={stamp}\n"
            return CommandResult(action_id=action,outcome="succeeded",started_at=self._now(),finished_at=self._now(),
                duration_seconds=0,exit_code=0,stdout=stdout,stderr="")
        if action.startswith("f09-inventory-"):
            self.actions.append(action)
            role = "vm_a" if action.endswith("vm_a") else "vm_b"
            root = self.workspace_roots[role]
            rows=[]
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    data=path.read_bytes(); rows.append({"path":path.relative_to(root).as_posix(),
                        "size_bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()})
                    self.inventory_roles[path.relative_to(root).as_posix()] = role
            return CommandResult(action_id=action,outcome="succeeded",started_at=self._now(),finished_at=self._now(),
                duration_seconds=0,exit_code=0,stdout=json.dumps({"files":rows},sort_keys=True,separators=(",",":")),stderr="")
        if action.startswith("f02r-retrieve-observe-"):
            self.actions.append(action)
            match = re.search(r"\[ -f (.+?) \] &&", request.argv[-1])
            assert match is not None, request.argv[-1]
            source = __import__("shlex").split(match.group(1))[0]
            from pathlib import PurePosixPath
            relative = PurePosixPath(source).relative_to("/var/lib/cnb/work").as_posix()
            artifact_id = action.removeprefix("f02r-retrieve-observe-")
            role = "vm_b" if artifact_id.startswith("vm_b_") or artifact_id in {
                "sockperf_server_log", "iperf3_server_log", "iperf3_server_error"} else "vm_a"
            local = self.workspace_roots[role] / relative
            data = local.read_bytes()
            return CommandResult(action_id=action,outcome="succeeded",started_at=self._now(),finished_at=self._now(),
                duration_seconds=0,exit_code=0,stdout=f"{len(data)} {hashlib.sha256(data).hexdigest()}",stderr="")
        if action.startswith("f02r-retrieve-") and request.action_type == "scp":
            self.actions.append(action)
            remote = next(value for value in request.argv if ":/var/lib/cnb/work/" in value)
            from pathlib import PurePosixPath
            role = "vm_a" if f"{self.public_a}:" in remote else "vm_b"
            local = self.workspace_roots[role] / PurePosixPath(remote.split(":",1)[1]).relative_to("/var/lib/cnb/work")
            Path(request.argv[-1]).write_bytes(local.read_bytes())
            return CommandResult(action_id=action,outcome="succeeded",started_at=self._now(),finished_at=self._now(),
                duration_seconds=0,exit_code=0,stdout="",stderr="")
        if action.startswith("f09-control-clock-"):
            self.actions.append(action)
            timestamp = (self._now() + timedelta(seconds=self.current_elapsed)).isoformat(timespec="microseconds").replace("+00:00", "Z")
            return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=0, stdout=timestamp, stderr="")
        return super().run(request)

    def _write_source_observed_receiver_logs(self, outcome):
        root = self.workspace_roots["vm_b"] / "server-logs"
        root.mkdir(parents=True, exist_ok=True)
        event_lines, source_lines = [], []
        for command in outcome.commands:
            request = command.get("request", {})
            argv = request.get("argv", [])
            if not argv or Path(argv[0]).name != "iperf3":
                continue
            duration = int(argv[argv.index("-t") + 1])
            streams = int(argv[argv.index("-P") + 1])
            cookie = command["result"]["action_id"]
            settings = {"protocol": "TCP", "num_streams": streams, "omit": 5,
                "duration": duration, "interval": 1, "blksize": 131072, "reverse": False}
            command_started_at = datetime.fromisoformat(command["started_at"]["value"].replace("Z", "+00:00"))
            start_mono = 1000 + (command_started_at - self.native_base_time).total_seconds()
            start_us = int(start_mono * 1_000_000)
            connected = [{"socket": 17 + i, "local_host": self.private_b, "local_port": 5201,
                "remote_host": self.private_a, "remote_port": 50100 + i} for i in range(streams)]
            native_intervals = []
            for i in range(streams):
                native_intervals.extend([
                    {"socket": 17 + i, "start": 0, "end": 5, "seconds": 5, "bytes": 250,
                        "omitted": True, "sender": False},
                    {"socket": 17 + i, "start": 0, "end": duration, "seconds": duration,
                        "bytes": 125000000 // streams, "omitted": False, "sender": False}])
            session_start = command_started_at
            events = [{"event": "start", "data": {"cookie": cookie, "test_start": settings,
                "connected": connected, "timestamp": {"timesecs": session_start.timestamp()}}},
                {"event": "interval", "data": {"streams": [row for row in native_intervals if row["omitted"]]}},
                {"event": "interval", "data": {"streams": [row for row in native_intervals if not row["omitted"]]}},
                {"event": "end", "data": {"sum_received": {"bytes": 125000000, "seconds": duration}}}]
            event_lines.extend(json.dumps(event, separators=(",", ":")) for event in events)
            common = {"format": 1, "tool": "iperf3", "semantics_id": "iperf-3.17.1-stats-v1",
                "invocation_id": "f02r-vm_b-listener-iperf3", "pid": 51,
                "boot_id": "12345678-1234-4234-8234-123456789def", "clock": "CLOCK_MONOTONIC", "cookie": cookie}
            anchor = {**common, "record_kind": "clock_anchor", "mono_before_ns": 1_000_000_000_000,
                "realtime_ns": int(self.native_base_time.timestamp() * 1_000_000_000), "mono_after_ns": 1_000_000_001_000}
            source_lines.append("CNB_ACQ_V1 " + json.dumps(anchor, separators=(",", ":")))
            source_lines.append("CNB_ACQ_V1 " + json.dumps({**common, "record_kind": "session_settings",
                "protocol": "TCP", "num_streams": streams, "omit": 5, "duration": duration,
                "interval_us": 1_000_000, "block_size": 131072, "reverse": False}, separators=(",", ":")))
            origins = []
            for i in range(streams):
                stream = str(17 + i)
                initial, post = start_us, start_us + 5_000_000
                origins.append((i, stream, initial, post))
                source_lines.append("CNB_ACQ_V1 " + json.dumps({**common, "record_kind": "stats_origin",
                    "stream_id": stream, "phase": "initial", "origin_us": initial,
                    "start_time_fixed_us": initial}, separators=(",", ":")))
                source_lines.append("CNB_ACQ_V1 " + json.dumps({**common, "record_kind": "stats_origin",
                    "stream_id": stream, "phase": "post_omit", "origin_us": post,
                    "start_time_fixed_us": initial}, separators=(",", ":")))
            # iperf emits each interval event with all streams, so the source
            # records must preserve that native order rather than interleave phases.
            for omitted in (True, False):
                for i, stream, initial, post in origins:
                    start, end = ((initial, initial + 4_000_000) if omitted else
                        (post, post + duration * 1_000_000))
                    count = 250 if omitted else 125000000 // streams
                    source_lines.append("CNB_ACQ_V1 " + json.dumps({**common, "record_kind": "receiver_interval",
                        "stream_id": stream, "role": "receiver", "protocol": "TCP",
                        "local_host": self.private_b, "local_port": "5201",
                        "remote_host": self.private_a, "remote_port": str(50100 + i),
                        "interval_start_us": start, "interval_end_us": end, "bytes": count,
                        "omitted": omitted}, separators=(",", ":")))
        (root / "iperf3-server.jsonl").write_text("\n".join(event_lines) + "\n", encoding="utf-8")
        (root / "iperf3-server.err").write_text("\n".join(source_lines) + "\n", encoding="utf-8")


def _cost_source(path: Path, run_id: str, cost_input_id: str, *, region: str = "eu-central-1") -> None:
    payload = json.loads((ROOT / "tests/fixtures/f11/cost-inputs.json").read_text())
    payload.update(cost_input_id=cost_input_id, prices_checked_on="2026-10-22",
        acquired_on="2026-10-22", source_sha256="a" * 64,
        funding={"primary": "250", "replacements": "0", "tax": "0", "uncertainty": "0"},
        refresh_required_before_paid_execution=False)
    components = {}
    for name in ("compute", "disks", "addresses", "traffic_export", "tax", "uncertainty"):
        components[name] = {"amount_usd": "0.1", "quantity": "1", "unit": "unit",
            "inclusion_rule": "synthetic test source", "funding_bucket": "primary"}
    components["traffic_export"].update(quantity="1.1", unit="GB-egress")
    components["expiry_cleanup_support"] = {"amount_usd": "0.0139", "quantity": "1",
        "unit": "region-session", "inclusion_rule": "synthetic test source", "funding_bucket": "primary"}
    payload["provider_run_envelopes"] = {"aws": {"envelope_id": "fixture-aws", "provider": "aws",
        "run_id": run_id, "priced_on": "2026-10-22", "source_kind": "provider-price-input",
        "regions": [region], "unit_basis": "one-two-vm-provider-run", "components": components,
        "result_transfer": {"payload_limit_bytes": 1_000_000_000,
            "protocol_overhead_allowance_bytes": 100_000_000,
            "protocol_overhead_priced_usd": "0.01"}}}
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


def _runtime(tmp_path, repository_root, cost_path, initialized_parent, cost_digest, *, full_native=False,
        region="eu-central-1"):
    aws_fixture = repository_root / "tests/fixtures/aws/cost-inputs/aws-ssm-automation-public-2026-10-22.json"
    fixture_hash = hashlib.sha256(aws_fixture.read_bytes()).hexdigest()
    refs = {}
    for gate in ("f10_offline", "paid_authorization", "quota_review"):
        evidence_source = tmp_path / f"{gate}.md"
        evidence_source.write_text(f"synthetic test evidence for {gate}\n", encoding="utf-8")
        evidence = {"evidence_id": f"fixture-{gate}", "source_path": evidence_source.name,
            "source_sha256": hashlib.sha256(evidence_source.read_bytes()).hexdigest()}
        evidence_path = tmp_path / f"{gate}.json"
        evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
        refs[gate] = evidence_path
    key = tmp_path / "test.pub"
    key.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA test\n")
    identity = tmp_path / "fake-private-key"
    identity.write_text("synthetic private identity for fake runner only\n")
    identity.chmod(0o600)
    from cloud_network_benchmark.admission import WorkflowAllowance
    from cloud_network_benchmark.access import TimeoutPolicy
    from cloud_network_benchmark.bootstrap import BootstrapConfig, SourceBuild
    from cloud_network_benchmark.contracts.common import VmRole
    from cloud_network_benchmark.readiness import ReadinessConfig
    from tests.integration.test_acquisition_producer import _build
    sockperf_build = _build("sockperf", VmRole.VM_A, "f02r-vm_a-sockperf-build")
    iperf3_build = _build("iperf3", VmRole.VM_A, "f02r-vm_a-iperf3-build")
    if full_native:
        source_builds = [SourceBuild(tool=build.tool, source_url=f"https://example.invalid/{build.tool}.tar.gz",
            source_reference=build.source_reference, archive_name=f"{build.tool}.tar.gz",
            source_sha256=build.source_sha256, upstream_commit=build.upstream_commit,
            observation_patch_path=build.patch_path, observation_patch_sha256=build.patch_sha256)
            for build in (sockperf_build, iperf3_build)]
    else:
        source_builds = [SourceBuild(tool="sockperf", source_url="https://example.invalid/sockperf.tar.gz",
            source_reference="sockperf-src", archive_name="sockperf.tar.gz", source_sha256="a" * 64),
            SourceBuild(tool="iperf3", source_url="https://example.invalid/iperf3.tar.gz",
            source_reference="iperf3-src", archive_name="iperf3.tar.gz", source_sha256="b" * 64)]
    bootstrap = BootstrapConfig(sources=source_builds,
        remote_root="/var/lib/cnb", workspace="/var/lib/cnb/work",
        install_prefix="/var/lib/cnb/install")
    access = {"timeouts": TimeoutPolicy(ssh_seconds=5, command_seconds=10,
            cloud_init_seconds=10, private_path_seconds=5, server_seconds=5, transfer_seconds=10),
        "readiness": ReadinessConfig(poll_interval_seconds=.01, attempt_ceiling=1),
        "bootstrap": bootstrap, "guest_remote_root": "/var/lib/cnb/runtime",
        "diagnostic_interfaces": {"aws": {"vm_a":"ens5", "vm_b":"ens5"}}}
    return {"initialized_campaign_manifest": initialized_parent,
        "ledger": {"path": tmp_path / "ledger.json", "scope_id": "test-aws", "initialize_if_missing": True},
        "allowance": WorkflowAllowance(10, 30, 30, 60, 80, 5, 10, 10,
            "synthetic-test-policy", {"aws": 360}), "copy_retry_seconds": 1,
        "approval_refs": refs,
        "approval_evidence": {gate: json.loads(path.read_text()) for gate, path in refs.items()},
        "access": access,
        "providers": {"aws": {"options": {"account_id": "123456789012", "controller_cidr": "203.0.113.4/32",
            "ami_ids": {region: "ami-0123456789abcdef0"}, "public_key_path": key,
            "authentication_reference": str(identity)},
            "bootstrap_template": repository_root / "terraform/aws/pair/main.tf",
            "terraform_directory": repository_root / "terraform/aws",
            "sources": {"expiry_cost_path": aws_fixture, "primary_review_path": None}}}}


def _roundtrip_f09_archive_capsule(*, tmp_path, repository_root, parent_path, child,
        child_ref, parent, lifecycle, runner, clock, recovery_path, fault=None):
    """Capture the actual F09 fake lifecycle outputs, then exercise capsule replay."""
    import shutil
    from cloud_network_benchmark.archive_replay import (write_batch_replay_capsule,
        restore_and_finalize_batch_capsule)
    from cloud_network_benchmark.closed_archive import create_closed_archive
    from cloud_network_benchmark.gcs_archive import publish_guest_archive_parts
    from cloud_network_benchmark.lifecycle_bundle import build_closed_inventory, lifecycle_declarations
    from cloud_network_benchmark.diagnostics import _declarations as diagnostic_declarations
    from tests.unit.test_gcs_archive import FakeGCS

    provider = "aws"
    provider_result = lifecycle.provider_results[provider]
    root = (repository_root / child_ref.result_path).resolve()
    child_path = repository_root / child_ref.manifest_path
    outcome = provider_result.values["measure"].evidence.outcome
    builds = provider_result.values["prepare"].evidence["bootstrap"].builds
    declarations = lifecycle_declarations(child.artifacts, mode=child.mode,
        measurement_units=child.measurement_units,
        schedule_supplied=child.schedule_entry.value is not None, build_observations=builds)
    declared_ids = {item.artifact_id for item in declarations}
    for role in ("vm_a", "vm_b"):
        for item in diagnostic_declarations(role):
            if item.artifact_id not in declared_ids:
                declarations.append(item)
                declared_ids.add(item.artifact_id)
    declarations = [item for item in declarations if item.kind != "build-identity"]
    if fault == "invalid_native":
        sockperf_csv = next(item for item in declarations
            if item.producer == "vm_a" and item.kind == "sockperf-csv")
        (runner.workspace_roots["vm_a"] / sockperf_csv.path).write_text(
            "this is not a Sockperf CSV\n", encoding="utf-8")
    create = provider_result.values["create"]
    deployment = getattr(create, "deployment", create)
    vm_ids = {"vm_a": deployment.vm_a.resource_id, "vm_b": deployment.vm_b.resource_id}
    close_evidence = provider_result.values["close"].evidence
    close_times = {role: close_evidence["diagnostics"][role].closed_at for role in ("vm_a", "vm_b")}
    closed = build_closed_inventory(identity={"experiment_id": child.experiment_id,
            "config_id": child.config_id, "campaign_id": child.campaign_id,
            "observation_id": child.observation_id, "run_id": child.run_id,
            "deployment_id": child.deployment_id, "provider": provider,
            "replaces_run_id": child.replaces_run_id},
        deployment_id=child.deployment_id, remote_workspace="/var/lib/cnb/work",
        declarations=declarations, source_roots=runner.workspace_roots, source_vm_ids=vm_ids,
        measurement_ended_at=outcome.guest_finished_at, closure=close_times)
    assert not closed.unavailable_items, closed.unavailable_items
    retrieved = provider_result.values["retrieve"].evidence.records
    retrieved_native = {(record.artifact_id, record.path, record.unit_id)
        for record in retrieved if str(record.producer) in {"vm_a", "vm_b"}
        and record.kind != "build-identity"}
    inventoried_native = {(item.artifact_id, item.destination_path, item.unit_id) for item in closed.items}
    assert inventoried_native == retrieved_native, {
        "missing_from_inventory": sorted(retrieved_native - inventoried_native),
        "not_retrieved": sorted(inventoried_native - retrieved_native)}
    guest_archives = []
    archive_root = tmp_path / "capsule-guest-archives"
    selected_root = tmp_path / "capsule-selected-native"
    for item in closed.items:
        relative = Path(item.destination_path)
        source = runner.workspace_roots[item.source_role] / relative
        target = selected_root / item.source_role / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    for role in ("vm_a", "vm_b"):
        source_root = selected_root / role
        destination = archive_root / role
        destination.parent.mkdir(parents=True, exist_ok=True)
        guest_archives.append({"role": role, "archive_directory": str(destination),
            "manifest": create_closed_archive(source_root, destination, max_part_bytes=2_000_000)})

    capsule_closed = closed.model_copy(update={"measurement_ended_at": outcome.guest_finished_at,
        "producers_closed_at": max(close_times.values()),
        "closure_evidence": "F09 fake guest close and flush evidence"})
    backend, staging = FakeGCS(), tmp_path / "capsule-upload-staging"
    staging.mkdir()
    def fetch(role, part):
        source = Path(next(row["archive_directory"] for row in guest_archives if row["role"] == role)) / part["path"]
        target = staging / f"{role}-{part['path']}"
        shutil.copyfile(source, target)
        return target
    receipt = publish_guest_archive_parts(guest_archives=guest_archives, fetch_part=fetch,
        staging_directory=staging, backend=backend, bucket="f09-fixture-archive",
        provider=provider, experiment_id=child.experiment_id, run_id=child.run_id,
        closed_inventory=capsule_closed.model_dump(mode="json"), maximum_part_bytes=2_000_000,
        maximum_archive_bytes=16_000_000, minimum_controller_free_bytes=0,
        controller_quota_free_bytes=32_000_000,
        deadline=type("Deadline", (), {"remaining": lambda self, _clock, **_kwargs: 600.0})(),
        clock=clock.monotonic)

    # Model the real archive-pending controller state: retain initialized
    # context, but leave all producer bytes to be materialized from the archive.
    original_context = {path.relative_to(root): path.read_bytes()
        for path in root.rglob("*") if path.is_file() and not path.is_symlink()}
    original_child = child_path.read_bytes()
    original_parent = parent_path.read_bytes()
    for item in closed.items:
        (root / item.destination_path).unlink(missing_ok=True)
    child_doc = json.loads(child_path.read_text(encoding="utf-8"))
    child_doc["artifact_records"] = []
    if fault == "late_projection":
        # The capsule retains original provider stage times, while a later
        # reconciliation has already advanced the child manifest high-water mark.
        child_doc["updated_at"] = (clock.utc_now() + timedelta(hours=1)).isoformat()
    child_path.write_text(json.dumps(child_doc, sort_keys=True), encoding="utf-8")
    reservation = lifecycle.reservation_evidence
    capsule_path = tmp_path / "archive-pending.json"
    capsule = write_batch_replay_capsule(capsule_path, archives={provider: receipt},
        parent_manifest_path=parent_path, child_manifest_paths={provider: child_path},
        result_roots={provider: root}, provider_results={provider: provider_result},
        reservation=reservation, repository_root=repository_root, maximum_capsule_bytes=8_000_000)
    if fault in {"nested_stage", "nested_stage_prune"}:
        from cloud_network_benchmark.lifecycle_cli import _verified_replay_entry
        stage_id, entry_id = "acceptance-nested-stage", "V-S1"
        stage_root = root.parent.parent
        stage_dir = tmp_path / "registered-stage"
        stage_dir.mkdir()
        prepared_path, journal_path = stage_dir / "prepared-stage.json", stage_dir / "campaign-journal.json"
        stage = {"stage_id": stage_id, "repository_root": str(repository_root),
            "results_root": str(stage_root), "entries": [{"entry_id": entry_id,
                "parent_manifest_path": str(parent_path), "run_ids": {provider: child.run_id}}]}
        record = {"state": "archive_pending_validation", "result": {"cleanup_open": False,
            "replay_capsule": {"path": str(capsule_path), "sha256": capsule["sha256"]}}}
        prepared_path.write_text(json.dumps(stage), encoding="utf-8")
        journal_path.write_text(json.dumps({"stage_id": stage_id,
            "entries": {entry_id: record}}), encoding="utf-8")
        verified = _verified_replay_entry(capsule_path=capsule_path,
            capsule_sha256=capsule["sha256"], observer={"stage_id": stage_id,
                "entry_id": entry_id, "prepared_stage_path": str(prepared_path),
                "journal_path": str(journal_path)}, repository_root=repository_root)
        assert verified == (entry_id, stage_root)
    restore_staging, materialized = tmp_path / "capsule-restore-staging", tmp_path / "capsule-native"
    restore_staging.mkdir(); materialized.mkdir()
    integrity_faults = {"missing_part", "mutated_part", "wrong_generation"}
    quota_args = {}
    if fault in {"prune_and_reconcile", "quota_underflow", "nested_stage_prune"}:
        registered_entry_id = "V-S1"
        free_bytes = 10**9
        metadata_bytes = 1_000_000
        growth_bytes = 900_000_000 if fault == "quota_underflow" else 1_000_000
        reserve_bytes = 512 * 1024 * 1024
        quota_path = tmp_path / "fresh-user-quota.json"
        quota_path.write_text(json.dumps({"measured_free_bytes": free_bytes,
            "metadata_headroom_bytes": metadata_bytes,
            "projected_other_growth_bytes": growth_bytes,
            "reserve_bytes": reserve_bytes,
            "measured_at": datetime.now(timezone.utc).isoformat()}), encoding="utf-8")
        quota_args = {"prune_verified_scratch": True,
            "closed_export_entry_id": registered_entry_id,
            "closed_export_results_root": (repository_root / "results" / "nested-stage"
                if fault == "nested_stage_prune" else repository_root / "results"),
            "controller_quota_free_bytes": free_bytes,
            "controller_quota_evidence_path": quota_path,
            "controller_quota_evidence_sha256": hashlib.sha256(quota_path.read_bytes()).hexdigest(),
            "metadata_headroom_bytes": metadata_bytes, "projected_other_growth_bytes": growth_bytes,
            "minimum_free_bytes": reserve_bytes}
    remote_objects_before = dict(backend.objects)
    if fault == "quota_underflow":
        with pytest.raises(OSError, match="user quota cannot cover"):
            restore_and_finalize_batch_capsule(capsule_path=capsule_path,
                expected_capsule_sha256=capsule["sha256"], backend=backend, bucket="f09-fixture-archive",
                archive_staging_root=restore_staging, materialization_root=materialized,
                repository_root=repository_root, maximum_part_bytes=2_000_000, **quota_args)
        assert not list(restore_staging.iterdir())
        assert not list(materialized.iterdir())
        restored = {"status": "quota_rejected_before_materialization"}
    elif fault in integrity_faults:
        object_ref = receipt["objects"][0]
        stored = backend.objects[object_ref["key"]]
        if fault == "missing_part":
            del backend.objects[object_ref["key"]]
        elif fault == "mutated_part":
            backend.objects[object_ref["key"]] = (stored[0] + b"tampered", stored[1])
        else:
            backend.objects[object_ref["key"]] = (stored[0], "different-generation")
        with pytest.raises((ValueError, RuntimeError, FileNotFoundError)):
            restore_and_finalize_batch_capsule(capsule_path=capsule_path,
                expected_capsule_sha256=capsule["sha256"], backend=backend, bucket="f09-fixture-archive",
                archive_staging_root=restore_staging, materialization_root=materialized,
                repository_root=repository_root, maximum_part_bytes=2_000_000,
                evaluated_at=clock.utc_now() + (timedelta(hours=2) if fault == "late_projection"
            else timedelta(minutes=1)), **quota_args)
        restored = {"status": "archive_integrity_rejected"}
    else:
        restored = restore_and_finalize_batch_capsule(capsule_path=capsule_path,
            expected_capsule_sha256=capsule["sha256"], backend=backend, bucket="f09-fixture-archive",
            archive_staging_root=restore_staging, materialization_root=materialized,
            repository_root=repository_root, maximum_part_bytes=2_000_000,
            evaluated_at=clock.utc_now() + (timedelta(hours=2) if fault == "late_projection"
                else timedelta(minutes=1)), **quota_args)
    if fault in {None, "nested_stage", "nested_stage_prune", "late_projection"}:
        assert restored["status"] == "replayed", restored.get("validation")
        assert restored["validation"][provider]["status"]["data_validity"] == "valid"
        assert Path(restored["analysis"]["report_path"]).is_file()
        assert Path(restored["replay_receipt"]["path"]).is_file()
    if fault in {"prune_and_reconcile", "nested_stage_prune"}:
        assert restored["scratch_prune"]["status"] == "complete"
        assert not Path(restored["native_roots"][provider]).exists()
        archive_scratch = restore_staging / provider / (
            f"{provider}-{receipt['manifest']['experiment_id']}-{receipt['run_id']}.guest-archive")
        assert not archive_scratch.exists()
        assert backend.objects == remote_objects_before
        closed_results = (repository_root / "results" / "nested-stage"
            if fault == "nested_stage_prune" else repository_root / "results")
        export_root = closed_results / "closed" / "V-S1" / "export"
        assert export_root.is_dir()
        for item in closed.items:
            target = root / item.destination_path
            assert hashlib.sha256(target.read_bytes()).hexdigest() == item.expected_sha256
            assert (export_root / "runs" / child.run_id / item.destination_path).read_bytes() == target.read_bytes()
    if fault in {"reconcile_campaign", "prune_and_reconcile"}:
        from cloud_network_benchmark.campaign import CampaignDriver
        from tests.integration.test_campaign_driver import FakeClock as CampaignClock, stage_fixture
        campaign_clock = CampaignClock()
        stage = stage_fixture(tmp_path, slots=1)
        stage.update(stage_id="archive-positive-reconcile", stage="calibration",
            repository_root=str(repository_root), results_root=str(repository_root / "results"),
            controller_session_id="fake-session")
        entry = stage["entries"][0]
        if fault == "prune_and_reconcile":
            entry["entry_id"] = "V-S1"
            assert entry["entry_id"] != str(parent.campaign_id)
        entry.update(run_ids={provider: child.run_id}, parent_manifest_path=str(parent_path),
            private_root=str(Path(recovery_path).parent),
            result_path=str(repository_root / child_ref.result_path))
        stage["entries"] = [entry]
        stage_dir = Path(stage["state_root"]) / stage["stage_id"]
        stage_dir.mkdir(parents=True, exist_ok=True)
        prepared_path = stage_dir / "prepared-stage.json"
        prepared_path.write_text(json.dumps(stage), encoding="utf-8")
        driver = CampaignDriver(prepare=lambda *a, **k: None, validate=lambda *a, **k: [],
            launch=lambda *_: pytest.fail("archive reconciliation must not launch"),
            clock=campaign_clock, sleep=campaign_clock.sleep)
        journal_path = stage_dir / "campaign-journal.json"
        saved = driver._load_or_create_journal(stage, journal_path)
        capsule_bytes = capsule_path.read_bytes()
        saved["entries"][entry["entry_id"]].update(state="archive_pending_validation",
            finished_at=campaign_clock.utc_now().isoformat(), result={
                "cleanup_open": False, "run_ids": entry["run_ids"],
                "replay_capsule": {"status": "archive_pending_replay", "path": str(capsule_path),
                    "sha256": hashlib.sha256(capsule_bytes).hexdigest()}})
        journal_path.write_text(json.dumps(saved), encoding="utf-8")
        reconciled = driver.reconcile_archive(Path(stage["state_root"]), stage["stage_id"],
            entry["entry_id"], Path(restored["replay_receipt"]["path"]))
        assert reconciled["counts"]["complete"] == 1
        assert reconciled["entries"][entry["entry_id"]]["result"]["archive_validation"] == "valid"
    elif fault in {"invalid_native", "partial_native"}:
        assert restored["status"] == "replayed_invalid", restored.get("validation")
        expected_data_status = "invalid" if fault == "invalid_native" else "partial"
        assert restored["validation"][provider]["status"]["data_validity"] == expected_data_status
        # The real restore path still materializes and analyzes the genuine
        # archived native bytes. The driver currently cannot settle this
        # cleanup-closed archive-pending attempt because it treats any invalid
        # child as a failed replay instead of preserving it as an ineligible run.
        selection = Path(restored["analysis"]["selection_path"])
        selected = json.loads(selection.read_text(encoding="utf-8"))
        assert len(selected["runs"]) == 1
        assert Path(restored["native_roots"][provider]).is_dir()
        from cloud_network_benchmark.campaign import CampaignDriver, _week_dispatch_blocked
        from tests.integration.test_campaign_driver import FakeClock as CampaignClock, stage_fixture
        campaign_clock = CampaignClock()
        stage = stage_fixture(tmp_path, slots=2)
        stage.update(stage_id="invalid-archive-reconciliation", stage="calibration",
            repository_root=str(repository_root), results_root=str(repository_root / "results"),
            controller_session_id="fake-session")
        entry = stage["entries"][0]
        entry.update(run_ids={provider: child.run_id}, parent_manifest_path=str(parent_path),
            private_root=str(Path(recovery_path).parent),
            result_path=str(repository_root / child_ref.result_path))
        stage["entries"] = [entry]
        stage_dir = Path(stage["state_root"]) / stage["stage_id"]
        stage_dir.mkdir(parents=True, exist_ok=True)
        prepared_path = stage_dir / "prepared-stage.json"
        prepared_path.write_text(json.dumps(stage), encoding="utf-8")
        driver = CampaignDriver(prepare=lambda *a, **k: None, validate=lambda *a, **k: [],
            launch=lambda *_: pytest.fail("archive reconciliation must not launch"),
            clock=campaign_clock, sleep=campaign_clock.sleep)
        journal_path = stage_dir / "campaign-journal.json"
        saved = driver._load_or_create_journal(stage, journal_path)
        capsule_bytes = capsule_path.read_bytes()
        saved["entries"][entry["entry_id"]].update(state="archive_pending_validation",
            finished_at=campaign_clock.utc_now().isoformat(), result={
                "cleanup_open": False, "run_ids": entry["run_ids"],
                "replay_capsule": {"status": "archive_pending_replay", "path": str(capsule_path),
                    "sha256": hashlib.sha256(capsule_bytes).hexdigest()}})
        journal_path.write_text(json.dumps(saved), encoding="utf-8")
        receipt_path = Path(restored["replay_receipt"]["path"])
        tampered_payload = json.loads(receipt_path.read_text(encoding="utf-8"))
        tampered_payload["validation"][provider]["result"]["validation_status"]["data_validity"] = "valid"
        tampered_receipt = tmp_path / "tampered-invalid-native-replay-receipt.json"
        tampered_receipt.write_text(json.dumps(tampered_payload, sort_keys=True), encoding="utf-8")
        with pytest.raises(ValueError, match="receipt validation differs from canonical replay"):
            driver.reconcile_archive(Path(stage["state_root"]), stage["stage_id"],
                entry["entry_id"], tampered_receipt)
        still_pending = json.loads(journal_path.read_text(encoding="utf-8"))
        assert still_pending["entries"][entry["entry_id"]]["state"] == "archive_pending_validation"
        assert _week_dispatch_blocked(still_pending)
        reconciled = driver.reconcile_archive(Path(stage["state_root"]), stage["stage_id"],
            entry["entry_id"], receipt_path)
        terminal = reconciled["entries"][entry["entry_id"]]
        assert terminal["state"] == "failed"
        assert terminal["result"]["archive_validation"] == "invalid"
        assert terminal["result"]["archive_validation_results"][provider]["data_validity"] == expected_data_status
        assert terminal["result"]["archive_replay_receipt_sha256"] == hashlib.sha256(
            receipt_path.read_bytes()).hexdigest()
        assert not _week_dispatch_blocked(reconciled)
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink() and path.relative_to(root) not in original_context:
            path.unlink()
    for relative, data in original_context.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    child_path.write_bytes(original_child)
    parent_path.write_bytes(original_parent)
    return restored


@pytest.mark.parametrize(("context_name", "full_native", "late_tail", "expected_validity", "region", "archive_fault"), [
    ("failure_check", False, False, "partial", "eu-central-1", None),
    ("failure_check", True, False, "partial", "eu-central-1", None),
    ("failure_check", True, False, "partial", "eu-north-1", "partial_native"),
    ("failure_check", True, True, "valid", "eu-central-1", None),
    ("failure_check", True, True, "valid", "eu-north-1", None),
    ("failure_check", True, True, "valid", "eu-north-1", "invalid_native"),
    ("failure_check", True, True, "valid", "eu-north-1", "missing_part"),
    ("failure_check", True, True, "valid", "eu-north-1", "mutated_part"),
    ("failure_check", True, True, "valid", "eu-north-1", "wrong_generation"),
    ("failure_check", True, True, "valid", "eu-north-1", "late_projection"),
    ("failure_check", True, True, "valid", "eu-north-1", "nested_stage"),
    ("failure_check", True, True, "valid", "eu-north-1", "nested_stage_prune"),
    ("failure_check", True, True, "valid", "eu-north-1", "reconcile_campaign"),
    ("failure_check", True, True, "valid", "eu-north-1", "prune_and_reconcile"),
    ("failure_check", True, True, "valid", "eu-north-1", "quota_underflow"),
])
def test_actual_f11_reserve_then_aws_protect_claim_provision_and_cleanup_fake_only(
        tmp_path, repository_root, request, fake_git_commits, context_name, full_native, late_tail,
        expected_validity, region, archive_fault):
    from cloud_network_benchmark.manifests import initialize_campaign
    from cloud_network_benchmark.lifecycle_runtime import load_initialized_campaign

    source_config = repository_root / "configs/tests" / (
        "exp-900-single-provider-north.yaml" if region == "eu-north-1" else "exp-900-single-provider.yaml")
    config_data = yaml.safe_load(source_config.read_text(encoding="utf-8"))
    config_data["context"] = context_name
    config = repository_root / "configs/tests" / f"f09-{tmp_path.name}-{context_name}.yaml"
    request.addfinalizer(lambda: config.unlink(missing_ok=True))
    config.write_text(yaml.safe_dump(config_data, sort_keys=False), encoding="utf-8")
    # Keep real implementation identity for the staged-source guard. Only the
    # design identity belongs to this explicitly synthetic, cloud-free fixture.
    from cloud_network_benchmark.manifests import StaticGitProvenance
    archive_roundtrip = (full_native and region == "eu-north-1" and (
        (not late_tail and expected_validity == "partial" and archive_fault == "partial_native")
        or (late_tail and expected_validity == "valid" and archive_fault in {
            None, "late_projection", "invalid_native", "missing_part", "mutated_part", "wrong_generation",
            "nested_stage", "nested_stage_prune", "reconcile_campaign", "prune_and_reconcile",
            "quota_underflow"})))
    if archive_roundtrip:
        import shutil
        results_root = (repository_root / "results" / "nested-stage"
            if archive_fault in {"nested_stage", "nested_stage_prune"} else repository_root / "results")
        existing_results = set(results_root.rglob("*")) if results_root.exists() else set()
        analysis_root = repository_root / "results" / "analysis" / "archive-replays"
        existing_analysis = set(analysis_root.rglob("*")) if analysis_root.exists() else set()
        def cleanup_test_results():
            for target, baseline in ((results_root, existing_results),
                    (analysis_root, existing_analysis)):
                for path in sorted(set(target.rglob("*")) - baseline,
                        key=lambda item: len(item.parts), reverse=True):
                    if path.is_dir() and not path.is_symlink():
                        path.rmdir()
                    else:
                        path.unlink(missing_ok=True)
        request.addfinalizer(cleanup_test_results)
    else:
        results_root = tmp_path / "results"
    initialized = initialize_campaign(config, repository_root, results_root,
        clock=lambda: NOW, token_source=lambda: "campaign",
        design_git=StaticGitProvenance(fake_git_commits["design"]))
    parent_path = Path(initialized.parent_manifest_path)
    parent, children = load_initialized_campaign(parent_path, repository_root=repository_root,
        config_path=config)
    child = children["aws"]
    runner = FakePreparedAwsRunner()
    runner.region = region
    runner.zone = "eu-north-1a" if region == "eu-north-1" else "eu-central-1a"
    runner.complete_cleanup = region == "eu-north-1"
    runner.full_native = full_native
    runner.late_tail = late_tail
    runner.workspace_roots = {"vm_a":tmp_path / "remote-vm-a", "vm_b":tmp_path / "remote-vm-b"}
    runner.native_root = runner.workspace_roots["vm_a"]
    runner.run_id, runner.deployment_id = child.run_id, child.deployment_id
    cost_path = tmp_path / "refreshed-costs.json"
    campaign, _ = resolve_campaign(config, repository_root)
    _cost_source(cost_path, child.run_id, campaign.admission.cost_input_id, region=region)
    costs = load_cost_inputs(cost_path)
    runtime = _runtime(tmp_path, repository_root, cost_path, parent_path, costs.payload_sha256,
        full_native=full_native, region=region)
    clock = FakeClock()
    runtime["sleep"] = clock.sleep
    built = build_runtime(campaign=campaign, parent=parent,
        children={"aws": child}, costs=costs, runtime=runtime,
        controller_session_id="fake-session", runner=runner, clock=clock,
        private_root=tmp_path / "private", repository_root=repository_root)
    result = run_lifecycle(ledger=built["ledger"], reservation_request=built["request"],
        admission_plan=built["plan"], allowance=built["allowance"],
        workflow_factory=built["workflow_factory"], clock=clock,
        recovery_path=built["recovery_path"], recovery_factory=built["recovery_factory"])
    assert result.admission_status == "reserved", result.admission_reasons
    provider_result = result.provider_results["aws"]
    assert provider_result.values["protect"].state == "registered"
    assert provider_result.values["claim"].eligible is True, provider_result.values
    assert provider_result.values["claim"].creation_granted is True, provider_result.values
    if region == "eu-north-1":
        assert provider_result.primary_failure is None
    else:
        assert provider_result.primary_failure is not None
    assert provider_result.values["create"].run_id == child.run_id
    assert provider_result.creation_may_have_started is True
    assert provider_result.values["cleanup"] is not None
    assert provider_result.values["prepare"].stage == "prepare"
    assert provider_result.values["prepare"].succeeded is True, provider_result.values["prepare"].evidence
    assert provider_result.values["measure"].succeeded is True, (runner.guest_exception, provider_result.values["measure"].evidence,
        clock.elapsed, built["ledger"].inspect()["reservations"])
    observed_builds = provider_result.values["prepare"].evidence["bootstrap"].builds
    from cloud_network_benchmark.contracts.measurements import CommandEvidence
    for raw_command in provider_result.values["measure"].evidence.outcome.commands:
        command = CommandEvidence.model_validate(raw_command)
        role = str(command.producer)
        tool = Path(command.request["argv"][0]).name
        build = next(item for item in observed_builds if str(item.role) == role and item.tool == tool)
        assert command.binary_version.value == build.binary_version
        assert command.source_identity.value == build.source_reference
    receiver_commands = provider_result.values["measure"].evidence.receiver_command_evidence
    assert {Path(token).name for command in receiver_commands
        for token in command.request["argv"] if token in {"/var/lib/cnb/install/bin/sockperf", "/var/lib/cnb/install/bin/iperf3"}} == {"sockperf", "iperf3"}
    assert provider_result.values["close"].stage == "close"
    assert provider_result.values["close"].succeeded is True, provider_result.values["close"].evidence
    assert provider_result.values["retrieve"].stage == "retrieve"
    assert provider_result.values["retrieve"].succeeded is True, getattr(provider_result.values["retrieve"].evidence, "failures", provider_result.values["retrieve"].evidence)
    assert any(action.startswith("f02r-retrieve-") for action in runner.actions)
    assert any(attempt.transport_encoding == "gzip"
        for attempt in provider_result.values["retrieve"].evidence.attempts)
    assert any(attempt.transport_encoding == "identity"
        for attempt in provider_result.values["retrieve"].evidence.attempts)
    assert any(action.startswith("f02r-") for action in runner.actions)
    assert f"aws-expiry-start-{region}" in runner.actions
    assert "aws-pair-apply" in runner.actions
    assert "aws-pair-output" in runner.actions
    assert "aws-pair-destroy" in runner.actions
    assert runner.pair_variables["primary_region"] == region
    assert runner.pair_variables["primary_zone"] == runner.zone
    assert runner.pair_variables["image_id_primary"] == runner.image_id
    if region == "eu-north-1":
        assert provider_result.cleanup_state == "succeeded", (
            provider_result.values["cleanup"].cleanup_failure,
            [(f.category, f.message) for f in provider_result.values["cleanup"].secondary_failures],
            [action for action in runner.actions if action.startswith("aws-")])
        assert runner.destroyed
        assert any(action.startswith("aws-describe-addresses") for action in runner.actions)
        assert "aws-expiry-cancel-eu-north-1" in runner.actions
        assert "aws-safety-destroy-eu-north-1" in runner.actions
        assert "aws-expiry-document-absence-eu-north-1" in runner.actions
        assert all("eu-central-1" not in request.argv and "eu-west-2" not in request.argv
            for request in runner.requests if request.action_id.startswith("aws-"))
        assert all(request.argv[request.argv.index("--region") + 1] == region
            for request in runner.requests if request.action_id.startswith("aws-") and "--region" in request.argv)
    from cloud_network_benchmark.lifecycle_projection import finalize_production_batch
    from cloud_network_benchmark.contracts.validation import ValidatorInput
    from cloud_network_benchmark.validation import validate_bundle
    if archive_roundtrip:
        child_ref = next(row for row in parent.child_runs if str(row.provider) == "aws")
        _roundtrip_f09_archive_capsule(tmp_path=tmp_path, repository_root=repository_root,
            parent_path=parent_path, child=child, child_ref=child_ref, parent=parent,
            lifecycle=result, runner=runner, clock=clock, recovery_path=built["recovery_path"],
            fault=archive_fault)
    finalized = finalize_production_batch(parent_path=parent_path, children={"aws": child},
        parent=parent, lifecycle=result, repository_root=repository_root, evaluated_at=NOW + timedelta(minutes=1))
    result_ref = next(row for row in parent.child_runs if str(row.provider) == "aws")
    result_root = (repository_root / result_ref.result_path).resolve()
    result_file = result_root / "validation" / "input.json"
    saved = ValidatorInput.model_validate_json(result_file.read_text(encoding="utf-8"))
    replay = validate_bundle(saved, evaluated_at=NOW + timedelta(minutes=1))
    assert replay.model_dump(mode="json") == finalized["aws"][0].model_dump(mode="json")
    assert replay.validation_status.data_validity == expected_validity, [
        (item.code, item.severity, item.message, item.unit_id, item.artifact_id) for item in replay.findings]
    assert not [item for item in replay.findings if item.severity == "error"], replay.findings
    if full_native:
        assert not [item for item in replay.findings if item.code == "command.listener_evidence_missing"], replay.findings
    else:
        assert any(item.code == "command.listener_evidence_missing" for item in replay.findings), replay.findings
    if full_native:
        assert not [item for item in replay.findings if item.code.startswith("native.iperf3.interval_")], replay.findings
        if expected_validity == "valid":
            assert not [item for item in replay.findings if item.code == "timing.coverage_unavailable"], replay.findings
        else:
            assert any(item.unit_id == "idle_latency" and item.code == "timing.coverage_unavailable"
                for item in replay.findings), replay.findings
    assert (result_file.parent.parent / "checksums.sha256").is_file()


@pytest.mark.parametrize("receive_fault", [None, "overflow", "cancelled", "readback", "unknown_create", "initial_stat", "debit_denied"])
def test_actual_lifecycle_archive_sink_bounded_receive_and_pending_capsule_fake_only(
        tmp_path, repository_root, fake_git_commits, request, receive_fault):
    """Exercise the production retrieve callback with an injected transport and GCS backend."""
    import shutil
    from cloud_network_benchmark.archive_replay import (
        restore_and_finalize_batch_capsule, write_batch_replay_capsule)
    from cloud_network_benchmark.guest_archive import create_guest_archive
    from cloud_network_benchmark.lifecycle_runtime import load_initialized_campaign
    from cloud_network_benchmark.manifests import StaticGitProvenance, initialize_campaign
    from tests.unit.test_gcs_archive import FakeGCS

    config_data = yaml.safe_load((repository_root / "configs/tests/exp-900-single-provider-north.yaml").read_text())
    config_data["context"] = "failure_check"
    config = repository_root / "configs/tests" / f"{tmp_path.name}-archive-sink-f09.yaml"
    request.addfinalizer(lambda: config.unlink(missing_ok=True))
    config.write_text(yaml.safe_dump(config_data, sort_keys=False), encoding="utf-8")
    campaign_token = "archive-sink-" + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:12]
    isolated_results = repository_root / "results" / f"archive-sink-test-{hashlib.sha256(str(tmp_path).encode()).hexdigest()[:16]}"
    initialized = initialize_campaign(config, repository_root, repository_root / "results",
        clock=lambda: NOW, token_source=lambda: campaign_token,
        design_git=StaticGitProvenance(fake_git_commits["design"]))
    parent_path = Path(initialized.parent_manifest_path)
    parent, children = load_initialized_campaign(parent_path, repository_root=repository_root,
        config_path=config)
    owned_result_paths = [parent_path]
    owned_result_paths.extend(Path(row.manifest_path) for row in parent.child_runs)
    owned_result_paths.extend(Path(row.result_path) for row in parent.child_runs)
    replay_campaign_id = str(parent.campaign_id)
    def cleanup_archive_sink_workspace():
        for path in owned_result_paths:
            candidate = path if path.is_absolute() else repository_root / path
            try:
                candidate.resolve(strict=False).relative_to((repository_root / "results").resolve())
            except ValueError:
                continue
            if candidate.is_dir() and not candidate.is_symlink():
                shutil.rmtree(candidate)
            else:
                candidate.unlink(missing_ok=True)
        if isolated_results.is_dir() and not isolated_results.is_symlink():
            shutil.rmtree(isolated_results)
        closed_export = repository_root / "results" / "closed" / replay_campaign_id / "export"
        if closed_export.is_dir() and not closed_export.is_symlink():
            shutil.rmtree(closed_export)
            closed_export.parent.rmdir()
        analysis_export = repository_root / "results" / "analysis" / "archive-replays" / replay_campaign_id
        if analysis_export.is_dir() and not analysis_export.is_symlink():
            shutil.rmtree(analysis_export)
    request.addfinalizer(cleanup_archive_sink_workspace)
    child = children["aws"]
    if receive_fault == "initial_stat":
        class InitialStatFailureGCS(FakeGCS):
            def stat(self, key, *, timeout_seconds):
                if not hasattr(self, "first_stat_seen"):
                    self.first_stat_seen = True
                    raise PermissionError("synthetic GCS stat failure; api_token=do-not-persist")
                return super().stat(key, timeout_seconds=timeout_seconds)
        backend = InitialStatFailureGCS()
    elif receive_fault == "readback":
        class ReadbackFailureGCS(FakeGCS):
            def download(self, key, destination, **kwargs):
                if "/parts/" in key:
                    raise TimeoutError("synthetic archive part readback timeout")
                return super().download(key, destination, **kwargs)
        backend = ReadbackFailureGCS()
    else:
        backend = FakeGCS()
    if receive_fault == "unknown_create":
        backend.interrupt_after = 1

    class ArchiveSinkAwsRunner(FakePreparedAwsRunner):
        def __init__(self):
            super().__init__()
            self.archive_roots = {role: tmp_path / "remote-archives" / role for role in ("vm_a", "vm_b")}
            self.archive_helpers = {role: tmp_path / "remote-helpers" / role for role in ("vm_a", "vm_b")}
            self.archive_receive_ids = []

        def _archive_role(self, action_id):
            role = next((candidate for candidate in ("vm_a", "vm_b") if f"-{candidate}" in action_id), None)
            assert role is not None, action_id
            return role

        def _mapped_guest_path(self, role, remote_path):
            helper_prefix = f"/tmp/cnb-guest-archive-{self.deployment_id}-{role}"
            archive_prefix = f"/tmp/cnb-closed-{self.deployment_id}-{role}"
            if remote_path == helper_prefix or remote_path.startswith(helper_prefix + "/"):
                return self.archive_helpers[role] / remote_path.removeprefix(helper_prefix).lstrip("/")
            if remote_path == archive_prefix or remote_path.startswith(archive_prefix + "/"):
                return self.archive_roots[role] / remote_path.removeprefix(archive_prefix).lstrip("/")
            raise AssertionError(f"unexpected archive guest path: {remote_path}")

        def run(self, request):
            action = request.action_id
            if action.startswith("f09-guest-archive-"):
                self.actions.append(action)
                role = self._archive_role(action)
                if "-mkdir-" in action:
                    self.archive_helpers[role].mkdir(parents=True, exist_ok=True)
                    self.archive_roots[role].parent.mkdir(parents=True, exist_ok=True)
                    return _aws_command_result(self, request)
                if request.action_type == "scp":
                    source = Path(request.argv[-2])
                    destination = self._mapped_guest_path(role, request.argv[-1].split(":", 1)[1])
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, destination)
                    return _aws_command_result(self, request)
                remote_argv = shlex.split(shlex.split(request.argv[-1])[-1])
                def option(name): return remote_argv[remote_argv.index(name) + 1]
                inventory_path = self._mapped_guest_path(role, option("--inventory"))
                manifest = create_guest_archive(self.workspace_roots[role], self.archive_roots[role],
                    maximum_part_bytes=int(option("--maximum-part-bytes")),
                    maximum_archive_bytes=int(option("--maximum-archive-bytes")),
                    minimum_free_bytes=int(option("--minimum-free-bytes")),
                    expected_inventory=json.loads(inventory_path.read_text(encoding="utf-8")))
                return _aws_command_result(self, request, stdout=json.dumps(manifest, sort_keys=True))
            return super().run(request)

        def run_bounded_copy(self, request, destination, maximum_payload_bytes):
            if not request.action_id.startswith("f09-guest-part-"):
                return super().run_bounded_copy(request, destination, maximum_payload_bytes)
            self.actions.append(request.action_id)
            self.archive_receive_ids.append(request.action_id)
            role_by_host = {self.public_a: "vm_a", self.public_b: "vm_b"}
            role = role_by_host[request.argv[-2].rsplit("@", 1)[-1]]
            remote_argv = shlex.split(request.argv[-1])
            script = remote_argv[-1]
            match = re.search(r"exec 3< (.*?) \|\| exit 1;", script)
            assert match is not None, script
            guest_path = shlex.split(match.group(1))[0]
            source = self._mapped_guest_path(role, guest_path)
            payload = source.read_bytes()
            if receive_fault == "cancelled":
                raise KeyboardInterrupt()
            if receive_fault == "overflow":
                Path(destination).write_bytes(payload[:maximum_payload_bytes])
                return CommandResult(action_id=request.action_id, outcome="failed", started_at=self._now(),
                    finished_at=self._now(), duration_seconds=0, exit_code=1, stdout="", stderr="source grew")
            Path(destination).write_bytes(payload)
            return CommandResult(action_id=request.action_id, outcome="succeeded", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=0, stdout="",
                stderr=BOUNDED_COPY_EOF_MARKER + "\n")

    def _aws_command_result(runner, request, *, stdout=""):
        return CommandResult(action_id=request.action_id, outcome="succeeded", started_at=runner._now(),
            finished_at=runner._now(), duration_seconds=0, exit_code=0, stdout=stdout, stderr="")

    runner = ArchiveSinkAwsRunner()
    runner.region, runner.zone, runner.complete_cleanup = "eu-north-1", "eu-north-1a", True
    runner.full_native, runner.late_tail = True, True
    runner.native_fault = getattr(request, "native_fault", None)
    if runner.native_fault == "partial_native":
        runner.late_tail = False
    runner.workspace_roots = {"vm_a": tmp_path / "remote-vm-a", "vm_b": tmp_path / "remote-vm-b"}
    runner.native_root = runner.workspace_roots["vm_a"]
    runner.run_id, runner.deployment_id = child.run_id, child.deployment_id
    cost_path = tmp_path / "refreshed-costs.json"
    campaign, _ = resolve_campaign(config, repository_root)
    _cost_source(cost_path, child.run_id, campaign.admission.cost_input_id, region="eu-north-1")
    costs = load_cost_inputs(cost_path)
    runtime = _runtime(tmp_path, repository_root, cost_path, parent_path, costs.payload_sha256,
        full_native=True, region="eu-north-1")
    staging_root = tmp_path / "archive-staging"
    archive_root = tmp_path / "archive-root"
    staging_root.mkdir()
    archive_root.mkdir()
    runtime["archive_sink"] = {"bucket": "f09-fixture-archive", "maximum_staging_bytes": 2_000_000,
        "maximum_archive_bytes": 16_000_000, "minimum_controller_free_bytes": 0,
        "minimum_guest_free_bytes": 0, "controller_quota_free_bytes": 32_000_000,
        "staging_directory": staging_root, "archive_root": archive_root,
        "maximum_capsule_bytes": 8_000_000}
    clock = FakeClock()
    runtime["sleep"] = clock.sleep
    built = build_runtime(campaign=campaign, parent=parent, children={"aws": child}, costs=costs,
        runtime=runtime, controller_session_id="archive-sink-session", runner=runner, clock=clock,
        private_root=tmp_path / "private", repository_root=repository_root)
    runtime["archive_sink"]["backend"] = backend
    import sys
    ledger_inspect_callers = []
    original_inspect = built["ledger"].inspect
    def observe_inspect():
        ledger_inspect_callers.append(sys._getframe(1).f_code.co_name)
        return original_inspect()
    built["ledger"].inspect = observe_inspect
    debit_attempts = []
    original_debit = built["ledger"].debit_result_transfer
    def observe_debit(reservation_id, **kwargs):
        debit_attempts.append(dict(kwargs))
        if receive_fault == "debit_denied":
            return False
        return original_debit(reservation_id, **kwargs)
    built["ledger"].debit_result_transfer = observe_debit
    lifecycle = run_lifecycle(ledger=built["ledger"], reservation_request=built["request"],
        admission_plan=built["plan"], allowance=built["allowance"],
        workflow_factory=built["workflow_factory"], clock=clock,
        recovery_path=built["recovery_path"], recovery_factory=built["recovery_factory"])
    provider_result = lifecycle.provider_results["aws"]
    retrieval = provider_result.values["retrieve"]
    assert "fetch_part" not in ledger_inspect_callers
    record = built["ledger"].inspect()["reservations"][lifecycle.reservation_evidence.reservation_id.value]
    if record.get("execution_scope") == "paid_request":
        assert len(debit_attempts) == (1 if receive_fault == "debit_denied" else len(runner.archive_receive_ids))
    else:
        assert debit_attempts == []
    if receive_fault in {"initial_stat", "debit_denied"}:
        assert runner.archive_receive_ids == []
    else:
        assert "f09-guest-part-" in " ".join(runner.archive_receive_ids)
    assert provider_result.values["cleanup"] is not None
    assert provider_result.cleanup_state == "succeeded"
    if receive_fault:
        assert retrieval.succeeded is False
        assert not list(staging_root.iterdir())
        if receive_fault == "debit_denied":
            assert runner.archive_receive_ids == []
            assert not backend.objects
            assert record["result_transfer"]["aws"]["debited_bytes"] == 0
            return
        if receive_fault == "initial_stat":
            from cloud_network_benchmark.lifecycle_cli import _retrieve_failure_projection
            assert retrieval.evidence["failure"] == "PermissionError: closed bundle retrieval failed"
            assert "api_token=do-not-persist" in retrieval.evidence["details"]
            assert retrieval.evidence["actions"]
            projected = _retrieve_failure_projection(child.run_id, "aws", retrieval)
            serialized = json.dumps(projected)
            assert projected["exception_type"] == "PermissionError"
            assert projected["action_count"] > 0
            assert "do-not-persist" not in serialized
            assert not backend.objects
            reservation_id = lifecycle.reservation_evidence.reservation_id.value
            state = built["ledger"].inspect()
            assert state["reservations"][reservation_id]["result_transfer"]["aws"]["debited_bytes"] == 0
            return
        if receive_fault in {"readback", "unknown_create"}:
            archive_status = retrieval.evidence.archive_status
            assert archive_status["status"] == "failed"
            assert archive_status["partial_objects"]
            saved = json.loads(built["recovery_path"].read_text(encoding="utf-8"))
            saved_status = saved["providers"][0]["archive_status"]
            assert saved_status["partial_objects"] == archive_status["partial_objects"]
            if receive_fault == "unknown_create":
                assert saved_status["partial_objects"][0]["create_outcome"] == "unknown"
                assert saved_status["partial_objects"][0]["generation"] == "unknown"
            assert backend.deleted == []
        else:
            assert not backend.objects
        return

    receipt = retrieval.evidence.archive_status
    assert receipt["status"] == "verified"
    assert receipt["validation_state"] == "archive_pending_validation"
    child_ref = next(row for row in parent.child_runs if str(row.provider) == "aws")
    child_path = Path(child_ref.manifest_path)
    result_root = Path(child_ref.result_path)
    capsule_path = archive_root / "replay-capsules" / "archive-sink-capsule.json"
    capsule = write_batch_replay_capsule(capsule_path, archives={"aws": receipt},
        parent_manifest_path=parent_path, child_manifest_paths={"aws": child_path},
        result_roots={"aws": result_root}, provider_results=lifecycle.provider_results,
        reservation=lifecycle.reservation_evidence, repository_root=repository_root,
        maximum_capsule_bytes=runtime["archive_sink"]["maximum_capsule_bytes"])
    materialization_root = tmp_path / "restored-results"
    materialization_root.mkdir()
    replay = restore_and_finalize_batch_capsule(capsule_path=capsule_path,
        expected_capsule_sha256=capsule["sha256"], backend=backend,
        bucket=runtime["archive_sink"]["bucket"], archive_staging_root=staging_root,
        materialization_root=materialization_root, repository_root=repository_root,
        maximum_part_bytes=runtime["archive_sink"]["maximum_staging_bytes"],
        evaluated_at=clock.utc_now() + timedelta(minutes=1))
    assert replay["status"] == "replayed", replay
    assert replay["scratch_prune"] == {"status": "not_requested", "items": []}
    assert Path(replay["native_roots"]["aws"]).is_dir()
    assert (staging_root / "aws" / f"aws-{child.experiment_id}-{child.run_id}.guest-archive").is_dir()


def test_default_factory_stabilizes_for_full_minimum_with_fake_clock(tmp_path, repository_root, monkeypatch):
    from cloud_network_benchmark.manifests import initialize_campaign
    from cloud_network_benchmark.lifecycle_runtime import load_initialized_campaign
    from cloud_network_benchmark.orchestration import ProviderStageOutcome
    import cloud_network_benchmark.lifecycle_adapters as adapters

    config = repository_root / "configs/tests/exp-900-single-provider.yaml"
    initialized = initialize_campaign(config, repository_root, tmp_path / "results",
        clock=lambda: NOW, token_source=lambda: "campaign")
    parent_path = Path(initialized.parent_manifest_path)
    parent, children = load_initialized_campaign(parent_path, repository_root=repository_root,
        config_path=config)
    child = children["aws"]
    runner = FakePreparedAwsRunner()
    runner.run_id, runner.deployment_id = child.run_id, child.deployment_id
    cost_path = tmp_path / "refreshed-costs.json"
    campaign, _ = resolve_campaign(config, repository_root)
    _cost_source(cost_path, child.run_id, campaign.admission.cost_input_id)
    costs = load_cost_inputs(cost_path)
    runtime = _runtime(tmp_path, repository_root, cost_path, parent_path, costs.payload_sha256)
    clock = FakeClock()
    runtime["sleep"] = clock.sleep
    monkeypatch.setattr(adapters, "prepare_remote_pair", lambda *args, **kwargs:
        ProviderStageOutcome("prepare", True, {"bootstrap": object(), "guest_runtime": object()}))
    built = build_runtime(campaign=campaign, parent=parent, children={"aws": child},
        costs=costs, runtime=runtime, controller_session_id="fake-session", runner=runner,
        clock=clock, private_root=tmp_path / "private", repository_root=repository_root)
    result = run_lifecycle(ledger=built["ledger"], reservation_request=built["request"],
        admission_plan=built["plan"], allowance=built["allowance"],
        workflow_factory=built["workflow_factory"], clock=clock,
        recovery_path=built["recovery_path"], recovery_factory=built["recovery_factory"])
    provider_result = result.provider_results["aws"]
    assert "stabilize" in provider_result.values, provider_result
    assert provider_result.values["stabilize"].succeeded is True
    assert provider_result.values["stabilize"].evidence["elapsed_seconds"] >= 60
    assert clock.elapsed >= 60
    assert provider_result.values["cleanup"] is not None


def test_post_cleanup_batch_projects_all_selected_providers_before_sealing(tmp_path, repository_root):
    from cloud_network_benchmark.manifests import initialize_campaign
    from cloud_network_benchmark.contracts.admission import ReservationEvidence
    from cloud_network_benchmark.contracts.common import Evidence, StringEvidence
    from cloud_network_benchmark.orchestration import LifecycleResult, ProviderLifecycleResult
    from cloud_network_benchmark.lifecycle_projection import finalize_production_batch
    from cloud_network_benchmark.lifecycle_runtime import load_initialized_campaign
    from cloud_network_benchmark.contracts.validation import ValidatorInput
    from cloud_network_benchmark.validation import validate_bundle

    config = repository_root / "configs/tests/exp-903-three-provider-smoke.yaml"
    initialized = initialize_campaign(config, repository_root, tmp_path / "results",
        clock=lambda: NOW, token_source=lambda: "batch")
    parent_path = Path(initialized.parent_manifest_path)
    parent, children = load_initialized_campaign(parent_path, repository_root=repository_root,
        config_path=config)
    reservation = ReservationEvidence(schema_version=2, campaign_id=parent.campaign_id,
        reservation_id=Evidence[str](value="synthetic-batch-reservation"), state="reserved",
        reserved_cost_usd=Evidence[float](value=1), cap_started_at=Evidence[datetime](value=NOW),
        expires_at=Evidence[datetime](value=NOW + timedelta(hours=1)),
        cap_start_policy_id=StringEvidence(value="synthetic-policy"), source_path="synthetic-test.json",
        source_sha256="a" * 64)
    provider_results = {provider: ProviderLifecycleResult(provider=provider,
        execution_state="failed", primary_failure=f"synthetic {provider} stage failure")
        for provider in children}
    lifecycle = LifecycleResult(provider_results, completed=False,
        reservation_evidence=reservation, started_at=NOW, finished_at=NOW + timedelta(minutes=1))
    evaluated_at = NOW + timedelta(minutes=2)
    finalized = finalize_production_batch(parent_path=parent_path, children=children,
        parent=parent, lifecycle=lifecycle, repository_root=repository_root, evaluated_at=evaluated_at)
    assert set(finalized) == {"aws", "azure", "gcp"}
    saved_inputs = {}
    for provider, child in children.items():
        ref = next(row for row in parent.child_runs if str(row.provider) == provider)
        root = (repository_root / ref.result_path).resolve()
        saved = ValidatorInput.model_validate_json((root / "validation/input.json").read_text())
        saved_inputs[provider] = saved
        assert (root / "checksums.sha256").is_file()
    preliminary = {provider: validate_bundle(value, evaluated_at=evaluated_at)
        for provider, value in saved_inputs.items()}
    from cloud_network_benchmark.validation import evaluate_comparison
    compared = evaluate_comparison(list(saved_inputs.values()), list(preliminary.values()))
    for provider, value in saved_inputs.items():
        replay = compared[value.identity.run_id]
        assert replay.model_dump(mode="json") == finalized[provider][0].model_dump(mode="json")
    assert Path(initialized.parent_manifest_path).is_file()
