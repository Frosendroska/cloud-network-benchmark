"""Positive real generation/runtime/admission wiring with explicit synthetic inputs.

All sources below are test-only local files. No provider command runs and these
review declarations cannot be delivered as empirical acceptance evidence.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from cloud_network_benchmark.admission import BudgetLedger, COST_COMPONENTS, load_cost_inputs
from cloud_network_benchmark.campaign_inputs import prepare_stage
from cloud_network_benchmark.config import resolve_campaign
from cloud_network_benchmark.lifecycle_runtime import load_runtime_config, load_initialized_campaign, build_admission_request
from cloud_network_benchmark.scheduling import load_schedule


class Clock:
    def __init__(self):
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def utc_now(self):
        return self.now

    def monotonic(self):
        return 100.0


def operator_settings(tmp_path, root, monkeypatch):
    import cloud_network_benchmark.campaign_inputs as inputs
    # Common-N selection is separately tested from saved real DTO fixtures; this
    # generator test isolates propagation of an already-reviewed selected value.
    monkeypatch.setattr(inputs, "_common_n", lambda _: {"state": "frozen", "common_n": 4,
        "source_campaign_id": "offline-calibration", "source_sha256": "a" * 64, "plateau_found": True})
    monkeypatch.setattr(inputs.shutil, "which", lambda name: f"/offline-test-bin/{name}")
    monkeypatch.setattr(inputs, "check_provider_identities", lambda _: [], raising=False)
    source = tmp_path / "synthetic-review.yaml"
    failure = tmp_path / "synthetic-failure-review.txt"
    failure.write_text("SYNTHETIC OFFLINE TEST ONLY: no provider validation")
    source.write_text(yaml.safe_dump({"fixture_scope": "synthetic-offline-test-only", "accepted_campaigns": [],
        "registered_failure_review": str(failure), "repository_root": str(root)}))
    key = tmp_path / "synthetic-key"
    key.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA offline-test-only\n")
    keys = {"authentication_reference": str(key), "controller_cidr": "192.0.2.1/32",
            "diagnostic_interfaces": {"vm_a": "ens5", "vm_b": "ens5"}}
    settings = {"schema_version": 1, "state_root": str(tmp_path / "private"),
        "results_root": str(tmp_path / "results"), "minimum_free_bytes": 4096,
        "ledger": {"path": str(tmp_path / "private" / "ledger.json"), "scope_id": "offline-generated-shared"},
        "credential_refresh": {"confirmed": True, "source": str(source),
            "valid_through_utc": (datetime.now(timezone.utc) + timedelta(days=40)).isoformat()},
        "providers": {
            "aws": {**keys, "account_id": "123456789012", "ami_ids": {"eu-central-1": "ami-0123456789abcdef0"}, "public_key_path": str(key)},
            "azure": {**keys, "subscription_id": "11111111-1111-1111-1111-111111111111",
                "tenant_id": "22222222-2222-2222-2222-222222222222", "selected_image": "Canonical:ubuntu-24_04-lts:server:24.04.202610010",
                "ssh_public_key_path": str(key), "poll_seconds": 1, "command_timeout_seconds": 30},
            "gcp": {**keys, "project_id": "offline-project", "images": {region: "projects/ubuntu-os-cloud/global/images/ubuntu-2404-lts-amd64-v20261001" for region in ("europe-west3", "europe-west2", "europe-north1")}, "public_key_path": str(key)}},
        "approvals": {name: {"confirmed": True, "source": str(source)} for name in
            ("f10_offline", "paid_authorization", "quota_review", "paid_acceptance", "common_n", "study_window", "calibration_authorized")},
        "pricing": {"reviewed": True, "id": "offline-generated-test-prices", "source": str(source),
            "checked_on": datetime.now(timezone.utc).date().isoformat(),
            "funding": {"primary": "100", "replacements": "0", "tax": "20", "uncertainty": "25"},
            "expiry": {"aws": {"automation_step_price": ".001", "script_second_price": ".00001"},
                "azure": {"automation_rate_per_job_minute": ".001", "job_minutes_bound": "5"},
                "gcp": {"zero_support_rationale": "synthetic fixture no cost"}}, "components": {},
            "result_transfer": {}},
        "stage_inputs": {}}
    for category in ("acceptance", "calibration", "day", "s1", "s3"):
        settings["pricing"]["components"][category] = {provider: {name: {
            "amount_usd": ".01", "quantity": "1", "unit": "GB-egress" if name == "traffic_export" else "test-unit", "inclusion_rule": "synthetic offline fixture",
            "funding_bucket": "primary"} for name in COST_COMPONENTS} for provider in ("aws", "azure", "gcp")}
        settings["pricing"]["result_transfer"][category] = {provider: {
            "payload_limit_bytes": 1000, "protocol_overhead_allowance_bytes": 1000,
            "protocol_overhead_priced_usd": ".001"} for provider in ("aws", "azure", "gcp")}
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()
    settings["approvals"]["weekly_concurrency"] = {"confirmed": True, "source": str(source),
        "fields": {"mode": "paired_s1_s3", "max_parallel_entries": 2}}
    settings["approvals"]["paired_acceptance"] = {"confirmed": True, "source": str(source),
        "fields": {"mode": "paired_acceptance_s1_s3", "max_parallel_entries": 2,
            "start_utc": f"{tomorrow}T06:00:00+00:00"}}
    for stage, measurement in (("acceptance", 76), ("week", 226), ("calibration", 1180)):
        settings["stage_inputs"][stage] = {"first_day_utc": tomorrow,
            "start_utc": f"{tomorrow}T06:00:00+00:00",
            "windows_utc": {"night": "00:00:00", "morning": "06:00:00", "afternoon": "12:00:00", "evening": "18:00:00"},
            "allowance": {"registration_seconds": 10, "provision_seconds": 60, "readiness_seconds": 10,
                "stabilization_seconds": 60, "measurement_seconds": measurement, "measurement_shutdown_seconds": 1,
                "retrieval_seconds": 20, "cleanup_seconds": 20, "source_id": "synthetic-measured-fixture",
                "provider_leads_seconds": {"aws": 360, "azure": 60, "gcp": 60}}}
    settings["approvals"]["size_export_review"] = {"confirmed": True, "source": str(source),
        "fields": {"measured_run_raw_bytes": 1, "measured_run_seconds": 180,
            "expected_raw_bytes": 2000, "expected_archive_bytes": 100,
            "max_guest_raw_bytes": 1, "measured_guest_free_bytes": 1000,
            "guest_headroom_bytes": 1, "destination_headroom_bytes": 1,
            "archive_manifest_sha256": "a" * 64, "archive_checksum_verified": True,
            "expected_archive_part_count": 1}}
    return settings


def register_generated_cleanup(stage, request):
    generated = Path(stage["entries"][0]["config_path"]).parent
    assert generated.name == stage["stage_id"] and generated.parent.name == "campaign-generated"
    request.addfinalizer(lambda: shutil.rmtree(generated, ignore_errors=True))


def load_entry(stage, entry, root):
    runtime = load_runtime_config(Path(entry["runtime_config_path"]))
    parent, children = load_initialized_campaign(Path(entry["parent_manifest_path"]), repository_root=root,
        config_path=Path(entry["config_path"]), schedule_path=Path(entry["schedule_path"]) if entry["schedule_path"] else None)
    schedule_entry = None
    if entry["schedule_path"]:
        base, _ = resolve_campaign(Path(entry["config_path"]), root)
        schedule_entry = load_schedule(Path(entry["schedule_path"]),
            config_paths={base.config_id: Path(entry["config_path"])}, repository_root=root)[0]
    campaign, _ = resolve_campaign(Path(entry["config_path"]), root, schedule_entry=schedule_entry)
    costs = load_cost_inputs(Path(entry["cost_inputs_path"]))
    request, plan = build_admission_request(campaign=campaign, parent=parent, children=children,
        costs=costs, runtime=runtime, controller_session_id=stage["controller_session_id"])
    return runtime, parent, children, request, plan


def test_generated_acceptance_does_not_manufacture_financial_authority(repository_root, tmp_path, monkeypatch, request):
    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    clock = Clock()
    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), clock)
    register_generated_cleanup(stage, request)
    assert stage["observer_bindings_path"]
    assert stage["observer_launch_receipt_root"]
    book = BudgetLedger(Path(stage["ledger_path"]), scope_id=stage["scope_id"],
        utc_now=clock.utc_now, monotonic_now=clock.monotonic, controller_session_id=stage["controller_session_id"])
    book.initialize(load_cost_inputs(Path(stage["entries"][0]["cost_inputs_path"])))
    namespaces = []
    for entry in stage["entries"]:
        runtime, parent, children, request, plan = load_entry(stage, entry, repository_root)
        assert runtime["observer"]["stage_id"] == stage["stage_id"]
        assert runtime["observer"]["entry_id"] == entry["entry_id"]
        assert runtime["observer"]["workspace"] == runtime["access"]["bootstrap"].workspace
        namespaces.extend(plan.namespaces.values())
        decision = book.reserve(request, plan=plan)
        assert decision.status == "rejected"
        assert decision.reasons == ("financial_authorization_invalid",)
        assert len(children) == len(entry["run_ids"])
        assert all(child.mode == "acceptance" for child in children.values())
        assert all(Path(row["bootstrap_template"]).is_file() for row in runtime["providers"].values())
    assert len(book.inspect()["reservations"]) == 0
    assert len(namespaces) == len(set(namespaces)) == 9


def test_prepared_stage_initializes_nested_manifests_and_raw_paths(repository_root, tmp_path, monkeypatch, request):
    """Exercise the source-bound prepare_stage layout without invoking providers."""
    from cloud_network_benchmark.manifests import recompute_parent_manifest

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    results_root = repository_root / "results"
    settings["results_root"] = str(results_root)
    baseline = set(results_root.rglob("*")) if results_root.exists() else set()
    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), results_root, Clock())
    register_generated_cleanup(stage, request)

    def cleanup_results():
        for path in sorted(set(results_root.rglob("*")) - baseline,
                key=lambda item: len(item.parts), reverse=True):
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            else:
                path.unlink(missing_ok=True)
    request.addfinalizer(cleanup_results)

    for entry in stage["entries"]:
        parent_path = Path(entry["parent_manifest_path"])
        parent = json.loads(parent_path.read_text(encoding="utf-8"))
        assert parent_path.is_relative_to(results_root / stage["stage_id"] / "manifests")
        for reference in parent["child_runs"]:
            assert reference["manifest_path"].startswith(f"results/{stage['stage_id']}/manifests/")
            assert reference["result_path"] == (
                f"results/{stage['stage_id']}/raw/{reference['run_id']}")
            assert (repository_root / reference["manifest_path"]).is_file()
            assert (repository_root / reference["result_path"]).is_dir()
            reference["manifest_path"] = str((repository_root / reference["manifest_path"]).resolve())
        parent_path.write_text(json.dumps(parent), encoding="utf-8")
        recomputed = recompute_parent_manifest(parent_path,
            datetime.fromisoformat(parent["updated_at"]) + timedelta(seconds=1),
            "offline nested-stage reference qualification")
        assert recomputed.campaign_id == parent["campaign_id"]


@pytest.mark.parametrize("fail_recovery_update", [False, True])
def test_campaign_consumer_reconciles_terminal_factory_failure_without_resuming_entry(
        fail_recovery_update,
        repository_root, tmp_path, monkeypatch, request):
    """Blocked timing closes only when every recovery journal update succeeded."""
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO
    from types import SimpleNamespace
    from cloud_network_benchmark.campaign import CampaignDriver, _write_json
    from cloud_network_benchmark.orchestration import SavedLifecycleRecovery, SavedProviderRecovery

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock())
    register_generated_cleanup(stage, request)
    assert [row["entry_id"] for row in stage["entries"][:2]] == ["V-S1", "V-S3"]
    entry = stage["entries"][0]
    recovery_path = Path(entry["private_root"]) / "lifecycle-recovery.json"
    recovery_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    recovery = SavedLifecycleRecovery(schema_version=1, attempt_id="synthetic-factory-failure",
        controller_session_id=stage["controller_session_id"], providers=[
            SavedProviderRecovery(provider=provider, deployment_id=f"{run_id}-deployment",
                journal_reference=str(recovery_path.parent / provider / "attempt.json"),
                expiry_registered=False, creation_may_have_started=False, cleanup_open=True,
                cleanup_timing_status=("late" if provider == "aws" else
                    "unknown" if provider == "azure" else None))
            for provider, run_id in entry["run_ids"].items()])
    recovery_path.write_text(recovery.model_dump_json(indent=2) + "\n")
    recovery_path.chmod(0o600)
    if fail_recovery_update:
        import cloud_network_benchmark.orchestration as orchestration_module
        original_update = orchestration_module.update_provider_recovery
        def fail_close_update(path, provider, stage, status, **kwargs):
            if provider == "aws" and stage == "cleanup" and status == "succeeded":
                raise OSError("synthetic recovery journal write failure")
            return original_update(path, provider, stage, status, **kwargs)
        monkeypatch.setattr(orchestration_module, "update_provider_recovery", fail_close_update)
    state_root = Path(stage["state_root"])
    journal_path = state_root / stage["stage_id"] / "campaign-journal.json"
    synthetic_cleanup_hook_calls = []
    def ordinary_cleanup_cli(command, *, cwd, stdout, stderr, check):
        assert command[1:3] == ["lifecycle", "cleanup"]
        from cloud_network_benchmark.lifecycle_cli import main
        actions = {provider: (lambda _record: synthetic_cleanup_hook_calls.append(provider) or {})
            for provider in entry["run_ids"]}
        output = StringIO()
        with redirect_stdout(output):
            with redirect_stderr(output):
                code = main(command[2:], cleanup_actions=actions,
                    reconcile=lambda _record, _result: {"absence_proved": True,
                        "billable_resources_present": False, "cleanup_open": False})
        stdout.write(output.getvalue().encode())
        return SimpleNamespace(returncode=code)
    import cloud_network_benchmark.campaign as campaign_module
    monkeypatch.setattr(campaign_module.subprocess, "run", ordinary_cleanup_cli)
    driver = CampaignDriver(clock=Clock(), reconcile=CampaignDriver._reconcile_lifecycle,
        launch=lambda *_: pytest.fail("terminal failed entry must never resume"))
    journal = driver._load_or_create_journal(stage, journal_path)
    journal["entries"]["V-S1"].update(state="failed", finished_at=Clock().utc_now().isoformat(),
        error="provider factory failed before initialization completed",
        result={"cleanup_open": True, "execution": "not_resumed"})
    _write_json(journal_path, journal)
    monkeypatch.setattr(CampaignDriver, "_archive_closed_entry", staticmethod(lambda *_: None))

    outcome = driver.run(stage)
    saved = json.loads(journal_path.read_text())
    assert saved["entries"]["V-S1"]["state"] == "failed"
    assert saved["entries"]["V-S1"]["result"]["execution"] == "not_resumed"
    cleanup_result = saved["entries"]["V-S1"]["result"]
    if fail_recovery_update:
        assert cleanup_result["cleanup_open"] is True
        from cloud_network_benchmark.campaign import _last_json_object
        failed_cli_report = _last_json_object(state_root / stage["stage_id"] / "V-S1-recovery.log")
        assert failed_cli_report["status"] == "blocked"
        assert failed_cli_report["providers"]["aws"]["absence_proved"] is True
        assert failed_cli_report["providers"]["aws"]["reconciled"] is False
        assert failed_cli_report["providers"]["aws"]["errors"]
    else:
        assert cleanup_result["cleanup_report"]["status"] == "blocked"
        assert cleanup_result["cleanup_open"] is False
        assert cleanup_result["cleanup_acceptance_failed"] is True
        assert all(not result["cleanup_open"] and result["absence_proved"]
            and result["reconciled"] and not result["errors"]
            for result in cleanup_result["cleanup_report"]["providers"].values())
    assert saved["entries"]["V-S3"]["state"] == "missed"
    assert outcome["status"] == "awaiting_operator"
    assert len(synthetic_cleanup_hook_calls) == 3  # In-process test hooks; no provider SDK/CLI.


def test_production_ready_acceptance_stage_composes_with_driver_pair_validation(
        repository_root, tmp_path, monkeypatch, request):
    """Exercise real stage generation and driver validation for the frozen all-ready pair."""
    from cloud_network_benchmark.campaign import _acceptance_pair
    from cloud_network_benchmark.validation_profiles import ACCEPTANCE_PROFILE, FAILURE_PROFILE

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    lower = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)).isoformat()
    upper = (datetime.fromisoformat(lower) + timedelta(hours=5)).isoformat()
    window = {"not_before_utc": lower, "not_after_utc": upper}
    dispatch_window = dict(window)
    acceptance = settings["stage_inputs"]["acceptance"]
    acceptance.update(workflow_profile=ACCEPTANCE_PROFILE,
        failure_workflow_profile=FAILURE_PROFILE, execution_window_utc=window,
        dispatch_window_utc=dispatch_window)
    acceptance.pop("allowance", None)
    settings["pricing"]["workflow_profiles"] = [ACCEPTANCE_PROFILE, FAILURE_PROFILE]
    settings["approvals"]["paired_acceptance"]["fields"] = {
        "mode": "paired_acceptance_s1_s3", "max_parallel_entries": 2,
        "execution_window_utc": window, "dispatch_window_utc": dispatch_window}

    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock())
    register_generated_cleanup(stage, request)

    pair = stage["entries"][:2]
    assert [row["entry_id"] for row in pair] == ["V-S1", "V-S3"]
    assert all(row["scheduled_start"] is None for row in pair)
    assert {row["launch_at"] for row in pair} == {lower}
    assert stage["dispatch_policy"]["execution_window"] == window
    assert stage["dispatch_policy"]["dispatch_window_utc"] == dispatch_window
    assert stage["dispatch_policy"]["ready_window_seconds"] == 600
    assert stage["measurement_start_barrier"]["execution_window"] == window
    assert stage["measurement_start_barrier"]["ready_window_seconds"] == 600
    expected = {(entry["entry_id"], provider, run_id)
        for entry in pair for provider, run_id in entry["run_ids"].items()}
    observed = {(row["entry_id"], row["provider"], row["run_id"])
        for row in stage["measurement_start_barrier"]["expected_participants"]}
    assert len(expected) == 6 and observed == expected
    assert _acceptance_pair(stage) == pair

    from cloud_network_benchmark.lifecycle_remote import build_provider_remote_stages
    for entry in pair:
        runtime, parent, children, _request, _plan = load_entry(stage, entry, repository_root)
        campaign, _ = resolve_campaign(Path(entry["config_path"]), repository_root)
        assert runtime["measurement_start_barrier"]["start_policy"] == "all_ready"
        for provider in children:
            stages = build_provider_remote_stages(provider=provider, campaign=campaign,
                parent=parent, children=children, runtime=runtime, ledger=None,
                reservation=None, runner=None, clock=Clock(), repository_root=repository_root,
                recovery_path=tmp_path / f"{entry['entry_id']}-{provider}-recovery.json")
            assert callable(stages.measure)


def test_operator_recovery_uses_entry_parent_campaign_not_stage_aggregation_id(
        repository_root, tmp_path, monkeypatch, request):
    """Production stage output binds recovery through the entry's real parent/child IDs."""
    from types import SimpleNamespace
    from cloud_network_benchmark import operator_recovery

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock())
    register_generated_cleanup(stage, request)
    entry = next(row for row in stage["entries"] if row["entry_id"] == "V-A-FAIL")
    parent_manifest = json.loads(Path(entry["parent_manifest_path"]).read_text())
    _, children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
        repository_root=repository_root, config_path=Path(entry["config_path"]))
    deployment = children["aws"]
    provider_record = SimpleNamespace(provider="aws", deployment_id=deployment.deployment_id,
        expiry_registered=True, cleanup_open=True, cleanup_settings_reference=None,
        journal_reference=None)

    assert stage["campaign_id"] == stage["stage_id"]
    assert parent_manifest["campaign_id"] != stage["campaign_id"]
    assert entry["run_ids"]["aws"] == deployment.run_id
    operator_recovery._validate_campaign_identity(entry=entry,
        recovery=SimpleNamespace(attempt_id=parent_manifest["campaign_id"]),
        provider_record=provider_record, parent_manifest=parent_manifest,
        saved_deployment=deployment)
    with pytest.raises(ValueError, match="parent manifest campaign"):
        operator_recovery._validate_campaign_identity(entry=entry,
            recovery=SimpleNamespace(attempt_id=stage["campaign_id"]),
            provider_record=provider_record, parent_manifest=parent_manifest,
            saved_deployment=deployment)

    stage_dir = Path(stage["state_root"]) / stage["stage_id"]
    prepared_path = stage_dir / "prepared-stage.json"
    prepared_path.write_text(json.dumps(stage) + "\n")
    prepared_path.chmod(0o600)
    journal_path = stage_dir / "campaign-journal.json"
    journal_path.write_text(json.dumps({"entries": {
        row["entry_id"]: {"state": "running" if row is entry else "scheduled"}
        for row in stage["entries"]}}) + "\n")
    journal_path.chmod(0o600)
    private_root = Path(entry["private_root"])
    private_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    recovery_path = private_root / "lifecycle-recovery.json"
    provider_journal = private_root / "provider-journal.json"
    cleanup_settings = private_root / "cleanup-settings.json"
    ledger_path = Path(stage["ledger_path"])
    for path in (provider_journal, cleanup_settings, ledger_path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text("{}\n")
        path.chmod(0o600)
    provider_record.cleanup_settings_reference = str(cleanup_settings)
    provider_record.journal_reference = str(provider_journal)
    recovery_path.write_text(json.dumps({"schema_version": 1,
        "attempt_id": parent_manifest["campaign_id"],
        "controller_session_id": stage["controller_session_id"],
        "ledger_path": str(ledger_path), "providers": [{
            "provider": "aws", "deployment_id": deployment.deployment_id,
            "journal_reference": str(provider_journal), "expiry_registered": True,
            "creation_may_have_started": True, "cleanup_open": True,
            "cleanup_settings_reference": str(cleanup_settings)}]}) + "\n")
    recovery_path.chmod(0o600)
    saved = SimpleNamespace(deployment=SimpleNamespace(provider="aws",
        campaign_id=deployment.campaign_id, run_id=deployment.run_id,
        deployment_id=deployment.deployment_id))
    from cloud_network_benchmark import lifecycle_cleanup
    monkeypatch.setattr(lifecycle_cleanup, "load_cleanup_settings", lambda _: saved)
    monkeypatch.setattr(operator_recovery, "original_expiry_window", lambda _: {
        "provider": "aws", "registration_id": "native-registration",
        "target_selector": "exact-vm-pair", "action": "stop",
        "expected_state": "stopped", "expiry_at": "2026-11-23T00:00:00+00:00",
        "latest_safe_cleanup_start": "2026-11-23T01:00:00+00:00",
        "cleanup_seconds": 660, "cap_at": "2026-11-23T01:11:00+00:00",
        "binding_sha256": "a" * 64})
    binding = operator_recovery.bind_failure_attempt(prepared_stage=prepared_path,
        campaign_journal=journal_path, recovery=recovery_path,
        runtime_config=Path(entry["runtime_config_path"]), entry_id="V-A-FAIL")
    assert binding["attempt_id"] == parent_manifest["campaign_id"]
    assert binding["attempt_id"] != stage["campaign_id"]
    assert binding["server_fault_unit"] == f"cnb-{deployment.deployment_id}-iperf3.service"
    published = json.loads(prepared_path.read_text())
    published["observer_bindings_sha256"] = "b" * 64
    prepared_path.write_text(json.dumps(published) + "\n")
    prepared_path.chmod(0o600)
    operator_recovery.revalidate_before_freeze(binding)
    published["status"] = "MUTATED_AUTHORITY"
    prepared_path.write_text(json.dumps(published) + "\n")
    prepared_path.chmod(0o600)
    with pytest.raises(ValueError, match="immutable authority changed"):
        operator_recovery.revalidate_before_freeze(binding)
    published["status"] = stage["status"]
    prepared_path.write_text(json.dumps(published) + "\n")
    prepared_path.chmod(0o600)
    cleanup_settings.write_text('{"changed":true}\n')
    cleanup_settings.chmod(0o600)
    with pytest.raises(ValueError, match="input changed before freeze"):
        operator_recovery.revalidate_before_freeze(binding)


def test_fixed_acceptance_draft_prices_the_northern_failure_configs(
        repository_root, tmp_path, monkeypatch, request):
    """Production drafting keeps plan overrides aligned with priced config identities."""
    from cloud_network_benchmark.validation_profiles import (
        ACCEPTANCE_PROFILE, CALIBRATION_PROFILE, FAILURE_PROFILE,
    )

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    settings["stage_inputs"]["acceptance"].update(
        workflow_profile=ACCEPTANCE_PROFILE, failure_workflow_profile=FAILURE_PROFILE)
    lower = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)).isoformat()
    upper = (datetime.fromisoformat(lower) + timedelta(hours=5)).isoformat()
    window = {"not_before_utc": lower, "not_after_utc": upper}
    dispatch_window = dict(window)
    settings["stage_inputs"]["acceptance"].update(execution_window_utc=window,
        dispatch_window_utc=dispatch_window)
    settings["stage_inputs"]["calibration"].update(workflow_profile=CALIBRATION_PROFILE)
    settings["stage_inputs"]["calibration"].update(execution_window_utc=window,
        dispatch_window_utc=dispatch_window)
    settings["stage_inputs"]["acceptance"].pop("allowance", None)
    settings["stage_inputs"]["calibration"].pop("allowance", None)
    settings["pricing"]["workflow_profiles"] = [
        ACCEPTANCE_PROFILE, FAILURE_PROFILE, CALIBRATION_PROFILE]
    plan = {"stage": "acceptance", "configs": {
        "aws_failure": "configs/tests/exp-900-single-provider-north.yaml",
        "azure_failure": "configs/tests/azure-901-single-provider-north.yaml",
        "gcp_failure": "configs/tests/exp-902-gcp-single-provider-north.yaml",
    }}

    stage = prepare_stage(plan, settings, repository_root, Path(settings["state_root"]),
        Path(settings["results_root"]), Clock(), draft=True)
    calibration = prepare_stage({"stage": "calibration"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)

    assert stage["status"] == "DRAFT_UNAPPROVED"
    assert len(stage["entries"]) == 5
    assert calibration["status"] == "DRAFT_UNAPPROVED"
    assert len(stage["entries"]) + len(calibration["entries"]) == 6
    assert sum(len(row["run_ids"]) for row in stage["entries"] + calibration["entries"]) == 12
    assert all(not Path(path).exists() for path in calibration["approval_refs"].values())
    failures = {row["config_alias"]: yaml.safe_load(Path(row["config_path"]).read_text())
        for row in stage["entries"] if row["entry_id"].endswith("FAIL")}
    expected = {
        "aws_failure": ("exp-900-north-acceptance", "eu-north-1"),
        "azure_failure": ("exp-901-north-acceptance", "swedencentral"),
        "gcp_failure": ("exp-902-north-acceptance", "europe-north1"),
    }
    for alias, (config_id, region) in expected.items():
        assert failures[alias]["config_id"] == config_id
        assert region in failures[alias]["provider_configs"][
            failures[alias]["selected_providers"][0]]["regions"].values()
    prices = json.loads(Path(stage["cost_input_path"]).read_text())["provider_run_envelope_templates"]
    for alias, (config_id, region) in expected.items():
        provider = {"aws_failure": "aws", "azure_failure": "azure", "gcp_failure": "gcp"}[alias]
        assert region in prices[config_id][provider]["regions"]
    assert {yaml.safe_load(Path(row["config_path"]).read_text())["admission"]["lifetime_cap_seconds"]
        for row in stage["entries"] if row["entry_id"] in {"V-S1", "V-S3"}} == {4200}
    assert {yaml.safe_load(Path(row["config_path"]).read_text())["admission"]["lifetime_cap_seconds"]
        for row in stage["entries"] if row["entry_id"].endswith("FAIL")} == {3900}
    assert yaml.safe_load(Path(calibration["entries"][0]["config_path"]).read_text())[
        "admission"]["lifetime_cap_seconds"] == 5100
    assert all(row["requires_supervision"] for row in stage["entries"] if row["entry_id"].endswith("FAIL"))
    assert all(not Path(path).exists() for path in stage["approval_refs"].values())

    # The unapproved six-entry acceptance + calibration batch must write the
    # same per-provider rounded estimate that lifecycle request construction
    # and F11 reservation validation use. Check every provider envelope and
    # cumulative funding against the generated source without activating it.
    from decimal import Decimal, ROUND_CEILING
    from cloud_network_benchmark.admission import rounded_provider_cost_total

    all_entries = stage["entries"] + calibration["entries"]
    source_payload = json.loads(Path(stage["cost_input_path"]).read_text())
    templates = source_payload["provider_run_envelope_templates"]
    cumulative_by_bucket = {}
    total_provider_liability = Decimal("0")
    for entry in all_entries:
        config = yaml.safe_load(Path(entry["config_path"]).read_text())
        priced = templates[config["config_id"]]
        selected_rows = {provider: priced[provider] for provider in config["selected_providers"]}
        estimate = rounded_provider_cost_total(selected_rows)
        assert Decimal(str(config["admission"]["estimated_cost_usd"]["value"])) == estimate
        for provider, row in selected_rows.items():
            provider_total = rounded_provider_cost_total({provider: row})
            total_provider_liability += provider_total
            for component in row["components"].values():
                bucket = component["funding_bucket"]
                cumulative_by_bucket[bucket] = cumulative_by_bucket.get(bucket, Decimal("0")) + Decimal(
                    str(component["amount_usd"]))
    for bucket, amount in cumulative_by_bucket.items():
        reserved = amount.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
        assert reserved <= Decimal(str(source_payload["funding"][bucket]))
    assert len(all_entries) == 6
    assert sum(len(entry["run_ids"]) for entry in all_entries) == 12
    assert total_provider_liability > 0



@pytest.mark.parametrize("case", ["V-S1", "V-S3", "V-AWS-FAIL", "V-AZURE-FAIL", "V-GCP-FAIL", "CAL-S1"])
def test_source_profile_allowance_reaches_materialized_azure_factory(
        repository_root, tmp_path, monkeypatch, request, case):
    """Materialize actual Azure hooks from generated normal, failure, and CAL runtimes."""
    import json
    from cloud_network_benchmark.admission import load_cost_inputs
    from cloud_network_benchmark.campaign_inputs import prepare_stage
    from cloud_network_benchmark.contracts.admission import ReservationEvidence
    from cloud_network_benchmark.contracts.common import Evidence, Provider, StringEvidence, StructuredEvidence
    from cloud_network_benchmark.lifecycle_adapters import RemoteStages
    from cloud_network_benchmark.lifecycle_runtime import build_provider_workflows
    from cloud_network_benchmark.validation_profiles import PROFILE_SPECS
    import cloud_network_benchmark.lifecycle_adapters as adapters
    import cloud_network_benchmark.azure_provider as azure_provider

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    lower = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)).isoformat()
    window = {"not_before_utc": lower,
        "not_after_utc": (datetime.fromisoformat(lower) + timedelta(hours=5)).isoformat()}
    dispatch_window = dict(window)
    settings["stage_inputs"]["acceptance"].update(workflow_profile="all_cloud_acceptance_v1",
        failure_workflow_profile="all_cloud_failure_acceptance_v1", execution_window_utc=window,
        dispatch_window_utc=dispatch_window)
    settings["stage_inputs"]["acceptance"].pop("allowance", None)
    settings["stage_inputs"]["calibration"].update(workflow_profile="all_cloud_calibration_v1",
        execution_window_utc=window, dispatch_window_utc=dispatch_window)
    settings["stage_inputs"]["calibration"].pop("allowance", None)
    settings["pricing"]["workflow_profiles"] = ["all_cloud_acceptance_v1",
        "all_cloud_failure_acceptance_v1", "all_cloud_calibration_v1"]
    plan = {"stage": "acceptance", "configs": {
        "aws_failure": "configs/tests/exp-900-single-provider-north.yaml",
        "azure_failure": "configs/tests/azure-901-single-provider-north.yaml",
        "gcp_failure": "configs/tests/exp-902-gcp-single-provider-north.yaml"}}
    acceptance = prepare_stage(plan, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    calibration = prepare_stage({"stage": "calibration"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    register_generated_cleanup(acceptance, request)
    register_generated_cleanup(calibration, request)
    entries = {row["entry_id"]: (row, acceptance) for row in acceptance["entries"]}
    entries.update({row["entry_id"]: (row, calibration) for row in calibration["entries"]})
    for alias, provider in (("aws_failure", "AWS"), ("azure_failure", "AZURE"), ("gcp_failure", "GCP")):
        failure_entry = next(row for row in acceptance["entries"] if row["config_alias"] == alias)
        entries[f"V-{provider}-FAIL"] = (failure_entry, acceptance)
    entry, stage = entries[case]
    runtime = load_runtime_config(Path(entry["runtime_config_path"]),
        allow_missing_approval_evidence=True)
    parent, all_children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
        repository_root=repository_root, config_path=Path(entry["config_path"]))
    campaign, _ = resolve_campaign(Path(entry["config_path"]), repository_root)
    costs = load_cost_inputs(Path(entry["cost_inputs_path"]))
    profile = runtime["workflow_profile"]
    spec = PROFILE_SPECS[profile]
    if "azure" in runtime["providers"]:
        public_key = tmp_path / f"{case}-azure.pub"
        public_key.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIE9F4huSqss0wx3n6f5+WJiEpePM3oXTbuOzBLRR5NCc test\n")
        runtime["providers"]["azure"]["options"]["ssh_public_key_path"] = public_key
        expiry_cost = json.loads(runtime["providers"]["azure"]["sources"]["expiry_cost_path"].read_text())
        expiry_cost["job_minutes_bound"] = 20
        expiry_cost_path = tmp_path / f"{case}-azure-expiry-cost.json"
        expiry_cost_path.write_text(json.dumps(expiry_cost))
        runtime["providers"]["azure"]["sources"]["expiry_cost_path"] = expiry_cost_path

    # Materialize the actual selected provider set from each generated source
    # entry. This yields 12 hooksets across paired S1/S3, three single-provider
    # failure checks and CAL, without invoking any provider command.
    children = all_children
    start = datetime.now(timezone.utc).replace(microsecond=0)
    cap = spec["cap_seconds"]
    reservation_id = f"factory-{case.lower()}-reservation"
    reservation = ReservationEvidence(schema_version=2, campaign_id=parent.campaign_id,
        workflow_profile=profile, reservation_id=Evidence(value=reservation_id), state="reserved",
        reserved_cost_usd=Evidence(value=100.0), cap_started_at=Evidence(value=start),
        expires_at=Evidence(value=start + timedelta(seconds=cap)),
        cap_start_policy_id=StringEvidence(value="synthetic-fixed-profile-cap"),
        source_path=costs.source_path, source_sha256=costs.payload_sha256)
    class FakeLedger:
        scope_id = stage["scope_id"]
        controller_session_id = stage["controller_session_id"]
        def inspect(self):
            return {"reservations": {reservation_id: {"session": self.controller_session_id,
                "cap_start_monotonic": 1000.0, "cap_seconds": cap}}}
    class FakeClock:
        def utc_now(self): return start
        def monotonic(self): return 1000.0
    clock = FakeClock()
    captured = {}
    original_azure_hooks = adapters.azure_hooks
    def capture_hooks(deployment, expiry_request, **kwargs):
        captured.update(deployment=deployment, request=expiry_request, options=kwargs["options"])
        return original_azure_hooks(deployment, expiry_request, **kwargs)
    monkeypatch.setattr(adapters, "azure_hooks", capture_hooks)
    stage_hooks = {provider: RemoteStages(prepare=lambda *_: None, stabilize=lambda *_: None,
        measure=lambda *_: None, close=lambda *_: None, retrieve=lambda *_: None,
        claim=lambda *_: None) for provider in children}
    cleanup_references = {}
    private_root = tmp_path / case / "private"
    private_root.mkdir(parents=True)
    workflows = build_provider_workflows(campaign=campaign, parent=parent, children=children,
        costs=costs, runtime=runtime, reservation=reservation, ledger=FakeLedger(), runner=object(),
        clock=clock, stages=stage_hooks, private_root=private_root,
        cleanup_references=cleanup_references)
    assert set(workflows) == set(children)
    assert all(callable(hooks.protect) and callable(hooks.create) for hooks in workflows.values())
    source = spec["allowance"]
    expected = {key: float(source[key]) for key in (
        "registration_seconds", "provision_seconds", "readiness_seconds", "stabilization_seconds",
        "measurement_seconds", "measurement_shutdown_seconds", "retrieval_seconds", "cleanup_seconds")}
    expected["azure_provider_lead_seconds"] = float(source["provider_leads_seconds"]["azure"])
    assert set(cleanup_references) == set(children)
    assert all(Path(path).is_file() for path in cleanup_references.values())
    if "azure" in children:
        assert captured["options"].profile_allowance == expected
        saved_settings = Path(cleanup_references["azure"])
        saved_value = json.loads(saved_settings.read_text())
        assert saved_value["settings"]["profile_allowance"] == expected
        missing_allowance = captured["options"].model_copy(update={"profile_allowance": None})
        with pytest.raises(ValueError, match="exact registered allowance vector"):
            azure_provider._validate_request(captured["deployment"], missing_allowance,
                start, None, check_live_clock=False)

    deadlines = {}
    def capture_registration(_deployment, _expiry_request, options, *_args, **_kwargs):
        deadlines["registration"] = options.workflow_stage_deadline_monotonic
        raise RuntimeError("offline cutoff capture")
    monkeypatch.setattr(azure_provider, "_register_expiry_impl", capture_registration)
    if "azure" in children:
        with pytest.raises(ValueError, match="reservation/deadline has expired"):
            azure_provider.register_expiry(captured["deployment"], captured["request"],
                captured["options"], object(), clock=lambda: 1000.0 + cap,
                utc_now=lambda: start + timedelta(seconds=cap))
        assert deadlines == {}
        assert workflows["azure"].protect().state == "failed"
        assert deadlines["registration"] == 1000.0 + source["registration_seconds"]

    if "azure" not in children:
        return
    stop_at = captured["request"].expires_at.value
    azure_provider._bind_profile_stop(captured["deployment"], captured["options"], stop_at)
    expiry = azure_provider.ExpiryEvidence(schema_version=2,
        run_id=captured["deployment"].run_id, deployment_id=captured["deployment"].deployment_id,
        provider=Provider.AZURE, action="deallocate", state="registered",
        registration_id=Evidence(value=f"schedule-{case}"), registered_at=Evidence(value=start),
        expires_at=Evidence(value=stop_at), target_selector=captured["request"].target_selector,
        provider_metadata=StructuredEvidence(value={"reservation_id": reservation_id,
            "source_sha256": reservation.source_sha256}))
    provision_deployment = captured["deployment"].model_copy(update={"expiry": Evidence(value=expiry)})
    provision_deadlines = []
    def capture_first_provider_command(_root, options, *_args, **_kwargs):
        provision_deadlines.append(options.workflow_stage_deadline_monotonic)
        raise RuntimeError("offline provision cutoff capture")
    monkeypatch.setattr(azure_provider, "_tf", capture_first_provider_command)
    azure_provider.provision(provision_deployment, captured["options"], object(),
        clock=clock.monotonic, utc_now=clock.utc_now)
    stop_cap = 1000.0 + (stop_at - start).total_seconds()
    expected_provision = min(1000.0 + source["registration_seconds"] + source["provision_seconds"],
        1000.0 + float(provision_deployment.provisioning_timeout_seconds),
        1000.0 + cap, stop_cap)
    assert provision_deadlines == [expected_provision]
    assert expected_provision > 1000.0



def test_generated_calibration_binds_runtime_observer_without_changing_workload(repository_root, tmp_path, monkeypatch, request):
    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    clock = Clock()
    stage = prepare_stage({"stage": "calibration"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), clock)
    register_generated_cleanup(stage, request)
    assert stage["observer_bindings_path"]
    assert stage["observer_launch_receipt_root"]
    assert len(stage["entries"]) == 1
    runtime = load_runtime_config(Path(stage["entries"][0]["runtime_config_path"]))
    assert runtime["observer"]["stage_id"] == stage["stage_id"]
    assert runtime["observer"]["entry_id"] == "CAL-S1"
    assert runtime["observer"]["workspace"] == runtime["access"]["bootstrap"].workspace
    _parent, children = load_initialized_campaign(Path(stage["entries"][0]["parent_manifest_path"]),
        repository_root=repository_root, config_path=Path(stage["entries"][0]["config_path"]))
    assert len(children) == 3
    assert all(child.mode == "calibration" for child in children.values())
    runtime, parent, children, reservation_request, admission_plan = load_entry(
        stage, stage["entries"][0], repository_root)
    ledger = BudgetLedger(Path(stage["ledger_path"]), scope_id=stage["scope_id"],
        utc_now=clock.utc_now, monotonic_now=clock.monotonic,
        controller_session_id=stage["controller_session_id"])
    ledger.initialize(load_cost_inputs(Path(stage["entries"][0]["cost_inputs_path"])))
    decision = ledger.reserve(reservation_request, plan=admission_plan)
    assert decision.status == "rejected"
    assert decision.reasons == ("financial_authorization_invalid",)


def test_ready_triggered_calibration_runtime_binds_all_factory_stages(repository_root, tmp_path, monkeypatch, request):
    from cloud_network_benchmark.lifecycle_remote import build_provider_remote_stages
    from cloud_network_benchmark.validation_profiles import CALIBRATION_PROFILE

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    lower = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)).isoformat()
    window = {"not_before_utc": lower,
        "not_after_utc": (datetime.fromisoformat(lower) + timedelta(hours=5)).isoformat()}
    dispatch_window = dict(window)
    settings["stage_inputs"]["calibration"].update(workflow_profile=CALIBRATION_PROFILE,
        execution_window_utc=window, dispatch_window_utc=dispatch_window)
    settings["stage_inputs"]["calibration"].pop("allowance", None)
    settings["pricing"]["workflow_profiles"] = [CALIBRATION_PROFILE]
    stage = prepare_stage({"stage": "calibration"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    register_generated_cleanup(stage, request)
    entry = stage["entries"][0]
    runtime = load_runtime_config(Path(entry["runtime_config_path"]),
        allow_missing_approval_evidence=True)
    assert runtime["dispatch_window_utc"] == runtime["measurement_start_barrier"]["dispatch_window_utc"]
    runtime_path = Path(entry["runtime_config_path"])
    original_runtime = json.loads(runtime_path.read_text())
    changed_runtime = json.loads(json.dumps(original_runtime))
    changed_runtime["dispatch_window_utc"]["not_after_utc"] = "2026-11-24T16:00:00+00:00"
    runtime_path.write_text(json.dumps(changed_runtime))
    with pytest.raises(ValueError, match="malformed or mismatched"):
        load_runtime_config(runtime_path, allow_missing_approval_evidence=True)
    runtime_path.write_text(json.dumps(original_runtime))
    parent, children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
        repository_root=repository_root, config_path=Path(entry["config_path"]))
    campaign, _ = resolve_campaign(Path(entry["config_path"]), repository_root)
    assert runtime["measurement_start_barrier"]["start_policy"] == "all_ready"
    assert runtime["observer"]["entry_id"] == "CAL-S1"
    for provider in children:
        stages = build_provider_remote_stages(provider=provider, campaign=campaign,
            parent=parent, children=children, runtime=runtime, ledger=None,
            reservation=None, runner=None, clock=Clock(), repository_root=repository_root,
            recovery_path=tmp_path / f"calibration-{provider}-recovery.json",
            archive_sink={"archive_root": str(tmp_path / "calibration-archive")})
        assert callable(stages.measure)


def test_production_measure_to_close_handles_prebuilt_identity_and_terminal_listener_states(
        repository_root, tmp_path, monkeypatch, request):
    """Run the real F09 stage callbacks through bounded synthetic SSH replies."""
    import hashlib
    import os
    import subprocess
    import sys
    from types import SimpleNamespace
    from cloud_network_benchmark.access import RemoteActionEvidence, RemoteDeadline
    from cloud_network_benchmark.bootstrap import (BootstrapResult, BuildObservation,
        ListenerObservation, _required_capabilities)
    from cloud_network_benchmark.contracts.common import IdentityContext, StructuredEvidence
    from cloud_network_benchmark.contracts.deployment import (ProviderDeploymentOutput,
        ProviderVmOutput, RemoteConnectionData)
    from cloud_network_benchmark.lifecycle_adapters import (GuestRuntimeEvidence,
        RemoteDiagnosticsClosure, RemoteGuestExecution)
    from cloud_network_benchmark.orchestration import ProviderStageOutcome
    from cloud_network_benchmark.post_measurement_barrier import PostMeasurementBarrier

    proc_root = Path("/proc/sys/kernel/random/boot_id")
    if not proc_root.is_file():
        pytest.skip("production listener identity path requires Linux /proc")
    boot_id = proc_root.read_text().strip()
    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    class MutableClock:
        def __init__(self, now): self.now, self.mono = now, 100.0
        def utc_now(self): return self.now
        def monotonic(self): return self.mono
        def sleep(self, seconds):
            self.now += timedelta(seconds=seconds)
            self.mono += seconds
    clock = MutableClock(datetime.now(timezone.utc).replace(microsecond=0))
    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), clock)
    register_generated_cleanup(stage, request)
    entry = next(row for row in stage["entries"] if row["entry_id"] == "V-S1")
    runtime, parent, children, _request, _plan = load_entry(stage, entry, repository_root)
    campaign, _ = resolve_campaign(Path(entry["config_path"]), repository_root)
    child = children["aws"]
    object.__setattr__(child.resolved_observation, "scheduled_start", clock.utc_now())
    if child.resolved_observation.schedule_entry is not None:
        object.__setattr__(child.resolved_observation.schedule_entry.value, "scheduled_start", clock.utc_now())
    deployment_id, run_id = child.deployment_id, child.run_id
    identity = IdentityContext(experiment_id=child.experiment_id, config_id=child.config_id,
        campaign_id=child.campaign_id, observation_id=child.observation_id,
        run_id=run_id, deployment_id=deployment_id, provider="aws")
    auth_ref, hostkey_ref = tmp_path / "synthetic-auth", tmp_path / "synthetic-known-hosts"
    auth_ref.write_text("synthetic private-key reference\n")
    hostkey_ref.write_text("10.0.0.11 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeBoundaryOnly\n")
    remote_a = RemoteConnectionData(role="vm_a", host="10.0.0.10", user="ubuntu",
        authentication_reference=str(auth_ref), host_key_reference=str(hostkey_ref))
    remote_b = RemoteConnectionData(role="vm_b", host="10.0.0.11", user="ubuntu",
        authentication_reference=str(auth_ref), host_key_reference=str(hostkey_ref))
    observed = StructuredEvidence(value={"fixture": "synthetic local stage composition"})
    vm_a = ProviderVmOutput(role="vm_a", resource_id="synthetic-vm-a", private_ipv4="10.0.0.10",
        image_identity="synthetic-image", actual_shape="synthetic-shape", region="eu-central-1",
        zone="eu-central-1a", placement_metadata=observed, connection=remote_a, unavailable=None)
    vm_b = ProviderVmOutput(role="vm_b", resource_id="synthetic-vm-b", private_ipv4="10.0.0.11",
        image_identity="synthetic-image", actual_shape="synthetic-shape", region="eu-central-1",
        zone="eu-central-1a", placement_metadata=observed, connection=remote_b, unavailable=None)
    now = clock.utc_now()
    deployment = ProviderDeploymentOutput(schema_version=2, identity=identity, run_id=run_id,
        deployment_id=deployment_id, mode=child.mode, provider="aws", scenario=child.scenario,
        apply_action_id="synthetic-apply", started_at=now, finished_at=now,
        vm_a=vm_a, vm_b=vm_b, provider_metadata=observed,
        documented_network_limit=observed)

    bundle_sha, source_sha, upstream, patch_sha = "c" * 64, "a" * 64, "d" * 40, "e" * 64
    builds = []
    for role in ("vm_a", "vm_b"):
        for tool in ("sockperf", "iperf3"):
            binary_sha = hashlib.sha256(f"{role}:{tool}:synthetic-binary".encode()).hexdigest()
            evidence_text = json.dumps({"role": role, "tool": tool, "kind": "synthetic controller build evidence"}, sort_keys=True)
            proof = {"schema": "CNB_PREBUILT_V1", "tool": tool, "role": role,
                "binary_sha256": binary_sha, "origin": "controller-prebuilt",
                "bundle_sha256": bundle_sha, "bundle_artifact_id": "controller-prebuilt-bundle",
                "controller_receipt": {"tool": tool, "source_reference": f"{tool}-source",
                    "source_sha256": source_sha, "binary_sha256": binary_sha, "upstream_commit": upstream,
                    "patch_path": f"patches/{tool}.patch", "patch_sha256": patch_sha,
                    "operational_build_evidence_json": evidence_text,
                    "build_evidence_sha256": hashlib.sha256(evidence_text.encode()).hexdigest()},
                "guest_verification": {"binary_sha256": binary_sha,
                    "binary_version": f"{tool} synthetic version",
                    "binary_path": f"/var/lib/cnb/install/bin/{tool}"}}
            builds.append(BuildObservation(role=role, tool=tool, source_reference=f"{tool}-source",
                source_sha256=source_sha, compiler_version="cc synthetic", binary_path=f"/var/lib/cnb/install/bin/{tool}",
                binary_version=f"{tool} synthetic version", binary_sha256=binary_sha,
                capabilities=_required_capabilities(tool), artifact_id=f"{role}-{tool}-build",
                upstream_commit=upstream, patch_path=f"patches/{tool}.patch", patch_sha256=patch_sha,
                build_configuration="synthetic configuration", observation_capability="CNB_ACQ_V1",
                observation_semantics="sockperf-3.10-enabled-v1" if tool == "sockperf" else "iperf-3.17.1-stats-v1",
                identity_bytes="synthetic identity bytes", build_origin="controller-prebuilt",
                origin_artifact_id=f"{role}-{tool}-origin", origin_proof_bytes=json.dumps(proof, sort_keys=True),
                prebuilt_bundle_path="/tmp/synthetic-prebuilt.tar.gz", prebuilt_bundle_sha256=bundle_sha,
                bundle_artifact_id="controller-prebuilt-bundle"))

    children_processes = {}
    listeners = []
    for tool, protocol, port in (("sockperf", "udp", 11111), ("iperf3", "tcp", 5201)):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        children_processes[tool] = process
        stat = Path(f"/proc/{process.pid}/stat").read_text()
        start_ticks = int(stat[stat.rfind(")") + 2:].split()[19])
        listeners.append(ListenerObservation(role="vm_b", tool=tool, address="10.0.0.11",
            protocol=protocol, port=port, unit=f"cnb-{deployment_id}-{tool}",
            binary_path=f"/var/lib/cnb/install/bin/{tool}", stdout_path=f"/var/lib/cnb/work/{tool}.out",
            stderr_path=f"/var/lib/cnb/work/{tool}.err", allowed_source="10.0.0.10/32",
            state="active", pid=process.pid, boot_id=boot_id, start_ticks=start_ticks))
    try:
        launch_actions = [RemoteActionEvidence(action_id=f"f02r-vm_b-listener-{tool}",
            action_type="ssh", vm_id="10.0.0.11", role="vm_b",
            request={"argv": ["ssh", "ubuntu@10.0.0.11",
                f"sudo systemd-run --unit=cnb-{deployment_id}-{tool} --property=Environment=CNB_ACQUISITION_ID=f02r-vm_b-listener-{tool}"]},
            result={"outcome": "succeeded"}) for tool in ("sockperf", "iperf3")]
        bootstrap = BootstrapResult(succeeded=True, identity=identity, deployment_id=deployment_id,
            builds=builds, listeners=listeners, actions=launch_actions)
        guest_runtime = GuestRuntimeEvidence(source_revision=child.config_provenance.implementation_git_commit.value,
            package_sha256="f" * 64, archive_sha256="1" * 64, remote_root="/var/lib/cnb",
            python_version="3.12", pydantic_version="2", yaml_version="6", actions=())
        prepared = ProviderStageOutcome("prepare", True,
            {"bootstrap": bootstrap, "guest_runtime": guest_runtime})

        barrier_spec = runtime["measurement_start_barrier"]
        barrier_spec["start_policy"] = "all_ready"
        barrier_spec["ready_window_seconds"] = 600
        barrier_spec["barrier_root"] = str(tmp_path / "measurement-ready")
        barrier_spec["execution_window"] = {
            "not_before_utc": (clock.utc_now() - timedelta(seconds=2)).isoformat(),
            "not_after_utc": (clock.utc_now() + timedelta(minutes=10)).isoformat()}
        if "post_measurement_barrier" in runtime:
            runtime["post_measurement_barrier"]["barrier_root"] = str(tmp_path / "measurement-terminal")
        reservation_id = "synthetic-o12-stage-reservation"
        cap_start_mono, cap_deadline_mono = 100.0, 4300.0
        cap_expiry = now + timedelta(seconds=cap_deadline_mono - cap_start_mono)
        reservation = SimpleNamespace(reservation_id=SimpleNamespace(value=reservation_id),
            cap_started_at=SimpleNamespace(value=now), expires_at=SimpleNamespace(value=cap_expiry))
        class Ledger:
            controller_session_id = stage["controller_session_id"]
            def inspect(self):
                return {"reservations": {reservation_id: {"session": self.controller_session_id,
                    "cap_start_monotonic": cap_start_mono, "cap_seconds": 4200.0,
                    "provider_trigger_monotonic": cap_deadline_mono}}}
            def check_stage_fit(self, *_args, **_kwargs):
                return SimpleNamespace(eligible=True, reason_codes=())

        ready_deadline = RemoteDeadline(readiness_deadline_monotonic=110.0,
            overall_deadline_monotonic=cap_deadline_mono, cleanup_reserve_seconds=runtime["allowance"].cleanup_seconds,
            cap_started_at=now, cap_expires_at=cap_expiry)
        ready_barrier = PostMeasurementBarrier(barrier_spec)
        for participant in ready_barrier.spec["participants"]:
            if participant == {"entry_id": entry["entry_id"], "provider": "aws", "run_id": run_id}:
                continue
            ready_barrier.signal_ready(participant, cap_expiry.isoformat(), deadline=ready_deadline,
                clock=clock.monotonic, utc_now=clock.utc_now)

        from cloud_network_benchmark import lifecycle_adapters, lifecycle_remote
        f03_calls = []
        monkeypatch.setattr(lifecycle_adapters, "prepare_remote_pair",
            lambda *_args, **_kwargs: prepared)
        def f03_boundary(_connection, _request, **_kwargs):
            f03_calls.append(True)
            return RemoteGuestExecution(outcome=None, actions=(),
                failure="F03 process_group_stopped after synthetic boundary failure")
        monkeypatch.setattr(lifecycle_adapters, "run_remote_f03", f03_boundary)
        def close_diagnostics(connection, process, **_kwargs):
            return RemoteDiagnosticsClosure(connection.deployment_id, process.role, "closed",
                clock.utc_now(), {"state": "interrupted"}, (), ())
        monkeypatch.setattr(lifecycle_adapters, "stop_remote_diagnostics", close_diagnostics)

        class Runner:
            def run(self, command):
                from tests.fixtures.f02r.support import result
                aid = command.action_id
                if aid.startswith("f09-diagnostics-start-"):
                    index = sum(item.startswith("f09-diagnostics-start-") for item in getattr(self, "seen", []))
                    self.seen = [*getattr(self, "seen", []), aid]
                    return result(aid, json.dumps({"pid": 41000 + index, "process_group": 41000 + index,
                        "boot_id": boot_id, "start_ticks": 12345 + index}))
                if aid.startswith("f09-control-clock-"):
                    return result(aid, clock.utc_now().isoformat().replace("+00:00", "Z"))
                if aid.startswith("f09-listener-closure-clock-"):
                    return result(aid, datetime.now(timezone.utc).isoformat())
                if aid.startswith("f09-listener-stop-"):
                    tool = aid.rsplit("-", 1)[-1]
                    process = children_processes[tool]
                    process.terminate(); process.wait(timeout=3)
                    return result(aid)
                if aid.startswith("f09-listener-exit-"):
                    if aid.endswith("-sockperf"):
                        return result(aid, "LoadState=not-found\nActiveState=inactive\nMainPID=0\nInactiveEnterTimestamp= \n")
                    return result(aid, "LoadState=loaded\nActiveState=failed\nMainPID=0\nInactiveEnterTimestamp=Fri 2026-11-27 12:18:04 UTC\n")
                if aid.startswith("f09-listener-process-absence-"):
                    import shlex
                    remote = shlex.split(command.argv[-1])
                    observed = subprocess.run([sys.executable, *remote[1:]], capture_output=True,
                        text=True, timeout=3)
                    return result(aid, observed.stdout, success=observed.returncode == 0, stderr=observed.stderr)
                return result(aid)

        runner = Runner()
        stages = lifecycle_remote.build_provider_remote_stages(provider="aws", campaign=campaign,
            parent=parent, children=children, runtime=runtime, ledger=Ledger(), reservation=reservation,
            runner=runner, clock=clock, sleep=clock.sleep, repository_root=repository_root,
            recovery_path=tmp_path / "aws-recovery.json")
        stages.prepare(deployment, deployment)
        stabilized = stages.stabilize(deployment, deployment)
        assert stabilized.succeeded
        measured = stages.measure(deployment, deployment)
        assert f03_calls, f"production measure did not reach F03: {measured.evidence!r}"
        assert not measured.succeeded and "process_group_stopped" in measured.evidence.failure
        assert sum(item.startswith("f09-diagnostics-start-") for item in runner.seen) == 2
        closed = stages.close(deployment, deployment)
        assert closed.succeeded, closed.evidence
        assert closed.evidence["listeners"].observations["sockperf"]["closure_timestamp_basis"] == "authenticated_guest_utc_after_saved_process_and_unit_cgroup_absence"
        assert closed.evidence["listeners"].observations["iperf3"]["ActiveState"] == "failed"
        assert not measured.succeeded, "listener closure must not convert the failed measurement into success"
        for tool in ("sockperf", "iperf3"):
            absence = next(row for row in closed.evidence["listeners"].actions
                if row.action_id == f"f09-listener-process-absence-{deployment_id}-{tool}")
            checked_at = datetime.fromisoformat(absence.result["finished_at"].replace("Z", "+00:00"))
            closed_at = datetime.fromisoformat(closed.evidence["listeners"].observations[tool]["closed_at_utc"])
            assert closed_at >= checked_at and closed_at.microsecond > 0
    finally:
        for process in children_processes.values():
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)


