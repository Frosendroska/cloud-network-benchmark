"""Synthetic, offline-only tests for the opt-in WEEK quality contract."""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from datetime import timedelta

import pytest


def _decision(evidence, campaign):
    import hashlib

    card_sha256 = hashlib.sha256(b"SYNTHETIC TEST CARD BYTES ONLY").hexdigest()
    draft_sha256 = hashlib.sha256(b"SYNTHETIC TEST DRAFT BYTES ONLY").hexdigest()
    scope_sha256 = hashlib.sha256(b"SYNTHETIC TEST SCOPE BYTES ONLY").hexdigest()
    authority = {"authority_id": "synthetic-authority", "stage_id": "synthetic-week-stage",
        "draft_sha256": draft_sha256, "campaign_scope_sha256": scope_sha256,
        "financial_source_sha256": card_sha256,
        "campaign_entries": [{"entry_id": "M-S01"}]}
    contract = {
        "kind": "week-engineering-acceptance-disposition",
        "schema_version": 1,
        "authority_id": authority["authority_id"],
        "paid_card_sha256": authority["financial_source_sha256"],
        "stage_id": authority["stage_id"],
        "draft_sha256": authority["draft_sha256"],
        "campaign_scope_sha256": authority["campaign_scope_sha256"],
        "mode": "short_study",
        "entry_ids": [evidence["week_entry_id"]],
        "o37_stage_id": "acceptance-20261129T213133Z-0c021aba",
        "o37_entries": ["V-S1", "V-S3"],
        "registered_failure_applicability": ["V-S1", "V-S3"],
        "historical_validation_sha256": {"V-S1": "8b4805bfd5374bd1205705ec2a11c46f87b2c3e0800e5a4f4e5e38e7a5ae7843",
            "V-S3": "5" * 64},
        "accepted_deviations": [
            {"entry_id": "V-S1", "provider": "azure", "kind": "timing_coverage_unavailable"},
            {"entry_id": "V-S3", "provider": "aws", "kind": "receiver_duration",
                "observed_seconds": 9.99975, "required_seconds": 10.0},
        ],
        "parent_manifests": [
            {"path": "/synthetic/O37/manifests/20261129T213134Z-exp-903-f33b363d.json", "sha256": "6" * 64},
            {"path": "/synthetic/O37/manifests/20261129T213134Z-exp-003-9fc280f4.json", "sha256": "7" * 64},
        ],
        "funding_or_dispatch_by_this_record": False,
    }
    decision = {"decision": "approved", "authority_id": authority["authority_id"],
        "stage_id": authority["stage_id"], "draft_sha256": authority["draft_sha256"],
        "engineering_acceptance": contract}
    return decision, authority


def _contract_context():
    entry = SimpleNamespace(entry_id="M-S01")
    campaign = SimpleNamespace(mode="short_study", schedule_entry=SimpleNamespace(value=entry),
        selected_providers=["aws", "azure", "gcp"])
    evidence = {"week_entry_id": "M-S01"}
    return evidence, campaign


def test_synthetic_schema_valid_week_decision_exercises_contract_shape_only():
    from cloud_network_benchmark.acceptance_review import _validate_week_quality_decision

    evidence, campaign = _contract_context()
    decision, authority = _decision(evidence, campaign)
    checked = _validate_week_quality_decision(decision, evidence, campaign,
        authority, {"sha256": "f" * 64, "entry_id": "M-S01",
            "campaign_scope_sha256": authority["campaign_scope_sha256"]})
    assert checked == decision["engineering_acceptance"]


@pytest.mark.parametrize("mutation", [
    "authority", "card", "campaign", "mode", "entry", "scope",
    "stage", "entries", "failure_scope", "deviation", "funding",
])
def test_week_decision_rejects_changed_scope_or_broader_disposition(mutation):
    from cloud_network_benchmark.acceptance_review import _validate_week_quality_decision

    evidence, campaign = _contract_context()
    decision, authority = _decision(evidence, campaign)
    contract = decision["engineering_acceptance"]
    if mutation == "authority":
        contract["authority_id"] = "foreign-authority"
    elif mutation == "card":
        contract["paid_card_sha256"] = "f" * 64
    elif mutation == "campaign":
        decision["authority_id"] = "different-authority"
    elif mutation == "mode":
        contract["mode"] = "calibration"
    elif mutation == "entry":
        contract["entry_ids"] = ["M-S02"]
    elif mutation == "scope":
        contract["campaign_scope_sha256"] = "f" * 64
    elif mutation == "stage":
        contract["o37_stage_id"] = "other-stage"
    elif mutation == "entries":
        contract["o37_entries"] = ["V-S1"]
    elif mutation == "failure_scope":
        contract["registered_failure_applicability"] = ["V-S1", "V-S3", "V-A-FAIL"]
    elif mutation == "deviation":
        contract["accepted_deviations"][1]["observed_seconds"] = 9.9
    elif mutation == "funding":
        contract["funding_or_dispatch_by_this_record"] = True
    with pytest.raises(ValueError):
        _validate_week_quality_decision(decision, evidence, campaign, authority,
            {"sha256": "f" * 64, "entry_id": "M-S01",
                "campaign_scope_sha256": authority["campaign_scope_sha256"]})


