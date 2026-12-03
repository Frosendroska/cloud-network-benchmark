"""Source-backed acceptance applicability using real materialized native DTOs.

Every review here is explicitly synthetic offline evidence for testing; this
module never executes a provider or asserts empirical acceptance.
"""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from pathlib import Path

import pytest
import yaml


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _materialize_review(repository_root, tmp_path, frozen_clock, deterministic_token,
                        fake_git_commits, request):
    from tests.f12_support import materialize_f08_pair
    from cloud_network_benchmark.manifests import ChildRunManifest, CampaignManifest, recompute_parent_manifest
    from cloud_network_benchmark.contracts.campaign import ResolvedCampaign

    # Materialize every selected provider in this actual one-provider scope,
    # rather than falsely marking untouched siblings of a three-cloud parent done.
    config_name = "exp-900-single-provider-north.yaml"
    value, result, _ = materialize_f08_pair(repository_root, tmp_path, frozen_clock,
        deterministic_token, fake_git_commits, request, mode="acceptance", config_name=config_name)
    raw = Path(value.child_result_root)
    (raw / "validation").mkdir(exist_ok=True)
    (raw / "validation/input.json").write_text(value.model_dump_json())
    (raw / "validation/result.json").write_text(result.model_dump_json())
    child_path = Path(value.child_manifest_path)
    child = ChildRunManifest.model_validate_json(child_path.read_bytes())
    child = child.model_copy(update={"validation_status": result.validation_status})
    child_path.write_text(child.model_dump_json())
    parent_path = Path(value.campaign_manifest_path)
    parent = CampaignManifest.model_validate_json(parent_path.read_bytes())
    parent = recompute_parent_manifest(parent_path, max(parent.updated_at, child.updated_at) + timedelta(seconds=1),
                                      "synthetic offline native fixture accepted")
    assert parent.aggregate_state == "succeeded"
    target = ResolvedCampaign.model_validate_json((raw / "config.resolved.json").read_bytes())
    checks = {}
    for name, provider in (("V-A-FAIL", "aws"), ("V-Z-FAIL", "azure"), ("V-G-FAIL", "gcp")):
        attempt = f"synthetic-offline-{provider}-attempt"
        row = {"provider": provider, "attempt_id": attempt}
        for action in ("server_failure", "controller_loss", "expiry", "cleanup"):
            source = tmp_path / f"{name}-{action}.txt"
            source.write_text(f"SYNTHETIC OFFLINE TEST ONLY: {attempt}, {action}\n")
            row[action] = {"status": "passed", "source_path": str(source), "source_sha256": _sha(source)}
        checks[name] = row
    failures = tmp_path / "synthetic-failure-review.yaml"
    failures.write_text(yaml.safe_dump({"schema_version": 1, "checks": checks}))
    accepted_options = {"account_id": "123456789012", "ami_ids": {"eu-north-1": "ami-0123456789abcdef0"}}
    runtime_path = tmp_path / "synthetic-accepted-runtime.json"
    runtime_path.write_text(json.dumps({"initialized_campaign_manifest": str(parent_path),
        "providers": {"aws": {"options": accepted_options}}}))
    source = tmp_path / "synthetic-paid-review.yaml"
    source.write_text(yaml.safe_dump({"schema_version": 1, "accepted_campaigns": [str(parent_path)],
        "repository_root": str(repository_root), "registered_failure_review": str(failures),
        "accepted_runtime_configs": {str(parent_path): {"path": str(runtime_path), "sha256": _sha(runtime_path)}}}))
    evidence = {"evidence_id": "synthetic-offline-acceptance-review", "source_path": str(source),
        "source_sha256": _sha(source), "accepted_campaigns": [{"path": str(parent_path), "sha256": _sha(parent_path)}],
        "repository_root": str(repository_root), "registered_failure_review": {"path": str(failures), "sha256": _sha(failures)},
        "requested_provider_scope": {"aws": accepted_options}}
    return target, evidence, raw


