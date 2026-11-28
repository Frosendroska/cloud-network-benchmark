from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import datetime, timezone

import pytest

from cloud_network_benchmark.azure_auxiliary_cleanup import (AuxiliaryCleanupCohort, authorization_payload,
    canonical, validate_spec)
from cloud_network_benchmark.lifecycle_runtime import _validate_azure_auxiliary_owners


SUBSCRIPTION = "188a5848-76fb-4d57-8f2a-32c09284d486"
GROUP = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/NetworkWatcherRG"
WATCHER = GROUP + "/providers/Microsoft.Network/networkWatchers/NetworkWatcher_swedencentral"


def _owner(entry: str, suffix: str) -> dict:
    campaign = f"campaign-{suffix}"
    run_id = f"{campaign}-azure"
    deployment = f"{run_id}-deployment"
    group_suffix = hashlib.sha256(f"{campaign}\0{deployment}".encode()).hexdigest()[:8]
    stem = re.sub(r"[^a-z0-9-]", "-", f"cnb-{campaign}-{deployment}".lower()).strip("-")[:36].rstrip("-")
    stem += "-" + group_suffix
    rg = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{stem}"
    return {
        "entry_id": entry,
        "run_id": run_id,
        "campaign_id": campaign,
        "deployment_id": deployment,
        "config_sha256": hashlib.sha256(suffix.encode()).hexdigest(),
        "resource_group_id": rg,
        "vm_ids": [rg + f"/providers/Microsoft.Compute/virtualMachines/{stem}-{i}" for i in ("a", "b")],
        "nic_ids": [rg + f"/providers/Microsoft.Network/networkInterfaces/{stem}-{i}-nic" for i in ("a", "b")],
    }


def _spec(tmp_path, *, owners=None, target=WATCHER, status="approved"):
    owners = owners or [_owner("V-S1", "s1"), _owner("V-S3", "s3")]
    members = []
    for index, owner in enumerate(owners):
        config_path = tmp_path / f"{owner['entry_id']}.yaml"
        config_path.write_text(f"config: {owner['entry_id']}\n")
        owner["config_sha256"] = hashlib.sha256(config_path.read_bytes()).hexdigest()
        source_config_path = tmp_path / f"{owner['entry_id']}-source.yaml"
        source_config_path.write_text(f"source: {owner['entry_id']}\n")
        runtime_path = tmp_path / f"{owner['entry_id']}-runtime.json"
        runtime_path.write_text(f'{{"entry_id":"{owner["entry_id"]}"}}\n')
        parent_path = tmp_path / f"{owner['entry_id']}-parent.json"
        parent_path.write_text(f'{{"campaign":"{owner["campaign_id"]}"}}\n')
        members.append({"entry_id": owner["entry_id"], "run_id": owner["run_id"],
            "config_sha256": owner["config_sha256"], "runtime_path": str(runtime_path),
            "runtime_sha256": hashlib.sha256(runtime_path.read_bytes()).hexdigest(),
            "parent_manifest_path": str(parent_path),
            "parent_manifest_sha256": hashlib.sha256(parent_path.read_bytes()).hexdigest(),
            "config_path": str(config_path), "source_config_path": str(source_config_path),
            "source_config_sha256": hashlib.sha256(source_config_path.read_bytes()).hexdigest()})
    cohort_id = "cleanup-test"
    profile = "normal_pair" if len(owners) == 2 else "calibration_self"
    manifest_path = tmp_path / "cohort-manifest.json"
    manifest = {"schema_version": 1, "cohort_id": cohort_id, "profile": profile,
        "subscription_id": SUBSCRIPTION, "region": "swedencentral", "resource_group_id": GROUP,
        "watcher_id": WATCHER, "owners": owners, "members": members}
    manifest_path.write_text(json.dumps(manifest))
    manifest_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    decision_source = tmp_path / "decision.md"
    decision_source.write_text("Synthetic offline approval fixture only.\n")
    card = {
        "schema_version": 1,
        "approval_status": status,
        "action": "delete_exact_auto_created_network_watcher_and_empty_parent",
        "profile": profile, "cohort_id": cohort_id,
        "subscription_id": SUBSCRIPTION,
        "region": "swedencentral",
        "resource_group_id": GROUP,
        "watcher_id": target,
        "cohort_manifest_path": str(manifest_path), "cohort_manifest_sha256": manifest_hash,
        "maximum_leaf_deletes": 1,
        "maximum_group_deletes": 1,
        "owners": owners,
        "source_path": str(manifest_path), "source_sha256": manifest_hash,
        "decision_source_path": str(decision_source),
        "decision_source_sha256": hashlib.sha256(decision_source.read_bytes()).hexdigest(),
        "approved_by": "synthetic-offline-reviewer",
        "approved_at_utc": "2026-11-25T00:00:00Z",
        "expected_watcher_create_caller": "11111111-1111-1111-1111-111111111111",
        "expected_owned_write_caller": "owner@example.invalid",
        "not_before_utc": "2026-11-25T00:00:00Z",
        "not_after_utc": "2026-11-26T00:00:00Z",
    }
    card_path = tmp_path / "approval.json"
    card_path.write_text(json.dumps(card))
    return {
        "schema_version": 1,
        "cohort_id": "cleanup-test",
        "state_root": str(tmp_path / "shared"),
        "subscription_id": SUBSCRIPTION,
        "region": "swedencentral",
        "resource_group_id": GROUP,
        "watcher_id": WATCHER,
        "profile": profile,
        "owners": owners,
        "authorization": {
            "card_path": str(card_path),
            "card_sha256": hashlib.sha256(card_path.read_bytes()).hexdigest(),
            "cohort_manifest_path": str(manifest_path),
            "cohort_manifest_sha256": manifest_hash,
        },
    }