def test_calibration_approval_backcompat_and_explicit_split_binding(repository_root, tmp_path, monkeypatch):
    from cloud_network_benchmark.campaign_inputs import validate_stage_inputs
    from cloud_network_benchmark.validation_profiles import CALIBRATION_PROFILE

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    lower = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)).isoformat()
    window = {"not_before_utc": lower,
        "not_after_utc": (datetime.fromisoformat(lower) + timedelta(hours=5)).isoformat()}
    calibration = settings["stage_inputs"]["calibration"]
    calibration.update(workflow_profile=CALIBRATION_PROFILE, execution_window_utc=window)
    calibration.pop("allowance", None)
    settings["pricing"]["workflow_profiles"] = [CALIBRATION_PROFILE]

    # Legacy ready CAL approval did not bind execution-window fields.
    errors = validate_stage_inputs({"stage": "calibration"}, settings, repository_root)
    assert not any("calibration_authorized must bind both exact ready-triggered validation windows" in item
        for item in errors)

    dispatch = {"not_before_utc": lower,
        "not_after_utc": (datetime.fromisoformat(lower) + timedelta(hours=4)).isoformat()}
    calibration["dispatch_window_utc"] = dispatch
    errors = validate_stage_inputs({"stage": "calibration"}, settings, repository_root)
    assert any("calibration_authorized must bind both exact ready-triggered validation windows" in item
        for item in errors)

    settings["approvals"]["calibration_authorized"]["fields"] = {
        "execution_window_utc": window, "dispatch_window_utc": dispatch}
    errors = validate_stage_inputs({"stage": "calibration"}, settings, repository_root)
    assert not any("calibration_authorized must bind both exact ready-triggered validation windows" in item
        for item in errors)

    settings["approvals"]["calibration_authorized"]["fields"]["dispatch_window_utc"] = window
    errors = validate_stage_inputs({"stage": "calibration"}, settings, repository_root)
    assert any("calibration_authorized must bind both exact ready-triggered validation windows" in item
        for item in errors)