def test_materialized_native_acceptance_and_exact_failure_sources_cover_matching_scope(repository_root, tmp_path,
        frozen_clock, deterministic_token, fake_git_commits, request):
    from cloud_network_benchmark.admission import _validate_paid_acceptance_evidence

    campaign, evidence, _ = _materialize_review(repository_root, tmp_path, frozen_clock,
        deterministic_token, fake_git_commits, request)
    _validate_paid_acceptance_evidence(evidence, campaign)


def test_public_cal_admission_requires_archived_replay_mapping_for_opt_in_policy(repository_root, tmp_path,
        frozen_clock, deterministic_token, fake_git_commits, request, monkeypatch):
    from cloud_network_benchmark.admission import _validate_paid_acceptance_evidence
    import cloud_network_benchmark.acceptance_review as review

    campaign, evidence, _ = _materialize_review(repository_root, tmp_path, frozen_clock,
        deterministic_token, fake_git_commits, request)
    # The public consumer still executes native validation/replay from materialized DTOs.
    # This test substitutes only the known policy digest so the genuine user record remains external.
    policy = {"kind": "genuine-human-engineering-quality-and-CAL-delegation", "schema_version": 1,
        "source_message": {"message_id": "4ed52f2a-a076-4830-8dfc-0ce61aedcdb7",
            "raw_line_sha256": "53b9e01843ecc696b34cae4bbbf25f80c536727ab3caf69b3266b4cf74786930"},
        "funding_or_dispatch_by_this_record": False, "new_spending_ceiling_or_reserve_release": False}
    source = tmp_path / "synthetic-policy.json"
    source.write_text(json.dumps(policy))
    digest = _sha(source)
    monkeypatch.setattr(review, "_HUMAN_CAL_POLICY_SHA256", digest)
    evidence["cal_quality_policy"] = {"path": str(source), "sha256": digest}
    with pytest.raises(ValueError, match="lacks historical validation source binding"):
        _validate_paid_acceptance_evidence(evidence, campaign)


def test_cal_quality_disposition_rejects_unusable_or_nonwhitelisted_replay():
    from types import SimpleNamespace
    from cloud_network_benchmark.acceptance_review import _cal_replay_disposition

    metrics = {"units": [
        {"phase": "idle_latency", "unit_id": "idle", "sample_count": 1,
            "rtt": {"median_us": {"value": 95}},
            "coverage": {"requested_seconds": 10, "active_probe_seconds": {"value": 9.9}}},
        {"phase": "single_flow", "unit_id": "single", "sample_count": 1, "receiver_interval_count": 1,
            "rtt": {"median_us": {"value": 1900}},
                "tcp": {"throughput_gbps": {"value": .1}, "received_bytes": {"value": 100},
                    "measured_seconds": {"value": 9.9}},
            "coverage": {"requested_seconds": 10, "observed_receiver_seconds": {"value": 9.9}}},
        {"phase": "multi_flow", "unit_id": "multi", "sample_count": 0, "receiver_interval_count": 1,
            "rtt": {"median_us": {"value": None}}, "tcp": {}}]}
    candidate = SimpleNamespace(metrics=SimpleNamespace(value=metrics), findings=[],
        validation_status=SimpleNamespace(data_validity="partial"))
    descriptor = SimpleNamespace(artifact_records=[], child_result_root=str(Path.cwd()))
    _cal_replay_disposition(candidate, candidate, descriptor)
    candidate.findings = [SimpleNamespace(severity="error", code="native.iperf3.session_mismatch", unit_id="multi", message="wrong session")]
    with pytest.raises(ValueError):
        _cal_replay_disposition(candidate, candidate, descriptor)
    candidate.findings = []
    metrics["units"][1]["tcp"]["throughput_gbps"]["value"] = None
    with pytest.raises(ValueError):
        _cal_replay_disposition(candidate, candidate, descriptor)