def test_future_authorization_fixture_accepts_exact_target_and_source_bindings(tmp_path):
    spec = _spec(tmp_path)
    assert validate_spec(spec)["watcher_id"] == WATCHER


@pytest.mark.parametrize("mutation", ["foreign_subscription", "foreign_region", "foreign_watcher", "draft_card"])
def test_authorization_fails_closed_for_foreign_or_unapproved_bindings(tmp_path, mutation):
    spec = _spec(tmp_path)
    if mutation == "foreign_subscription":
        spec["subscription_id"] = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    elif mutation == "foreign_region":
        spec["region"] = "northeurope"
    elif mutation == "foreign_watcher":
        spec = _spec(tmp_path, target=GROUP + "/providers/Microsoft.Network/networkWatchers/other")
    else:
        spec = _spec(tmp_path, status="draft")
    with pytest.raises((ValueError, PermissionError)):
        validate_spec(spec)


def test_authorization_card_byte_change_is_rejected(tmp_path):
    spec = _spec(tmp_path)
    with open(spec["authorization"]["card_path"], "a") as stream:
        stream.write(" ")
    with pytest.raises(PermissionError, match="changed"):
        validate_spec(spec)


def test_authorization_source_parent_symlink_is_rejected(tmp_path):
    spec = _spec(tmp_path)
    real = tmp_path / "decision-real"
    real.mkdir()
    source = real / "decision.md"
    source.write_text("Synthetic offline approval fixture only.\n")
    link = tmp_path / "decision-link"
    link.symlink_to(real, target_is_directory=True)
    card_path = spec["authorization"]["card_path"]
    card = json.loads(open(card_path).read())
    card["decision_source_path"] = str(link / source.name)
    card["decision_source_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    open(card_path, "w").write(json.dumps(card))
    spec["authorization"]["card_sha256"] = hashlib.sha256(open(card_path, "rb").read()).hexdigest()
    with pytest.raises(PermissionError, match="human decision source is missing or changed"):
        validate_spec(spec)


def test_two_parent_barrier_grants_one_leaf_claim_and_orders_group_after_leaf(tmp_path):
    spec = _spec(tmp_path)
    coordinator_a = AuxiliaryCleanupCohort(spec)
    coordinator_b = AuxiliaryCleanupCohort(spec)
    owners = spec["owners"]
    hashes = [hashlib.sha256(b"baseline-" + str(i).encode()).hexdigest() for i in range(2)]
    event_hashes = [hashlib.sha256(b"events-" + str(i).encode()).hexdigest() for i in range(2)]
    results = []

    def register(coordinator, owner, baseline, activity):
        results.append(coordinator.wait_all_absent(owner=owner, baseline_sha256=baseline,
            activity_sha256=activity, deadline_monotonic=100.0, clock=lambda: 10.0))

    first = threading.Thread(target=register, args=(coordinator_a, owners[0], hashes[0], event_hashes[0]))
    first.start()
    register(coordinator_b, owners[1], hashes[1], event_hashes[1])
    first.join(timeout=2)
    assert not first.is_alive()
    claim_a = coordinator_a.claim_leaf(now_monotonic=20.0)
    claim_b = coordinator_b.claim_leaf(now_monotonic=20.0)
    assert (claim_a is None) != (claim_b is None)
    claim_id = claim_a or claim_b
    assert claim_id
    leaf_evidence = hashlib.sha256(b"typed-exact-404").hexdigest()
    winner = coordinator_a if claim_a else coordinator_b
    winner.record_outcome(claim_id, action="leaf_delete", identity=WATCHER,
        outcome="succeeded", evidence_sha256=leaf_evidence, now_monotonic=20.5,
        typed_404_identity=WATCHER)
    assert winner.claim_group(claim_id, now_monotonic=21.0)
    winner.record_outcome(claim_id, action="group_delete", identity=GROUP,
        outcome="succeeded", evidence_sha256=hashlib.sha256(b"group-absent").hexdigest(), now_monotonic=21.5)
    assert winner.wait_complete(deadline_monotonic=90, clock=lambda: 22.0)["claim"]["state"] == "complete"
    with pytest.raises(ValueError, match="moved backwards after completion"):
        winner.wait_complete(deadline_monotonic=90, clock=lambda: 21.0)


def test_group_only_intent_and_receipt_leave_original_claim_and_bound_unchanged(tmp_path):
    spec = _spec(tmp_path)
    cohort = AuxiliaryCleanupCohort(spec)
    for index, owner in enumerate(spec["owners"]):
        cohort.register_absent(owner, baseline_sha256=hashlib.sha256(f"base-{index}".encode()).hexdigest(),
            activity_sha256=hashlib.sha256(f"events-{index}".encode()).hexdigest(), deadline_monotonic=80.0)
    claim_id = cohort.claim_leaf(now_monotonic=20.0, bounded_recovery_deadline_monotonic=50.0)
    before = cohort.snapshot()
    claim = dict(before["claim"])
    owners, pin = before["owners"], before["bounded_recovery_deadline_monotonic"]
    leaf_hash = hashlib.sha256(b"real validated saved leaf receipt").hexdigest()
    intent = {"schema_version": 1, "spec_sha256": cohort.digest, "claim_id": claim_id,
        "source_entry_id": spec["owners"][0]["entry_id"], "leaf_receipt_sha256": leaf_hash,
        "group_id": GROUP, "group_delete_action_id": "azure-group-delete-1",
        "started_at_utc": "2026-11-26T06:00:00+00:00",
        "operation_deadline_utc": "2026-11-26T06:11:00+00:00"}
    intent["intent_sha256"] = hashlib.sha256(canonical(intent)).hexdigest()
    cohort.record_group_only_recovery_intent(intent)
    with pytest.raises(ValueError, match="intent already exists"):
        cohort.record_group_only_recovery_intent(intent)
    receipt = {"schema_version": 1, "spec_sha256": cohort.digest, "claim_id": claim_id,
        "source_entry_id": spec["owners"][0]["entry_id"], "leaf_receipt_sha256": leaf_hash,
        "group_id": GROUP, "group_delete_action_id": intent["group_delete_action_id"],
        "group_absence_action_id": "azure-group-absence-1", "group_absent": True,
        "occurred_at_utc": "2026-11-26T06:00:12+00:00",
        "operation_deadline_utc": intent["operation_deadline_utc"]}
    receipt["receipt_sha256"] = hashlib.sha256(canonical(receipt)).hexdigest()
    cohort.record_group_only_recovery_receipt(receipt)
    after = cohort.snapshot()
    assert after["claim"] == claim
    assert after["owners"] == owners
    assert after["bounded_recovery_deadline_monotonic"] == pin
    assert after["outcomes"] == []
    assert after["group_only_recovery_intent"] == intent
    assert after["group_only_recovery_receipt"] == receipt


def test_valid_precreation_baseline_is_persisted_with_its_original_capture_time(tmp_path):
    spec = _spec(tmp_path)
    owner = spec["owners"][0]
    baseline = {"schema_version": 2, "subscription_id": SUBSCRIPTION,
        "run_id": owner["run_id"], "deployment_id": owner["deployment_id"],
        "config_sha256": owner["config_sha256"], "profile": "all_cloud_acceptance_v1",
        "capture_started_at_utc": "2026-11-25T11:59:00+00:00", "capture_started_monotonic": 900.0,
        "capture_finished_at_utc": "2026-11-25T11:59:01+00:00", "capture_finished_monotonic": 901.0,
        "groups": [], "watchers": [], "resource_inventory": [], "group_inventory": [],
        "source_action_ids": ["baseline-resources", "baseline-groups"],
        "inventory_sha256": hashlib.sha256(b'{"groups":[],"resources":[]}').hexdigest()}
    baseline["sha256"] = hashlib.sha256(json.dumps(baseline, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()
    cohort = AuxiliaryCleanupCohort(spec)
    cohort.record_precreation_baseline(owner, baseline)
    assert cohort.precreation_baseline() == baseline
    assert cohort.snapshot()["precreation_baseline"]["captured_at_utc"] == baseline["capture_started_at_utc"]


def test_missing_peer_and_deadline_never_claim_leaf_or_extend_deadline(tmp_path):
    spec = _spec(tmp_path)
    coordinator = AuxiliaryCleanupCohort(spec)
    owner = spec["owners"][0]
    coordinator.register_absent(owner, baseline_sha256=hashlib.sha256(b"base").hexdigest(),
        activity_sha256=hashlib.sha256(b"events").hexdigest(), deadline_monotonic=2.0)
    with pytest.raises(TimeoutError, match="deadline"):
        coordinator.wait_all_absent(owner=owner, baseline_sha256=hashlib.sha256(b"base").hexdigest(),
            activity_sha256=hashlib.sha256(b"events").hexdigest(), deadline_monotonic=2.0,
            clock=lambda: 2.0, sleep=lambda _: None)
    with pytest.raises(RuntimeError, match="active or unproven peer"):
        coordinator.claim_leaf(now_monotonic=1.0)


def test_claim_terminal_outcome_cannot_be_retried(tmp_path):
    spec = _spec(tmp_path)
    cohort = AuxiliaryCleanupCohort(spec)
    for index, owner in enumerate(spec["owners"]):
        cohort.register_absent(owner, baseline_sha256=hashlib.sha256(f"b{index}".encode()).hexdigest(),
            activity_sha256=hashlib.sha256(f"a{index}".encode()).hexdigest(), deadline_monotonic=100.0)
    claim = cohort.claim_leaf(now_monotonic=1.0)
    assert claim
    cohort.record_outcome(claim, action="leaf_delete", identity=WATCHER, outcome="unknown",
        evidence_sha256=hashlib.sha256(b"unknown").hexdigest(), now_monotonic=1.5)
    assert cohort.claim_leaf(now_monotonic=2.0) is None
    with pytest.raises(RuntimeError, match="terminal"):
        cohort.record_outcome(claim, action="leaf_delete", identity=WATCHER, outcome="succeeded",
            evidence_sha256=hashlib.sha256(b"later").hexdigest(), now_monotonic=2.0,
            typed_404_identity=WATCHER)


@pytest.mark.parametrize("late_recovery", [False, True])
def test_unknown_group_reconciliation_appends_separate_receipt_without_rewriting_history(tmp_path, late_recovery):
    spec = _spec(tmp_path)
    cohort = AuxiliaryCleanupCohort(spec)
    for index, owner in enumerate(spec["owners"]):
        cohort.register_absent(owner, baseline_sha256=hashlib.sha256(f"b{index}".encode()).hexdigest(),
            activity_sha256=hashlib.sha256(f"a{index}".encode()).hexdigest(), deadline_monotonic=100.0)
    claim_now = 101.0 if late_recovery else 1.0
    bounded = 120.0 if late_recovery else None
    claim_id = cohort.claim_leaf(now_monotonic=claim_now, bounded_recovery_deadline_monotonic=bounded)
    leaf_hash = hashlib.sha256(b"leaf typed 404").hexdigest()
    unknown_hash = hashlib.sha256(b"immediate group exists true").hexdigest()
    leaf_now, group_claim_now, group_outcome_now = ((102.0, 103.0, 104.0) if late_recovery else (2.0, 3.0, 4.0))
    cohort.record_outcome(claim_id, action="leaf_delete", identity=WATCHER, outcome="succeeded",
        evidence_sha256=leaf_hash, now_monotonic=leaf_now, typed_404_identity=WATCHER,
        bounded_recovery_deadline_monotonic=bounded)
    assert cohort.claim_group(claim_id, now_monotonic=group_claim_now,
        bounded_recovery_deadline_monotonic=bounded)
    cohort.record_outcome(claim_id, action="group_delete", identity=GROUP, outcome="unknown",
        evidence_sha256=unknown_hash, now_monotonic=group_outcome_now,
        bounded_recovery_deadline_monotonic=bounded)
    original = cohort.path.read_bytes()
    original_state = cohort.read_snapshot()
    proofs = {}
    for owner in spec["owners"]:
        key = hashlib.sha256(canonical(owner)).hexdigest()
        row = original_state["owners"][key]
        proofs[key] = {"entry_id": owner["entry_id"], "state": "parent_absent",
            "baseline_sha256": row["baseline_sha256"], "activity_sha256": row["activity_sha256"],
            "cleanup_settings_path": str(tmp_path / f"{owner['entry_id']}-settings.json"),
            "cleanup_settings_sha256": hashlib.sha256(f"settings-{owner['entry_id']}".encode()).hexdigest(),
            "provider_journal_path": str(tmp_path / f"{owner['entry_id']}-journal.json"),
            "provider_journal_sha256": hashlib.sha256(f"journal-{owner['entry_id']}".encode()).hexdigest(),
            "lifecycle_identity_sha256": hashlib.sha256(f"lifecycle-{owner['entry_id']}".encode()).hexdigest()}
    payload = {"schema_version": 1, "kind": "azure-shared-group-unknown-absence-reconciliation",
        "spec_sha256": cohort.digest, "claim_id": claim_id, "cohort_path": str(cohort.path),
        "cohort_sha256": hashlib.sha256(original).hexdigest(), "leaf_outcome_sha256": leaf_hash,
        "unknown_outcome_sha256": unknown_hash, "group_delete_action_id": "azure-delete-once",
        "group_delete_result_sha256": hashlib.sha256(b"saved successful delete").hexdigest(),
        "unknown_absence_action_id": "azure-immediate-exists", "unknown_absence_result_sha256": unknown_hash,
        "owner_absence_proofs": proofs, "readback_path": str(tmp_path / "actual-false-readback.json"),
        "readback_sha256": hashlib.sha256(b"false readback").hexdigest(),
        "observed_absent_at_utc": "2026-11-27T12:34:58+00:00",
        "reconciled_at_utc": "2026-11-27T12:35:01+00:00"}
    payload["receipt_sha256"] = hashlib.sha256(canonical(payload)).hexdigest()
    receipt_path = cohort.append_unknown_group_reconciliation(payload)
    assert receipt_path.is_file()
    assert "group_delete_finished_monotonic" not in payload
    assert cohort.path.read_bytes() == original
    after = cohort.read_snapshot()
    assert after["claim"] == original_state["claim"]
    assert after["outcomes"] == original_state["outcomes"]
    assert after["claim"]["state"] == "unknown"
    assert cohort.append_unknown_group_reconciliation(payload) == receipt_path
    bad = {**payload, "claim_id": hashlib.sha256(b"foreign").hexdigest()}
    bad["receipt_sha256"] = hashlib.sha256(canonical({k: v for k, v in bad.items()
        if k != "receipt_sha256"})).hexdigest()
    with pytest.raises(ValueError, match="terminal two-outcome claim"):
        cohort.append_unknown_group_reconciliation(bad)


def test_read_snapshot_does_not_rewrite_durable_cohort(tmp_path):
    spec = _spec(tmp_path)
    cohort = AuxiliaryCleanupCohort(spec)
    baseline = {
        "schema_version": 2, "subscription_id": SUBSCRIPTION,
        "run_id": spec["owners"][0]["run_id"], "deployment_id": spec["owners"][0]["deployment_id"],
        "config_sha256": spec["owners"][0]["config_sha256"], "profile": "all_cloud_acceptance_v1",
        "capture_started_at_utc": "2026-11-25T11:59:00+00:00", "capture_started_monotonic": 900.0,
        "capture_finished_at_utc": "2026-11-25T11:59:01+00:00", "capture_finished_monotonic": 901.0,
        "groups": [], "watchers": [], "resource_inventory": [], "group_inventory": [],
        "source_action_ids": ["baseline-resources", "baseline-groups"]}
    inventory = {"resources": [], "groups": []}
    baseline["inventory_sha256"] = hashlib.sha256(canonical(inventory)).hexdigest()
    baseline["sha256"] = hashlib.sha256(canonical(baseline)).hexdigest()
    cohort.record_precreation_baseline(spec["owners"][0], baseline)
    before = cohort.path.stat().st_mtime_ns
    raw = cohort.path.read_bytes()
    assert cohort.read_snapshot()["precreation_baseline"]
    assert cohort.path.read_bytes() == raw
    assert cohort.path.stat().st_mtime_ns == before


def test_leaf_absence_journal_can_resume_group_only_without_reclaiming_leaf(tmp_path):
    spec = _spec(tmp_path)
    cohort = AuxiliaryCleanupCohort(spec)
    owners = spec["owners"]
    for index, owner in enumerate(owners):
        cohort.register_absent(owner, baseline_sha256=hashlib.sha256(f"b{index}".encode()).hexdigest(),
            activity_sha256=hashlib.sha256(f"a{index}".encode()).hexdigest(), deadline_monotonic=100.0)
    claim_id = cohort.claim_leaf(now_monotonic=1.0)
    assert claim_id
    cohort.record_outcome(claim_id, action="leaf_delete", identity=WATCHER, outcome="succeeded",
        evidence_sha256=hashlib.sha256(b"persisted exact 404").hexdigest(), now_monotonic=1.5,
        typed_404_identity=WATCHER)
    recovered = AuxiliaryCleanupCohort(spec)
    assert recovered.claim_leaf(now_monotonic=2.0) == claim_id
    assert recovered.claim_group(claim_id, now_monotonic=2.0)
    recovered.record_outcome(claim_id, action="group_delete", identity=GROUP, outcome="succeeded",
        evidence_sha256=hashlib.sha256(b"group absent").hexdigest(), now_monotonic=2.5)
    assert recovered.snapshot()["claim"]["state"] == "complete"


def test_authorization_window_expiry_blocks_action(tmp_path):
    spec = _spec(tmp_path)
    with pytest.raises(PermissionError, match="outside its finite validity window"):
        authorization_payload(spec, datetime(2026, 11, 27, tzinfo=timezone.utc))


def test_negative_deadlines_and_backwards_action_clocks_are_rejected(tmp_path):
    spec = _spec(tmp_path)
    cohort = AuxiliaryCleanupCohort(spec)
    owner = spec["owners"][0]
    with pytest.raises(ValueError, match="deadline"):
        cohort.register_absent(owner, baseline_sha256=hashlib.sha256(b"b").hexdigest(),
            activity_sha256=hashlib.sha256(b"a").hexdigest(), deadline_monotonic=-1.0)
    for index, row in enumerate(spec["owners"]):
        cohort.register_absent(row, baseline_sha256=hashlib.sha256(f"b{index}".encode()).hexdigest(),
            activity_sha256=hashlib.sha256(f"a{index}".encode()).hexdigest(), deadline_monotonic=100.0)
    claim = cohort.claim_leaf(now_monotonic=20.0)
    with pytest.raises(ValueError, match="backwards"):
        cohort.record_outcome(claim, action="leaf_delete", identity=WATCHER, outcome="unknown",
            evidence_sha256=hashlib.sha256(b"e").hexdigest(), now_monotonic=10.0)
    cohort.record_outcome(claim, action="leaf_delete", identity=WATCHER, outcome="succeeded",
        evidence_sha256=hashlib.sha256(b"e").hexdigest(), now_monotonic=21.0,
        typed_404_identity=WATCHER)
    with pytest.raises(ValueError, match="backwards"):
        cohort.claim_group(claim, now_monotonic=20.0)


def test_replaced_cohort_root_cannot_redirect_journal_writes(tmp_path):
    spec = _spec(tmp_path)
    cohort = AuxiliaryCleanupCohort(spec)
    original = tmp_path / "shared-original"
    os.rename(tmp_path / "shared", original)
    redirect = tmp_path / "redirect"
    redirect.mkdir(mode=0o700)
    os.symlink(redirect, tmp_path / "shared")
    with pytest.raises(ValueError, match="symlink"):
        cohort.snapshot()
    assert list(redirect.iterdir()) == []


@pytest.mark.parametrize("cohort_id", ["../escape", "/absolute", "..", "a/b"])
def test_cohort_id_cannot_escape_state_directory(tmp_path, cohort_id):
    spec = _spec(tmp_path)
    spec["cohort_id"] = cohort_id
    with pytest.raises(ValueError, match="filename component"):
        AuxiliaryCleanupCohort(spec)


@pytest.mark.parametrize("deadline", [float("nan"), float("inf"), True, 0.0])
def test_owner_deadline_must_be_finite_positive_nonboolean(tmp_path, deadline):
    coordinator = AuxiliaryCleanupCohort(_spec(tmp_path))
    with pytest.raises(ValueError, match="deadline"):
        coordinator.register_absent(coordinator.spec["owners"][0],
            baseline_sha256=hashlib.sha256(b"base").hexdigest(),
            activity_sha256=hashlib.sha256(b"events").hexdigest(), deadline_monotonic=deadline)


def test_outcomes_require_exact_target_and_claim_transition(tmp_path):
    cohort = AuxiliaryCleanupCohort(_spec(tmp_path))
    for index, owner in enumerate(cohort.spec["owners"]):
        cohort.register_absent(owner, baseline_sha256=hashlib.sha256(f"b{index}".encode()).hexdigest(),
            activity_sha256=hashlib.sha256(f"a{index}".encode()).hexdigest(), deadline_monotonic=100.0)
    claim = cohort.claim_leaf(now_monotonic=1.0)
    digest = hashlib.sha256(b"evidence").hexdigest()
    with pytest.raises(ValueError, match="exact target"):
        cohort.record_outcome(claim, action="leaf_delete", identity="/foreign", outcome="unknown",
            evidence_sha256=digest, now_monotonic=2.0)
    with pytest.raises(ValueError, match="out of order"):
        cohort.record_outcome(claim, action="group_delete", identity=GROUP, outcome="unknown",
            evidence_sha256=digest, now_monotonic=2.0)


def test_wait_complete_rejects_late_complete_journal(tmp_path):
    cohort = AuxiliaryCleanupCohort(_spec(tmp_path))
    for index, owner in enumerate(cohort.spec["owners"]):
        cohort.register_absent(owner, baseline_sha256=hashlib.sha256(f"b{index}".encode()).hexdigest(),
            activity_sha256=hashlib.sha256(f"a{index}".encode()).hexdigest(), deadline_monotonic=10.0)
    claim = cohort.claim_leaf(now_monotonic=1.0)
    cohort.record_outcome(claim, action="leaf_delete", identity=WATCHER, outcome="succeeded",
        evidence_sha256=hashlib.sha256(b"404").hexdigest(), now_monotonic=2.0, typed_404_identity=WATCHER)
    assert cohort.claim_group(claim, now_monotonic=3.0)
    cohort.record_outcome(claim, action="group_delete", identity=GROUP, outcome="succeeded",
        evidence_sha256=hashlib.sha256(b"absent").hexdigest(), now_monotonic=4.0)
    with pytest.raises(TimeoutError, match="completion exceeded"):
        cohort.wait_complete(deadline_monotonic=9.0, clock=lambda: 10.0)


def test_state_root_symlink_is_rejected(tmp_path):
    spec = _spec(tmp_path)
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    spec["state_root"] = str(link)
    with pytest.raises(ValueError, match="symlink"):
        AuxiliaryCleanupCohort(spec)


def test_runtime_owner_set_is_bound_to_barrier_run_identities():
    owners = [_owner("V-S1", "s1"), _owner("V-S3", "s3")]
    runtime = {"post_measurement_barrier": {"expected_participants": [
        {"entry_id": entry, "provider": provider, "run_id": run_id}
        for entry, provider, run_id in (("V-S1", "azure", "campaign-s1-azure"),
            ("V-S3", "azure", "campaign-s3-azure"), ("V-S1", "aws", "a1"),
            ("V-S1", "gcp", "g1"), ("V-S3", "aws", "a3"), ("V-S3", "gcp", "g3"))]}}
    auxiliary = {"profile": "normal_pair", "owners": owners}
    assert len(_validate_azure_auxiliary_owners(auxiliary, runtime)) == 2
    runtime["post_measurement_barrier"]["expected_participants"][1]["run_id"] = "foreign-run"
    with pytest.raises(ValueError, match="barrier identities"):
        _validate_azure_auxiliary_owners(auxiliary, runtime)


def test_calibration_runtime_allows_only_the_single_registered_azure_parent():
    owner = _owner("CAL-S1", "cal")
    runtime = {"measurement_start_barrier": {"expected_participants": [
        {"entry_id": "CAL-S1", "provider": provider, "run_id": run}
        for provider, run in (("azure", owner["run_id"]), ("aws", "calibration-aws"),
            ("gcp", "calibration-gcp"))]}}
    auxiliary = {"profile": "calibration_self", "owners": [owner]}
    assert len(_validate_azure_auxiliary_owners(auxiliary, runtime)) == 1
    auxiliary["owners"] = [_owner("V-S1", "foreign")]
    with pytest.raises(ValueError, match="scope"):
        _validate_azure_auxiliary_owners(auxiliary, runtime)