def test_week_decision_without_combined_approval_block_fails_closed():
    from cloud_network_benchmark.acceptance_review import _validate_week_quality_decision

    evidence, campaign = _contract_context()
    decision, authority = _decision(evidence, campaign)
    del decision["engineering_acceptance"]
    with pytest.raises(ValueError, match="lacks its combined engineering-acceptance disposition"):
        _validate_week_quality_decision(decision, evidence, campaign, authority,
            {"sha256": "f" * 64, "entry_id": "M-S01",
                "campaign_scope_sha256": authority["campaign_scope_sha256"]})


def test_week_failure_applicability_is_one_decision_bound_exception_without_mutating_waiver(tmp_path):
    from cloud_network_benchmark.acceptance_review import _validate_registered_failure_applicability
    from cloud_network_benchmark.campaign_inputs import _review_from_prepared
    from tests.unit.test_failure_waiver import _declaration, _prepared

    prepared = _prepared(tmp_path)
    _review, record = _review_from_prepared(_declaration(tmp_path), prepared)
    original_stages = list(record["waiver"]["supported_stages"])
    with pytest.raises(ValueError, match="only"):
        _validate_registered_failure_applicability(record, "short_study")
    decision = {"o37_stage_id": "acceptance-20261129T213133Z-0c021aba",
        "registered_failure_applicability": ["V-S1", "V-S3"]}
    _validate_registered_failure_applicability(record, "short_study", decision)
    assert record["waiver"]["supported_stages"] == original_stages == ["acceptance", "calibration", "day"]


def test_s3_receiver_deviation_requires_both_loaded_tcp_phases_but_ignores_idle_receiver():
    from cloud_network_benchmark.acceptance_review import _week_replay_disposition

    def unit(phase, observed, *, loaded=True):
        return {"phase": phase, "sample_count": 2 if loaded else 0,
            "receiver_interval_count": 1 if loaded else 0,
            "coverage": {"requested_seconds": 10,
                "observed_receiver_seconds": {"value": observed},
                "complete": phase == "single_flow" and loaded,
                "unavailable_reason": "source-bound short receiver interval" if phase == "multi_flow" else None},
            "tcp": {"received_bytes": {"value": 125000000 if loaded else None},
                "throughput_gbps": {"value": .1 if loaded else None}}}

    candidate = SimpleNamespace(
        metrics=SimpleNamespace(value={"units": [unit("idle_latency", None),
            unit("single_flow", 10.00025),
            unit("multi_flow", 9.99975)]}),
        findings=[], validation_status=SimpleNamespace(data_validity="partial"))
    _week_replay_disposition(candidate, candidate, "V-S3", "aws")

    candidate.metrics.value["units"][1]["coverage"]["observed_receiver_seconds"]["value"] += 0.0000001
    with pytest.raises(ValueError, match="exact source observations"):
        _week_replay_disposition(candidate, candidate, "V-S3", "aws")
    candidate.metrics.value["units"][1]["coverage"]["observed_receiver_seconds"]["value"] -= 0.0000001

    candidate.metrics.value["units"].pop()
    with pytest.raises(ValueError, match="lacks both loaded TCP phases"):
        _week_replay_disposition(candidate, candidate, "V-S3", "aws")

    candidate.metrics.value["units"].append(unit("multi_flow", None, loaded=False))
    with pytest.raises(ValueError, match="lacks a loaded receiver result"):
        _week_replay_disposition(candidate, candidate, "V-S3", "aws")