def test_cal_boundary_errors_must_be_outside_complete_server_sessions(tmp_path):
    from types import SimpleNamespace
    from cloud_network_benchmark.acceptance_review import _validate_boundary_only_iperf3_errors

    rows = [
        {"event": "error", "data": {"error": "before session"}},
        {"event": "end", "data": {}},
        {"event": "start", "data": {"cookie": "single"}},
        {"event": "interval", "data": {"sum": {"bytes": 10}}},
        {"event": "end", "data": {"sum_received": {"bytes": 10}}},
        {"event": "start", "data": {"cookie": "multi"}},
        {"event": "end", "data": {"sum_received": {"bytes": 20}}},
        {"event": "error", "data": {"error": "after session"}},
        {"event": "end", "data": {}},
    ]
    source = tmp_path / "server.jsonl"
    source.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    record = SimpleNamespace(artifact_id="server", path=str(source), sha256=SimpleNamespace(value=_sha(source)))
    descriptor = SimpleNamespace(artifact_records=[record], child_result_root=str(tmp_path))
    error = SimpleNamespace(code="native.iperf3.error", message="line 1: iperf3 error event", artifact_id="server")
    _validate_boundary_only_iperf3_errors([error], descriptor)
    rows[3] = {"event": "error", "data": {"error": "in session"}}
    source.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    record.sha256 = SimpleNamespace(value=_sha(source))
    error.message = "line 4: iperf3 error event"
    with pytest.raises(ValueError):
        _validate_boundary_only_iperf3_errors([error], descriptor)


def test_cal_terminal_cleanup_closeout_accepts_closed_late_and_rejects_open(tmp_path):
    from types import SimpleNamespace
    from cloud_network_benchmark.acceptance_review import _cal_cleanup_closeout, _cal_original_state_allowed

    assert _cal_original_state_allowed("partially_complete", quality_policy=True)
    assert not _cal_original_state_allowed("partially_complete", quality_policy=False)
    assert not _cal_original_state_allowed("initialized", quality_policy=True)

    providers = ("aws", "azure", "gcp")
    run_groups = {entry: {provider: f"{entry}-{provider}-run" for provider in providers}
        for entry in ("V-S1", "V-S3")}
    original = SimpleNamespace(child_runs=[SimpleNamespace(provider=provider, run_id=run_id)
        for provider, run_id in run_groups["V-S1"].items()],
        config_provenance=SimpleNamespace(implementation_git_commit=SimpleNamespace(value="a" * 40)))
    child = SimpleNamespace(provider="azure", run_id=run_groups["V-S1"]["azure"])

    def write_json(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value, sort_keys=True))
        return {"path": str(path), "sha256": _sha(path)}

    original_journal = write_json("original-failed-journal.json", {"preserved": True})
    recovery = write_json("saved-recovery.json", {"schema_version": 1, "attempt_id": "attempt",
        "providers": [{"provider": provider, "cleanup_open": False,
            "creation_may_have_started": False, "expiry_registered": False} for provider in providers]})
    reconciliation = write_json("cleanup-reconciliation.json", {"stage_id": "stage",
        "measurement_not_resumed": True, "entries": {entry: {"cleanup_open": False,
            "execution": "not_resumed", "state": "failed"} for entry in run_groups}})
    absence = write_json("independent-absence.json", {"kind": "independent-absence-v1", "stage_id": "stage",
        "expected_children": run_groups, "status": "PASS",
        "rows": [{"passed": True} for _ in range(11)]})
    provider_evidence = {entry: {"saved_recovery": recovery,
        "current_provider_cleanup_closed": {provider: True for provider in providers},
        "original_provider_outcomes": {provider: "failed" for provider in providers}}
        for entry in run_groups}
    closeout_doc = {"kind": "O37-terminal-failed-data-partial-with-recovered-cleanup", "stage_id": "stage",
        "measurement_source": "a" * 40, "tree": "source-bound", "original_failed_journal": original_journal,
        "cleanup_reconciliation": reconciliation, "independent_absence": absence,
        "current_cleanup_closed": True, "provider_evidence": provider_evidence}
    closeout = write_json("terminal-closeout.json", closeout_doc)
    policy = {"stage_id": "stage", "terminal_closeout": closeout}
    _cal_cleanup_closeout(policy, original, child)

    recovery_path = Path(recovery["path"])
    data = json.loads(recovery_path.read_text())
    data["providers"][1]["cleanup_open"] = True
    recovery_path.write_text(json.dumps(data, sort_keys=True))
    recovery["sha256"] = _sha(recovery_path)
    for entry in run_groups:
        provider_evidence[entry]["saved_recovery"] = recovery
    closeout_path = Path(closeout["path"])
    closeout_path.write_text(json.dumps(closeout_doc, sort_keys=True))
    closeout["sha256"] = _sha(closeout_path)
    with pytest.raises(ValueError):
        _cal_cleanup_closeout(policy, original, child)
    data["providers"][1]["cleanup_open"] = False
    recovery_path.write_text(json.dumps(data, sort_keys=True))
    recovery["sha256"] = _sha(recovery_path)
    for entry in run_groups:
        provider_evidence[entry]["saved_recovery"] = recovery
    closeout_path.write_text(json.dumps(closeout_doc | {"measurement_source": "b" * 40}, sort_keys=True))
    closeout["sha256"] = _sha(closeout_path)
    with pytest.raises(ValueError, match="measurement source commit"):
        _cal_cleanup_closeout(policy, original, child)


