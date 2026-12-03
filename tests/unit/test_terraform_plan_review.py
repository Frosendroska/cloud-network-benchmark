"""Real review boundary; only external commands and operator are simulated."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from cloud_network_benchmark.contracts.execution import CommandRequest, CommandResult
from cloud_network_benchmark import terraform_plan as tp

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 14, tzinfo=timezone.utc)


def result(req, stdout="", failed=False):
    return CommandResult(action_id=req.action_id, outcome="failed" if failed else "succeeded", started_at=NOW,
                         finished_at=NOW, duration_seconds=0, exit_code=1 if failed else 0, stdout=stdout, stderr="")


def scope(provider, root, scenario="same_zone"):
    if provider == "gcp":
        v = dict(project_id="review-project", zone_a="europe-north1-c", zone_b="europe-north1-c")
        if root == "pair":
            v.update(name_a="scope-a", name_b="scope-b", template_a="projects/review-project/global/instanceTemplates/a?uniqueId=101", template_b="projects/review-project/global/instanceTemplates/b?uniqueId=102", cleanup_mode=False)
            r = {"terraform_data.scope_guard": {"input": v["project_id"]}}
            for role in ("a", "b"):
                r["google_compute_instance_from_template.vm_" + role] = {"project": v["project_id"], "zone": v["zone_" + role], "name": v["name_" + role], "source_instance_template": v["template_" + role]}
            return v, r
        v.update(namespace="scope", scenario=scenario, placement_policy_name="registered-s3-policy" if scenario == "placement_optimization" else "", controller_cidr="203.0.113.4/32", public_key="fixture-public-key", labels={"cnb-run": "run", "cnb-deploy": "deploy"}, expiry_time="2026-11-14T00:20:00Z", image_a="projects/ubuntu-os-cloud/global/images/ubuntu-2404-noble-amd64-v20261105", image_b="projects/ubuntu-os-cloud/global/images/ubuntu-2404-noble-amd64-v20261105")
        if scenario == "inter_region": v["zone_b"] = "europe-west2-a"
        ips = ["10.80.1.10", "10.81.1.11" if scenario == "inter_region" else "10.80.1.11"]
        r = {"terraform_data.scope_guard": {"input": v["project_id"]}, "google_compute_network.attempt": {"project": v["project_id"], "name": "scope-net", "auto_create_subnetworks": False, "mtu": 1460}, "google_compute_subnetwork.a": {"project": v["project_id"], "name": "scope-a", "region": "europe-north1", "ip_cidr_range": "10.80.1.0/24"}}
        for name, sources, allow, tags in (("ssh", [v["controller_cidr"]], [{"protocol": "tcp", "ports": ["22"]}], []), ("listeners", [ips[0]+"/32"], [{"protocol": "tcp", "ports": ["5201"]}, {"protocol": "udp", "ports": ["11111"]}], ["scope-vm-b"]), ("pair_icmp", [ip+"/32" for ip in ips], [{"protocol": "icmp", "ports": []}], [])):
            r["google_compute_firewall."+name] = {"project": v["project_id"], "direction": "INGRESS", "source_ranges": sources, "allow": allow, "target_tags": tags}
        for i, role in enumerate(("a", "b")):
            r[f'google_compute_instance_template.role["vm_{role}"]'] = {"project": v["project_id"], "name": "scope-"+role, "machine_type": "n2-standard-4", "can_ip_forward": False, "labels": v["labels"], "scheduling": [{"provisioning_model": "STANDARD", "automatic_restart": False, "instance_termination_action": "STOP", "termination_time": v["expiry_time"]}], "disk": [{"source_image": v["image_"+role], "disk_size_gb": 32, "disk_type": "pd-balanced", "boot": True, "auto_delete": True}], "network_interface": [{"network_ip": ips[i], "nic_type": "GVNIC", "access_config": [{}]}], "reservation_affinity": [{"type": "NO_RESERVATION"}]}
        if scenario == "inter_region": r["google_compute_subnetwork.b[0]"] = {"project": v["project_id"], "name": "scope-b", "region": "europe-west2", "ip_cidr_range": "10.81.1.0/24"}
        if scenario == "placement_optimization": r["google_compute_resource_policy.compact[0]"] = {"project": v["project_id"], "name": v["placement_policy_name"], "region": "europe-north1", "group_placement_policy": [{"collocation": "COLLOCATED"}]}
        return v, r
    v = dict(account_id="238360820461", resource_namespace="scope", run_id="run-aws", deployment_id="run-aws-deployment")
    if root == "safety":
        v["region"] = "eu-north-1"
        name = "cnb-expiry-scope-"+hashlib.sha256(b"run-aws:run-aws-deployment:eu-north-1").hexdigest()[:24]
        trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "ssm.amazonaws.com"}, "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"aws:SourceAccount": v["account_id"]}, "ArnLike": {"aws:SourceArn": "arn:aws:ssm:eu-north-1:238360820461:automation-execution/*"}}}]}
        policy = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": ["ec2:DescribeInstances"], "Resource": "*"}, {"Effect": "Allow", "Action": ["ec2:StopInstances"], "Resource": "arn:aws:ec2:eu-north-1:238360820461:instance/*", "Condition": {"StringEquals": {"ec2:ResourceTag/cnb_run_id": v["run_id"], "ec2:ResourceTag/cnb_deployment_id": v["deployment_id"]}}}]}
        body = {"assumeRole": "{{ AutomationAssumeRole }}", "parameters": {k: {"type": "String"} for k in ("AutomationAssumeRole", "ExpiryTriggerUtc", "RunId", "DeploymentId", "Region")}, "mainSteps": [{"name": "waitUntilExpiry", "action": "aws:sleep", "inputs": {"Timestamp": "{{ ExpiryTriggerUtc }}"}}, {"name": "discoverAndStopOwnedInstances", "action": "aws:executeScript", "inputs": {"Runtime": "python3.11", "Handler": "handler", "Script": (ROOT/"terraform/aws/safety/expiry.py").read_text(), "InputPayload": {"run_id": "{{ RunId }}", "deployment_id": "{{ DeploymentId }}", "region": "{{ Region }}"}}, "timeoutSeconds": 330}]}
        return v, {"aws_iam_role.expiry": {"name": name, "assume_role_policy": json.dumps(trust)}, "aws_iam_role_policy.expiry": {"name": "cnb-expiry-stop-owned-instances", "policy": json.dumps(policy)}, "aws_ssm_document.expiry": {"name": name, "document_type": "Automation", "document_format": "JSON", "content": json.dumps(body)}}
    v.update(scenario=scenario, primary_region="eu-north-1", primary_zone="eu-north-1a", image_id_primary="ami-084df9e6ad4622caf", image_id_london="ami-fixture-london", controller_cidr="203.0.113.4/32", placement_group_name="scope-cluster")
    # Independently enumerated same-zone layout (no EIP, placement or London resources).
    names = ["terraform_data.account_guard", "aws_vpc.frankfurt", "aws_internet_gateway.frankfurt", "aws_route_table.frankfurt", "aws_subnet.a", "aws_route_table_association.a", "aws_security_group.vm_a", "aws_security_group.vm_b_frankfurt[0]", "aws_instance.vm_a", "aws_instance.vm_b_frankfurt[0]", "aws_ec2_tag.eni_a", "aws_ec2_tag.eni_a_deployment", "aws_ec2_tag.eni_b_frankfurt[0]", "aws_ec2_tag.eni_b_frankfurt_deployment[0]"]
    r = {name: {} for name in names}
    r["terraform_data.account_guard"] = {"input": v["account_id"]}
    r["aws_vpc.frankfurt"] = {"cidr_block": "10.60.0.0/16"}
    r["aws_subnet.a"] = {"cidr_block": "10.60.1.0/24", "availability_zone": "eu-north-1a", "map_public_ip_on_launch": True}
    for role, address in (("vm_a", "aws_instance.vm_a"), ("vm_b", "aws_instance.vm_b_frankfurt[0]")):
        r[address] = {"ami": v["image_id_primary"], "instance_type": "m7i.xlarge", "private_ip": "10.60.1.10" if role=="vm_a" else "10.60.1.11", "associate_public_ip_address": True, "user_data_replace_on_change": True, "root_block_device": [{"volume_size": 32, "volume_type": "gp3", "delete_on_termination": True}], "tags": {"cnb_run_id": v["run_id"], "cnb_deployment_id": v["deployment_id"], "cnb_role": role}}
    for role, address in (("vm_a", "aws_security_group.vm_a"), ("vm_b", "aws_security_group.vm_b_frankfurt[0]")):
        ingress = [{"protocol": "tcp", "from_port": 22, "to_port": 22, "cidr_blocks": [v["controller_cidr"]]}, {"protocol": "icmp", "from_port": 8, "to_port": 0, "cidr_blocks": ["10.60.1.11/32" if role=="vm_a" else "10.60.1.10/32"]}]
        if role=="vm_b": ingress += [{"protocol": protocol, "from_port": port, "to_port": port, "cidr_blocks": ["10.60.1.10/32"]} for protocol, port in (("tcp",5201),("udp",11111))]
        r[address] = {"ingress": ingress}
    return v, r


def plan_document(v, resources, provider):
    return {"format_version": "1.2", "variables": {k: {"value": value} for k, value in v.items()}, "resource_changes": [{"mode": "managed", "address": address, "type": address.split(".")[0], "provider_name": "terraform.io/builtin/terraform" if address.startswith("terraform_data.") else "registry.terraform.io/hashicorp/"+("aws" if provider=="aws" else "google"), "change": {"actions": ["create"], "before": None, "after": attributes}} for address, attributes in resources.items()]}


@pytest.mark.parametrize("provider,root", [("aws","safety"),("aws","pair"),("gcp","protection"),("gcp","pair")])
def test_all_four_roots_have_exact_fresh_scope(provider, root):
    v, resources = scope(provider,root)
    checked = tp.validate_scope(plan_document(v,resources,provider), provider, ROOT/"terraform"/provider/root, v)
    assert len(checked) == len(resources)


def test_gcp_s3_plan_requires_registered_policy_name():
    v, resources = scope("gcp", "protection", "placement_optimization")
    accepted = plan_document(v, resources, "gcp")
    tp.validate_scope(accepted, "gcp", ROOT/"terraform/gcp/protection", v)
    wrong = deepcopy(accepted)
    policy = next(item for item in wrong["resource_changes"] if item["address"] == "google_compute_resource_policy.compact[0]")
    policy["change"]["after"]["name"] = v["namespace"] + "-compact"
    with pytest.raises(tp.PlanReviewError, match="GCP compact policy"):
        tp.validate_scope(wrong, "gcp", ROOT/"terraform/gcp/protection", v)


def test_gcp_pair_review_binds_cleanup_mode_default_and_rejects_cleanup_plan():
    variables, resources = scope("gcp", "pair")
    approved = plan_document(variables, resources, "gcp")
    assert len(tp.validate_scope(approved, "gcp", ROOT/"terraform/gcp/pair", variables)) == 3

    cleanup_plan = deepcopy(approved)
    cleanup_plan["variables"]["cleanup_mode"]["value"] = True
    with pytest.raises(tp.PlanReviewError, match="saved plan differs from approved input variables"):
        tp.validate_scope(cleanup_plan, "gcp", ROOT/"terraform/gcp/pair", variables)


def test_aws_expiry_scope_binds_optional_permissions_boundary_to_configured_account():
    v, resources = scope("aws", "safety")
    boundary = f"arn:aws:iam::{v['account_id']}:policy/cnb/ExpiryBoundary"
    v["expiry_role_permissions_boundary_arn"] = boundary
    resources["aws_iam_role.expiry"]["permissions_boundary"] = boundary
    resources["aws_iam_role.expiry"]["tags"] = {
        "cnb_run_id": v["run_id"], "cnb_deployment_id": v["deployment_id"]}
    plan = plan_document(v, resources, "aws")
    assert len(tp.validate_scope(plan, "aws", ROOT/"terraform/aws/safety", v)) == 3

    changed = deepcopy(resources)
    changed["aws_iam_role.expiry"]["permissions_boundary"] = f"arn:aws:iam::{v['account_id']}:policy/Other"
    with pytest.raises(tp.PlanReviewError, match="permissions boundary"):
        tp.validate_scope(plan_document(v, changed, "aws"), "aws", ROOT/"terraform/aws/safety", v)

    foreign = deepcopy(v)
    foreign["expiry_role_permissions_boundary_arn"] = "arn:aws:iam::111122223333:policy/Other"
    foreign_resources = deepcopy(resources)
    foreign_resources["aws_iam_role.expiry"]["permissions_boundary"] = foreign["expiry_role_permissions_boundary_arn"]
    with pytest.raises(tp.PlanReviewError, match="configured account"):
        tp.validate_scope(plan_document(foreign, foreign_resources, "aws"), "aws", ROOT/"terraform/aws/safety", foreign)

    for mutation in ("wrong_account", "wrong_boundary", "missing_tag", "wrong_tag_value"):
        changed = deepcopy(plan)
        role = next(item for item in changed["resource_changes"]
                    if item["address"] == "aws_iam_role.expiry")["change"]["after"]
        if mutation == "wrong_account":
            role["permissions_boundary"] = "arn:aws:iam::999999999999:policy/cnb/ExpiryBoundary"
        elif mutation == "wrong_boundary":
            role["permissions_boundary"] = f"arn:aws:iam::{v['account_id']}:policy/cnb/Other"
        elif mutation == "missing_tag":
            role["tags"].pop("cnb_deployment_id")
        else:
            role["tags"]["cnb_run_id"] = "another-run"
        with pytest.raises(tp.PlanReviewError):
            tp.validate_scope(changed, "aws", ROOT/"terraform/aws/safety", v)


def test_legacy_aws_safety_plan_accepts_only_declared_null_default():
    v, resources = scope("aws", "safety")
    plan = plan_document({**v, "expiry_role_permissions_boundary_arn": None}, resources, "aws")
    assert len(tp.validate_scope(plan, "aws", ROOT/"terraform/aws/safety", v)) == len(resources)


@pytest.mark.parametrize("extra", [
    {"unapproved_null_input": None},
    {"expiry_role_permissions_boundary_arn": "arn:aws:iam::111122223333:policy/Other"},
])
def test_aws_safety_plan_rejects_unexpected_variables(extra):
    v, resources = scope("aws", "safety")
    plan = plan_document({**v, **extra}, resources, "aws")
    with pytest.raises(tp.PlanReviewError):
        tp.validate_scope(plan, "aws", ROOT/"terraform/aws/safety", v)


@pytest.mark.parametrize("scenario,count", [("same_zone",8),("cross_zone",8),("placement_optimization",9),("inter_region",9)])
def test_gcp_protection_scenario_scope(scenario,count):
    v,r = scope("gcp","protection",scenario)
    assert len(tp.validate_scope(plan_document(v,r,"gcp"),"gcp",ROOT/"terraform/gcp/protection",v)) == count


@pytest.mark.parametrize("mutation", ["extra","missing","update","delete","replace","noop","drift","variables","provider","import","deferred"])
def test_rejects_unreviewable_resource_or_input_changes(mutation):
    v,r = scope("gcp","pair")
    p = plan_document(v,r,"gcp")
    item = p["resource_changes"][1]
    if mutation == "extra": p["resource_changes"].append({**deepcopy(item),"address":"google_compute_disk.unapproved"})
    elif mutation == "missing": p["resource_changes"].pop()
    elif mutation in {"update","delete","replace","noop"}: item["change"]["actions"] = {"update":["update"],"delete":["delete"],"replace":["delete","create"],"noop":["no-op"]}[mutation]
    elif mutation == "drift": p["resource_drift"] = [item]
    elif mutation == "variables": p["variables"]["project_id"]["value"] = "foreign"
    elif mutation == "provider": item["provider_name"] = "unapproved/provider"
    elif mutation == "import": item["change"]["importing"] = {"id":"foreign"}
    elif mutation == "deferred": p["deferred_changes"] = [item]
    with pytest.raises(tp.PlanReviewError): tp.validate_scope(p,"gcp",ROOT/"terraform/gcp/pair",v)


@pytest.mark.parametrize("provider,root,address,path,value", [
    ("aws","pair","aws_instance.vm_a",("instance_type",),"m7i.2xlarge"),
    ("aws","pair","aws_instance.vm_a",("ami",),"ami-unapproved"),
    ("aws","pair","aws_instance.vm_a",("root_block_device",0,"volume_size"),64),
    ("aws","pair","aws_instance.vm_a",("associate_public_ip_address",),False),
    ("aws","pair","aws_subnet.a",("availability_zone",),"eu-west-2a"),
    ("aws","pair","aws_security_group.vm_a",("ingress",0,"cidr_blocks"),["0.0.0.0/0"]),
    ("aws","safety","aws_iam_role_policy.expiry",("policy",),'{"Statement":[]}'),
    ("gcp","pair","google_compute_instance_from_template.vm_b",("source_instance_template",),"foreign"),
    ("gcp","pair","google_compute_instance_from_template.vm_a",("project",),"foreign"),
    ("gcp","protection",'google_compute_instance_template.role["vm_a"]',("disk",0,"disk_size_gb"),64),
    ("gcp","protection",'google_compute_instance_template.role["vm_a"]',("scheduling",0,"instance_termination_action"),"DELETE"),
    ("gcp","protection",'google_compute_instance_template.role["vm_a"]',("scheduling",0,"termination_time"),"later"),
    ("gcp","protection",'google_compute_instance_template.role["vm_b"]',("network_interface",0,"access_config"),[{},{}]),
    ("gcp","protection","google_compute_firewall.ssh",("source_ranges",),["0.0.0.0/0"]),
])
def test_critical_provider_scope_drift(provider,root,address,path,value):
    v,r = scope(provider,root)
    target = r[address]
    for key in path[:-1]: target = target[key]
    target[path[-1]] = value
    with pytest.raises(tp.PlanReviewError): tp.validate_scope(plan_document(v,r,provider),provider,ROOT/"terraform"/provider/root,v)


class SavedPlanRunner:
    def __init__(self, document): self.document, self.requests = document, []
    def run(self, req):
        self.requests.append(req)
        if "plan" in req.argv:
            Path(next(a.split("=",1)[1] for a in req.argv if a.startswith("-out="))).write_bytes(b"actual-saved-plan-fixture")
        return result(req, json.dumps(self.document) if "show" in req.argv else "")


def request(tmp_path, provider="gcp", root="pair"):
    v,r = scope(provider,root)
    variables = tmp_path/"vars.json"
    variables.write_text(json.dumps(v))
    state = tmp_path/"terraform.tfstate"
    return CommandRequest(action_id=f"{provider}-{root}-apply",action_type="provider_control",argv=["terraform",f"-chdir={ROOT/'terraform'/provider/root}","apply","-input=false","-auto-approve",f"-state={state}",f"-var-file={variables}"],cwd=str(tmp_path),timeout_seconds=60), SavedPlanRunner(plan_document(v,r,provider))


def approve(directory,binding,_deadline):
    receipt = {"decision":"approved", "binding":binding, "reviewer":"offline fixture", "inspection":"checked complete JSON and approved source scope"}
    (directory/"operator-review.json").write_text(json.dumps(receipt))
    return tp.await_review_original(directory,binding,_deadline)


@pytest.fixture
def operator(monkeypatch):
    monkeypatch.setattr(tp,"await_review_original",tp.await_review,raising=False)
    monkeypatch.setattr(tp,"await_review",approve)


@pytest.mark.parametrize("provider,root",[("aws","safety"),("aws","pair"),("gcp","protection"),("gcp","pair")])
def test_applies_exact_reviewed_binary_without_vars_or_replanning(tmp_path,operator,provider,root):
    req,runner = request(tmp_path,provider,root)
    assert tp.reviewed_apply(req,runner.run).outcome == "succeeded"
    assert [r.argv[2] for r in runner.requests] == ["plan","show","apply"]
    planned = next(a.split("=",1)[1] for a in runner.requests[0].argv if a.startswith("-out="))
    state_arg = next(a for a in req.argv if a.startswith("-state="))
    assert runner.requests[-1].argv == [*req.argv[:2],"apply","-input=false",state_arg,planned]
    directory=Path(planned).parent
    evidence=json.loads((directory/"review-request.json").read_text())
    assert evidence["plan_sha256"] == hashlib.sha256(Path(planned).read_bytes()).hexdigest()
    assert json.loads((directory/"accepted-review.json").read_text())["binding"] == evidence
    assert all(p.stat().st_mode & 0o077 == 0 for p in directory.iterdir())
    assert directory.stat().st_mode & 0o077 == 0
    assert runner.requests[-1].timeout_seconds <= runner.requests[0].timeout_seconds


def test_reviewed_apply_accepts_legacy_aws_safety_tfvars_with_null_default(tmp_path, operator):
    req, runner = request(tmp_path, "aws", "safety")
    v, resources = scope("aws", "safety")
    runner.document = plan_document({**v, "expiry_role_permissions_boundary_arn": None}, resources, "aws")
    assert tp.reviewed_apply(req, runner.run).outcome == "succeeded"
    assert [item.argv[2] for item in runner.requests] == ["plan", "show", "apply"]


def test_missing_operator_receipt_never_applies_and_preserves_files(tmp_path):
    req,runner=request(tmp_path)
    with pytest.raises(tp.PlanReviewError,match="inspection required"): tp.reviewed_apply(req,runner.run)
    assert [r.argv[2] for r in runner.requests] == ["plan","show"]
    directory=next(tmp_path.glob("*-review-*"))
    assert {p.name for p in directory.iterdir()} >= {"saved.tfplan","saved-plan.json","review-request.json","failure.json"}


@pytest.mark.parametrize("field",["plan_sha256","json_sha256","variables_sha256","source_sha256","state_sha256","action_id","scope"])
def test_receipt_rejects_mismatched_binding(tmp_path,monkeypatch,field):
    original=tp.await_review
    def mismatched(directory,binding,deadline):
        bad={**binding,field:"different"}
        (directory/"operator-review.json").write_text(json.dumps({"decision":"approved","binding":bad,"reviewer":"fixture","inspection":"checked"}))
        return original(directory,binding,deadline)
    monkeypatch.setattr(tp,"await_review",mismatched)
    req,runner=request(tmp_path)
    with pytest.raises(tp.PlanReviewError,match="bound to different"): tp.reviewed_apply(req,runner.run)
    assert not any("apply" in r.argv for r in runner.requests)


@pytest.mark.parametrize("target",["binary","json","vars","state"])
def test_tampering_after_review_blocks_apply(tmp_path,monkeypatch,target):
    def tamper(directory,binding,deadline):
        path={"binary":directory/"saved.tfplan","json":directory/"saved-plan.json","vars":tmp_path/"vars.json","state":tmp_path/"terraform.tfstate"}[target]
        path.write_bytes(b"changed")
        return {"decision":"approved","binding":binding,"reviewer":"fixture","inspection":"checked"}
    monkeypatch.setattr(tp,"await_review",tamper)
    req,runner=request(tmp_path)
    with pytest.raises(tp.PlanReviewError,match="artifact hashes"): tp.reviewed_apply(req,runner.run)
    assert not any("apply" in r.argv for r in runner.requests)


def test_operator_wait_cannot_extend_command_deadline(tmp_path,monkeypatch):
    elapsed=[0.0]
    monkeypatch.setattr(tp.time,"monotonic",lambda:elapsed[0])
    def late_review(directory,binding,deadline):
        elapsed[0]=61
        return {"decision":"approved","binding":binding,"reviewer":"fixture","inspection":"checked"}
    monkeypatch.setattr(tp,"await_review",late_review)
    req,runner=request(tmp_path)
    with pytest.raises(tp.PlanReviewError,match="deadline elapsed"): tp.reviewed_apply(req,runner.run,review_seconds=600)
    assert not any("apply" in r.argv for r in runner.requests)


@pytest.mark.parametrize("review_seconds,expected_deadline", [(0, 160.0), (5, 105.0)])
def test_review_window_uses_legacy_request_budget_or_explicit_manual_window(
        tmp_path, monkeypatch, review_seconds, expected_deadline):
    monkeypatch.setattr(tp.time, "monotonic", lambda: 100.0)
    original_await = tp.await_review
    observed = []

    def approve(directory, binding, deadline):
        observed.append(deadline)
        (directory / "operator-review.json").write_text(json.dumps({
            "decision": "approved", "binding": binding,
            "reviewer": "offline fixture", "inspection": "checked complete JSON and approved source scope"}))
        return original_await(directory, binding, deadline)

    monkeypatch.setattr(tp, "await_review", approve)
    req, runner = request(tmp_path)
    tp.reviewed_apply(req, runner.run, review_seconds=review_seconds)
    assert observed == [expected_deadline]
    assert runner.requests[-1].argv[2] == "apply"


@pytest.mark.parametrize(("request_budget", "expected_apply_budget"), [(240, 120), (180, 60)])
def test_queued_review_debits_original_plan_queue_and_manual_budget(
        tmp_path, monkeypatch, request_budget, expected_apply_budget):
    elapsed = [100.0]
    wall_start = time.time()
    monkeypatch.setattr(tp.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(tp.time, "time", lambda: wall_start + elapsed[0] - 100.0)
    req, runner = request(tmp_path)
    req = req.model_copy(update={"timeout_seconds": request_budget})
    original_run = runner.run

    def timed_run(command):
        if command.argv[2] in {"plan", "show"}:
            elapsed[0] += 5
        return original_run(command)

    runner.run = timed_run
    # This represents the earlier normal parent's 55-second inspection while
    # this request waits for the campaign-wide review slot.
    monkeypatch.setattr(tp, "_review_admission_lock",
        lambda _path, _deadline: elapsed.__setitem__(0, elapsed[0] + 55))
    observed = {}

    def inspect(directory, binding, deadline):
        observed.update(binding=binding, deadline=deadline)
        publication_epoch = binding["review_published_at_utc_epoch"]
        os.utime(directory / "review-request.json", (publication_epoch, publication_epoch))
        assert binding["review_window_seconds"] == 120
        cutoff = tp.original_review_cutoff(directory, binding, publication_epoch + 120)
        assert cutoff <= binding["review_deadline_utc_epoch"]
        assert cutoff <= publication_epoch + 120
        elapsed[0] += 55  # a complete second normal root review
        return {"decision": "approved", "binding": binding,
            "reviewer": "offline fixture", "inspection": "full bounded payload reviewed"}

    monkeypatch.setattr(tp, "await_review", inspect)
    result = tp.reviewed_apply(req, runner.run, review_seconds=120,
        command_timeout_seconds=120, review_admission_path=tmp_path / "review.lock")
    assert result.outcome == "succeeded"
    assert runner.requests[-1].argv[2] == "apply"
    assert runner.requests[-1].timeout_seconds == expected_apply_budget
    assert observed["deadline"] == min(100.0 + request_budget, 165.0 + 120)


@pytest.mark.parametrize(("registration_deadline", "expect_all_gates"), [(900, True), (300, False)])
def test_six_child_protection_then_pair_reviews_fit_only_original_stages(
        tmp_path, monkeypatch, registration_deadline, expect_all_gates):
    """Six serialized 55s inspections consume the sourced stage clock; commands stay <=120s."""
    elapsed = [0.0]
    wall_start = time.time()
    monkeypatch.setattr(tp.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(tp.time, "time", lambda: wall_start + elapsed[0])
    original_private = tp._private
    def private_at_fake_publication(path, content):
        original_private(path, content)
        if path.name == "review-request.json":
            published = json.loads(content)["review_published_at_utc_epoch"]
            os.utime(path, (published, published))
    monkeypatch.setattr(tp, "_private", private_at_fake_publication)
    review_calls = []
    failures = []

    def run_stage(stage_name, stage_deadline):
        completed = 0
        for child in range(6):
            child_dir = tmp_path / f"{stage_name}-{child}"
            child_dir.mkdir()
            req, runner = request(child_dir)
            starting = elapsed[0]
            req = req.model_copy(update={"timeout_seconds": max(1, stage_deadline - starting)})
            real_run = runner.run

            def timed_run(command):
                assert command.timeout_seconds <= 120
                if command.argv[2] in {"plan", "show"}:
                    elapsed[0] += 5
                return real_run(command)

            runner.run = timed_run

            def inspect(directory, binding, deadline):
                review_calls.append((stage_name, child, deadline))
                elapsed[0] += 55
                if elapsed[0] >= min(starting + req.timeout_seconds, stage_deadline):
                    return {"decision": "approved", "binding": binding,
                        "reviewer": "offline fixture", "inspection": "late review"}
                return {"decision": "approved", "binding": binding,
                    "reviewer": "offline fixture", "inspection": "bounded complete review"}

            monkeypatch.setattr(tp, "await_review", inspect)
            try:
                tp.reviewed_apply(req, runner.run, review_seconds=120,
                    command_timeout_seconds=120,
                    review_admission_path=tmp_path / f"{stage_name}.lock")
            except tp.PlanReviewError as exc:
                failures.append((stage_name, child, str(exc)))
                assert not any(command.argv[2] == "apply" for command in runner.requests)
                assert not next(child_dir.glob("*-review-*")).joinpath("accepted-review.json").exists()
                return completed
            assert runner.requests[-1].argv[2] == "apply"
            assert runner.requests[-1].timeout_seconds <= 120
            completed += 1
        return completed

    protection = run_stage("protection", registration_deadline)
    if expect_all_gates:
        assert protection == 6, failures
        # Pair gates use the original cumulative registration + provision cap.
        pair = run_stage("pair", 1800)
        assert pair == 6
        assert len(review_calls) == 12
        assert elapsed[0] < 1800
    else:
        assert protection < 6
        assert failures


@pytest.mark.parametrize(("stage", "overall", "stop", "expected"), [
    ("registration", 3100.0, 2600.0, 1000.0),
    ("provision", 3100.0, 2600.0, 1900.0),
    ("provision", 1500.0, 2600.0, 1500.0),
    ("provision", 3100.0, 1700.0, 1700.0),
])
def test_review_stage_deadline_preserves_original_stage_overall_and_stop_caps(
        stage, overall, stop, expected):
    assert tp.workflow_review_stage_deadline(cap_started_monotonic=100.0,
        registration_allowance_seconds=900, provision_allowance_seconds=900,
        stage=stage, overall_deadline=overall, stop_deadline=stop) == expected


def test_failure_profile_review_deadline_keeps_300_second_registration_stage():
    assert tp.workflow_review_stage_deadline(cap_started_monotonic=100.0,
        registration_allowance_seconds=300, provision_allowance_seconds=900,
        stage="registration", overall_deadline=3100.0, stop_deadline=2600.0) == 400.0


def test_receipt_after_finite_review_cutoff_never_reaches_apply(tmp_path, monkeypatch):
    elapsed = [100.0]
    monkeypatch.setattr(tp.time, "monotonic", lambda: elapsed[0])
    req, runner = request(tmp_path)
    req = req.model_copy(update={"timeout_seconds": 240})

    def late_receipt(directory, binding, deadline):
        (directory / "operator-review.json").write_text(json.dumps({
            "decision": "approved", "binding": binding,
            "reviewer": "offline fixture", "inspection": "completed"}))
        elapsed[0] = deadline + 0.1
        return {"decision": "approved", "binding": binding,
            "reviewer": "offline fixture", "inspection": "completed"}

    monkeypatch.setattr(tp, "await_review", late_receipt)
    with pytest.raises(tp.PlanReviewError, match="review cutoff"):
        tp.reviewed_apply(req, runner.run, review_seconds=50)
    assert not any(command.argv[2] == "apply" for command in runner.requests)
    assert not next(tmp_path.glob("*-review-*")).joinpath("accepted-review.json").exists()


def test_machine_authority_ignores_human_review_timeout_but_keeps_request_deadline(tmp_path, monkeypatch):
    elapsed = [100.0]
    monkeypatch.setattr(tp.time, "monotonic", lambda: elapsed[0])
    req, runner = request(tmp_path)
    req = req.model_copy(update={"timeout_seconds": 240})
    private_root = tmp_path / "private"
    private_root.mkdir()
    authority = {"authority_ref": {"path": "unused", "sha256": "a" * 64},
        "entry_id": "V-S1", "stage_id": "stage", "draft_sha256": "b" * 64,
        "scope_sha256": "c" * 64, "implementation_source_sha256": "d" * 64,
        "config_sha256": "e" * 64, "runtime_sha256": "f" * 64,
        "private_root": str(private_root), "reservation_expires_at": "2026-12-01T00:00:00Z"}

    def decide(**_kwargs):
        elapsed[0] = 200.0  # Past review_seconds=50, before the request deadline at 340.
        return {"decision": "approved", "decision_type": "fixture"}

    monkeypatch.setattr("cloud_network_benchmark.acceptance_plan_authority.machine_decision", decide)
    result = tp.reviewed_apply(req, runner.run, review_seconds=50, machine_authority=authority)
    assert result.outcome == "succeeded"
    assert [row.argv[2] for row in runner.requests] == ["plan", "show", "apply"]

    elapsed[0] = 100.0
    deadline_root = tmp_path / "deadline"
    deadline_root.mkdir()
    req, runner = request(deadline_root)
    req = req.model_copy(update={"timeout_seconds": 240})
    private_root = tmp_path / "deadline-private"
    private_root.mkdir()
    authority["private_root"] = str(private_root)

    def expire(**_kwargs):
        elapsed[0] = 341.0
        return {"decision": "approved", "decision_type": "fixture"}

    monkeypatch.setattr("cloud_network_benchmark.acceptance_plan_authority.machine_decision", expire)
    with pytest.raises(tp.PlanReviewError, match="original apply deadline"):
        tp.reviewed_apply(req, runner.run, review_seconds=50, machine_authority=authority)
    assert not any(row.argv[2] == "apply" for row in runner.requests)


@pytest.mark.parametrize("condition", ["late", "cancelled", "request_mutated"])
def test_manual_receipt_helper_rejects_late_cancelled_or_mutated_review(
        tmp_path, monkeypatch, condition):
    elapsed = [100.0]
    wall_start = time.time()
    monkeypatch.setattr(tp.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(tp.time, "time", lambda: wall_start + elapsed[0] - 100.0)
    req, runner = request(tmp_path)
    req = req.model_copy(update={"timeout_seconds": 240})
    request_hashes = []

    def invoke_helper(directory, binding, deadline):
        request_path = directory / "review-request.json"
        publication = binding["review_published_at_utc_epoch"]
        os.utime(request_path, (publication, publication))
        request_hash = hashlib.sha256(request_path.read_bytes()).hexdigest()
        request_hashes.append((directory, request_hash))
        if condition == "late":
            elapsed[0] = deadline + 1
        elif condition == "cancelled":
            (directory / "review-cancelled.json").write_text("{}")
        else:
            request_path.write_text("{}")
        return tp.record_operator_review(directory, request_hash, "offline reviewer", "checked", deadline_utc_epoch=deadline)

    monkeypatch.setattr(tp, "await_review", invoke_helper)
    with pytest.raises(tp.PlanReviewError):
        tp.reviewed_apply(req, runner.run, review_seconds=50,
            review_admission_path=tmp_path / "review.lock")
    directory = request_hashes[0][0]
    assert not (directory / "operator-review.json").exists()
    assert not any(command.argv[2] == "apply" for command in runner.requests)


def test_saved_apply_uses_fresh_provider_budget_after_review(tmp_path, monkeypatch):
    def approve(directory, binding, deadline):
        return {"decision":"approved","binding":binding,"reviewer":"fixture","inspection":"checked"}
    monkeypatch.setattr(tp,"await_review",approve)
    req,runner=request(tmp_path)
    result=tp.reviewed_apply(req,runner.run,apply_timeout_seconds=20,before_apply=lambda:12.5)
    assert result.outcome == "succeeded"
    assert runner.requests[-1].timeout_seconds == pytest.approx(12.5)


def test_saved_apply_rejects_missing_split_deadline_callback(tmp_path):
    req,runner=request(tmp_path)
    with pytest.raises(tp.PlanReviewError,match="both a stage ceiling"):
        tp.reviewed_apply(req,runner.run,apply_timeout_seconds=20)
    assert runner.requests == []


def test_saved_apply_fails_closed_when_provider_budget_elapsed(tmp_path,monkeypatch):
    def approve(directory, binding, deadline):
        return {"decision":"approved","binding":binding,"reviewer":"fixture","inspection":"checked"}
    monkeypatch.setattr(tp,"await_review",approve)
    req,runner=request(tmp_path)
    with pytest.raises(tp.PlanReviewError,match="positive remaining provider budget"):
        tp.reviewed_apply(req,runner.run,apply_timeout_seconds=20,before_apply=lambda:0)
    assert not any("apply" in call.argv for call in runner.requests)


@pytest.mark.parametrize("provider,root",[("aws","safety"),("aws","pair"),("gcp","protection"),("gcp","pair")])
def test_provider_dispatch_requires_review_but_destroy_remains_accessible(tmp_path,provider,root):
    req,runner=request(tmp_path,provider,root)
    if provider == "aws":
        from tests.unit.test_aws_provider import make_settings
        from cloud_network_benchmark.providers.aws import AwsProviderDriver
        driver=AwsProviderDriver(runner,make_settings(tmp_path))
        run=lambda argv:driver._run(req.action_id,argv,60,cwd=tmp_path)
    else:
        from tests.unit.test_gcp_provider import settings
        from cloud_network_benchmark.providers.gcp import GcpProviderDriver
        driver=GcpProviderDriver(runner,settings(tmp_path))
        run=lambda argv:driver._run(req.action_id,argv,tmp_path,timeout=60)
    with pytest.raises(tp.PlanReviewError,match="inspection required"): run(req.argv)
    assert not any("apply" in r.argv for r in runner.requests)
    # Original owned recovery stays available without a review/financial receipt.
    destroy=["destroy" if a=="apply" else a for a in req.argv]
    assert run(destroy).outcome=="succeeded"
    assert "destroy" in runner.requests[-1].argv


@pytest.mark.parametrize("stage",["plan","show"])
def test_failed_external_plan_or_show_never_applies(tmp_path,stage):
    req,runner=request(tmp_path)
    def fail(command):
        response=runner.run(command)
        return result(command,response.stdout,failed=True) if stage in command.argv else response
    with pytest.raises(tp.PlanReviewError):tp.reviewed_apply(req,fail)
    assert not any("apply" in r.argv for r in runner.requests)


def test_source_hash_binds_child_source_and_lock(tmp_path):
    root=tmp_path/"terraform"
    root.mkdir()
    for name in ("main.tf","expiry.py",".terraform.lock.hcl"):
        p=root/name
        p.write_text("original")
        original=tp.source_hash(root)
        p.write_text("modified")
        assert tp.source_hash(root)!=original


def test_operator_recipe_publishes_receipt_for_exact_inspected_request(tmp_path,monkeypatch):
    original=tp.await_review
    def inspect(directory,binding,deadline):
        request_hash=hashlib.sha256((directory/"review-request.json").read_bytes()).hexdigest()
        assert tp.main([str(directory),"--request-sha256",request_hash,"--reviewer","offline operator","--inspection","checked scope, unknowns and support resources against approved source"])==0
        return original(directory,binding,deadline)
    monkeypatch.setattr(tp,"await_review",inspect)
    req,runner=request(tmp_path)
    assert tp.reviewed_apply(req,runner.run).outcome=="succeeded"


def test_recursive_financial_binding_includes_actual_child_roots(tmp_path):
    from types import SimpleNamespace
    from cloud_network_benchmark.lifecycle_runtime import _financial_runtime_binding
    from cloud_network_benchmark.contracts.common import StringEvidence
    tf=tmp_path/"terraform/aws/safety"
    tf.mkdir(parents=True)
    for name in ("main.tf","expiry.py",".terraform.lock.hcl"):(tf/name).write_text("fixture")
    bootstrap=tmp_path/"cloud-init.yaml"
    bootstrap.write_text("fixture")
    runtime={"providers":{"aws":{"bootstrap_template":bootstrap,"terraform_directory":tf.parent,"sources":{}}}}
    child=SimpleNamespace(config_provenance=SimpleNamespace(implementation_git_commit=StringEvidence(value="a"*40)))
    binding=_financial_runtime_binding(runtime,{"aws":child})
    paths={item["path"] for item in binding["sources"]}
    assert all(str(tf/name) in paths for name in ("main.tf","expiry.py",".terraform.lock.hcl"))
    assert any(path.endswith("/terraform_plan.py") for path in paths)


def test_gcp_fractional_deadline_is_not_rounded_up(tmp_path,monkeypatch):
    from cloud_network_benchmark.providers.gcp import GcpProviderDriver
    from tests.unit.test_gcp_provider import settings
    runner=SavedPlanRunner({})
    driver=GcpProviderDriver(runner,settings(tmp_path))
    monkeypatch.setattr(tp.time,"monotonic",lambda:10.0)
    driver._deadline=10.25
    driver._run("gcp-read-only-fixture",["gcloud","fixture"],tmp_path)
    assert runner.requests[-1].timeout_seconds==0.25


def test_operator_rejection_never_applies(tmp_path,monkeypatch):
    original=tp.await_review
    def rejected(directory,binding,deadline):
        (directory/"operator-review.json").write_text(json.dumps({"decision":"rejected","binding":binding,"reviewer":"fixture","inspection":"unexpected scope"}))
        return original(directory,binding,deadline)
    monkeypatch.setattr(tp,"await_review",rejected)
    req,runner=request(tmp_path)
    with pytest.raises(tp.PlanReviewError,match="rejected"):tp.reviewed_apply(req,runner.run)
    assert not any("apply" in r.argv for r in runner.requests)