def test_s1_azure_allows_only_hash_verified_boundary_iperf_error(tmp_path):
    import json
    from types import SimpleNamespace
    from cloud_network_benchmark.acceptance_review import _week_replay_disposition

    source = tmp_path / "server.jsonl"
    source.write_text(json.dumps({"event": "error", "data": {"error": "boundary"}}) + "\n"
        + json.dumps({"event": "start"}) + "\n"
        + json.dumps({"event": "end", "data": {"sum_received": {"bytes": 1}}}) + "\n")
    ref = SimpleNamespace(artifact_id="server-jsonl", path=str(source),
        sha256=SimpleNamespace(value=hashlib.sha256(source.read_bytes()).hexdigest()))
    descriptor = SimpleNamespace(artifact_records=[ref], child_result_root=str(tmp_path))
    findings = [SimpleNamespace(code="native.iperf3.error", severity="error",
        message="line 1: iperf3 error event", artifact_id="server-jsonl"),
        SimpleNamespace(code="timing.coverage_unavailable", severity="warning",
            message="approved timing deviation", artifact_id="receiver"),
        SimpleNamespace(code="comparison.ineligible", severity="warning",
            message="paired result is not comparison eligible", artifact_id="comparison")]
    candidate = SimpleNamespace(findings=findings,
        validation_status=SimpleNamespace(data_validity="invalid"),
        metrics=SimpleNamespace(value={"units": [{"coverage": {"complete": False,
            "unavailable_reason": "approved timing limitation"}}]}))
    _week_replay_disposition(candidate, candidate, "V-S1", "azure", descriptor)

    source.write_text(json.dumps({"event": "start"}) + "\n"
        + json.dumps({"event": "error", "data": {"error": "interior"}}) + "\n"
        + json.dumps({"event": "end", "data": {"sum_received": {"bytes": 1}}}) + "\n")
    ref.sha256.value = hashlib.sha256(source.read_bytes()).hexdigest()
    findings[0].message = "line 2: iperf3 error event"
    with pytest.raises(ValueError, match="inside or between"):
        _week_replay_disposition(candidate, candidate, "V-S1", "azure", descriptor)

    findings[:] = findings[1:]
    with pytest.raises(ValueError, match="invalid native data"):
        _week_replay_disposition(candidate, candidate, "V-S1", "azure", descriptor)


def test_public_consumer_keeps_ordinary_failed_parent_rejected(repository_root, tmp_path,
        frozen_clock, deterministic_token, fake_git_commits, request):
    """The real public gate still rejects failed parent evidence without the future policy."""
    from tests.integration.test_campaign_acceptance import _materialize_review
    from cloud_network_benchmark.admission import _validate_paid_acceptance_evidence
    from cloud_network_benchmark.manifests import CampaignManifest, LifecycleEvent

    campaign, evidence, _raw = _materialize_review(repository_root, tmp_path, frozen_clock,
        deterministic_token, fake_git_commits, request)
    parent_ref = evidence["accepted_campaigns"][0]
    parent_path = Path(parent_ref["path"])
    parent = CampaignManifest.model_validate_json(parent_path.read_bytes())
    failed_at = parent.updated_at + timedelta(seconds=1)
    failed = CampaignManifest.model_validate(parent.model_dump(mode="json") | {
        "aggregate_state": "failed", "updated_at": failed_at,
        "lifecycle_events": [*parent.model_dump(mode="python")["lifecycle_events"],
            LifecycleEvent(state_domain="campaign", state="failed", occurred_at=failed_at,
                detail="SYNTHETIC OFFLINE TEST ONLY: parent terminal failure")],
    })
    parent_path.write_text(failed.model_dump_json())
    parent_ref["sha256"] = hashlib.sha256(parent_path.read_bytes()).hexdigest()
    week_campaign = campaign.model_copy(update={"mode": "short_study"})
    with pytest.raises(ValueError, match="acceptance campaign has not completed successfully"):
        _validate_paid_acceptance_evidence(evidence, week_campaign)


def test_public_consumer_requires_existing_source_bound_week_decision(repository_root, tmp_path,
        frozen_clock, deterministic_token, fake_git_commits, request):
    """A WEEK-shaped flag or the CAL route cannot stand in for the combined decision."""
    from tests.integration.test_campaign_acceptance import _materialize_review
    from cloud_network_benchmark.admission import _validate_paid_acceptance_evidence

    campaign, evidence, _raw = _materialize_review(repository_root, tmp_path, frozen_clock,
        deterministic_token, fake_git_commits, request)
    week_campaign = campaign.model_copy(update={"mode": "short_study"})

    evidence["week_engineering_acceptance_policy"] = {"enabled": True}
    with pytest.raises(ValueError, match="lacks the existing whole-campaign authority reference"):
        _validate_paid_acceptance_evidence(evidence, week_campaign)

    # A CAL human source only reaches the CAL validator and cannot validate a
    # WEEK campaign or provide the missing whole-campaign WEEK authority.
    evidence.pop("week_engineering_acceptance_policy")
    cal_source = tmp_path / "synthetic-cal-policy.json"
    cal_source.write_text("{}", encoding="utf-8")
    evidence["cal_quality_policy"] = {"path": str(cal_source),
        "sha256": hashlib.sha256(cal_source.read_bytes()).hexdigest()}
    with pytest.raises(ValueError, match="CAL quality policy source is not the delegated human record"):
        _validate_paid_acceptance_evidence(evidence, week_campaign)