def test_cal_historical_validation_requires_pinned_clean_consumer_and_materialized_artifacts(repository_root,
        tmp_path, frozen_clock, deterministic_token, fake_git_commits, request, monkeypatch):
    import subprocess
    import cloud_network_benchmark.acceptance_review as review
    from cloud_network_benchmark.contracts.validation import ValidatorInput, ValidationResult

    _campaign, _evidence, raw = _materialize_review(repository_root, tmp_path, frozen_clock,
        deterministic_token, fake_git_commits, request)
    descriptor_path = raw / "validation/input.json"
    result_path = raw / "validation/result.json"
    descriptor = ValidatorInput.model_validate_json(descriptor_path.read_bytes())
    saved = ValidationResult.model_validate_json(result_path.read_bytes())
    consumer_root = tmp_path / "historical-consumer"
    consumer_root.mkdir()
    subprocess.run(["git", "init", "-q", str(consumer_root)], check=True)
    subprocess.run(["git", "-C", str(consumer_root), "config", "user.email", "offline@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(consumer_root), "config", "user.name", "Offline test"], check=True)
    modules = {}
    for name in ("validation.py", "build_bundle.py"):
        module = consumer_root / "src/cloud_network_benchmark" / name
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text(f"# synthetic pinned consumer module: {name}\n")
        modules["validation_module" if name == "validation.py" else "build_bundle_module"] = {
            "path": str(module.relative_to(consumer_root)), "sha256": _sha(module)}
    subprocess.run(["git", "-C", str(consumer_root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(consumer_root), "commit", "-qm", "synthetic offline consumer"], check=True)
    consumer = {"repository_root": str(consumer_root), "revision": subprocess.check_output(
        ["git", "-C", str(consumer_root), "rev-parse", "HEAD"], text=True).strip(),
        "tree": subprocess.check_output(["git", "-C", str(consumer_root), "rev-parse", "HEAD^{tree}"], text=True).strip(),
        "clean": True, **modules}
    monkeypatch.setattr(review, "_HISTORICAL_V3_CONSUMER_REVISION", consumer["revision"])
    measurement_commit = descriptor.implementation_git_commit.value
    result_json = saved.model_dump(mode="json")
    source = {"kind": "O37-original-V3-semantic-revalidation", "historical_consumer": consumer,
        "original_measurement_source": measurement_commit, "materialization_root": str(tmp_path),
        "rows": {"aws": {"descriptor": {"path": str(descriptor_path), "sha256": _sha(descriptor_path)},
            "saved_result": {"path": str(result_path), "sha256": _sha(result_path)},
            "result": result_json, "artifact_count": len(descriptor.artifact_records)}}}
    historical_source = tmp_path / "historical-validation-source.json"
    historical_source.write_text(json.dumps(source, sort_keys=True))
    source_ref = {"path": str(historical_source), "sha256": _sha(historical_source)}
    monkeypatch.setattr(review, "_HISTORICAL_V3_SOURCE_SHA256", source_ref["sha256"])
    result = review._cal_historical_results(source_ref, {"aws"})
    assert result["aws"][0].run_id == descriptor.identity.run_id
    assert json.loads(result_path.read_text())["validation_status"]["comparison_eligibility"] == "ineligible"

    source["rows"]["aws"]["result"]["metrics"]["value"]["units"][0]["sample_count"] += 1
    historical_source.write_text(json.dumps(source, sort_keys=True))
    source_ref["sha256"] = _sha(historical_source)
    monkeypatch.setattr(review, "_HISTORICAL_V3_SOURCE_SHA256", source_ref["sha256"])
    with pytest.raises(ValueError, match="comparison-only"):
        review._cal_historical_results(source_ref, {"aws"})


def test_registered_failure_review_accepts_explicit_physical_loss_waiver_with_ordinary_recovery(tmp_path):
    from cloud_network_benchmark.acceptance_review import _failure_review, _runtime_scope_sha256

    checks = {}
    for registered, provider in (("V-A-FAIL", "aws"), ("V-Z-FAIL", "azure"), ("V-G-FAIL", "gcp")):
        attempt = f"synthetic-{provider}-attempt"
        config = tmp_path / f"{registered}-config.yaml"
        config.write_text("SYNTHETIC OFFLINE TEST ONLY: registered config\n")
        runtime = tmp_path / f"{registered}-runtime.json"
        runtime.write_text('{"synthetic": true}\n')
        row = {"provider": provider, "attempt_id": attempt, "config_identity": {
            "config_path": str(config), "config_sha256": _sha(config), "source_config_sha256": "a" * 64,
            "runtime_config_path": str(runtime), "runtime_config_sha256": _sha(runtime),
            "runtime_scope_sha256": _runtime_scope_sha256(runtime), "implementation_git_commit": {"value": "a" * 40}}}
        for action in ("server_failure", "expiry", "cleanup", "ordinary_recovery"):
            source = tmp_path / f"{registered}-{action}.txt"
            source.write_text(f"SYNTHETIC OFFLINE TEST ONLY: {attempt}: {action}\n")
            row[action] = {"status": "passed", "source_path": str(source), "source_sha256": _sha(source)}
        waiver = tmp_path / f"{registered}-waiver.txt"
        waiver.write_text("SYNTHETIC OFFLINE TEST ONLY: the physical controller-loss check is waived.\n")
        row["controller_loss"] = {"status": "waived", "reason": "Physical Halle loss is explicitly waived.",
            "source_path": str(waiver), "source_sha256": _sha(waiver)}
        checks[registered] = row
    review = tmp_path / "failure-review.yaml"
    review.write_text(yaml.safe_dump({"schema_version": 1, "checks": checks}))
    _failure_review({"path": str(review), "sha256": _sha(review)})


@pytest.mark.parametrize("damage", ["no_waiver", "missing_recovery", "missing_expiry",
    "missing_server_failure", "missing_cleanup", "wrong_attempt", "wrong_source_hash", "changed_config"])
def test_physical_loss_waiver_does_not_bypass_registered_failure_outcomes(tmp_path, damage):
    from cloud_network_benchmark.acceptance_review import _failure_review, _runtime_scope_sha256

    checks = {}
    for registered, provider in (("V-A-FAIL", "aws"), ("V-Z-FAIL", "azure"), ("V-G-FAIL", "gcp")):
        attempt = f"synthetic-{provider}-attempt"
        config = tmp_path / f"{registered}-{damage}-config.yaml"
        config.write_text("SYNTHETIC OFFLINE TEST ONLY: registered config\n")
        runtime = tmp_path / f"{registered}-{damage}-runtime.json"
        runtime.write_text('{"synthetic": true}\n')
        row = {"provider": provider, "attempt_id": attempt, "config_identity": {
            "config_path": str(config), "config_sha256": _sha(config), "source_config_sha256": "b" * 64,
            "runtime_config_path": str(runtime), "runtime_config_sha256": _sha(runtime),
            "runtime_scope_sha256": _runtime_scope_sha256(runtime), "implementation_git_commit": {"value": "b" * 40}}}
        for action in ("server_failure", "expiry", "cleanup", "ordinary_recovery"):
            if damage == "missing_recovery" and action == "ordinary_recovery":
                continue
            if damage == "missing_expiry" and action == "expiry":
                continue
            if damage == "missing_server_failure" and action == "server_failure":
                continue
            if damage == "missing_cleanup" and action == "cleanup":
                continue
            source = tmp_path / f"{registered}-{damage}-{action}.txt"
            token = "some-other-attempt" if damage == "wrong_attempt" and action == "ordinary_recovery" else attempt
            source.write_text(f"SYNTHETIC OFFLINE TEST ONLY: {token}: {action}\n")
            row[action] = {"status": "passed", "source_path": str(source), "source_sha256": _sha(source)}
            if damage == "wrong_source_hash" and action == "cleanup":
                row[action]["source_sha256"] = "0" * 64
        waiver = tmp_path / f"{registered}-{damage}-waiver.txt"
        waiver.write_text("SYNTHETIC OFFLINE TEST ONLY: physical controller loss was waived.\n")
        if damage == "no_waiver":
            row["controller_loss"] = {"status": "missing"}
        else:
            row["controller_loss"] = {"status": "waived", "reason": "Explicitly waived.",
                "source_path": str(waiver), "source_sha256": _sha(waiver)}
        checks[registered] = row
        if damage == "changed_config":
            config.write_text("SYNTHETIC OFFLINE TEST ONLY: changed registered config\n")
    review = tmp_path / f"failure-review-{damage}.yaml"
    review.write_text(yaml.safe_dump({"schema_version": 1, "checks": checks}))
    with pytest.raises(ValueError):
        _failure_review({"path": str(review), "sha256": _sha(review)})


@pytest.mark.parametrize("corruption", ["arbitrary_failure_file", "changed_snapshot", "forged_review_wrapper", "changed_image_intent", "changed_account", "changed_concrete_image", "changed_accepted_runtime"])
def test_acceptance_scope_rejects_unverified_or_mismatched_sources(repository_root, tmp_path,
        frozen_clock, deterministic_token, fake_git_commits, request, corruption):
    from cloud_network_benchmark.admission import _validate_paid_acceptance_evidence

    campaign, evidence, raw = _materialize_review(repository_root, tmp_path, frozen_clock,
        deterministic_token, fake_git_commits, request)
    if corruption == "arbitrary_failure_file":
        failures = Path(evidence["registered_failure_review"]["path"])
        failures.write_text("This arbitrary file is not a supervised failure review.\n")
        evidence["registered_failure_review"]["sha256"] = _sha(failures)
    elif corruption == "changed_snapshot":
        path = raw / "config.resolved.json"
        payload = json.loads(path.read_text())
        payload["observations"][0]["vm_a"]["image"] = "changed-image"
        path.write_text(json.dumps(payload))
    elif corruption == "forged_review_wrapper":
        evidence["repository_root"] = str(tmp_path / "forged-root")
    elif corruption == "changed_account":
        evidence["requested_provider_scope"]["aws"]["account_id"] = "999999999999"
    elif corruption == "changed_concrete_image":
        evidence["requested_provider_scope"]["aws"]["ami_ids"] = {"eu-north-1": "ami-fedcba98765432100"}
    elif corruption == "changed_accepted_runtime":
        runtime = tmp_path / "synthetic-accepted-runtime.json"
        runtime.write_text(runtime.read_text() + " ")
    else:
        observation = campaign.observations[0]
        changed_vm = observation.vm_a.model_copy(update={"image": "changed-image"})
        changed = observation.model_copy(update={"vm_a": changed_vm})
        campaign = campaign.model_copy(update={"observations": [changed]})
    with pytest.raises(ValueError):
        _validate_paid_acceptance_evidence(evidence, campaign)
