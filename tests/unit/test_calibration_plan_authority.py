import hashlib
import json

import pytest
from datetime import datetime, timezone
from pathlib import Path

from cloud_network_benchmark import calibration_plan_authority as authority


def _instruction_source():
    return {
        "kind": "genuine-human-CAL-replacement-automatic-plan-and-independent-start-decision",
        "does_not_apply_funding_or_launch": True,
        "bounded_operator_interpretation": {
            "replacement_paid_CAL_executions": 1,
            "same_all_cloud_S1_profile": True,
            "resource_lifetime_seconds": 5100,
            "provider_case_max_eur": "8",
            "new_archive_max_eur": "1.44",
            "complete_case_max_eur": "9.44",
            "total_and_cumulative_cash_ceiling_eur": "1000",
            "new_reserve_release_eur": "0",
            "automatic_saved_plan_checks_for_exact_CAL_scope": True,
            "deterministic_saved_plan_checks_required_for_future_launches": True,
            "manual_or_chat_review_fallback_allowed": False,
            "independently_ready_protected_CAL_clouds_may_start": True,
            "prior_CAL09_liabilities_remain_unknown_and_retained": True,
        },
    }


def test_source02_preflight_requires_exact_human_source_and_policy(tmp_path, monkeypatch):
    path = tmp_path / "source-02.json"
    path.write_text(json.dumps(_instruction_source()), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(authority, "SOURCE_SHA256", digest)

    loaded = authority.validate_instruction_source({"path": str(path), "sha256": digest})
    assert loaded["kind"] == "genuine-human-CAL-replacement-automatic-plan-and-independent-start-decision"
    with pytest.raises(ValueError, match="missing or changed"):
        authority.validate_instruction_source({"path": str(path), "sha256": "0" * 64})

    changed = _instruction_source()
    changed["bounded_operator_interpretation"]["manual_or_chat_review_fallback_allowed"] = True
    path.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ValueError, match="missing or changed"):
        authority.validate_instruction_source({"path": str(path), "sha256": digest})


def test_actual_source02_is_accepted_before_native_preflight():
    from pathlib import Path

    path = Path("/etc/cloud-network-benchmark/unbound-evidence/fixture/genuine-human-CAL-replacement-02.json")
    if not path.is_file():
        pytest.skip("protected Source 02 is not present in this checkout environment")
    source = authority.validate_instruction_source({"path": str(path), "sha256": authority.SOURCE_SHA256})
    assert source["source_message"]["message_id"] == "msg_01a22b69-6ff8-7e61-9864-cdd0ba9bef87"


def _machine_fixture(tmp_path, monkeypatch):
    from cloud_network_benchmark.campaign_draft import _canonical_digest, _repository_sources
    from cloud_network_benchmark.terraform_plan import source_hash

    source_path = tmp_path / "source.json"
    source_path.write_text(json.dumps(_instruction_source()), encoding="utf-8")
    source_sha = hashlib.sha256(source_path.read_bytes()).hexdigest()
    monkeypatch.setattr(authority, "SOURCE_SHA256", source_sha)
    repository = tmp_path / "repo"
    for path in (repository / "src", repository / "configs", repository / "terraform" / "gcp" / "pair"):
        path.mkdir(parents=True, exist_ok=True)
    (repository / "src" / "sample.py").write_text("original\n", encoding="utf-8")
    (repository / "terraform" / "gcp" / "pair" / "main.tf").write_text("# fixture\n", encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir()
    gcp_root = repository / "terraform" / "gcp" / "pair"
    template_path = "/compute/v1/projects/synthetic-project/global/instanceTemplates/template-a"
    variables = {"project_id": "synthetic-project",
        "template_a": "https://compute.googleapis.com/compute/v1/projects/synthetic-project/global/instanceTemplates/template-a?uniqueId=1"}
    providers = {}
    for provider, roots in {"aws": {"safety", "pair"}, "azure": {"expiry", "pair"},
            "gcp": {"protection", "pair"}}.items():
        terraform_dir = repository / "terraform" / provider
        for root_name in roots:
            (terraform_dir / root_name).mkdir(parents=True, exist_ok=True)
        root_map = {}
        for root_name in roots:
            root = terraform_dir / root_name
            binding = {"exact": {}, "required": []}
            if provider == "gcp" and root_name == "pair":
                binding = {"exact": {"project_id": "synthetic-project"}, "required": ["project_id"],
                    "template_paths": {"template_a": template_path}}
            root_map[root_name] = {"root": str(root), "terraform_source_sha256": source_hash(root),
                "identity_binding": binding}
        providers[provider] = {"identity": {"aws": "123456789012", "azure": "subscription",
            "gcp": "synthetic-project"}[provider], "terraform_directory": str(terraform_dir),
            "private_state_root": str(private / provider), "roots": root_map}
    impl_sha = _canonical_digest(_repository_sources([{"repository_root": str(repository)}]))
    authority_doc = {"schema_version": 1, "authority_type": authority.AUTHORITY_TYPE,
        "plan_policy_id": authority.PLAN_POLICY, "source_ref": {"path": str(source_path), "sha256": source_sha},
        "stage_id": "stage-cal", "draft_sha256": "d" * 64, "scope_sha256": "s" * 64,
        "implementation_source_sha256": impl_sha, "config_sha256": "c" * 64,
        "runtime_sha256": "r" * 64, "schedule_sha256": None, "scheduled_start": None,
        "repository_root": str(repository), "entry_id": "CAL-S1", "providers": providers}
    authority_path = private / "authority.json"
    authority_path.write_text(json.dumps(authority_doc), encoding="utf-8")
    authority_path.chmod(0o600)
    binding = {"root": str(gcp_root), "state": str(private / "gcp" / "pair.tfstate"),
        "action_id": "gcp-pair-apply", "source_sha256": source_hash(gcp_root),
        "state_sha256": None, "variables_sha256": "v" * 64, "plan_sha256": "p" * 64,
        "json_sha256": "j" * 64, "scope": [{"address": "google_compute_instance_template.vm_a", "actions": ["create"]}]}
    args = {"authority_ref": {"path": str(authority_path), "sha256": hashlib.sha256(authority_path.read_bytes()).hexdigest(),
            "reservation_expires_at": "2026-12-01T00:00:00Z"}, "binding": binding,
        "variables": variables, "provider": "gcp", "entry_id": "CAL-S1", "stage_id": "stage-cal",
        "draft_sha256": "d" * 64, "scope_sha256": "s" * 64,
        "implementation_source_sha256": impl_sha, "config_sha256": "c" * 64,
        "runtime_sha256": "r" * 64, "schedule_sha256": None, "scheduled_start": None,
        "private_root": private, "now": datetime(2026, 11, 30, tzinfo=timezone.utc)}
    return args, repository


def test_cal_machine_decision_rechecks_implementation_sources(tmp_path, monkeypatch):
    args, repository = _machine_fixture(tmp_path, monkeypatch)
    (repository / "src" / "sample.py").write_text("changed after activation\n", encoding="utf-8")
    with pytest.raises(ValueError, match="implementation sources changed"):
        authority.machine_decision(**args)


def test_cal_machine_decision_rejects_changed_gcp_template_link(tmp_path, monkeypatch):
    args, _repository = _machine_fixture(tmp_path, monkeypatch)
    args["variables"]["template_a"] = (
        "https://compute.googleapis.com/compute/v1/projects/synthetic-project/global/instanceTemplates/other?uniqueId=2")
    with pytest.raises(ValueError, match="template link differs"):
        authority.machine_decision(**args)