def _o37_fixture_result(result, entry_id, provider):
    """Produce explicit synthetic DTOs for the two O37 exceptions."""
    payload = result.model_dump(mode="json")
    if (entry_id, provider) == ("V-S1", "azure"):
        unit = payload["metrics"]["value"]["units"][0]
        unit["coverage"].update(complete=False,
            unavailable_reason="SYNTHETIC OFFLINE fixture: timing coverage unavailable")
        message = "SYNTHETIC OFFLINE fixture: Azure timing coverage unavailable"
    elif (entry_id, provider) == ("V-S3", "aws"):
        from cloud_network_benchmark.acceptance_review import _O37_WEEK_S3_RECEIVER_SECONDS

        loaded = {row["phase"]: row for row in payload["metrics"]["value"]["units"]
                  if row["phase"] in {"single_flow", "multi_flow"}}
        for phase, observed in _O37_WEEK_S3_RECEIVER_SECONDS.items():
            coverage = loaded[phase]["coverage"]
            coverage["observed_receiver_seconds"]["value"] = observed
            coverage.update(complete=phase == "single_flow", unavailable_reason=(
                None if phase == "single_flow" else "SYNTHETIC OFFLINE fixture: receiver duration"))
        unit = loaded["multi_flow"]
        message = "SYNTHETIC OFFLINE fixture: short multi-flow receiver interval"
    else:
        return result
    payload["validation_status"].update(data_validity="partial", data_reasons=[message],
        comparison_eligibility="ineligible", comparison_reasons=[message])
    payload["findings"].append({"code": "timing.coverage_unavailable", "severity": "warning",
        "message": message, "unit_id": unit["unit_id"]})
    from cloud_network_benchmark.contracts.validation import ValidationResult
    return ValidationResult.model_validate(payload)


