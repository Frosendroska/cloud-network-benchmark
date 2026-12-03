import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cloud_network_benchmark.acceptance_plan_authority import (
    AUTHORITY_TYPE, PLAN_POLICY, machine_decision, validate_activation_authority,
)
from cloud_network_benchmark.campaign_draft import _canonical_digest, _repository_sources, _stage_identity
from cloud_network_benchmark.terraform_plan import source_hash


def _write(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _repo(root: Path):
    for name in ("src", "configs", "terraform"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text("[project]\nname='synthetic'\n", encoding="utf-8")
    return root


def _provider_setup(root: Path, entry_id: str):
    provider_roots = {"aws": ("safety", "pair"), "azure": ("expiry", "pair"),
        "gcp": ("protection", "pair")}
    identity_keys = {"aws": ("account_id", "123456789012"),
        "azure": ("subscription_id", "synthetic-subscription"),
        "gcp": ("project_id", "synthetic-project")}
    providers, auth_providers = {}, {}
    for provider, roots in provider_roots.items():
        tf_dir = root / "terraform" / provider
        tf_dir.mkdir(parents=True, exist_ok=True)
        options = {identity_keys[provider][0]: identity_keys[provider][1]}
        source_roots, auth_roots = {}, {}
        for root_name in roots:
            tf_root = tf_dir / root_name
            tf_root.mkdir(parents=True, exist_ok=True)
            (tf_root / "main.tf").write_text("# synthetic root\n", encoding="utf-8")
            source_roots[root_name] = source_hash(tf_root)
            root_state = root / "private" / entry_id / provider / f"{root_name}.tfstate"
            auth_roots[root_name] = {"root": str(tf_root), "terraform_source_sha256": source_roots[root_name],
                "identity_binding": {"exact": {}, "required": []}}
        providers[provider] = {"options": options, "terraform_directory": str(tf_dir)}
        auth_providers[provider] = {"identity": options[identity_keys[provider][0]],
            "terraform_directory": str(tf_dir), "private_state_root": str(root / "private" / entry_id / provider),
            "roots": auth_roots}
    return providers, auth_providers


def _machine_fixture(tmp_path):
    now = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
    repo = _repo(tmp_path / "repo")
    providers, auth_providers = _provider_setup(repo, "V-S1")
    private = repo / "private" / "V-S1"
    private.mkdir(parents=True)
    variables = {"subscription_id": "synthetic-subscription"}
    auth_providers["azure"]["roots"]["pair"]["identity_binding"] = {
        "exact": variables, "required": list(variables)}
    config_sha, runtime_sha, draft_sha, scope_sha = "a"*64, "b"*64, "c"*64, "d"*64
    source, authority = tmp_path / "human-source.json", tmp_path / "authority.json"
    impl_sha = _canonical_digest(_repository_sources([{"repository_root": str(repo)}]))
    source_sha = _write(source, {"decision": "approved", "authority_id": "synthetic",
        "stage_id": "stage-acceptance", "draft_sha256": draft_sha, "scope_sha256": scope_sha,
        "implementation_source_sha256": impl_sha})
    entries = {entry_id: {"config_sha256": config_sha, "runtime_sha256": runtime_sha,
        "schedule_sha256": None, "scheduled_start": None, "providers": auth_providers}
        for entry_id in ("V-S1", "V-S3")}
    authority_doc = {"schema_version": 1, "authority_type": AUTHORITY_TYPE,
        "approval_status": "approved", "authority_id": "synthetic",
        "decision_source_path": str(source), "decision_source_sha256": source_sha,
        "stage_id": "stage-acceptance", "draft_sha256": draft_sha, "scope_sha256": scope_sha,
        "implementation_source_sha256": impl_sha, "plan_policy_id": PLAN_POLICY,
        "validity_utc": {"not_before_utc": (now-timedelta(minutes=1)).isoformat(),
            "not_after_utc": (now+timedelta(minutes=1)).isoformat()}, "entries": entries}
    authority_sha = _write(authority, authority_doc)
    root = Path(auth_providers["azure"]["roots"]["pair"]["root"])
    state = Path(auth_providers["azure"]["private_state_root"]) / "pair.tfstate"
    binding = {"root": str(root), "state": str(state), "state_sha256": None,
        "review_window_seconds": 120, "review_deadline_utc_epoch": 1_888_000_000.0,
        "review_published_at_utc_epoch": 1_887_999_880.0,
        "source_sha256": source_hash(root), "variables_sha256": "e"*64,
        "plan_sha256": "f"*64, "json_sha256": "1"*64,
        "scope": [{"address": "synthetic.vm", "actions": ["create"]}]}
    args = dict(authority_ref={"path": str(authority), "sha256": authority_sha,
            "repository_root": str(repo)}, binding=binding, variables=variables,
        provider="azure", entry_id="V-S1", stage_id="stage-acceptance", draft_sha256=draft_sha,
        scope_sha256=scope_sha, implementation_source_sha256=impl_sha,
        config_sha256=config_sha, runtime_sha256=runtime_sha, schedule_sha256=None,
        scheduled_start=None, private_root=private, reservation_expires_at=(now+timedelta(hours=1)).isoformat(), now=now)
    return now, repo, source, authority, args


def test_machine_decision_binds_exact_authorized_child_root_and_state(tmp_path):
    _now, _repo_path, _source, _authority, args = _machine_fixture(tmp_path)
    receipt = machine_decision(**args)
    assert receipt["decision_type"] == "acceptance_machine_plan_scope_admission"
    assert receipt["provider"] == "azure" and receipt["entry_id"] == "V-S1"
    assert receipt["checked_hashes"]["plan_sha256"] == "f" * 64
    assert receipt["review_window_seconds"] == 120
    assert receipt["review_deadline_utc_epoch"] == 1_888_000_000.0


@pytest.mark.parametrize("mutation", ["changed_root", "foreign_state", "changed_source", "changed_variables", "out_of_scope_entry", "expired"])
def test_machine_decision_rejects_scope_or_source_drift(tmp_path, mutation):
    now, repo, _source, _authority, args = _machine_fixture(tmp_path)
    if mutation == "changed_root":
        args["binding"]["root"] = str(repo / "terraform" / "azure" / "other" / "pair")
    elif mutation == "foreign_state":
        args["binding"]["state"] = str(tmp_path / "foreign.tfstate")
    elif mutation == "changed_source":
        args["binding"]["source_sha256"] = "9" * 64
    elif mutation == "changed_variables":
        args["variables"] = {"subscription_id": "outside"}
    elif mutation == "out_of_scope_entry":
        args["entry_id"] = "V-CAL"
    else:
        args["now"] = now + timedelta(hours=1)
    with pytest.raises(ValueError):
        machine_decision(**args)


def test_machine_decision_rejects_changed_human_source(tmp_path):
    _now, _repo_path, source, _authority, args = _machine_fixture(tmp_path)
    source.write_text('{"decision":"rejected"}', encoding="utf-8")
    with pytest.raises(ValueError, match="human decision source is missing or changed"):
        machine_decision(**args)


def test_activation_authority_rejects_nonpaired_or_partial_topology(tmp_path):
    # The activation validator fails closed before trusting any plan-level vars.
    now, repo, _source, authority, _args = _machine_fixture(tmp_path)
    doc = json.loads(authority.read_text())
    doc["entries"].pop("V-S3")
    sha = _write(authority, doc)
    stage = {"stage": "acceptance", "stage_id": "stage-acceptance", "entries": []}
    draft = {"draft_sha256": doc["draft_sha256"], "repository_sources": _repository_sources([{"repository_root": str(repo)}])}
    # The precise failure is scope/topology before attempting provider calls.
    with pytest.raises(ValueError):
        validate_activation_authority(path=authority, draft=draft, stage=stage, repository_root=repo)


def test_legacy_campaign_start_has_no_machine_authority_argument():
    from cloud_network_benchmark.campaign_cli import main

    class LegacyDriver:
        def start(self, plan, *, settings_path=None, execute=False):
            assert str(plan) == "plan.json"
            assert settings_path is None and execute is False
            return {"status": "ready"}

    assert main(["start", "--plan", "plan.json"], driver=LegacyDriver()) == 0


def test_runtime_digest_excludes_only_independently_bound_authority_metadata():
    from cloud_network_benchmark.lifecycle_runtime import _effective_financial_runtime

    frozen = {"providers": {"aws": {"account_id": "123456789012"}},
        "workflow_profile": "all_cloud_acceptance_v1"}
    enriched = {**frozen, "acceptance_plan_authority": {"authority_id": "synthetic"}}
    assert _effective_financial_runtime(enriched) == frozen
    assert _effective_financial_runtime({**frozen, "workflow_profile": "changed"})["workflow_profile"] == "changed"


def test_machine_decision_receipt_is_rechecked_before_apply(tmp_path):
    import hashlib
    from cloud_network_benchmark.terraform_plan import (
        PlanReviewError, _recheck_machine_decision)

    receipt = {"decision": "approved", "checked_hashes": {"plan_sha256": "abc"}}
    path = tmp_path / "machine-plan-decision.json"
    path.write_text(json.dumps(receipt, sort_keys=True), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    _recheck_machine_decision(path, digest, receipt)
    path.write_text(json.dumps({**receipt, "decision": "rejected"}), encoding="utf-8")
    with pytest.raises(PlanReviewError, match="receipt hash"):
        _recheck_machine_decision(path, digest, receipt)


def test_machine_decision_persists_exact_binding_under_private_root(tmp_path):
    import shutil
    from cloud_network_benchmark.terraform_plan import (
        PlanReviewError, _persist_machine_decision, _recheck_persisted_machine_decision)

    private_root = tmp_path / "private-entry"
    private_root.mkdir(mode=0o700)
    binding = {"root": "/terraform/aws/pair", "plan_sha256": "a" * 64,
        "state_sha256": "b" * 64, "scope": [{"address": "vm", "actions": ["create"]}]}
    receipt = {"decision": "approved", "entry_id": "V-S1",
        "checked_hashes": {"plan_sha256": "a" * 64, "state_sha256": "b" * 64}}
    path, digest = _persist_machine_decision(private_root, "azure", binding, receipt)
    assert path.parent == private_root / "machine-plan-decisions" / "azure"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    volatile_review = tmp_path / "azure-attempt-review"
    volatile_review.mkdir()
    (volatile_review / "accepted-machine-plan-decision.json").write_text("volatile copy")
    shutil.rmtree(volatile_review)
    assert not volatile_review.exists() and path.is_file()
    _recheck_persisted_machine_decision(path, digest, binding, receipt, "azure")
    with pytest.raises(FileExistsError):
        _persist_machine_decision(private_root, "azure", binding, receipt)
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["decision"]["decision"] = "rejected"
    path.write_text(json.dumps(saved), encoding="utf-8")
    with pytest.raises(PlanReviewError, match="persisted machine decision hash"):
        _recheck_persisted_machine_decision(path, digest, binding, receipt, "azure")


def test_machine_decision_persistence_rejects_outside_or_symlinked_private_root(tmp_path):
    from cloud_network_benchmark.terraform_plan import PlanReviewError, _persist_machine_decision

    outside = tmp_path / "outside"
    outside.mkdir()
    linked_root = tmp_path / "linked-private-root"
    linked_root.symlink_to(outside, target_is_directory=True)
    with pytest.raises(PlanReviewError, match="absolute non-symlink"):
        _persist_machine_decision(linked_root, "aws", {}, {})

    private_root = tmp_path / "private-entry"
    private_root.mkdir()
    decision_root = private_root / "machine-plan-decisions"
    decision_root.mkdir(mode=0o700)
    (decision_root / "aws").symlink_to(outside, target_is_directory=True)
    with pytest.raises(PlanReviewError, match="private regular directory"):
        _persist_machine_decision(private_root, "aws", {}, {})


def test_provider_factory_handoff_is_paired_only_and_preserves_manual_default(tmp_path):
    from cloud_network_benchmark.lifecycle_runtime import _provider_machine_authority

    assert _provider_machine_authority(None, "aws") is None
    entries = {entry_id: {"providers": {provider: {} for provider in ("aws", "azure", "gcp")}}
        for entry_id in ("V-S1", "V-S3")}
    document = {"entries": entries}
    path = tmp_path / "authority.json"
    payload = json.dumps(document, sort_keys=True).encode()
    path.write_bytes(payload)
    reference = {"path": str(path), "sha256": hashlib.sha256(payload).hexdigest()}
    authority = {"authority_ref": reference, "entry_id": "V-S1"}
    for provider in ("aws", "azure", "gcp"):
        assert _provider_machine_authority(authority, provider) is authority
    with pytest.raises(ValueError, match="provider"):
        _provider_machine_authority(authority, "unsupported")
    with pytest.raises(ValueError, match="entry"):
        _provider_machine_authority({**authority, "entry_id": "V-CAL"}, "aws")
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="missing or changed"):
        _provider_machine_authority(authority, "aws")