def test_draft_activation_parses_runtime_and_runs_preflight_before_evidence(repository_root, tmp_path, monkeypatch, request):
    from cloud_network_benchmark.campaign_inputs import activate_prepared_stage

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    register_generated_cleanup(stage, request)
    observed = {}

    def preflight(candidate, *, runtime_configs):
        observed["candidate"] = candidate
        observed["runtimes"] = runtime_configs
        for entry in stage["entries"]:
            runtime = runtime_configs[entry["entry_id"]]
            assert runtime["runtime_source"] == {"path": entry["runtime_config_path"],
                "sha256": entry["runtime_config_sha256"]}
            assert runtime["approval_evidence"] == {}
        raise ValueError("synthetic financial preflight rejection")

    with pytest.raises(ValueError, match="synthetic financial preflight rejection"):
        activate_prepared_stage(stage, settings, repository_root, preflight=preflight)
    assert observed["candidate"]["status"] == "READY_FOR_ADMISSION"
    assert set(observed["runtimes"]) == {entry["entry_id"] for entry in stage["entries"]}
    assert all(not Path(path).exists() for path in stage["approval_refs"].values())


def test_real_calibration_activation_without_acceptance_receipt_writes_no_approval_files(
        repository_root, tmp_path, monkeypatch, request):
    from cloud_network_benchmark.campaign_inputs import activate_prepared_stage
    from cloud_network_benchmark.validation_profiles import CALIBRATION_PROFILE

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    lower = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)).isoformat()
    window = {"not_before_utc": lower,
        "not_after_utc": (datetime.fromisoformat(lower) + timedelta(hours=5)).isoformat()}
    dispatch_window = dict(window)
    calibration = settings["stage_inputs"]["calibration"]
    calibration.update(workflow_profile=CALIBRATION_PROFILE, execution_window_utc=window,
        dispatch_window_utc=dispatch_window)
    calibration.pop("allowance", None)
    settings["pricing"]["workflow_profiles"] = [CALIBRATION_PROFILE]
    stage = prepare_stage({"stage": "calibration"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    register_generated_cleanup(stage, request)
    # Remove the fixture's generic review source: a calibration activation must
    # not mistake that placeholder for a completed acceptance receipt.
    Path(settings["approvals"]["paid_acceptance"]["source"]).unlink()

    with pytest.raises(ValueError):
        activate_prepared_stage(stage, settings, repository_root,
            preflight=lambda *_a, **_k: pytest.fail("missing acceptance receipt reached financial preflight"))
    assert stage["status"] == "DRAFT_UNAPPROVED"
    assert all(not Path(path).exists() for path in stage["approval_refs"].values())


def test_generated_week_freezes_the_bounded_source_hashed_pair_policy(repository_root, tmp_path, monkeypatch, request):
    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    stage = prepare_stage({"stage": "week"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock())
    register_generated_cleanup(stage, request)
    policy = stage["dispatch_policy"]
    evidence_path = Path(policy["evidence_path"])
    evidence = json.loads(evidence_path.read_text())
    assert len(stage["entries"]) == 56
    assert policy["policy_id"] == "weekly-paired-s1-s3-v1"
    assert policy["max_parallel_entries"] == 2
    assert policy["evidence_sha256"] == hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    assert evidence["mode"] == "paired_s1_s3" and evidence["max_parallel_entries"] == 2
    assert evidence["source_sha256"] == hashlib.sha256(Path(evidence["source_path"]).read_bytes()).hexdigest()
    assert {(entry["scenario"], entry["priority"]) for entry in stage["entries"][:2]} == {("S1", "P0"), ("S3", "P1")}
    assert len({entry["config_path"] for entry in stage["entries"]}) == 56
    assert len({entry["parent_manifest_path"] for entry in stage["entries"]}) == 56
    assert len({entry["private_root"] for entry in stage["entries"]}) == 56
    assert len({entry["runtime_config_path"] for entry in stage["entries"]}) == 56
    assert len({run_id for entry in stage["entries"] for run_id in entry["run_ids"].values()}) == 168


def test_archive_sink_runtime_config_loads_through_real_stage_generation(repository_root, tmp_path, monkeypatch, request):
    import json
    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    archive_root, staging_root = tmp_path / "archive", tmp_path / "archive-staging"
    archive_root.mkdir()
    staging_root.mkdir()
    quota_evidence = tmp_path / "quota-evidence.json"
    quota_payload = json.dumps({"measured_free_bytes": 1_000_000}, sort_keys=True).encode()
    quota_evidence.write_bytes(quota_payload)
    settings["archive_sink"] = {"bucket": "valid-bucket", "maximum_staging_bytes": 8192,
        "maximum_archive_bytes": 1_000_000, "minimum_controller_free_bytes": 1024,
        "minimum_guest_free_bytes": 2048, "maximum_capsule_bytes": 65536,
        "controller_quota_free_bytes": 1_000_000,
        "controller_quota_evidence_path": str(quota_evidence),
        "controller_quota_evidence_sha256": hashlib.sha256(quota_payload).hexdigest(),
        "source_credentials_file": str(tmp_path / "synthetic-adc.json"),
        "expected_source_principal": "katyabraun0@gmail.com",
        "expected_project_id": "project-a70f8497-3463-4ef2-9cd",
        "expected_service_account_email": "cnb-archive-halle@project-a70f8497-3463-4ef2-9cd.iam.gserviceaccount.com",
        "restore_path": str(tmp_path / "restore"),
        "archive_root": str(archive_root), "staging_directory": str(staging_root)}

    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock())
    register_generated_cleanup(stage, request)
    entry = stage["entries"][0]
    runtime = load_runtime_config(Path(entry["runtime_config_path"]))
    assert runtime["archive_sink"]["bucket"] == "valid-bucket"
    assert runtime["archive_sink"]["maximum_archive_bytes"] == 1_000_000
    assert runtime["archive_sink"]["maximum_capsule_bytes"] == 65536
    assert runtime["archive_sink"]["archive_root"] == archive_root
    assert runtime["archive_sink"]["staging_directory"] == staging_root
    assert runtime["archive_sink"]["source_credentials_file"] == tmp_path / "synthetic-adc.json"
    assert runtime["archive_sink"]["expected_source_principal"] == "katyabraun0@gmail.com"


def test_supported_preparer_pair_reserves_then_launches_both_normal_lifecycles(
        repository_root, tmp_path, monkeypatch, request):
    import copy
    import subprocess
    from types import SimpleNamespace
    from cloud_network_benchmark.admission import load_cost_inputs
    from cloud_network_benchmark.campaign import CampaignDriver
    from cloud_network_benchmark.contracts.common import Evidence, Provider
    from tests.integration.test_f11_ledger import scheduled_request_and_plan

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    class AdvancingClock(Clock):
        def __init__(self):
            self.now = datetime.now(timezone.utc).replace(microsecond=0)
            self.tick = 100.0
        def monotonic(self):
            return self.tick
        def sleep(self, seconds):
            self.tick += seconds
            self.now += timedelta(seconds=seconds)
    clock = AdvancingClock()
    fixed_start = (clock.utc_now() + timedelta(seconds=600)).isoformat()
    settings["stage_inputs"]["acceptance"]["start_utc"] = fixed_start
    settings["approvals"]["paired_acceptance"]["fields"]["start_utc"] = fixed_start
    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), clock)
    register_generated_cleanup(stage, request)
    providers = [Provider.AWS, Provider.AZURE, Provider.GCP]
    costs_path = repository_root / "tests/fixtures/f11/cost-inputs.json"
    for entry in stage["entries"][:2]:
        entry["runtime_config_path"] = str(tmp_path / f"{entry['entry_id']}-runtime.json")
        entry["parent_manifest_path"] = str(tmp_path / f"{entry['entry_id']}-parent.json")
        entry["cost_inputs_path"] = str(costs_path)
    costs = load_cost_inputs(costs_path)
    from cloud_network_benchmark.config import resolve_campaign
    campaign, _ = resolve_campaign(repository_root / "configs/tests/exp-903-three-provider-smoke.yaml", repository_root)
    runtime = {"ledger": {"path": stage["ledger_path"], "scope_id": stage["scope_id"],
                          "initialize_if_missing": True}}
    initialized_ids = iter(("V-S1", "V-S3"))

    def runtime_loader(_path, *, selected_providers=None):
        assert selected_providers == {"aws", "azure", "gcp"}
        return copy.deepcopy(runtime)

    def initialized(_path, *, repository_root, config_path, schedule_path):
        assert schedule_path is None
        entry_id = next(initialized_ids)
        return SimpleNamespace(campaign_id=entry_id), {
            provider.value: SimpleNamespace(run_id=f"{entry_id}-{provider.value}") for provider in providers}

    def admission_inputs(*, campaign, parent, children, costs, runtime, ledger_state, controller_session_id):
        admission, plan = scheduled_request_and_plan(campaign, costs, campaign_id=parent.campaign_id,
            providers=providers, child_prefix=parent.campaign_id, namespace_prefix=parent.campaign_id,
            funding={"primary": "50.20"}, measurement_seconds=76)
        admission = admission.model_copy(update={
            "incurred_cost_usd": Evidence[float](unavailable_reason="offline test ledger derives spend"),
            "active_reserved_usd": Evidence[float](unavailable_reason="offline test ledger derives holds")})
        return admission, plan

    import cloud_network_benchmark.lifecycle_runtime as lifecycle_runtime
    import cloud_network_benchmark.config as config_module
    monkeypatch.setattr(lifecycle_runtime, "load_runtime_config", runtime_loader)
    monkeypatch.setattr(lifecycle_runtime, "load_initialized_campaign", initialized)
    monkeypatch.setattr(lifecycle_runtime, "build_admission_request", admission_inputs)
    monkeypatch.setattr(config_module, "resolve_campaign", lambda *_a, **_k: (campaign, None))
    launched = []

    class OfflineLifecycle:
        returncode = 1
        pid = 999999
        def __init__(self, command, **kwargs):
            launched.append(command)
            kwargs["stdout"].write(b'{"status":"failed","providers":{}}\n')
            kwargs["stdout"].flush()
        def poll(self):
            return self.returncode

    monkeypatch.setattr(subprocess, "Popen", OfflineLifecycle)
    result = CampaignDriver(clock=clock, sleep=clock.sleep).run(stage)
    normal = {command[command.index("--config") + 1] for command in launched
        if command[command.index("--config") + 1].endswith(("v-s1.yaml", "v-s3.yaml"))}
    assert len(normal) == 2, {"launched": launched, "result": result,
        "states": {key: value["state"] for key, value in result["entries"].items()},
        "errors": {key: value.get("error") for key, value in result["entries"].items()},
        "schedule": [(row["entry_id"], row["scheduled_start"], row["launch_at"]) for row in stage["entries"]]}
    assert {Path(path).stem for path in normal} == {"v-s1", "v-s3"}
    ledger = BudgetLedger(Path(stage["ledger_path"]), scope_id=stage["scope_id"],
        utc_now=clock.utc_now, monotonic_now=clock.monotonic,
        controller_session_id=stage["controller_session_id"])
    assert len(ledger.inspect()["reservations"]) == 2
    assert set(result["entries"]) >= {"V-S1", "V-S3"}