def _make_synthetic_public_week_evidence(repository_root, tmp_path, frozen_clock,
        deterministic_token, fake_git_commits, request, monkeypatch):
    """Use the real local manifest/native/replay verifier chain with labeled synthetic sources."""
    import json
    import subprocess
    from datetime import datetime, timedelta, timezone
    import yaml

    from cloud_network_benchmark.contracts.admission import ScheduleEntry
    from cloud_network_benchmark.manifests import (
        CampaignManifest, ChildRunManifest, LifecycleEvent, StaticGitProvenance,
        initialize_campaign, recompute_parent_manifest,
    )
    from tests.f12_support import materialize_f08_pair
    from tests.unit.test_validation import NOW

    providers = ("aws", "azure", "gcp")
    parents, targets, native_rows = {}, {}, {}
    for entry, name, config_source in (
        ("V-S1", "20261129T213134Z-exp-903-f33b363d.json",
            repository_root / "configs/tests/exp-903-three-provider-smoke.yaml"),
        ("V-S3", "20261129T213134Z-exp-003-9fc280f4.json",
            repository_root / "configs/experiments/exp-003-placement-optimization.yaml"),
    ):
        entry_root = tmp_path / entry
        entry_root.mkdir()
        config = yaml.safe_load(config_source.read_text(encoding="utf-8"))
        if entry == "V-S3":
            smoke = yaml.safe_load((repository_root / "configs/tests/exp-903-three-provider-smoke.yaml").read_text())
            config.update(mode="acceptance", config_id="exp-003-acceptance")
            config["benchmark"] = smoke["benchmark"]
            config["admission"] = smoke["admission"]
            config["admission"].update(priority="P1", requires_common_n=False, requires_schedule=False)
        config["scheduled_start"] = "2026-10-21T00:00:00Z"
        # Config resolution requires a repository-owned configs/tests path.
        # Keep this synthetic file transient and remove it via pytest finalization.
        config_path = repository_root / "configs" / "tests" / f"f08-week-engineering-{tmp_path.name}-{entry.lower()}.yaml"
        request.addfinalizer(lambda path=config_path: path.unlink(missing_ok=True))
        config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        row_text = f"{entry},{config['experiment_id']},{config['config_id']}"
        schedule = ScheduleEntry(schema_version=2, entry_id=entry, config_id=config["config_id"],
            experiment_id=config["experiment_id"], scheduled_start=datetime(2026, 10, 21, tzinfo=NOW.tzinfo),
            window_label="morning", source_path="tests/fixtures/f08/schedule.csv",
            source_sha256=hashlib.sha256(b"SYNTHETIC OFFLINE schedule").hexdigest(),
            row_sha256=hashlib.sha256(row_text.encode()).hexdigest(),
            original_header="entry_id,experiment_id,config_id", original_row=row_text,
            columns=["entry_id", "experiment_id", "config_id"],
            priority="P0" if entry == "V-S1" else "P1")
        initialized = initialize_campaign(config_path, repository_root, entry_root / "results",
            frozen_clock, deterministic_token, StaticGitProvenance(fake_git_commits["implementation"]),
            StaticGitProvenance(fake_git_commits["design"]), schedule_entry=schedule)
        rows = {}
        for provider in providers:
            provider_root = entry_root / f"provider-{provider}"
            provider_root.mkdir()
            descriptor, result, _selection = materialize_f08_pair(repository_root, provider_root,
                frozen_clock, deterministic_token, fake_git_commits, request, mode="acceptance",
                provider=provider, config_name=config_path.name, shared_slot=True,
                initialized_campaign=initialized, initialized_config_path=config_path,
                schedule_entry=schedule)
            result = _o37_fixture_result(result, entry, provider)
            result_root = Path(descriptor.child_result_root)
            (result_root / "validation").mkdir(exist_ok=True)
            (result_root / "validation/input.json").write_text(descriptor.model_dump_json())
            (result_root / "validation/result.json").write_text(result.model_dump_json())
            child_path = Path(descriptor.child_manifest_path)
            child = ChildRunManifest.model_validate_json(child_path.read_bytes())
            child_path.write_text(child.model_copy(update={
                "validation_status": result.validation_status}).model_dump_json())
            rows[provider] = {"descriptor": descriptor, "result": result,
                "descriptor_path": result_root / "validation/input.json",
                "result_path": result_root / "validation/result.json", "child_path": child_path}
            if provider == "aws":
                from cloud_network_benchmark.contracts.campaign import ResolvedCampaign
                snapshot_path = Path(descriptor.resolved_snapshot_path)
                if not snapshot_path.is_absolute():
                    snapshot_path = result_root / snapshot_path
                targets[entry] = ResolvedCampaign.model_validate_json(snapshot_path.read_bytes())
        parent_path = Path(initialized.parent_manifest_path)
        recompute_parent_manifest(parent_path, datetime.now(timezone.utc) + timedelta(seconds=1),
            "SYNTHETIC OFFLINE native acceptance fixture")
        parent = CampaignManifest.model_validate_json(parent_path.read_bytes())
        failed_at = parent.updated_at + timedelta(seconds=1)
        parent = CampaignManifest.model_validate(parent.model_dump(mode="json") | {
            "aggregate_state": "failed", "updated_at": failed_at,
            "lifecycle_events": [*parent.model_dump(mode="python")["lifecycle_events"],
                LifecycleEvent(state_domain="campaign", state="failed", occurred_at=failed_at,
                    detail="SYNTHETIC OFFLINE fixture preserves failed original state")],
        })
        named = parent_path.parent / name
        named.write_text(parent.model_dump_json())
        parents[entry] = {"path": named, "parent": parent, "rows": rows,
            "run_ids": {str(ref.provider): ref.run_id for ref in parent.child_runs},
            "config_path": config_path}

    # Build actual content-addressed replay parents and receipts. These are local
    # synthetic capsules; only the ordinary trusted verifier path is exercised.
    import cloud_network_benchmark.acceptance_review as review
    receipt_refs, replay_rows = {}, []
    replay_root = tmp_path / "synthetic-replays"
    replay_root.mkdir()
    for entry, parent_data in parents.items():
        replay_path = replay_root / parent_data["path"].name
        replay_path.write_bytes(parent_data["path"].read_bytes())
        replay_parent = CampaignManifest.model_validate_json(replay_path.read_bytes())
        children, archives, validations = {}, {}, {}
        for provider, row in parent_data["rows"].items():
            child_path = row["child_path"]
            digest = hashlib.sha256(child_path.read_bytes()).hexdigest()
            children[provider] = {"path": str(child_path), "sha256": digest}
            archives[provider] = {"manifest_sha256": digest,
                "completion_generation": f"SYNTHETIC-{entry}-{provider}"}
            validations[provider] = {"result": {"run_id": row["descriptor"].identity.run_id}}
        receipt = {"status": "replayed_invalid", "capsule_sha256": "synthetic-capsule",
            "replayed_manifests": {"parent": {"path": str(replay_path),
                "sha256": hashlib.sha256(replay_path.read_bytes()).hexdigest()}, "children": children},
            "archives": archives, "validation": validations}
        receipt_path = replay_root / f"{entry}-receipt.json"
        receipt_path.write_text(json.dumps(receipt, sort_keys=True), encoding="utf-8")
        receipt_refs[entry] = {"path": str(receipt_path),
            "sha256": hashlib.sha256(receipt_path.read_bytes()).hexdigest()}
        replay_rows.append({"original_parent": {"path": str(parent_data["path"]),
            "sha256": hashlib.sha256(parent_data["path"].read_bytes()).hexdigest()},
            "replay_parent": {"path": str(replay_path),
                "sha256": hashlib.sha256(replay_path.read_bytes()).hexdigest()}})

    # The historical source fixture is tied to a real clean temporary git commit
    # and to the actual generated descriptors, result files, and native artifacts.
    consumer_root = tmp_path / "synthetic-v3-consumer"
    consumer_root.mkdir()
    subprocess.run(["git", "init", "-q", str(consumer_root)], check=True)
    subprocess.run(["git", "-C", str(consumer_root), "config", "user.email", "offline@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(consumer_root), "config", "user.name", "Synthetic Offline"], check=True)
    module_bindings = {}
    for module_name in ("validation.py", "build_bundle.py"):
        path = consumer_root / "src/cloud_network_benchmark" / module_name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# SYNTHETIC OFFLINE pinned consumer fixture: {module_name}\n", encoding="utf-8")
        key = "validation_module" if module_name == "validation.py" else "build_bundle_module"
        module_bindings[key] = {"path": str(path.relative_to(consumer_root)),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    subprocess.run(["git", "-C", str(consumer_root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(consumer_root), "commit", "-qm", "synthetic offline consumer"], check=True)
    consumer_revision = subprocess.check_output(["git", "-C", str(consumer_root), "rev-parse", "HEAD"], text=True).strip()
    consumer_tree = subprocess.check_output(["git", "-C", str(consumer_root), "rev-parse", "HEAD^{tree}"], text=True).strip()
    consumer = {"repository_root": str(consumer_root), "revision": consumer_revision,
        "tree": consumer_tree, "clean": True, **module_bindings}
    monkeypatch.setattr(review, "_HISTORICAL_V3_CONSUMER_REVISION", consumer_revision)
    historical_refs, historical_hashes = {}, {}
    for entry, parent_data in parents.items():
        rows = {}
        for provider, row in parent_data["rows"].items():
            rows[provider] = {
                "descriptor": {"path": str(row["descriptor_path"]),
                    "sha256": hashlib.sha256(row["descriptor_path"].read_bytes()).hexdigest()},
                "saved_result": {"path": str(row["result_path"]),
                    "sha256": hashlib.sha256(row["result_path"].read_bytes()).hexdigest()},
                "result": row["result"].model_dump(mode="json"),
                "artifact_count": len(row["descriptor"].artifact_records),
            }
        source = {"kind": "O37-original-V3-semantic-revalidation",
            "historical_consumer": consumer,
            "original_measurement_source": fake_git_commits["implementation"],
            "materialization_root": str(tmp_path / entry), "rows": rows}
        source_path = tmp_path / f"{entry}-historical-validation.json"
        source_path.write_text(json.dumps(source, sort_keys=True), encoding="utf-8")
        digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
        historical_refs[entry] = {"path": str(source_path), "sha256": digest}
        historical_hashes[entry] = digest
    # Both hashes are synthetic fixture identities. Production constants and
    # source pins are untouched outside this isolated test process.
    monkeypatch.setattr(review, "_HISTORICAL_V3_SOURCE_SHA256", historical_hashes["V-S1"])
    monkeypatch.setattr(review, "_O37_WEEK_REPLAY_RECEIPTS", {
        entry: receipt_refs[entry]["sha256"] for entry in receipt_refs})

    # Create independent closed-cleanup proof with exact original failed run IDs.
    providers = ("aws", "azure", "gcp")
    run_groups = {entry: parent_data["run_ids"] for entry, parent_data in parents.items()}
    def write_json(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    journal_ref = write_json("synthetic-original-failed-journal.json", {"synthetic": True})
    recovery_ref = write_json("synthetic-saved-recovery.json", {"providers": [
        {"provider": provider, "cleanup_open": False, "creation_may_have_started": False,
            "expiry_registered": False} for provider in providers]})
    reconciliation_ref = write_json("synthetic-cleanup-reconciliation.json", {
        "stage_id": review._O37_WEEK_STAGE_ID, "measurement_not_resumed": True,
        "entries": {entry: {"cleanup_open": False, "execution": "not_resumed", "state": "failed"}
            for entry in run_groups}})
    absence_ref = write_json("synthetic-independent-absence.json", {
        "kind": "synthetic-independent-absence-v1", "stage_id": review._O37_WEEK_STAGE_ID,
        "expected_children": run_groups, "status": "PASS",
        "rows": [{"passed": True, "resource_mutation": False} for _ in range(11)]})
    provider_evidence = {entry: {"saved_recovery": recovery_ref,
        "current_provider_cleanup_closed": {provider: True for provider in providers}}
        for entry in run_groups}
    closeout_doc = {"kind": "O37-terminal-failed-data-partial-with-recovered-cleanup",
        "stage_id": review._O37_WEEK_STAGE_ID, "measurement_source": fake_git_commits["implementation"],
        "current_cleanup_closed": True, "original_failed_journal": journal_ref,
        "cleanup_reconciliation": reconciliation_ref, "independent_absence": absence_ref,
        "provider_evidence": provider_evidence}
    closeout_ref = write_json("synthetic-terminal-closeout.json", closeout_doc)

    # Construct a hash-consistent card -> human decision -> authority chain.
    card_path = tmp_path / "synthetic-paid-card.json"
    card_path.write_text('{"synthetic_offline_only":true}', encoding="utf-8")
    card_hash = hashlib.sha256(card_path.read_bytes()).hexdigest()
    decision_id = "synthetic-week-authority"
    stage_id = "synthetic-week-stage"
    draft_hash = hashlib.sha256(b"SYNTHETIC OFFLINE week draft").hexdigest()
    scope_hash = hashlib.sha256(b"SYNTHETIC OFFLINE week whole campaign scope").hexdigest()
    entry_ids = [f"M-S{index:02d}" for index in range(1, 29)] + [f"M-S{index:02d}" for index in range(29, 57)]
    parent_bindings = [{"path": str(data["path"]),
        "sha256": hashlib.sha256(data["path"].read_bytes()).hexdigest()} for data in parents.values()]
    decision = {"decision": "approved", "authority_id": decision_id, "stage_id": stage_id,
        "draft_sha256": draft_hash, "approved_project_ceiling_eur": "100.00",
        "workflow_lifetime_cap_seconds": 1_000_000, "financial_freshness_policy": {"synthetic": True},
        "engineering_acceptance": {"kind": "week-engineering-acceptance-disposition",
            "schema_version": 1, "authority_id": decision_id, "paid_card_sha256": card_hash,
            "stage_id": stage_id, "draft_sha256": draft_hash, "campaign_scope_sha256": scope_hash,
            "mode": "short_study", "entry_ids": entry_ids,
            "o37_stage_id": review._O37_WEEK_STAGE_ID, "o37_entries": ["V-S1", "V-S3"],
            "registered_failure_applicability": ["V-S1", "V-S3"],
            "historical_validation_sha256": historical_hashes,
            "accepted_deviations": review._O37_WEEK_DEVIATIONS,
            "parent_manifests": parent_bindings, "funding_or_dispatch_by_this_record": False}}
    decision_path = tmp_path / "synthetic-week-human-decision.json"
    decision_path.write_text(json.dumps(decision, sort_keys=True), encoding="utf-8")
    decision_hash = hashlib.sha256(decision_path.read_bytes()).hexdigest()
    authority = {"authority_type": __import__("cloud_network_benchmark.week_plan_authority",
        fromlist=["AUTHORITY_TYPE"]).AUTHORITY_TYPE, "schema_version": 2,
        "approval_status": "approved", "authority_id": decision_id, "stage_id": stage_id,
        "draft_sha256": draft_hash, "campaign_scope_sha256": scope_hash,
        "financial_source_sha256": card_hash, "workflow_lifetime_cap_seconds": 1_000_000,
        "approved_project_ceiling_eur": "100.00", "financial_freshness_policy": {"synthetic": True},
        "decision_source_path": str(decision_path), "decision_source_sha256": decision_hash,
        "campaign_entries": [{"entry_id": entry_id} for entry_id in entry_ids]}
    authority_path = tmp_path / "synthetic-week-authority.json"
    authority_path.write_text(json.dumps(authority, sort_keys=True), encoding="utf-8")
    authority_ref = {"path": str(authority_path),
        "sha256": hashlib.sha256(authority_path.read_bytes()).hexdigest(),
        **{key: authority[key] for key in ("authority_id", "stage_id", "draft_sha256",
            "campaign_scope_sha256", "financial_source_sha256", "workflow_lifetime_cap_seconds",
            "approved_project_ceiling_eur")}, "financial_source_path": str(card_path),
        "entry_id": "M-S01"}

    # Rewrite the source-valid public wrapper with both exact source paths.
    from tests.integration.test_campaign_acceptance import _materialize_review
    from cloud_network_benchmark.admission import _validate_paid_acceptance_evidence
    base_root = tmp_path / "base"
    base_root.mkdir()
    _base_campaign, evidence, _raw = _materialize_review(repository_root, base_root,
        frozen_clock, deterministic_token, fake_git_commits, request)
    accepted = [{"path": str(data["path"]),
        "sha256": hashlib.sha256(data["path"].read_bytes()).hexdigest()} for data in parents.values()]
    wrapper = {"schema_version": 1, "accepted_campaigns": [row["path"] for row in accepted],
        "repository_root": str(repository_root),
        "registered_failure_review": evidence["registered_failure_review"]["path"]}
    wrapper_path = tmp_path / "synthetic-public-acceptance-review.yaml"
    wrapper_path.write_text(yaml.safe_dump(wrapper, sort_keys=False), encoding="utf-8")
    evidence.update(source_path=str(wrapper_path),
        source_sha256=hashlib.sha256(wrapper_path.read_bytes()).hexdigest(),
        accepted_campaigns=accepted, requested_provider_scope=None,
        week_entry_id="M-S01")
    evidence["week_engineering_acceptance_policy"] = {
        "authority": authority_ref, "financial_source_path": str(card_path),
        "entry_id": "M-S01", "stage_id": review._O37_WEEK_STAGE_ID,
        "accepted_campaigns": accepted, "historical_validation": historical_refs,
        "replay_receipts": receipt_refs, "replay_campaigns": replay_rows,
        "replay_repository_root": str(replay_root), "terminal_closeout": closeout_ref}
    # Create one target for each original accepted scenario and rewrite only its
    # disposable schedule identity to the matching synthetic whole-WEEK entry.
    targets_by_week_entry = {}
    for source_entry, week_entry in (("V-S1", "M-S01"), ("V-S3", "M-S29")):
        target = targets[source_entry].model_copy(update={"mode": "short_study"})
        schedule_ref = target.schedule_entry
        schedule_value = schedule_ref.value.model_copy(update={"entry_id": week_entry})
        target = target.model_copy(update={"schedule_entry": schedule_ref.model_copy(update={"value": schedule_value})})
        evidence["week_engineering_acceptance_policy"]["entry_id"] = week_entry
        _validate_paid_acceptance_evidence(evidence, target)
        targets_by_week_entry[week_entry] = target
    return evidence, targets_by_week_entry, parents, historical_refs, receipt_refs, closeout_ref


def test_public_consumer_synthetic_week_pair_and_bound_negative_cases(repository_root, tmp_path,
        frozen_clock, deterministic_token, fake_git_commits, request, monkeypatch):
    import json
    from cloud_network_benchmark.admission import _validate_paid_acceptance_evidence

    evidence, targets, _parents, historical, receipts, closeout = _make_synthetic_public_week_evidence(
        repository_root, tmp_path, frozen_clock, deterministic_token, fake_git_commits, request, monkeypatch)
    # Both original scenarios pass through the public gate using complete,
    # hash-consistent synthetic descriptors, replay receipts, decision and authority.
    for entry_id, target in targets.items():
        if entry_id == "M-S01":
            evidence["week_engineering_acceptance_policy"].pop("entry_id", None)
        else:
            evidence["week_engineering_acceptance_policy"]["entry_id"] = entry_id
        _validate_paid_acceptance_evidence(evidence, target)

    policy = evidence["week_engineering_acceptance_policy"]
    policy["entry_id"] = "M-S29"
    with pytest.raises(ValueError, match="entry differs"):
        _validate_paid_acceptance_evidence(evidence, targets["M-S01"])
    policy["entry_id"] = "M-S01"
    policy["historical_validation"] = {"V-S1": historical["V-S3"], "V-S3": historical["V-S1"]}
    with pytest.raises(ValueError, match="historical source ref differs"):
        _validate_paid_acceptance_evidence(evidence, targets["M-S01"])
    policy["historical_validation"] = historical

    receipt_path = Path(receipts["V-S3"]["path"])
    receipt_bytes = receipt_path.read_bytes()
    receipt_path.write_bytes(receipt_bytes + b"\n")
    with pytest.raises(ValueError, match="replay receipt hash differs"):
        _validate_paid_acceptance_evidence(evidence, targets["M-S01"])
    receipt_path.write_bytes(receipt_bytes)

    recovery_ref = json.loads(Path(closeout["path"]).read_text())["provider_evidence"]["V-S1"]["saved_recovery"]
    recovery_path = Path(recovery_ref["path"])
    recovery = json.loads(recovery_path.read_text())
    recovery["providers"][0]["cleanup_open"] = True
    recovery_path.write_text(json.dumps(recovery, sort_keys=True), encoding="utf-8")
    recovery_ref["sha256"] = hashlib.sha256(recovery_path.read_bytes()).hexdigest()
    closeout_doc = json.loads(Path(closeout["path"]).read_text())
    for row in closeout_doc["provider_evidence"].values():
        row["saved_recovery"] = recovery_ref
    closeout_path = Path(closeout["path"])
    closeout_path.write_text(json.dumps(closeout_doc, sort_keys=True), encoding="utf-8")
    closeout["sha256"] = hashlib.sha256(closeout_path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="saved recovery still records an open provider cleanup"):
        _validate_paid_acceptance_evidence(evidence, targets["M-S01"])