def test_actual_week_generation_preserves_all56_schedule_hashes_and_runtime_isolation(repository_root, tmp_path, monkeypatch, request):
    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    stage = prepare_stage({"stage": "week"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock())
    register_generated_cleanup(stage, request)
    entries = stage["entries"]
    assert len(entries) == 56
    assert len(Counter(entry["scheduled_start"] for entry in entries)) == 28
    assert set(Counter(entry["scheduled_start"] for entry in entries).values()) == {2}
    namespaces, all_run_ids, priorities = [], [], []
    for entry in entries:
        runtime, parent, children, request, plan = load_entry(stage, entry, repository_root)
        priorities.append(request.priority)
        namespaces.extend(plan.namespaces.values())
        all_run_ids.extend(child.run_id for child in children.values())
        saved_schedule = Path(entry["schedule_path"]).read_bytes()
        expected_hash = hashlib.sha256(saved_schedule).hexdigest()
        assert all(child.schedule_entry.value.source_sha256 == expected_hash for child in children.values())
        for child in children.values():
            # Source CSV bytes and the manifest's canonical single-row
            # snapshot may use different newline encodings; retain both hashes.
            config_snapshot = Path(child.config_provenance.snapshot_path)
            if not config_snapshot.is_absolute():
                config_snapshot = repository_root / config_snapshot
            snapshot_hash = hashlib.sha256((config_snapshot.parent / "schedule.csv").read_bytes()).hexdigest()
            assert child.config_provenance.schedule_sha256.value == snapshot_hash
        assert all(row["options"]["authentication_reference"] == str(tmp_path / "synthetic-key") for row in runtime["providers"].values())
        assert runtime["ledger"]["scope_id"] == stage["scope_id"]
        assert plan.execution_scope == "paid_request"
    assert Counter(priorities) == {"P0": 28, "P1": 28}
    assert len(all_run_ids) == len(set(all_run_ids)) == 168
    assert len(namespaces) == len(set(namespaces)) == 168
    assert len({entry["private_root"] for entry in entries}) == 56
    policy = stage["dispatch_policy"]
    assert policy["policy_id"] == "weekly-paired-s1-s3-v1"
    assert policy["max_parallel_entries"] == 2
    assert policy["evidence_sha256"] == hashlib.sha256(Path(policy["evidence_path"]).read_bytes()).hexdigest()
    policy_source = json.loads(Path(policy["evidence_path"]).read_text())
    assert policy_source["mode"] == "paired_s1_s3" and policy_source["max_parallel_entries"] == 2
    assert {(entry["scenario"], entry["priority"]) for entry in entries[:2]} == {("S1", "P0"), ("S3", "P1")}
    assert len({entry["runtime_config_path"] for entry in entries}) == 56
    assert len({entry["cost_inputs_path"] for entry in entries}) == 1
    # Real source-template accounting at the paired first slot. Production paid
    # admission must still refuse our synthetic empty acceptance review.
    slot_clock = Clock()
    slot_clock.now = datetime.fromisoformat(entries[0]["launch_at"])
    book = BudgetLedger(Path(stage["ledger_path"]), scope_id=stage["scope_id"],
        utc_now=slot_clock.utc_now, monotonic_now=slot_clock.monotonic,
        controller_session_id=stage["controller_session_id"])
    book.initialize(load_cost_inputs(Path(entries[0]["cost_inputs_path"])))
    for entry in entries[:2]:
        _, _, _, request, plan = load_entry(stage, entry, repository_root)
        denied = book.reserve(request, plan=plan)
        assert denied.status in {"rejected", "pending"} and "financial_authorization_invalid" in denied.reasons
        # An empirical acceptance stub cannot override missing financial authority.
        with monkeypatch.context() as approval_boundary:
            approval_boundary.setattr("cloud_network_benchmark.admission._validate_paid_acceptance_evidence", lambda *_: None)
            admitted = book.reserve(request, plan=plan)
        assert admitted.status == "rejected"
        assert admitted.reasons == ("financial_authorization_invalid",)
    assert len(book.inspect()["reservations"]) == 0
    assert {row["session"] for row in book.inspect()["reservations"].values()} == set()


def test_week_check_requires_exact_bounded_concurrency_admission(repository_root, tmp_path, monkeypatch):
    import cloud_network_benchmark.campaign_inputs as inputs

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    settings["approvals"]["weekly_concurrency"]["fields"]["max_parallel_entries"] = 3
    blockers = inputs.validate_stage_inputs({"stage": "week"}, settings, repository_root,
        local_preparation=True)
    assert blockers == ["weekly_concurrency must explicitly admit paired_s1_s3 with max_parallel_entries: 2"]
    assert not Path(settings["state_root"]).exists()
    assert not Path(settings["results_root"]).exists()


def test_complete_static_check_reaches_identity_review_without_mutation(repository_root, tmp_path, monkeypatch):
    import copy
    import cloud_network_benchmark.campaign_inputs as inputs

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    original = copy.deepcopy(settings)
    called = []
    monkeypatch.setattr(inputs, "check_provider_identities", lambda providers: called.append(providers) or [])
    before = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))
    assert inputs.validate_stage_inputs({"stage": "acceptance"}, settings, repository_root) == []
    assert called == [settings["providers"]]
    assert settings == original
    assert sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*")) == before
    assert not Path(settings["state_root"]).exists()
    assert not Path(settings["results_root"]).exists()


def test_missing_real_identity_is_actionable_and_does_not_prepare_state(repository_root, tmp_path, monkeypatch):
    import cloud_network_benchmark.campaign_inputs as inputs

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    monkeypatch.setattr(inputs, "check_provider_identities", lambda _: ["AWS credentials unavailable; refresh reviewed account"])
    blockers = inputs.validate_stage_inputs({"stage": "acceptance"}, settings, repository_root)
    assert blockers == ["AWS credentials unavailable; refresh reviewed account"]
    assert not Path(settings["state_root"]).exists()
    assert not Path(settings["results_root"]).exists()


def test_operator_confirmations_generate_bound_acceptance_review_without_asserting_unrun_measurements(repository_root, tmp_path, monkeypatch, request):
    import cloud_network_benchmark.campaign_inputs as inputs
    from cloud_network_benchmark.admission import _validate_paid_acceptance_evidence

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock())
    register_generated_cleanup(stage, request)
    declarations = {}
    for entry in stage["entries"]:
        if not entry["entry_id"].endswith("FAIL"):
            continue
        attempt = json.loads(Path(entry["parent_manifest_path"]).read_text())["campaign_id"]
        row = {}
        for action in ("server_failure", "expiry", "cleanup"):
            evidence = tmp_path / f"{entry['entry_id']}-{action}-observed.txt"
            evidence.write_text(f"SYNTHETIC OFFLINE TEST ONLY: {attempt}: {action}")
            row[action] = {"confirmed": True, "source": str(evidence)}
        recovery = tmp_path / f"{entry['entry_id']}-ordinary-recovery-observed.txt"
        recovery.write_text(f"SYNTHETIC OFFLINE TEST ONLY: {attempt}: ordinary recovery")
        waiver = tmp_path / f"{entry['entry_id']}-physical-loss-waiver.txt"
        waiver.write_text("SYNTHETIC OFFLINE TEST ONLY: physical Halle loss is waived by the current decision")
        row["ordinary_recovery"] = {"confirmed": True, "source": str(recovery)}
        row["controller_loss"] = {"waived": True, "reason": "Physical Halle loss is explicitly waived.", "source": str(waiver)}
        declarations[entry["entry_id"]] = row
    settings["stage_inputs"]["acceptance"]["failure_checks"] = declarations
    prepared = Path(stage["state_root"]) / stage["stage_id"] / "prepared.json"
    refs = inputs._write_evidence(tmp_path / "generated-review", {
        "paid_acceptance": {"confirmed": True, "source": str(prepared)}},
        inputs.provider_scope(settings["providers"]), settings)
    evidence = json.loads(Path(refs["paid_acceptance"]).read_text())
    review = yaml.safe_load(Path(evidence["source_path"]).read_text())
    assert evidence["source_sha256"] == hashlib.sha256(Path(evidence["source_path"]).read_bytes()).hexdigest()
    assert review["prepared_stage_source"]["sha256"] == hashlib.sha256(prepared.read_bytes()).hexdigest()
    assert len(review["accepted_campaigns"]) == 2
    for entry in stage["entries"][:2]:
        reference = review["accepted_runtime_configs"][entry["parent_manifest_path"]]
        assert reference["path"] == entry["runtime_config_path"]
        assert reference["sha256"] == hashlib.sha256(Path(reference["path"]).read_bytes()).hexdigest()
    _, _, _, _, plan = load_entry(stage, stage["entries"][0], repository_root)
    # Generated wrappers do not turn an initialized fake campaign into actual
    # completed native acceptance, even with operator failure confirmations.
    with pytest.raises(ValueError, match="completed|success"):
        _validate_paid_acceptance_evidence(evidence, plan.resolved_campaign)


def test_production_preparer_builds_only_bound_normal_entries_when_user_waives_failures(
        repository_root, tmp_path, monkeypatch, request):
    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    source = tmp_path / "DECISIONS.md"
    source.write_text("## 2026-11-23 Waive deliberate pre-DAY fault, expiry and recovery experiments\n")
    settings["stage_inputs"]["acceptance"]["failure_waiver"] = {
        "confirmed": True, "source": str(source),
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}

    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)

    register_generated_cleanup(stage, request)
    assert [row["entry_id"] for row in stage["entries"]] == ["V-S1", "V-S3"]
    assert stage["failure_waiver"]["status"] == "WAIVED"
    assert stage["failure_waiver"]["not_tested"] == ["V-A-FAIL", "V-Z-FAIL", "V-G-FAIL"]
    assert [row["entry_id"] for row in stage["failure_waiver"]["normal_acceptance"]] == ["V-S1", "V-S3"]


def test_source_bound_waiver_uses_reduced_acceptance_and_calibration_profiles(
        repository_root, tmp_path, monkeypatch, request):
    from cloud_network_benchmark.validation_profiles import ACCEPTANCE_PROFILE, CALIBRATION_PROFILE, FAILURE_PROFILE

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    source = tmp_path / "DECISIONS.md"
    source.write_text("## 2026-11-23 Waive deliberate pre-DAY fault, expiry and recovery experiments\n")
    settings["stage_inputs"]["acceptance"].update(
        workflow_profile=ACCEPTANCE_PROFILE, failure_workflow_profile=FAILURE_PROFILE)
    settings["stage_inputs"]["calibration"]["workflow_profile"] = CALIBRATION_PROFILE
    lower = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)).isoformat()
    window = {"not_before_utc": lower,
        "not_after_utc": (datetime.fromisoformat(lower) + timedelta(hours=5)).isoformat()}
    dispatch_window = dict(window)
    settings["stage_inputs"]["acceptance"].update(execution_window_utc=window,
        dispatch_window_utc=dispatch_window)
    settings["stage_inputs"]["calibration"].update(execution_window_utc=window,
        dispatch_window_utc=dispatch_window)
    settings["stage_inputs"]["acceptance"].pop("allowance", None)
    settings["stage_inputs"]["calibration"].pop("allowance", None)
    settings["stage_inputs"]["acceptance"]["failure_waiver"] = {
        "confirmed": True, "source": str(source),
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    settings["pricing"]["workflow_profiles"] = [ACCEPTANCE_PROFILE, CALIBRATION_PROFILE]

    acceptance = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    calibration = prepare_stage({"stage": "calibration"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    register_generated_cleanup(acceptance, request)
    register_generated_cleanup(calibration, request)

    assert acceptance["status"] == calibration["status"] == "DRAFT_UNAPPROVED"
    assert [row["entry_id"] for row in acceptance["entries"]] == ["V-S1", "V-S3"]
    assert acceptance["failure_waiver"]["status"] == "WAIVED"
    assert acceptance["failure_waiver"]["not_tested"] == ["V-A-FAIL", "V-Z-FAIL", "V-G-FAIL"]
    cost_payload = json.loads(Path(acceptance["cost_input_path"]).read_text())
    assert [row["profile_id"] for row in cost_payload["workflow_profiles"]] == sorted(
        [ACCEPTANCE_PROFILE, CALIBRATION_PROFILE])
    assert not any("failure" in config_id for config_id in
        cost_payload["provider_run_envelope_templates"])


def test_supported_fixed_draft_binds_final_waiver_runtime_hashes_and_rejects_tampering(
        repository_root, tmp_path, monkeypatch, request):
    from cloud_network_benchmark.campaign import CampaignDriver
    from cloud_network_benchmark.campaign_draft import load_and_verify_draft
    from cloud_network_benchmark.validation_profiles import ACCEPTANCE_PROFILE, CALIBRATION_PROFILE, FAILURE_PROFILE

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    source = tmp_path / "DECISIONS.md"
    source.write_text("## 2026-11-23 Waive deliberate pre-DAY fault, expiry and recovery experiments\n")
    settings["stage_inputs"]["acceptance"].update(
        workflow_profile=ACCEPTANCE_PROFILE, failure_workflow_profile=FAILURE_PROFILE)
    settings["stage_inputs"]["calibration"]["workflow_profile"] = CALIBRATION_PROFILE
    lower = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)).isoformat()
    window = {"not_before_utc": lower,
        "not_after_utc": (datetime.fromisoformat(lower) + timedelta(hours=5)).isoformat()}
    dispatch_window = dict(window)
    settings["stage_inputs"]["acceptance"].update(execution_window_utc=window,
        dispatch_window_utc=dispatch_window)
    settings["stage_inputs"]["calibration"].update(execution_window_utc=window,
        dispatch_window_utc=dispatch_window)
    settings["stage_inputs"]["acceptance"].pop("allowance", None)
    settings["stage_inputs"]["calibration"].pop("allowance", None)
    settings["stage_inputs"]["acceptance"]["failure_waiver"] = {
        "confirmed": True, "source": str(source),
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    settings["pricing"]["workflow_profiles"] = [ACCEPTANCE_PROFILE, CALIBRATION_PROFILE]

    settings_path = tmp_path / "operator-settings.yaml"
    settings_path.write_text(yaml.safe_dump(settings, sort_keys=False))
    generated_roots = [repository_root / "configs/tests/campaign-generated",
        repository_root / "configs/experiments/campaign-generated"]
    generated_before = {path: {item.name for item in path.iterdir()} if path.exists() else set()
        for path in generated_roots}
    def cleanup_generated():
        for path, existing in generated_before.items():
            if path.exists():
                for item in path.iterdir():
                    if item.name not in existing:
                        shutil.rmtree(item, ignore_errors=True)
    request.addfinalizer(cleanup_generated)

    output_path = Path(settings["state_root"]) / "fixed-pre-day-draft.json"
    driver = CampaignDriver(clock=Clock())
    bundle = driver.draft([repository_root / "plans/acceptance.yaml",
            repository_root / "plans/calibration.yaml"], settings_path=settings_path,
        output_path=output_path, root=repository_root)

    assert bundle["status"] == "DRAFT_UNAPPROVED"
    acceptance = next(stage for stage in bundle["stages"] if stage["stage"] == "acceptance")
    assert [row["entry_id"] for row in acceptance["entries"]] == ["V-S1", "V-S3"]
    for binding, entry in zip(acceptance["failure_waiver"]["normal_acceptance"], acceptance["entries"]):
        runtime_path = Path(entry["runtime_config_path"])
        final_hash = hashlib.sha256(runtime_path.read_bytes()).hexdigest()
        assert binding["runtime_config_path"] == str(runtime_path)
        assert binding["runtime_config_sha256"] == entry["runtime_config_sha256"] == final_hash
    load_and_verify_draft(output_path)

    runtime_path = Path(acceptance["failure_waiver"]["normal_acceptance"][0]["runtime_config_path"])
    runtime = json.loads(runtime_path.read_text())
    runtime["tamper_marker"] = "changed after draft freeze"
    runtime_path.write_text(json.dumps(runtime) + "\n")
    with pytest.raises(ValueError, match="campaign draft source/config/runtime/cost/manifest artifacts changed"):
        load_and_verify_draft(output_path)


@pytest.mark.parametrize("waiver_state", ["absent", "malformed", "tampered", "wrong_scope"])
def test_reduced_profiles_require_a_valid_source_bound_waiver(
        repository_root, tmp_path, monkeypatch, waiver_state):
    from cloud_network_benchmark.campaign_inputs import validate_stage_inputs
    from cloud_network_benchmark.validation_profiles import ACCEPTANCE_PROFILE

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    settings["stage_inputs"]["acceptance"].update(workflow_profile=ACCEPTANCE_PROFILE)
    if waiver_state != "absent":
        source = tmp_path / "DECISIONS.md"
        title = "## 2026-11-23 Waive deliberate pre-DAY fault, expiry and recovery experiments"
        source.write_text(title + "\n")
        declaration = {"confirmed": True, "source": str(source),
            "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
        if waiver_state == "malformed":
            declaration["unexpected"] = True
        elif waiver_state == "tampered":
            source.write_text("changed decision source\n")
        elif waiver_state == "wrong_scope":
            source.write_text("## unrelated decision with a different scope\n")
            declaration["sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
        settings["stage_inputs"]["acceptance"]["failure_waiver"] = declaration

    errors = validate_stage_inputs({"stage": "acceptance"}, settings, repository_root, draft=True)
    assert errors
    if waiver_state == "absent":
        assert any("separate finite registered-failure profile" in error for error in errors)


def test_exact_registered_failure_receipt_can_be_reused_without_recreating_its_attempt(repository_root, tmp_path,
        monkeypatch, request):
    import cloud_network_benchmark.campaign_inputs as inputs
    from cloud_network_benchmark.acceptance_review import _runtime_scope_sha256

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock())
    register_generated_cleanup(stage, request)
    declarations = {}
    for entry in stage["entries"]:
        if not entry["entry_id"].endswith("FAIL"):
            continue
        attempt = json.loads(Path(entry["parent_manifest_path"]).read_text())["campaign_id"]
        row = {}
        for action in ("server_failure", "expiry", "cleanup"):
            source = tmp_path / f"{entry['entry_id']}-{action}.txt"
            source.write_text(f"SYNTHETIC OFFLINE TEST ONLY: {attempt}: {action}")
            row[action] = {"confirmed": True, "source": str(source)}
        recovery = tmp_path / f"{entry['entry_id']}-recovery.txt"
        recovery.write_text(f"SYNTHETIC OFFLINE TEST ONLY: {attempt}: ordinary recovery")
        waiver = tmp_path / f"{entry['entry_id']}-waiver.txt"
        waiver.write_text("SYNTHETIC OFFLINE TEST ONLY: explicit physical loss waiver")
        row["ordinary_recovery"] = {"confirmed": True, "source": str(recovery)}
        row["controller_loss"] = {"waived": True, "reason": "Physical loss is waived.", "source": str(waiver)}
        declarations[entry["entry_id"]] = row

    reused_entry = next(entry for entry in stage["entries"] if entry["entry_id"] == "V-A-FAIL")
    parent = json.loads(Path(reused_entry["parent_manifest_path"]).read_text())
    config_path = Path(reused_entry["config_path"])
    runtime_path = Path(reused_entry["runtime_config_path"])
    identity = {"config_path": str(config_path), "config_sha256": hashlib.sha256(config_path.read_bytes()).hexdigest(),
        "source_config_sha256": reused_entry["source_config_sha256"], "runtime_config_path": str(runtime_path),
        "runtime_config_sha256": hashlib.sha256(runtime_path.read_bytes()).hexdigest(),
        "runtime_scope_sha256": _runtime_scope_sha256(runtime_path),
        "implementation_git_commit": parent.get("implementation_git_commit")}
    check = {"provider": "aws", "attempt_id": parent["campaign_id"], "config_identity": identity}
    for action in ("server_failure", "expiry", "cleanup", "ordinary_recovery"):
        source = tmp_path / f"reuse-{action}.txt"
        source.write_text(f"SYNTHETIC OFFLINE TEST ONLY: {parent['campaign_id']}: {action}")
        check[action] = {"status": "passed", "source_path": str(source), "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    waiver = tmp_path / "reuse-waiver.txt"
    waiver.write_text("SYNTHETIC OFFLINE TEST ONLY: physical loss is waived")
    check["controller_loss"] = {"status": "waived", "reason": "Physical loss is waived.",
        "source_path": str(waiver), "source_sha256": hashlib.sha256(waiver.read_bytes()).hexdigest()}
    old = tmp_path / "completed-registered-check.yaml"
    old.write_text(yaml.safe_dump({"schema_version": 1, "checks": {"V-A-FAIL": check}}))
    declarations["V-A-FAIL"] = {"reuse": {"source": str(old), "sha256": hashlib.sha256(old.read_bytes()).hexdigest()}}
    settings["stage_inputs"]["acceptance"]["failure_checks"] = declarations
    _, review = inputs._review_from_prepared(settings, stage)
    assert review["checks"]["V-A-FAIL"]["attempt_id"] == parent["campaign_id"]
    assert review["checks"]["V-A-FAIL"]["config_identity"] == identity
    check["config_identity"]["runtime_config_sha256"] = "0" * 64
    old.write_text(yaml.safe_dump({"schema_version": 1, "checks": {"V-A-FAIL": check}}))
    settings["stage_inputs"]["acceptance"]["failure_checks"]["V-A-FAIL"]["reuse"]["sha256"] = hashlib.sha256(old.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="identity changed|exact prepared config/runtime"):
        inputs._review_from_prepared(settings, stage)


@pytest.mark.parametrize(("stage_name", "activation_fault"), [
    ("acceptance", "none"),
    ("acceptance", "v19_release_success"),
    ("acceptance", "v19_missing_prior"),
    ("acceptance", "v19_missing_prior_file"),
    ("acceptance", "v19_wrong_prior_hash"),
    ("acceptance", "v19_wrong_prior_caps"),
    ("acceptance", "v19_expired_prior"),
    ("acceptance", "v19_missing_current"),
    ("acceptance", "v19_missing_current_file"),
    ("acceptance", "v19_missing_current_hash"),
    ("acceptance", "v19_wrong_current_hash"),
    ("acceptance", "v19_wrong_current_caps"),
    ("acceptance", "v19_expired_current"),
    ("acceptance", "expired_auxiliary_card"),
    ("acceptance", "future_auxiliary_card"),
    ("acceptance", "ordinary_pending_evidence"),
    ("acceptance", "other_stage_pending_evidence"),
    ("acceptance", "financial_callback_source_mutation"),
    ("calibration", "none"),
])
def test_azure_auxiliary_production_draft_freezes_parent_scope_and_financial_binding(
        stage_name, activation_fault, repository_root, tmp_path, monkeypatch, request):
    """Exercise real preparation and read-only paid preflight with synthetic sources only."""
    from cloud_network_benchmark.campaign_inputs import activate_prepared_stage
    from cloud_network_benchmark.validation_profiles import ACCEPTANCE_PROFILE, CALIBRATION_PROFILE, FAILURE_PROFILE

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    v19_cases = {"v19_release_success", "v19_missing_prior", "v19_wrong_prior_hash",
        "v19_missing_prior_file", "v19_wrong_prior_caps", "v19_expired_prior",
        "v19_missing_current", "v19_missing_current_file", "v19_missing_current_hash",
        "v19_wrong_current_hash", "v19_wrong_current_caps", "v19_expired_current"}
    if activation_fault in v19_cases:
        settings["pricing"]["funding"].update(primary="200.73562207733502645502645501",
            uncertainty="54.60454259936507936507936508", tax="11.16189295488931216931216931",
            replacements="0", total_limit="300", working_limit="250", protected_buffer="50")
        settings["pricing"]["pending_eur_reserve_release"] = {
            "status": "pending", "currency": "EUR", "prior_release_eur": "14",
            "additional_release_eur": "15", "cumulative_release_eur": "29"}
    source = tmp_path / "DECISIONS.md"
    source.write_text("## 2026-11-23 Waive deliberate pre-DAY fault, expiry and recovery experiments\n")
    settings["providers"]["azure"]["subscription_id"] = "188a5848-76fb-4d57-8f2a-32c09284d486"
    lower = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)).isoformat()
    window = {"not_before_utc": lower,
        "not_after_utc": (datetime.fromisoformat(lower) + timedelta(hours=5)).isoformat()}
    if stage_name == "acceptance":
        profile = ACCEPTANCE_PROFILE
        settings["stage_inputs"][stage_name].update(workflow_profile=profile,
            failure_workflow_profile=FAILURE_PROFILE, execution_window_utc=window,
            dispatch_window_utc=dict(window), azure_auxiliary_cleanup=True,
            failure_waiver={"confirmed": True, "source": str(source),
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest()})
        settings["stage_inputs"][stage_name].pop("allowance", None)
        settings["approvals"]["paired_acceptance"]["fields"].update(
            execution_window_utc=window, dispatch_window_utc=dict(window))
        expected_ids = {"V-S1", "V-S3"}
    else:
        profile = CALIBRATION_PROFILE
        settings["stage_inputs"][stage_name].update(workflow_profile=profile,
            execution_window_utc=window, dispatch_window_utc=dict(window), azure_auxiliary_cleanup=True)
        settings["stage_inputs"][stage_name].pop("allowance", None)
        settings["approvals"]["calibration_authorized"]["fields"] = {
            "execution_window_utc": window, "dispatch_window_utc": dict(window)}
        expected_ids = {"CAL-S1"}
    if stage_name == "acceptance":
        settings["stage_inputs"]["calibration"].update(workflow_profile=CALIBRATION_PROFILE,
            execution_window_utc=window, dispatch_window_utc=dict(window), azure_auxiliary_cleanup=True)
        settings["stage_inputs"]["calibration"].pop("allowance", None)
        settings["approvals"]["calibration_authorized"]["fields"] = {
            "execution_window_utc": window, "dispatch_window_utc": dict(window)}
    settings["pricing"]["workflow_profiles"] = ([ACCEPTANCE_PROFILE, CALIBRATION_PROFILE]
        if stage_name == "acceptance" else [profile])

    stage = prepare_stage({"stage": stage_name}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    register_generated_cleanup(stage, request)
    if activation_fault in v19_cases:
        pending_payload = json.loads(Path(stage["cost_input_path"]).read_text())
        assert pending_payload["normalization"]["reserve_release"] == settings["pricing"]["pending_eur_reserve_release"]
        assert pending_payload["funding"]["total_limit"] == "300"
        assert pending_payload["funding"]["working_limit"] == "250"
        assert pending_payload["funding"]["protected_buffer"] == "50"
    calibration_stage = None
    batch_draft_path = None
    if stage_name == "acceptance":
        calibration_stage = prepare_stage({"stage": "calibration"}, settings, repository_root,
            Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
        register_generated_cleanup(calibration_stage, request)
        assert stage["cost_input_sha256"] == calibration_stage["cost_input_sha256"]
    scope_ref = stage["azure_auxiliary_cleanup_scope"]
    scope_path = Path(scope_ref["path"])
    scope = json.loads(scope_path.read_text())
    assert {row["entry_id"] for row in scope["owners"]} == expected_ids
    assert all(set(owner) == {"entry_id", "run_id", "campaign_id", "deployment_id", "config_sha256",
        "resource_group_id", "vm_ids", "nic_ids"} for owner in scope["owners"])
    assert "azure_shared_cleanup" in stage["approval_refs"]
    assert not Path(stage["approval_refs"]["azure_shared_cleanup"]).exists()
    assert all(not Path(value).exists() for key, value in stage["approval_refs"].items()
        if key != "azure_shared_cleanup")

    from cloud_network_benchmark.manifests import recompute_parent_manifest
    for entry in stage["entries"]:
        member = next(row for row in scope["members"] if row["entry_id"] == entry["entry_id"])
        snapshot = Path(member["parent_manifest_path"])
        live = Path(entry["parent_manifest_path"])
        assert snapshot != live and snapshot.read_bytes() == live.read_bytes()
        assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == member["parent_manifest_sha256"]
        runtime_bytes = Path(entry["runtime_config_path"]).read_bytes()
        assert hashlib.sha256(runtime_bytes).hexdigest() == entry["runtime_config_sha256"]
        parent = json.loads(live.read_text())
        recompute_parent_manifest(live, datetime.fromisoformat(parent["updated_at"]) + timedelta(seconds=1),
            "synthetic offline lifecycle rewrite")
        assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == member["parent_manifest_sha256"]

    if calibration_stage is not None:
        from cloud_network_benchmark.campaign_draft import create_draft_bundle
        batch_draft_path = Path(settings["state_root"]) / "fixed-pre-day-driver-draft.json"
        create_draft_bundle(plan={"batch_id": "fixed-pre-day-v1"},
            stages=[stage, calibration_stage], output_path=batch_draft_path,
            missing_prerequisites={stage["stage_id"]: ["paid_authorization"],
                calibration_stage["stage_id"]: ["paid_authorization"]}, preparer=lambda: None)

    def draft_admission(entry, runtime=None, owner_stage=None):
        from cloud_network_benchmark.lifecycle_runtime import load_initialized_campaign
        owner_stage = owner_stage or stage
        runtime = runtime or load_runtime_config(Path(entry["runtime_config_path"]),
            selected_providers=set(entry["run_ids"]), allow_missing_approval_evidence=True)
        parent, children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
            repository_root=repository_root, config_path=Path(entry["config_path"]),
            schedule_path=Path(entry["schedule_path"]) if entry["schedule_path"] else None)
        base, _ = resolve_campaign(Path(entry["config_path"]), repository_root)
        campaign = base
        costs = load_cost_inputs(Path(entry["cost_inputs_path"]))
        return build_admission_request(campaign=campaign, parent=parent, children=children,
            costs=costs, runtime=runtime, controller_session_id=owner_stage["controller_session_id"])

    from cloud_network_benchmark.financial_controls import financial_binding

    pre_card_bindings = {}
    for entry in stage["entries"]:
        runtime = load_runtime_config(Path(entry["runtime_config_path"]),
            selected_providers=set(entry["run_ids"]), allow_missing_approval_evidence=True)
        _paid_request, plan = draft_admission(entry, runtime)
        assert "authorization" not in runtime["azure_auxiliary_cleanup"]
        pre_card_bindings[entry["entry_id"]] = (plan.financial_binding,
            financial_binding(plan, _paid_request), _paid_request.model_dump(mode="json"))

    batch_financial_entries = []
    if calibration_stage is not None:
        for prepared in (stage, calibration_stage):
            for entry in prepared["entries"]:
                runtime = load_runtime_config(Path(entry["runtime_config_path"]),
                    selected_providers=set(entry["run_ids"]), allow_missing_approval_evidence=True)
                request_obj, plan_obj = draft_admission(entry, runtime, owner_stage=prepared)
                batch_financial_entries.append(financial_binding(plan_obj, request_obj))

    decision = tmp_path / "synthetic-cleanup-decision.txt"
    decision.write_text("SYNTHETIC OFFLINE TEST ONLY: no Azure cleanup authority\n")
    card_path = Path(stage["approval_refs"]["azure_shared_cleanup"])
    created = datetime.now(timezone.utc).replace(microsecond=0)
    card = {"schema_version": 1, "approval_status": "approved",
        "action": "delete_exact_auto_created_network_watcher_and_empty_parent",
        "profile": scope["profile"], "cohort_id": scope["cohort_id"],
        "subscription_id": scope["subscription_id"], "region": scope["region"],
        "resource_group_id": scope["resource_group_id"], "watcher_id": scope["watcher_id"],
        "cohort_manifest_path": str(scope_path), "cohort_manifest_sha256": scope_ref["sha256"],
        "owners": scope["owners"],
        "expected_watcher_create_caller": "00000000-0000-0000-0000-000000000001",
        "expected_owned_write_caller": "00000000-0000-0000-0000-000000000002",
        "maximum_leaf_deletes": 1, "maximum_group_deletes": 1,
        "source_path": str(scope_path), "source_sha256": scope_ref["sha256"],
        "decision_source_path": str(decision),
        "decision_source_sha256": hashlib.sha256(decision.read_bytes()).hexdigest(),
        "approved_by": "synthetic-offline-test", "approved_at_utc": created.isoformat(),
        "not_before_utc": (created - timedelta(minutes=1)).isoformat(),
        "not_after_utc": (created + timedelta(days=30)).isoformat()}
    card_path.write_text(json.dumps(card, sort_keys=True) + "\n")

    def read_only_preflight(candidate, *, runtime_configs):
        assert candidate["status"] == "READY_FOR_ADMISSION"
        assert set(runtime_configs) == expected_ids
        for entry in stage["entries"]:
            runtime = runtime_configs[entry["entry_id"]]
            assert runtime["azure_auxiliary_cleanup"]["authorization"]["card_path"] == str(card_path)
            _paid_request, plan = draft_admission(entry, runtime)
            assert (plan.financial_binding, financial_binding(plan, _paid_request),
                _paid_request.model_dump(mode="json")) == pre_card_bindings[entry["entry_id"]]
            assert Path(entry["runtime_config_path"]).read_bytes() == runtime_bytes_by_entry[entry["entry_id"]]

    runtime_bytes_by_entry = {entry["entry_id"]: Path(entry["runtime_config_path"]).read_bytes()
        for entry in stage["entries"]}
    if calibration_stage is None:
        activated = activate_prepared_stage(stage, settings, repository_root, preflight=read_only_preflight)
        assert activated["status"] == "READY_FOR_ADMISSION"
    else:
        from cloud_network_benchmark.campaign import CampaignDriver
        from tests.financial_helpers import synthetic_finances

        auth_root = tmp_path / "synthetic-financial-card"; auth_root.mkdir()
        _book, _plans, paid_card, paid_card_path = synthetic_finances(auth_root, count=3, paid=True)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        valid_until = now + timedelta(days=60)
        paid_card.update(batch_id="fixed-pre-day-v1", stage_id="synthetic-fixed-batch",
            ledger_scope_id=stage["scope_id"], approved_by="SYNTHETIC-OFFLINE-TEST",
            approved_at=now.isoformat(), valid_from=(now - timedelta(minutes=1)).isoformat(),
            valid_until=valid_until.isoformat(), approved_run_count=9,
            entries=batch_financial_entries)
        cost_path = Path(stage["cost_input_path"])
        cost_sha256 = load_cost_inputs(cost_path).payload_sha256
        paid_card["price"] = {"path": str(cost_path), "sha256": cost_sha256,
            "official_urls": ["https://example.invalid/SYNTHETIC-OFFLINE"],
            "checked_at": now.isoformat(), "valid_until": valid_until.isoformat()}
        for key in ("fx", "external_liabilities"):
            reference = paid_card[key]
            source_path = Path(reference["path"])
            source = json.loads(source_path.read_text())
            source.update(checked_at=now.isoformat(), valid_until=valid_until.isoformat())
            if key == "external_liabilities":
                source.update(ledger_scope_id=stage["scope_id"], currency="EUR", gross_eur="0",
                    personal_cash_eur="0", excludes_this_ledger=True)
            source_path.write_text(json.dumps(source, sort_keys=True) + "\n")
            reference.update(sha256=hashlib.sha256(source_path.read_bytes()).hexdigest(),
                checked_at=now.isoformat(), valid_until=valid_until.isoformat())
        prior_card_path = auth_root / "SYNTHETIC-prior-v18-card.json"
        prior_card_hash = None
        if activation_fault in v19_cases:
            import copy
            prior_card = copy.deepcopy(paid_card)
            prior_card["caps"].update(project_eur="300", working_eur="264", protected_eur="36",
                personal_cash_eur="264", batch_eur="264", stage_eur="264")
            if activation_fault == "v19_wrong_prior_caps":
                prior_card["caps"]["working_eur"] = "263"
            if activation_fault == "v19_expired_prior":
                prior_card["valid_until"] = (now - timedelta(seconds=1)).isoformat()
            prior_card_path.write_text(json.dumps(prior_card, sort_keys=True) + "\n")
            prior_card_hash = hashlib.sha256(prior_card_path.read_bytes()).hexdigest()
            import cloud_network_benchmark.campaign_inputs as campaign_inputs
            monkeypatch.setattr(campaign_inputs, "_EUR14_AUTHORITY_SHA256", prior_card_hash)
            settings["approvals"]["prior_paid_authorization"] = {
                "confirmed": True, "source": str(prior_card_path), "sha256": prior_card_hash}
            paid_card["caps"].update(project_eur="300", working_eur="279", protected_eur="21",
                personal_cash_eur="279", batch_eur="279", stage_eur="279")
            if activation_fault == "v19_wrong_current_caps":
                paid_card["caps"].update(working_eur="264", protected_eur="36")
            if activation_fault == "v19_expired_current":
                paid_card["valid_until"] = (now - timedelta(seconds=1)).isoformat()
        paid_card_path.write_text(json.dumps(paid_card, sort_keys=True) + "\n")
        current_card_hash = hashlib.sha256(paid_card_path.read_bytes()).hexdigest()
        settings["approvals"]["paid_authorization"].update(confirmed=True, source=str(paid_card_path),
            sha256=current_card_hash)
        if activation_fault == "v19_missing_prior":
            settings["approvals"].pop("prior_paid_authorization")
        elif activation_fault == "v19_missing_prior_file":
            settings["approvals"]["prior_paid_authorization"]["source"] = str(
                auth_root / "missing-SYNTHETIC-prior-v18-card.json")
        elif activation_fault == "v19_wrong_prior_hash":
            settings["approvals"]["prior_paid_authorization"]["sha256"] = "0" * 64
        elif activation_fault == "v19_missing_current":
            settings["approvals"].pop("paid_authorization")
        elif activation_fault == "v19_missing_current_file":
            settings["approvals"]["paid_authorization"]["source"] = str(
                auth_root / "missing-SYNTHETIC-current-v19-card.json")
        elif activation_fault == "v19_missing_current_hash":
            settings["approvals"]["paid_authorization"].pop("sha256")
        elif activation_fault == "v19_wrong_current_hash":
            settings["approvals"]["paid_authorization"]["sha256"] = "0" * 64
        settings_path = tmp_path / "operator-settings.yaml"; settings_path.write_text("synthetic offline fixture\n")
        dispatched = []
        driver = CampaignDriver(settings_loader=lambda _path: settings, clock=Clock(),
            dispatch=lambda activated: dispatched.append(activated["stage_id"]) or
                {"supervisor": "synthetic-no-call"})
        pending_fixture_bytes = {}
        financial_preflight_calls = []
        if activation_fault in v19_cases:
            validate_finances = driver._validate_activated_stage_finances

            def count_v19_preflight(*args, **kwargs):
                financial_preflight_calls.append(True)
                return validate_finances(*args, **kwargs)

            driver._validate_activated_stage_finances = count_v19_preflight
        if activation_fault == "expired_auxiliary_card":
            changed = json.loads(card_path.read_text())
            changed["not_after_utc"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
            card_path.write_text(json.dumps(changed, sort_keys=True) + "\n")
        elif activation_fault == "future_auxiliary_card":
            changed = json.loads(card_path.read_text())
            changed["not_before_utc"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            card_path.write_text(json.dumps(changed, sort_keys=True) + "\n")
        elif activation_fault == "ordinary_pending_evidence":
            ordinary_path = Path(next(value for key, value in stage["approval_refs"].items()
                if key != "azure_shared_cleanup"))
            ordinary_path.parent.mkdir(parents=True, exist_ok=True)
            ordinary_path.write_text("SYNTHETIC PENDING ORDINARY EVIDENCE\n")
            pending_fixture_bytes[str(ordinary_path)] = ordinary_path.read_bytes()
        elif activation_fault == "other_stage_pending_evidence":
            foreign_card_path = Path(calibration_stage["approval_refs"]["azure_shared_cleanup"])
            foreign_card_path.write_text("SYNTHETIC PENDING CALIBRATION EVIDENCE\n")
            pending_fixture_bytes[str(foreign_card_path)] = foreign_card_path.read_bytes()
        elif activation_fault == "financial_callback_source_mutation":
            validate_finances = driver._validate_activated_stage_finances
            validated = {"called": False}

            def validate_then_mutate(*args, **kwargs):
                result = validate_finances(*args, **kwargs)
                validated["called"] = True
                decision.write_bytes(decision.read_bytes() + b"synthetic callback mutation\n")
                return result

            driver._validate_activated_stage_finances = validate_then_mutate

        if activation_fault in v19_cases and activation_fault != "v19_release_success":
            with pytest.raises((ValueError, PermissionError)):
                driver.activate_frozen_draft(batch_draft_path, stage_id=stage["stage_id"],
                    settings_path=settings_path, execute=True, root=repository_root)
            assert financial_preflight_calls == []
            assert dispatched == []
            assert all(not Path(value).exists() for key, value in stage["approval_refs"].items()
                if key != "azure_shared_cleanup")
            assert not (Path(settings["state_root"]) / stage["stage_id"] / "activated-stage.json").exists()
            consumed_path = batch_draft_path.with_suffix(
                batch_draft_path.suffix + f".{stage['stage_id']}.consumed.json")
            assert not consumed_path.exists()
            return

        if activation_fault not in {"none", "v19_release_success"}:
            if activation_fault in {"expired_auxiliary_card", "future_auxiliary_card"}:
                with pytest.raises(PermissionError, match="validity window"):
                    driver.activate_frozen_draft(batch_draft_path, stage_id=stage["stage_id"],
                        settings_path=settings_path, execute=True, root=repository_root)
            elif activation_fault in {"ordinary_pending_evidence", "other_stage_pending_evidence"}:
                with pytest.raises(ValueError, match="approval evidence appeared before activation"):
                    driver.activate_frozen_draft(batch_draft_path, stage_id=stage["stage_id"],
                        settings_path=settings_path, execute=True, root=repository_root)
            else:
                with pytest.raises((ValueError, PermissionError),
                                   match="decision source is missing or changed"):
                    driver.activate_frozen_draft(batch_draft_path, stage_id=stage["stage_id"],
                        settings_path=settings_path, execute=True, root=repository_root)
                assert validated["called"]
            for key, value in stage["approval_refs"].items():
                if key == "azure_shared_cleanup":
                    continue
                ordinary_path = Path(value)
                expected_bytes = pending_fixture_bytes.get(str(ordinary_path))
                assert ordinary_path.exists() == (expected_bytes is not None)
                if expected_bytes is not None:
                    assert ordinary_path.read_bytes() == expected_bytes
            for pending_path, expected_bytes in pending_fixture_bytes.items():
                assert Path(pending_path).read_bytes() == expected_bytes
            assert not (Path(settings["state_root"]) / stage["stage_id"] / "activated-stage.json").exists()
            consumed_path = batch_draft_path.with_suffix(
                batch_draft_path.suffix + f".{stage['stage_id']}.consumed.json")
            assert not consumed_path.exists()
            if activation_fault == "financial_callback_source_mutation":
                decision.write_text("SYNTHETIC OFFLINE TEST ONLY: no Azure cleanup authority\n")
            return

        result = driver.activate_frozen_draft(batch_draft_path, stage_id=stage["stage_id"],
            settings_path=settings_path, execute=True, root=repository_root)
        assert result["status"] == "dispatched"
        if activation_fault == "v19_release_success":
            assert financial_preflight_calls == [True]
            assert dispatched == [stage["stage_id"]]
        consumed = batch_draft_path.with_suffix(batch_draft_path.suffix + f".{stage['stage_id']}.consumed.json")
        assert json.loads(consumed.read_text())["status"] == "CONSUMED"
        with pytest.raises(ValueError, match="already activated or dispatched"):
            driver.activate_frozen_draft(batch_draft_path, stage_id=stage["stage_id"],
                settings_path=settings_path, execute=True, root=repository_root)

        # Explicitly terminalize only this pytest-temp journal so the fixture
        # can probe CAL activation sequencing. The synthetic dispatch above
        # performed no provider calls and produced no normal-run evidence.
        journal_path = Path(result["journal"])
        journal = json.loads(journal_path.read_text())
        fixture_terminal_at = datetime.now(timezone.utc).isoformat()
        for entry_id, record in journal["entries"].items():
            record.update(state="complete", finished_at=fixture_terminal_at,
                result={"fixture_scope": "SYNTHETIC_TEST_ONLY_NO_PROVIDER_CALLS",
                    "provider_acceptance": False, "valid_normals": 0})
        journal["updated_at"] = fixture_terminal_at
        journal_path.write_text(json.dumps(journal, sort_keys=True) + "\n")

        calibration_scope_ref = calibration_stage["azure_auxiliary_cleanup_scope"]
        calibration_scope_path = Path(calibration_scope_ref["path"])
        calibration_scope = json.loads(calibration_scope_path.read_text())
        calibration_decision = tmp_path / "synthetic-calibration-cleanup-decision.txt"
        calibration_decision.write_text("SYNTHETIC OFFLINE TEST ONLY: no Azure cleanup authority\n")
        calibration_card_path = Path(calibration_stage["approval_refs"]["azure_shared_cleanup"])
        calibration_card = {**card, "profile": calibration_scope["profile"],
            "cohort_id": calibration_scope["cohort_id"], "subscription_id": calibration_scope["subscription_id"],
            "region": calibration_scope["region"], "resource_group_id": calibration_scope["resource_group_id"],
            "watcher_id": calibration_scope["watcher_id"],
            "cohort_manifest_path": str(calibration_scope_path),
            "cohort_manifest_sha256": calibration_scope_ref["sha256"], "owners": calibration_scope["owners"],
            "source_path": str(calibration_scope_path), "source_sha256": calibration_scope_ref["sha256"],
            "decision_source_path": str(calibration_decision),
            "decision_source_sha256": hashlib.sha256(calibration_decision.read_bytes()).hexdigest()}
        calibration_card_path.write_text(json.dumps(calibration_card, sort_keys=True) + "\n")
        calibration_result = driver.activate_frozen_draft(batch_draft_path,
            stage_id=calibration_stage["stage_id"], settings_path=settings_path,
            execute=True, root=repository_root)
        assert calibration_result["status"] == "dispatched"
        calibration_consumed = batch_draft_path.with_suffix(
            batch_draft_path.suffix + f".{calibration_stage['stage_id']}.consumed.json")
        assert json.loads(calibration_consumed.read_text())["status"] == "CONSUMED"
        activated = {"status": "READY_FOR_ADMISSION"}
    assert not Path(stage["ledger_path"]).exists()
    for entry in stage["entries"]:
        strict_runtime, _parent, _children, paid_request, plan = load_entry(stage, entry, repository_root)
        assert strict_runtime["azure_auxiliary_cleanup"]["authorization"]["card_path"] == str(card_path)
        assert (plan.financial_binding, financial_binding(plan, paid_request),
            paid_request.model_dump(mode="json")) == pre_card_bindings[entry["entry_id"]]
        assert Path(entry["runtime_config_path"]).read_bytes() == runtime_bytes_by_entry[entry["entry_id"]]

    runtime_path = Path(stage["entries"][0]["runtime_config_path"])
    original_runtime = runtime_path.read_bytes()
    original_card = card_path.read_bytes()
    original_scope = scope_path.read_bytes()
    member = scope["members"][0]
    snapshot_path = Path(member["parent_manifest_path"])
    original_snapshot = snapshot_path.read_bytes()
    parent = json.loads(Path(stage["entries"][0]["parent_manifest_path"]).read_text())
    child_ref = next(row for row in parent["child_runs"] if row["provider"] == "azure")
    child_path = Path(child_ref["manifest_path"])
    if not child_path.is_absolute():
        child_path = repository_root / child_path
    original_child = child_path.read_bytes()

    def reject_runtime_source():
        with pytest.raises((ValueError, PermissionError)):
            load_runtime_config(runtime_path, allow_missing_approval_evidence=True)

    runtime_path.write_bytes(original_runtime + b" ")
    reject_runtime_source()
    runtime_path.write_bytes(original_runtime)
    snapshot_path.write_bytes(original_snapshot + b" ")
    reject_runtime_source()
    snapshot_path.write_bytes(original_snapshot)
    scope_path.write_bytes(original_scope + b" ")
    reject_runtime_source()
    scope_path.write_bytes(original_scope)
    pending_card = json.loads(original_card)
    pending_card["approval_status"] = "pending"
    card_path.write_text(json.dumps(pending_card, sort_keys=True) + "\n")
    with pytest.raises((ValueError, PermissionError)):
        load_runtime_config(runtime_path)
    card_path.write_bytes(original_card)
    child = json.loads(original_child)
    child["config_provenance"]["sha256"] = "0" * 64
    child_path.write_text(json.dumps(child, sort_keys=True) + "\n")
    reject_runtime_source()
    child_path.write_bytes(original_child)
    card_path.unlink()
    with pytest.raises((ValueError, PermissionError)):
        load_runtime_config(runtime_path)
    card_path.write_bytes(original_card)


def test_over_250_cost_payload_is_pending_only_in_explicit_draft(repository_root, tmp_path, monkeypatch):
    from cloud_network_benchmark.campaign_inputs import (
        _EUR_RESERVE_RELEASE_REQUEST, _cost_payload,
    )

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    settings["pricing"]["funding"].update(primary="189.10562207733502645502645501",
        uncertainty="51.11454259936507936507936508", tax="11.16189295488931216931216931",
        replacements="0", total_limit="300", working_limit="250", protected_buffer="50")
    settings["pricing"]["pending_eur_reserve_release"] = dict(_EUR_RESERVE_RELEASE_REQUEST)
    payload = _cost_payload(settings, repository_root, stage="acceptance", draft=True)
    assert payload["funding"]["primary"] == "189.10562207733502645502645501"
    assert payload["normalization"]["reserve_release"] == _EUR_RESERVE_RELEASE_REQUEST
    with pytest.raises(ValueError, match="exact declared source sha256"):
        _cost_payload(settings, repository_root, stage="acceptance", draft=False)

    settings["pricing"].pop("pending_eur_reserve_release")
    with pytest.raises(ValueError, match="without an explicit EUR 14"):
        _cost_payload(settings, repository_root, stage="acceptance", draft=True)


def test_v19_cost_payload_keeps_legacy_usd_split_and_records_exact_pending_eur_metadata(
        repository_root, tmp_path, monkeypatch):
    from cloud_network_benchmark.campaign_inputs import _cost_payload

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    funding = settings["pricing"]["funding"]
    funding.update(primary="200.73562207733502645502645501",
        uncertainty="54.60454259936507936507936508", tax="11.16189295488931216931216931",
        replacements="0", total_limit="300", working_limit="250", protected_buffer="50")
    request = {"status": "pending", "currency": "EUR", "prior_release_eur": "14",
        "additional_release_eur": "15", "cumulative_release_eur": "29"}
    settings["pricing"]["pending_eur_reserve_release"] = request

    payload = _cost_payload(settings, repository_root, stage="acceptance", draft=True)

    assert payload["normalization"]["reserve_release"] == request
    assert payload["funding"]["total_limit"] == "300"
    assert payload["funding"]["working_limit"] == "250"
    assert payload["funding"]["protected_buffer"] == "50"
    assert payload["funding"]["primary"] == funding["primary"]


def test_unsigned_v19_prepare_stage_preserves_pending_release_as_draft_only(
        repository_root, tmp_path, monkeypatch, request):
    from cloud_network_benchmark.campaign_inputs import prepare_stage

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    settings["pricing"]["funding"].update(primary="200.73562207733502645502645501",
        uncertainty="54.60454259936507936507936508", tax="11.16189295488931216931216931",
        replacements="0", total_limit="300", working_limit="250", protected_buffer="50")
    pending = {"status": "pending", "currency": "EUR", "prior_release_eur": "14",
        "additional_release_eur": "15", "cumulative_release_eur": "29"}
    settings["pricing"]["pending_eur_reserve_release"] = pending

    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    register_generated_cleanup(stage, request)

    cost_payload = json.loads(Path(stage["entries"][0]["cost_inputs_path"]).read_text())
    assert cost_payload["normalization"]["reserve_release"] == pending
    assert cost_payload["funding"]["working_limit"] == "250"
    assert cost_payload["funding"]["protected_buffer"] == "50"
