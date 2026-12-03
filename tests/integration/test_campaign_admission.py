"""Positive real generation/runtime/admission wiring with explicit synthetic inputs.

All sources below are test-only local files. No provider command runs and these
review declarations cannot be delivered as empirical acceptance evidence.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections import Counter
from decimal import Decimal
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
    def __init__(self, now=None):
        self.now = now or datetime.now(timezone.utc).replace(microsecond=0)

    def utc_now(self):
        return self.now

    def monotonic(self):
        return 100.0


def operator_settings(tmp_path, root, monkeypatch, *, clock_now=None):
    import cloud_network_benchmark.campaign_inputs as inputs
    settings_now = clock_now or datetime.now(timezone.utc)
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
            "valid_through_utc": (settings_now + timedelta(days=40)).isoformat()},
        "providers": {
            "aws": {**keys, "account_id": "123456789012", "ami_ids": {"eu-central-1": "ami-0123456789abcdef0"}, "public_key_path": str(key)},
            "azure": {**keys, "subscription_id": "11111111-1111-1111-1111-111111111111",
                "tenant_id": "22222222-2222-2222-2222-222222222222", "selected_image": "Canonical:ubuntu-24_04-lts:server:24.04.202610010",
                "ssh_public_key_path": str(key), "poll_seconds": 1, "command_timeout_seconds": 30},
            "gcp": {**keys, "project_id": "offline-project", "images": {region: "projects/ubuntu-os-cloud/global/images/ubuntu-2404-lts-amd64-v20261001" for region in ("europe-west3", "europe-west2", "europe-north1")}, "public_key_path": str(key)}},
        "approvals": {name: {"confirmed": True, "source": str(source)} for name in
            ("f10_offline", "paid_authorization", "quota_review", "paid_acceptance", "common_n", "study_window", "calibration_authorized")},
        "pricing": {"reviewed": True, "id": "offline-generated-test-prices", "source": str(source),
            "checked_on": settings_now.date().isoformat(),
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
    tomorrow = (settings_now + timedelta(days=1)).date().isoformat()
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


def load_entry(stage, entry, root, *, allow_missing_approval_evidence=False):
    runtime = load_runtime_config(Path(entry["runtime_config_path"]),
        allow_missing_approval_evidence=allow_missing_approval_evidence)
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



@pytest.mark.parametrize(("timing_case", "lifetime_profile", "tamper_gcp_plan"), [
    ("enough_after_reserve", None, False),
    ("insufficient_before_first_request", None, False),
    ("enough_after_reserve", "diagnostic_day_26h_v1", False),
    ("insufficient_before_first_request", "diagnostic_day_26h_v1", False),
    ("enough_after_reserve", "diagnostic_day_27h_v1", False),
    ("enough_after_reserve", "diagnostic_day_26h_v1", True),
], ids=["legacy-enough", "legacy-insufficient", "opt-in-enough",
    "opt-in-insufficient", "opt-in-27h-checkpointed", "opt-in-gcp-plan-tamper"])
def test_driver_freezes_one_production_day_without_regenerating_its_identity(repository_root, tmp_path,
        monkeypatch, request, frozen_clock, deterministic_token, fake_git_commits, timing_case,
        lifetime_profile, tamper_gcp_plan):
    from cloud_network_benchmark.campaign import CampaignDriver
    from cloud_network_benchmark.campaign_draft import load_and_verify_draft
    from cloud_network_benchmark.validation_profiles import DAY_26H_PROFILE, DAY_27H_PROFILE, PROFILE_SPECS
    selected_day_profile = lifetime_profile

    import cloud_network_benchmark.campaign_inputs as inputs
    reviewed_common_n = inputs._common_n
    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    if lifetime_profile:
        from tests.unit.test_build_bundle import make_bundle
        synthetic_bundle_root = tmp_path / "synthetic-prebuilt-bundle"
        synthetic_bundle_root.mkdir()
        _bundle_sources, synthetic_bundle_path, synthetic_bundle = make_bundle(synthetic_bundle_root)
        settings["prebuilt_bundle"] = {"path": str(synthetic_bundle_path),
            "sha256": synthetic_bundle["sha256"]}
        results_root = repository_root / "results"
        settings["results_root"] = str(results_root)
        # The DAY full-path fixture reuses a syntactically valid offline public
        # key from the existing provider factory fixtures.
        Path(settings["providers"]["azure"]["ssh_public_key_path"]).write_text(
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIE9F4huSqss0wx3n6f5+WJiEpePM3oXTbuOzBLRR5NCc offline-test-only\n",
            encoding="utf-8")
        from tests.support.reduced_archive_protocol import synthetic_archive_sink_settings
        archive_fixture_root = Path("/tmp") / f"cnb-day-archive-{tmp_path.name}"
        archive_settings = synthetic_archive_sink_settings(archive_fixture_root)
        request.addfinalizer(lambda: shutil.rmtree(archive_fixture_root, ignore_errors=True))
        restore_path = archive_fixture_root / "restore"
        restore_path.mkdir()
        archive_settings["restore_path"] = str(restore_path)
        quota_path = Path(archive_settings["controller_quota_evidence_path"])
        quota_bytes = 512_000_000
        quota_path.write_text(json.dumps({"measured_free_bytes": quota_bytes}, sort_keys=True) + "\n",
            encoding="utf-8")
        archive_settings["controller_quota_free_bytes"] = quota_bytes
        archive_settings["controller_quota_evidence_sha256"] = hashlib.sha256(quota_path.read_bytes()).hexdigest()
        settings["archive_sink"] = archive_settings
        review_fields = settings["approvals"]["size_export_review"]["fields"]
        review_fields.update({
            "measured_run_raw_bytes": 100_000,
            "measured_run_seconds": 180,
            "expected_raw_bytes": 200_000_000,
            "expected_archive_bytes": 3_000_000,
            "expected_archive_part_count": 3,
            "max_guest_raw_bytes": 80_000_000,
            "measured_guest_free_bytes": 110_000_000,
            "guest_headroom_bytes": 10_000_000,
            "destination_headroom_bytes": 1_000_000,
            "archive_manifest_sha256": "a" * 64,
            "archive_checksum_verified": True,
            "expected_concurrent_archive_part_count": 3,
            "maximum_archive_part_bytes": 1_000_000,
            "capsule_state_manifest_bytes": archive_settings["maximum_capsule_bytes"],
            "controller_reserve_bytes": 1_000_000,
            "maximum_guest_archive_bytes": 2_000_000,
            "controller_quota_free_bytes": archive_settings["controller_quota_free_bytes"],
            "controller_quota_evidence_path": archive_settings["controller_quota_evidence_path"],
            "controller_quota_evidence_sha256": archive_settings["controller_quota_evidence_sha256"],
        })
        settings["minimum_free_bytes"] = 300_000_000
    monkeypatch.setattr(inputs, "_common_n", reviewed_common_n)
    recommendation = tmp_path / "synthetic-local-common-n-recommendation.json"
    recommendation.write_text(json.dumps({"status": "recommended",
        "common_n": {"value": 4}, "source_campaign_id": {"value": "synthetic-cal-campaign"},
        "source_sha256": {"value": "a" * 64}, "plateau_found": {"value": True},
        "source_run_ids": ["synthetic-cal-aws", "synthetic-cal-azure", "synthetic-cal-gcp"]}))
    settings["common_n_recommendation"] = str(recommendation)
    settings["stage_inputs"]["day"] = {"start_utc": (datetime.now(timezone.utc)
        + timedelta(minutes=60 if lifetime_profile else 10)).replace(microsecond=0).isoformat()}
    if lifetime_profile:
        settings["stage_inputs"]["day"]["workflow_profile"] = lifetime_profile
        if lifetime_profile == DAY_27H_PROFILE:
            review_fields = settings["approvals"]["size_export_review"]["fields"]
            review_fields.pop("measured_guest_free_bytes", None)
            review_fields.update({"max_guest_raw_bytes": 8 * 1024**3,
                "guest_headroom_bytes": 4 * 1024**3,
                "maximum_guest_archive_bytes": 4 * 1024**3,
                "maximum_archive_part_bytes": 64 * 1024**2,
                "guest_free_evidence_status": "deferred_until_guest_boot",
                "minimum_guest_free_bytes": 17_381_195_776})
        if lifetime_profile == DAY_27H_PROFILE:
            settings["pricing"]["funding"] = {
                "primary": "51.39238131943406957333333333",
                "replacements": "0", "tax": "0",
                "uncertainty": "15.417714395830220872"}
            primary_by_provider = {
                "aws": "17.13081186814468985777777778",
                "azure": "17.13081186814468985777777778",
                "gcp": "17.13075758314468985777777777"}
            uncertainty_per_provider = "5.139238131943406957333333333"
            for provider, primary_amount in primary_by_provider.items():
                components = settings["pricing"]["components"]["day"][provider]
                components["compute"].update(amount_usd=str(
                    Decimal(primary_amount) - Decimal("0.04")), funding_bucket="primary")
                components["uncertainty"].update(amount_usd=uncertainty_per_provider,
                    funding_bucket="uncertainty")
                components["tax"].update(amount_usd="0", funding_bucket="tax")
            settings["stage_inputs"]["day"]["day_checkpoint"] = {
                "cadence_seconds": 900, "maximum_checkpoint_bytes": 134217728,
                "maximum_source_bytes": 2147483648, "maximum_transfer_seconds": 90,
                "maximum_io_bytes_per_second": 10000000, "maximum_attempts": 110}
            settings["stage_inputs"]["day"]["azure_auxiliary_cleanup"] = True
            settings["providers"]["azure"]["subscription_id"] = "188a5848-76fb-4d57-8f2a-32c09284d486"
        settings["stage_inputs"]["day"]["start_utc"] = (
            datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=45)).isoformat()
        settings["providers"]["aws"]["ami_ids"]["eu-north-1"] = "ami-0123456789abcdef0"
        for transfer in settings["pricing"]["result_transfer"]["day"].values():
            transfer["payload_limit_bytes"] = 2_000_000
        day_now = datetime.now(timezone.utc).replace(microsecond=0)
        day_start_window = day_now - timedelta(minutes=1)
        day_end_window = day_now + timedelta(hours=8)
        day_window = {"not_before_utc": day_start_window.isoformat(),
            "not_after_utc": day_end_window.isoformat()}
        settings["stage_inputs"]["day"]["execution_window_utc"] = day_window
        settings["stage_inputs"]["day"]["dispatch_window_utc"] = dict(day_window)
        settings["pricing"]["workflow_profiles"] = [lifetime_profile]
    else:
        settings["stage_inputs"]["day"]["allowance"] = {
            "registration_seconds": 10, "provision_seconds": 60, "readiness_seconds": 10,
            "stabilization_seconds": 60, "measurement_seconds": 86409,
            "measurement_shutdown_seconds": 1, "retrieval_seconds": 20, "cleanup_seconds": 20,
            "source_id": "synthetic-offline-fixture",
            "provider_leads_seconds": {"aws": 360, "azure": 60, "gcp": 30}}
    day_finance_book = day_finance_card = day_finance_baseline = None
    day_finance_root = tmp_path / "synthetic-day-finance"
    if lifetime_profile:
        from tests.financial_helpers import synthetic_finances, rewrite_card
        import cloud_network_benchmark.financial_controls as fc
        day_finance_root.mkdir()
        day_finance_book, _base_plans, day_finance_card, _base_card_path = synthetic_finances(
            day_finance_root, count=1, paid=True, scope_id=settings["ledger"]["scope_id"])
        prior_external_eur = Decimal("0.06")
        prior_external = json.loads(Path(day_finance_card["external_liabilities"]["path"]).read_text())
        prior_external.update(gross_eur=str(prior_external_eur),
            personal_cash_eur=str(prior_external_eur))
        Path(day_finance_card["external_liabilities"]["path"]).write_text(
            json.dumps(prior_external, sort_keys=True) + "\n")
        day_finance_card["external_liabilities"]["sha256"] = hashlib.sha256(
            Path(day_finance_card["external_liabilities"]["path"]).read_bytes()).hexdigest()
        day_finance_card["other_gross_eur"] = str(prior_external_eur)
        day_finance_card["other_personal_cash_eur"] = str(prior_external_eur)
        _base_plans = rewrite_card(_base_plans, _base_card_path, day_finance_card)
        prior_request, prior_plan = _base_plans[0]
        prior_decision = day_finance_book.reserve(prior_request, plan=prior_plan)
        assert prior_decision.status == "reserved"
        prior_reservation_id = prior_decision.evidence.reservation_id.value
        prior_state = day_finance_book.inspect()
        prior_record = prior_state["reservations"][prior_reservation_id]
        prior_record["cleanup_open"] = False
        prior_record["lifecycle_terminal"] = True
        prior_record["provider_cleanup"] = {provider: True for provider in
            prior_record["plan"]["providers"]}
        prior_state["cleanup_open"].remove(prior_reservation_id)
        day_finance_book._write(prior_state)
        day_finance_book.utc_now = lambda: datetime.now(timezone.utc).replace(microsecond=0)
        settings["ledger"]["path"] = str(day_finance_book.path)
        # Preserve an actual closed prior reservation with unknown final bills.
        # Free primary and uncertainty funding are insufficient, so reconcile may
        # add only the positive bucket shortfall for this generated DAY case.
        baseline_state = day_finance_book.inspect()
        # Synthetic closed history mirrors a current cumulative commitment above
        # the legacy USD split while preserving the original record and unknown
        # final provider bills. It is a nonauthorizing fixture only.
        baseline_state["reservations"][prior_reservation_id]["incurred_usd"] = (
            "780.56926213312")
        prior_record_sha = hashlib.sha256(json.dumps(
            baseline_state["reservations"][prior_reservation_id], sort_keys=True,
            separators=(",", ":")).encode()).hexdigest()
        assert any(not row["final"] and row["actual_usd"] is None
            for row in baseline_state["reservations"][prior_reservation_id]["provider_billing"].values())
        baseline_state["funding_remaining"]["primary"] = "0.001"
        baseline_state["funding_remaining"]["uncertainty"] = "0"
        baseline_state["funding_remaining"]["tax"] = "0"
        day_finance_book._write(baseline_state)
        baseline_state = day_finance_book.inspect()
        day_finance_baseline = {"revision": baseline_state["revision"],
            "sha256": hashlib.sha256(day_finance_book.path.read_bytes()).hexdigest()}
        history_path = day_finance_root / "SYNTHETIC-DAY-frozen-history.json"
        history_payload = fc.frozen_shared_history_payload(baseline_state)
        history_path.write_text(json.dumps(history_payload, sort_keys=True) + "\n")
        history_ref = {"path": str(history_path),
            "sha256": hashlib.sha256(history_path.read_bytes()).hexdigest()}
        directive_text = "SYNTHETIC NONAUTHORIZING direct DAY instruction fixture"
        directive_path = day_finance_root / "SYNTHETIC-DAY-human-carrier.json"
        directive_path.write_text(json.dumps({"source_message": {
            "role": "user", "text": directive_text}}, sort_keys=True) + "\n")
        directive_sha = hashlib.sha256(directive_path.read_bytes()).hexdigest()
        monkeypatch.setattr(fc, "_DAY_DIRECTIVE_SOURCE_SHA256", directive_sha)
        monkeypatch.setattr(fc, "_DAY_DIRECTIVE_SOURCE_PATH", str(directive_path))
        monkeypatch.setattr(fc, "_DAY_DIRECTIVE_TEXT_SHA256",
            hashlib.sha256(directive_text.encode("utf-8")).hexdigest())
        o9_path = day_finance_root / "SYNTHETIC-O9-budget.json"
        o16_path = day_finance_root / "SYNTHETIC-O16-ceiling.json"
        o9_path.write_text("{}\n")
        o16_path.write_text("{}\n")
        o9_ref = {"path": str(o9_path), "sha256": hashlib.sha256(o9_path.read_bytes()).hexdigest()}
        o16_ref = {"path": str(o16_path), "sha256": hashlib.sha256(o16_path.read_bytes()).hexdigest()}
        monkeypatch.setattr(fc, "validate_o9_budget_amendment_source", lambda ref: ref)
        monkeypatch.setattr(fc, "validate_o16_ceiling_amendment_source",
            lambda ref, *, prior_budget_amendment: ref)
        o32_path = day_finance_root / "SYNTHETIC-O32-ceiling.json"
        o32_payload = {"schema_version": 1,
            "kind": "genuine-human-O32-total1000-next-working-funding-amendment",
            "evidence_id": "user-question-reply-call_86413c458e713d5e3958b41c14f6e05e-0",
            "exact_answer": "Unbound private total ceiling approval",
            "prior_whole_thesis_ceiling_eur": "700", "whole_thesis_ceiling_eur": "1000",
            "prior_cumulative_cash_ceiling_eur": "700", "cumulative_cash_ceiling_eur": "1000",
            "chair_allowance_eur": "300", "maximum_personal_exposure_above_chair_allowance_eur": "700",
            "reimbursement_beyond_chair_allowance_assumed": False, "parent_cap_eur": "8",
            "stage_cap_eur": "16", "new_reserve_release_eur": "0",
            "new_reserve_release_applied": False, "normal_S1_S3_continuation_scope_unchanged": True,
            "pilots_or_deliberate_cloud_failure_tests_authorized": False, "DAY_or_WEEK_authority": False,
            "dispatch_by_this_record": False, "ledger_or_funding_mutation_by_this_record": False,
            "old_v2_funding_restoration_not_reusable_again": True,
            "fixed_family": fc._O2_FIXED_FAMILY_BATCH_ID,
            "prior_ceiling_amendment": {"path": fc._O16_CEILING_AMENDMENT_PATH,
                "sha256": fc._O16_CEILING_AMENDMENT_SHA256},
            "prior_continuation_source_sha256": fc._O3_CONTINUATION_SHA256,
            "prior_retry_cap_removal_source_sha256": fc._O4_RETRY_CAP_REMOVAL_SHA256,
            "current_closed_ledger": {"revision": 1007,
                "sha256": "4eaf460e2311c2b0fbda4e41ff284a9684783b5c888616c5dc405ca8254b7336"},
            "next_identical_pair_working_funding_max_usd": {"primary": "11.6266",
                "uncertainty": "3.4790", "tax": "0", "replacements": "0", "total": "15.1056"},
            "conditional_single_CAL": {"case_max_eur": "9.44",
                "existing_prerequisites_scope_funding_limits_and_no_paid_retry_unchanged": True,
                "latest_start_berlin": "2026-11-29T06:30:00+01:00",
                "prior_question_call_id": "call_387b4e028e45ba23717faff03df3c68e",
                "whole_and_cumulative_cash_ceiling_eur": "1000"},
            "source_message": {"role": "user", "line": 103968,
                "raw_line_sha256": "2c426d04c8714948b6b4547dbc82b421ddae97fdbeb205a7849c836e0960f36b"},
            "raw_ledger_sha256_unchanged": "ae5875a6830a0007707eb50323622513e37052d0d44c72c0aeac65a8e746074e",
            "change_is_ceiling_only": True, "dispatch_authorized_by_this_record_alone": False,
            "funding_applied": False, "reserve_released": False, "provider_calls": 0}
        o32_path.write_text(json.dumps(o32_payload, sort_keys=True) + "\n")
        o32_sha = hashlib.sha256(o32_path.read_bytes()).hexdigest()
        monkeypatch.setattr(fc, "_O32_TOTAL_CEILING_AMENDMENT_SHA256", o32_sha)
        monkeypatch.setattr(fc, "_O32_TOTAL_CEILING_AMENDMENT_PATH", str(o32_path))
        numeric_agreement_ref = None
        if lifetime_profile == DAY_27H_PROFILE:
            import cloud_network_benchmark.financial_controls as fc
            agreement_path = day_finance_root / "SYNTHETIC-DAY-numeric-agreement-reference.json"
            agreement = dict(fc._DAY_NUMERIC_AGREEMENT_REFERENCE_FIELDS)
            agreement.update(source_thread_id="synthetic-thread", source_message_id="synthetic-message",
                raw_message_id="synthetic-raw-message", approved_at_utc="2026-11-30T14:00:00Z",
                source_capture_sha256="a" * 64, source_user_text_sha256="b" * 64,
                capture_path_on_local_controller="/synthetic/controller/approval-reference.json")
            agreement["derived_terms_not_literal_quotation"] = dict(
                fc._DAY_NUMERIC_AGREEMENT_REFERENCE_FIELDS["derived_terms_not_literal_quotation"])
            agreement_path.write_text(json.dumps(agreement, sort_keys=True) + "\n")
            numeric_agreement_ref = {"path": str(agreement_path),
                "sha256": hashlib.sha256(agreement_path.read_bytes()).hexdigest()}
            monkeypatch.setattr(fc, "_DAY_NUMERIC_AGREEMENT_REFERENCE_PATH", str(agreement_path))
            monkeypatch.setattr(fc, "_DAY_NUMERIC_AGREEMENT_REFERENCE_SHA256",
                numeric_agreement_ref["sha256"])
            monkeypatch.setattr(fc, "_DAY_NUMERIC_AGREEMENT_REFERENCE_FIELDS", agreement)
        settings["pricing"]["day_financial_sources"] = {
            "directive": {"path": str(directive_path), "sha256": directive_sha},
            "o9_budget": o9_ref, "o16_ceiling": o16_ref,
            "o32_ceiling": {"path": str(o32_path), "sha256": o32_sha},
            "shared_history": history_ref,
            **({"numeric_agreement": numeric_agreement_ref} if numeric_agreement_ref else {})}
        if lifetime_profile == DAY_27H_PROFILE:
            from cloud_network_benchmark.campaign_inputs import _validate_funding_budget
            cumulative_funding = {
                "primary": Decimal("592.6870021369318907693121974"),
                "tax": Decimal("11.16189295488931216931216931"),
                "uncertainty": Decimal("176.6997479773081386593651069"),
                "replacements": Decimal("0"), "optional": Decimal("0"),
                "total_limit": Decimal("300"), "working_limit": Decimal("250"),
                "protected_buffer": Decimal("50")}
            policy_now = datetime(2026, 11, 30, 15, tzinfo=timezone.utc)
            day_release, day_proposal = inputs._reserve_release_policy(
                settings, "day", draft=True, now=policy_now)
            assert day_release is None
            assert day_proposal["kind"] == "non-authorizing-day-financial-proposal"
            assert day_proposal["shared_history"]["sha256"] == history_ref["sha256"]
            assert prior_reservation_id not in baseline_state["cleanup_open"]
            assert any(not row["final"] and row["actual_usd"] is None
                for row in baseline_state["reservations"][prior_reservation_id]["provider_billing"].values())
            _validate_funding_budget(cumulative_funding, None, day_proposal,
                draft=True, now=policy_now)
            import copy
            high_settings = copy.deepcopy(settings)
            high_settings["pricing"]["funding"].update({
                "primary": str(cumulative_funding["primary"]),
                "tax": str(cumulative_funding["tax"]),
                "uncertainty": str(cumulative_funding["uncertainty"]),
                "replacements": "0", "optional": "0",
                "total_limit": "300", "working_limit": "250", "protected_buffer": "50"})
            high_cost = inputs._cost_payload(high_settings, repository_root, stage="day", draft=True)
            assert Decimal(high_cost["funding"]["primary"]) == cumulative_funding["primary"]
            assert Decimal(high_cost["funding"]["tax"]) == cumulative_funding["tax"]
            assert Decimal(high_cost["funding"]["uncertainty"]) == cumulative_funding["uncertainty"]
            with pytest.raises(ValueError, match=r"the unchanged \$300 USD limit"):
                _validate_funding_budget(cumulative_funding, None, None,
                    draft=True, now=policy_now)
            with pytest.raises(ValueError, match=r"the unchanged \$300 USD limit"):
                _validate_funding_budget(cumulative_funding, None, day_proposal,
                    draft=False, now=policy_now)
            altered_limits = {**cumulative_funding, "total_limit": Decimal("301")}
            with pytest.raises(ValueError, match="must preserve"):
                _validate_funding_budget(altered_limits, None, day_proposal,
                    draft=True, now=policy_now)
        settings["day_plan_authority_source"] = {
            "path": str(directive_path), "sha256": directive_sha}
    settings["approvals"]["diagnostic_day_authorized"] = settings["approvals"]["f10_offline"]
    generated_acceptance_dir = repository_root / "configs/tests/campaign-generated"
    generated_acceptance_dir.mkdir(parents=True, exist_ok=True)
    accepted_config = generated_acceptance_dir / f"f08-{tmp_path.name}-day-acceptance.yaml"
    accepted_data = yaml.safe_load((repository_root / "configs/tests/exp-903-three-provider-smoke.yaml").read_text())
    day_config_data = yaml.safe_load((repository_root / "configs/experiments/exp-001-diagnostic-day.yaml").read_text())
    accepted_data["provider_configs"] = day_config_data["provider_configs"]
    for provider in ("aws", "azure", "gcp"):
        accepted_data["provider_configs"][provider]["security"]["controller_cidr"] = {
            "value": settings["providers"][provider]["controller_cidr"]}
    accepted_data["scheduled_start"] = "2026-10-21T00:00:00Z"
    accepted_config.write_text(yaml.safe_dump(accepted_data, sort_keys=False))
    def remove_generated_acceptance_config():
        accepted_config.unlink(missing_ok=True)
        try:
            generated_acceptance_dir.rmdir()
        except OSError:
            pass
    request.addfinalizer(remove_generated_acceptance_config)
    from cloud_network_benchmark.contracts.admission import ScheduleEntry
    from cloud_network_benchmark.manifests import StaticGitProvenance, initialize_campaign, recompute_parent_manifest
    from tests.unit.test_validation import NOW as ACCEPTANCE_NOW
    schedule_row = f"f08-shared-short-study,{accepted_data['experiment_id']},{accepted_data['config_id']}"
    schedule = ScheduleEntry(schema_version=2, entry_id="f08-shared-short-study",
        config_id=accepted_data["config_id"], experiment_id=accepted_data["experiment_id"],
        scheduled_start=datetime(2026, 10, 21, tzinfo=ACCEPTANCE_NOW.tzinfo), window_label="morning",
        source_path="tests/fixtures/f08/schedule.csv", source_sha256=hashlib.sha256(b"synthetic F08 schedule fixture").hexdigest(),
        row_sha256=hashlib.sha256(schedule_row.encode()).hexdigest(),
        original_header="entry_id,experiment_id,config_id", original_row=schedule_row,
        columns=["entry_id", "experiment_id", "config_id"], priority="P0")
    initialized_acceptance = initialize_campaign(accepted_config, repository_root,
        tmp_path / "synthetic-accepted-results", frozen_clock, deterministic_token,
        StaticGitProvenance(fake_git_commits["implementation"]),
        StaticGitProvenance(fake_git_commits["design"]), schedule_entry=schedule)
    from tests.f12_support import materialize_f08_pair
    from cloud_network_benchmark.manifests import ChildRunManifest
    for provider in ("aws", "azure", "gcp"):
        provider_tmp = tmp_path / f"accepted-{provider}"
        provider_tmp.mkdir()
        native_input, native_result, _selection = materialize_f08_pair(repository_root, provider_tmp, frozen_clock, deterministic_token,
            fake_git_commits, request, mode="acceptance", provider=provider,
            config_name=accepted_config.name, shared_slot=True,
                initialized_campaign=initialized_acceptance, initialized_config_path=accepted_config,
                schedule_entry=schedule)
        result_root = Path(native_input.child_result_root)
        (result_root / "validation").mkdir(exist_ok=True)
        (result_root / "validation/input.json").write_text(native_input.model_dump_json())
        (result_root / "validation/result.json").write_text(native_result.model_dump_json())
        child_path = Path(native_input.child_manifest_path)
        child_manifest = ChildRunManifest.model_validate_json(child_path.read_bytes())
        child_path.write_text(child_manifest.model_copy(update={
            "validation_status": native_result.validation_status}).model_dump_json())
    accepted_parent_path = Path(initialized_acceptance.parent_manifest_path)
    recompute_parent_manifest(accepted_parent_path, datetime.now(timezone.utc) + timedelta(seconds=1),
        "synthetic offline native acceptance fixture completed")
    accepted_runtime_path = tmp_path / "synthetic-accepted-runtime.json"
    accepted_runtime_path.write_text(json.dumps({"initialized_campaign_manifest": str(accepted_parent_path),
        "providers": {provider: {"options": settings["providers"][provider]} for provider in ("aws", "azure", "gcp")}},
        sort_keys=True) + "\n")
    failure_checks = {}
    for entry_id, provider in (("V-A-FAIL", "aws"), ("V-Z-FAIL", "azure"), ("V-G-FAIL", "gcp")):
        attempt = f"synthetic-offline-{provider}-attempt"
        row = {"provider": provider, "attempt_id": attempt}
        for action in ("server_failure", "controller_loss", "expiry", "cleanup"):
            source = tmp_path / f"{entry_id}-{action}.txt"
            source.write_text(f"SYNTHETIC OFFLINE ONLY: {attempt}: {action}\n")
            row[action] = {"status": "passed", "source_path": str(source), "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
        failure_checks[entry_id] = row
    failure_review = tmp_path / "synthetic-failure-review.yaml"
    failure_review.write_text(yaml.safe_dump({"schema_version": 1, "checks": failure_checks}, sort_keys=True))
    acceptance_review = tmp_path / "synthetic-day-paid-acceptance.yaml"
    acceptance_review.write_text(yaml.safe_dump({"schema_version": 1,
        "accepted_campaigns": [str(accepted_parent_path)], "repository_root": str(repository_root),
        "registered_failure_review": str(failure_review), "accepted_runtime_configs": {
            str(accepted_parent_path): {"path": str(accepted_runtime_path),
                "sha256": hashlib.sha256(accepted_runtime_path.read_bytes()).hexdigest()}}}, sort_keys=True))
    settings["approvals"]["paid_acceptance"] = {"confirmed": True,
        "source": str(acceptance_review), "fields": {"requested_provider_scope": {
            provider: settings["providers"][provider] for provider in ("aws", "azure", "gcp")}}}
    if lifetime_profile:
        finance_card = day_finance_card
    else:
        finance_root = tmp_path / "synthetic-day-finance"
        finance_root.mkdir()
        _, _, finance_card, _template_finance_path = __import__("tests.financial_helpers",
            fromlist=["synthetic_finances"]).synthetic_finances(finance_root, count=1, paid=True,
                scope_id=settings["ledger"]["scope_id"])
    finance_path = tmp_path / "synthetic-day-exact-financial-authorization.json"
    final_quota_review = None
    if lifetime_profile == DAY_27H_PROFILE:
        final_quota_review = dict(settings["approvals"]["quota_review"])
        pending_quota_path = tmp_path / "not-created-day-quota-review.json"
        settings["approvals"]["quota_review"] = {"confirmed": False,
            "source": str(pending_quota_path), "fields": {}}
        settings["approvals"]["paid_authorization"] = {"confirmed": False,
            "source": str(finance_path), "fields": {}}
        assert not finance_path.exists() and not pending_quota_path.exists()
    else:
        finance_path.write_text("SYNTHETIC PLACEHOLDER ONLY; never an authorization\n", encoding="utf-8")
        settings["approvals"]["paid_authorization"] = {"confirmed": True,
            "source": str(finance_path)}
    settings_path = tmp_path / "synthetic-day-settings.yaml"
    settings_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    plan_path = tmp_path / "synthetic-day-plan.yaml"
    plan_path.write_text(yaml.safe_dump({"stage": "day", "settings": str(settings_path)}), encoding="utf-8")
    output = Path(settings["state_root"]) / "day.draft.json"
    dispatch_evidence = {}
    def fake_dispatch(activated):
        if lifetime_profile:
            from cloud_network_benchmark.calibration_plan_authority import DAY_AUTHORITY_TYPE
            authority_ref = activated.get("day_plan_authority_ref")
            assert isinstance(authority_ref, dict)
            authority_path = Path(authority_ref["path"])
            authority = json.loads(authority_path.read_text(encoding="utf-8"))
            assert authority["authority_type"] == DAY_AUTHORITY_TYPE
            assert authority["entry_id"] == "DAY"
            assert authority["workflow_profile"] == selected_day_profile
            assert authority["source_ref"] == settings["day_plan_authority_source"]
            assert authority["stage_id"] == activated["stage_id"]
            assert authority["draft_sha256"] == frozen["draft_sha256"]
            assert authority["config_sha256"] == hashlib.sha256(
                Path(activated["entries"][0]["config_path"]).read_bytes()).hexdigest()
            assert authority["runtime_sha256"] == hashlib.sha256(
                Path(activated["entries"][0]["runtime_config_path"]).read_bytes()).hexdigest()
            assert authority["schedule_sha256"] == hashlib.sha256(
                Path(activated["entries"][0]["schedule_path"]).read_bytes()).hexdigest()
            assert set(authority["providers"]) == {"aws", "azure", "gcp"}
            assert {provider: set(row["roots"]) for provider, row
                in authority["providers"].items()} == {
                    "aws": {"safety", "pair"}, "azure": {"expiry", "pair"},
                    "gcp": {"protection", "pair"}}
            assert authority_path.stat().st_mode & 0o777 == 0o600
            dispatch_evidence["authority"] = authority
        if lifetime_profile and timing_case == "enough_after_reserve":
            import subprocess
            import time as wall_time
            from tests.integration import test_f09_multi_provider_factory as lifecycle_fixture
            from tests.integration.test_reduced_operator_chain import (
                _ActualCliPopenBoundary, _install_cli_output_routers)
            from tests.support.reduced_command_router import ReducedCommandRouter
            from tests.support.reduced_plan_protocol import ReducedPlanProtocol
            from tests.unit.test_gcs_archive import FakeGCS
            from cloud_network_benchmark import gcs_archive, lifecycle_adapters, lifecycle_cli, terraform_plan
            now = (datetime.fromisoformat(activated["entries"][0]["launch_at"]).astimezone(timezone.utc)
                if lifetime_profile else datetime.now(timezone.utc).replace(microsecond=0))
            monkeypatch.setattr(lifecycle_fixture, "NOW", now)
            lifecycle_clock = lifecycle_fixture.Clock()
            real_monotonic = wall_time.monotonic
            lifecycle_clock.monotonic = lambda: real_monotonic() + lifecycle_clock._offset()
            lifecycle_fixture._bridge_gcp_monotonic(monkeypatch, lifecycle_clock)
            router = ReducedCommandRouter(remote_root=tmp_path / "day-native-guests",
                repository_root=repository_root, clock=lifecycle_clock)
            original_remote_for = router._remote_for
            private_root = Path(activated["entries"][0]["private_root"])
            def fail_aws_after_one_real_probe_chunk(provider, run_id, deployment_id):
                responder = original_remote_for(provider, run_id, deployment_id)
                if hasattr(router, "cal_bootstrap_config"):
                    responder.cal_bootstrap_config = router.cal_bootstrap_config
                if provider == "aws" and not tamper_gcp_plan:
                    responder.failed_action_ids = {"iperf3-diagnostic-day"}
                    def require_all_six_plan_gates():
                        stop_at = wall_time.monotonic() + 45
                        decisions = []
                        while wall_time.monotonic() < stop_at:
                            decisions = list((private_root / "machine-plan-decisions").glob("*/*.json"))
                            if len(decisions) == 6:
                                break
                            wall_time.sleep(0.025)
                        assert len(decisions) == 6, [
                            path.as_posix() for path in decisions]
                        rows = [json.loads(path.read_text(encoding="utf-8")) for path in decisions]
                        assert all(row["decision"]["decision_type"] == "day_machine_plan_scope_admission"
                            and row["decision"]["decision"] == "approved" for row in rows)
                    responder.before_failed_action_callback = require_all_six_plan_gates
                if lifetime_profile == DAY_27H_PROFILE:
                    from datetime import timedelta
                    from pathlib import PurePosixPath
                    import base64, re, shlex, uuid
                    from cloud_network_benchmark.contracts.execution import CommandResult
                    from cloud_network_benchmark.lifecycle_guest import GuestRequest
                    from cloud_network_benchmark.observer_publisher import GuestObserverProgress
                    from cloud_network_benchmark.day_checkpoint import reconstruct_checkpoint_chain
                    checkpoint_state = {"polls": 0, "published_before_terminal": False,
                        "progress_bytes": 0, "recovered": None, "recovered_after_source_loss": None,
                        "lost_guest_source": False}
                    responder.day_checkpoint_state = checkpoint_state
                    checkpoint_root = Path(settings["state_root"]) / activated["stage_id"] / "day-checkpoints"
                    def guest_file(role, remote_path):
                        relative = PurePosixPath(remote_path).relative_to("/var/lib/cnb/work")
                        return Path(responder.workspace_roots[role]).joinpath(*relative.parts)
                    def command_result(request, *, stdout=""):
                        if request.action_id.startswith("day-checkpoint-"):
                            (tmp_path / f"day-checkpoint-response-entered-{provider}.txt").write_text(request.action_id, encoding="utf-8")
                        stamp = lifecycle_clock.utc_now()
                        result = CommandResult(action_id=request.action_id, outcome="succeeded",
                            started_at=stamp, finished_at=stamp, duration_seconds=0,
                            exit_code=0, stdout=stdout, stderr="")
                        if request.action_id.startswith("day-checkpoint-"):
                            checkpoint_state.setdefault("responses", []).append({"action": request.action_id, "outcome": str(result.outcome), "stdout": stdout})
                            (tmp_path / f"day-checkpoint-responses-{provider}.json").write_text(json.dumps(checkpoint_state["responses"], indent=2), encoding="utf-8")
                        return result
                    def write_running_progress():
                        guest_request = GuestRequest.model_validate_json(responder.guest_request)
                        writer = GuestObserverProgress(Path(responder.native_root) / ".observer-progress.json",
                            deployment_id=responder.deployment_id, observation=guest_request.observation)
                        day_unit = next(unit for unit in guest_request.observation.measurement_units
                            if str(getattr(unit.kind, "value", unit.kind)) == "continuous_day")
                        chunk_id = "probe-chunk-000001"
                        relpath = f"measurements/day/probes/{chunk_id}.csv"
                        if not (Path(responder.native_root) / relpath).is_file():
                            raise AssertionError(f"closed DAY probe chunk is absent: {relpath}")
                        base = lifecycle_clock.utc_now()
                        boot_id = "12345678-1234-4234-8234-123456789abc"
                        fields = {"kind": "producer", "action_id": f"sockperf-{chunk_id}",
                            "unit_id": chunk_id, "pid": 4000, "boot_id": boot_id,
                            "start_ticks": 10000, "path": relpath,
                            "timeout_seconds": 310.0, "requested_seconds": 300,
                            "finalization_grace_seconds": 10.0, "phase": str(getattr(day_unit.phase, "value", day_unit.phase)),
                            "streams": day_unit.streams, "trial_index": None,
                            "parent_unit_id": day_unit.unit_id, "streaming_output": False,
                            "argv": ["/var/lib/cnb/install/bin/sockperf", "under-load", "-t", "300",
                                "--full-log", relpath],
                            "started_at": (base - timedelta(seconds=300)).isoformat(), "started_monotonic": 0.0}
                        from cloud_network_benchmark.measurement import sockperf_argv
                        sockperf_command = sockperf_argv("10.0.0.1", Path(relpath), 300)
                        sockperf_command[0] = "/var/lib/cnb/install/bin/sockperf"
                        fields["argv"] = sockperf_command
                        writer({"event": "started", **fields})
                        writer({"event": "completed", **fields, "exit_code": 0,
                            "finished_at": base.isoformat(), "finished_monotonic": 300.0})
                        client_path = "measurements/day/iperf3-client.jsonl"
                        receiver_path = "server-logs/iperf3-server.jsonl"
                        if not (Path(responder.native_root) / client_path).is_file():
                            raise AssertionError("DAY TCP client JSONL is absent at the running poll")
                        receiver_file = Path(responder.workspace_roots["vm_b"]) / receiver_path
                        if not receiver_file.is_file() or not receiver_file.read_bytes().endswith(b"\n"):
                            raise AssertionError("DAY receiver JSONL lacks a complete published record at the running poll")
                        from cloud_network_benchmark.measurement import iperf3_argv
                        tcp_command = iperf3_argv("10.0.0.2", day_unit.streams or 1, 86400, day=True)
                        tcp_command[0] = "/var/lib/cnb/install/bin/iperf3"
                        writer({"event": "started", "kind": "tcp_client",
                            "action_id": "iperf3-diagnostic-day", "unit_id": day_unit.unit_id,
                            "pid": 5000, "boot_id": boot_id, "start_ticks": 20000,
                            "path": client_path, "timeout_seconds": 86430.0,
                            "requested_seconds": 86400, "finalization_grace_seconds": 15.0,
                            "phase": str(getattr(day_unit.phase, "value", day_unit.phase)),
                            "streams": day_unit.streams, "trial_index": day_unit.trial_index,
                            "parent_unit_id": day_unit.parent_unit_id, "streaming_output": True,
                            "argv": tcp_command,
                            "started_at": base.isoformat(), "started_monotonic": 86400.0})
                        progress_path = Path(responder.native_root) / ".observer-progress.json"
                        progress = progress_path.read_text(encoding="utf-8")
                        checkpoint_state["progress_bytes"] = len(progress.encode("utf-8"))
                        if checkpoint_state["progress_bytes"] > 628000:
                            raise AssertionError(f"DAY progress snapshot exceeds 5s control bound: {checkpoint_state['progress_bytes']}")
                        return progress
                    def run_with_day_checkpoint(request):
                        action = request.action_id
                        command = request.argv[-1]
                        if action.startswith("f09-day-guest-free-space-"):
                            role = action.rsplit("-", 1)[-1]
                            checkpoint_state.setdefault("guest_free_commands", []).append(
                                {"action": action, "role": role, "command": command})
                            return command_result(request, stdout="Avail\n18381195776\n")
                        if action.startswith("day-checkpoint-"):
                            checkpoint_state.setdefault("commands", []).append({"action": action, "command": command})
                            (tmp_path / f"day-checkpoint-commands-{provider}.json").write_text(json.dumps(checkpoint_state["commands"], indent=2), encoding="utf-8")
                        if action.startswith("f09-guest-status-"):
                            checkpoint_state["polls"] += 1
                            if checkpoint_state["polls"] == 1:
                                try:
                                    progress = write_running_progress()
                                except Exception as exc:
                                    checkpoint_state["failure"] = f"{type(exc).__name__}: {exc}"
                                    (tmp_path / f"day-checkpoint-fixture-{provider}.txt").write_text(
                                        checkpoint_state["failure"], encoding="utf-8")
                                    raise
                                return command_result(request,
                                    stdout="CNB_STATUS=running\nCNB_OBSERVER_PROGRESS=" + progress)
                            if checkpoint_state["polls"] == 2:
                                lifecycle_clock._sleep_for(threading.current_thread(), 900)
                                progress = write_running_progress()
                                return command_result(request,
                                    stdout="CNB_STATUS=running\nCNB_OBSERVER_PROGRESS=" + progress)
                            published = [path for path in checkpoint_root.iterdir()
                                if path.is_dir() and not path.name.startswith(".")]
                            if not published:
                                raise AssertionError("DAY checkpoint was not published before the F03 terminal status")
                            identity = {"run_id": responder.run_id,
                                "deployment_id": responder.deployment_id, "provider": provider}
                            recovered = reconstruct_checkpoint_chain(checkpoint_root, identity=identity)
                            receiver_key = "vm_b/server-logs/iperf3-server.jsonl"
                            if not recovered.get(receiver_key):
                                raise AssertionError("provider checkpoint did not retain a complete receiver prefix")
                            checkpoint_state["published_before_terminal"] = True
                            checkpoint_state["recovered"] = {key: len(value)
                                for key, value in recovered.items()}
                            if provider == "aws" and not checkpoint_state["lost_guest_source"]:
                                guest_file("vm_b", "/var/lib/cnb/work/server-logs/iperf3-server.jsonl").unlink()
                                checkpoint_state["lost_guest_source"] = True
                                recovered_after_loss = reconstruct_checkpoint_chain(checkpoint_root,
                                    identity=identity)
                                if not recovered_after_loss.get(receiver_key):
                                    raise AssertionError("verified checkpoint receiver prefix did not survive source loss")
                                checkpoint_state["recovered_after_source_loss"] = {
                                    key: len(value) for key, value in recovered_after_loss.items()}
                            return command_result(request, stdout="CNB_STATUS=exited 0\n")
                        if action.startswith("day-checkpoint-observe-"):
                            (tmp_path / f"day-checkpoint-observe-enter-{provider}.txt").write_text(action, encoding="utf-8")
                            role = action.rsplit("-", 1)[-1]
                            match = re.search(r"\[ -f (.*?) \]", command)
                            try:
                                if match is None:
                                    raise AssertionError("checkpoint inventory command lost its exact source path")
                                source_path = shlex.split(match.group(1))[0]
                                source = guest_file(role, source_path)
                                data = source.read_bytes()
                            except Exception as exc:
                                (tmp_path / f"day-checkpoint-observe-error-{provider}.txt").write_text(
                                    f"{type(exc).__name__}: {exc}; role={role}; command={command!r}", encoding="utf-8")
                                raise
                            try:
                                return command_result(request,
                                    stdout=f"{len(data)} {hashlib.sha256(data).hexdigest()}\n")
                            except Exception as exc:
                                (tmp_path / f"day-checkpoint-result-error-{provider}.txt").write_text(
                                    f"{type(exc).__name__}: {exc}; action={action}; request={request!r}", encoding="utf-8")
                                raise
                        if action.startswith("day-checkpoint-snapshot-clean-"):
                            match = re.match(r"^day-checkpoint-snapshot-clean-\d+-(vm_[ab])-", action)
                            if match is None:
                                raise AssertionError("checkpoint snapshot cleanup action lost its exact role")
                            role = match.group(1)
                            remote_path = shlex.split(command)[-1]
                            guest_file(role, remote_path).unlink(missing_ok=True)
                            return command_result(request)
                        if action.startswith("day-checkpoint-snapshot-"):
                            args = shlex.split(command)
                            match = re.match(r"^day-checkpoint-snapshot-\d+-(vm_[ab])-", action)
                            if match is None:
                                raise AssertionError("checkpoint snapshot action lost its exact role")
                            role = match.group(1)
                            helper = re.search(r"base64\.b64decode\('(.*?)'\)", args[2])
                            if helper is None:
                                raise AssertionError("checkpoint helper command lost its embedded source")
                            helper_source = base64.b64decode(helper.group(1)).decode("utf-8")
                            source_path, remote_tmp, *fields = args[3:]
                            local_source = guest_file(role, source_path)
                            local_tmp = guest_file(role, remote_tmp)
                            import contextlib, io, sys
                            helper_stdout = io.StringIO()
                            previous_argv, previous_stdout = sys.argv, sys.stdout
                            with guest_archive_lock:
                                try:
                                    sys.argv = ["day-checkpoint-snapshot", str(local_source),
                                        str(local_tmp), *fields]
                                    with contextlib.redirect_stdout(helper_stdout):
                                        try:
                                            exec(compile(helper_source, "<day-checkpoint-snapshot>", "exec"),
                                                {"__name__": "__main__"})
                                        except SystemExit as exc:
                                            if exc.code not in (None, 0):
                                                raise
                                finally:
                                    sys.argv, sys.stdout = previous_argv, previous_stdout
                            output = helper_stdout.getvalue()
                            if output.strip():
                                (tmp_path / f"day-checkpoint-helper-output-{provider}.txt").write_text(repr(output), encoding="utf-8")
                                metadata = json.loads(output.strip().splitlines()[-1])
                                if metadata.get("empty") is not True:
                                    metadata["path"] = str(PurePosixPath(remote_tmp) / Path(metadata["path"]).name)
                                output = json.dumps(metadata, separators=(",", ":")) + "\n"
                            return command_result(request, stdout=output)
                        return original_run(request)
                    original_run = responder.run
                    responder.run = run_with_day_checkpoint
                    original_bounded_copy = responder.run_bounded_copy
                    def bounded_copy_with_day_checkpoint(request, destination, maximum_payload_bytes):
                        if request.action_id.startswith("day-checkpoint-copy-"):
                            command_text = request.argv[-1]
                            match = re.search(r"exec 3< (.*?) \|\| exit 1", command_text)
                            if match is None:
                                raise AssertionError("checkpoint bounded-copy source grammar changed")
                            remote_path = shlex.split(match.group(1))[0]
                            role = request.action_id.rsplit("-", 1)[-1]
                            data = guest_file(role, remote_path).read_bytes()
                            if len(data) > maximum_payload_bytes:
                                raise AssertionError("checkpoint copy exceeded its exact byte cap")
                            Path(destination).write_bytes(data)
                            return command_result(request)
                        return original_bounded_copy(request, destination, maximum_payload_bytes)
                    responder.run_bounded_copy = bounded_copy_with_day_checkpoint
                    responder.day_checkpoint_test_state = checkpoint_state
                return responder
            router._remote_for = fail_aws_after_one_real_probe_chunk
            router.install_hook_observers(monkeypatch, lifecycle_adapters)
            plan_protocol = ReducedPlanProtocol(repository_root)
            rejected_day_plan_scopes = []
            if tamper_gcp_plan:
                import copy
                original_document = plan_protocol._document
                def document_with_unsafe_day_resource(provider, root, variables):
                    document = original_document(provider, root, variables)
                    if provider == "gcp" and Path(root).name == "pair":
                        if not document.get("resource_changes"):
                            raise AssertionError("GCP DAY pair plan fixture has no source-shaped change")
                        extra = copy.deepcopy(document["resource_changes"][0])
                        extra["address"] = "google_compute_instance.cnb_day_unsafe_extra"
                        document["resource_changes"].append(extra)
                    return document
                monkeypatch.setattr(plan_protocol, "_document", document_with_unsafe_day_resource)
                original_validate_scope = terraform_plan.validate_scope
                def observe_unsafe_day_scope(plan, provider, root, variables):
                    addresses = [row.get("address") for row in plan.get("resource_changes", [])
                        if isinstance(row, dict)]
                    plan_json_sha256 = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
                    try:
                        return original_validate_scope(plan, provider, root, variables)
                    except terraform_plan.PlanReviewError as exc:
                        if "google_compute_instance.cnb_day_unsafe_extra" in addresses:
                            rejected_day_plan_scopes.append({"provider": provider,
                                "root": Path(root).name, "addresses": addresses,
                                "reason": str(exc), "json_sha256": plan_json_sha256})
                        raise
                monkeypatch.setattr(terraform_plan, "validate_scope", observe_unsafe_day_scope)
            router.install_plan_protocol(plan_protocol)
            router.install_command_boundary(monkeypatch)
            class TrackingFakeGCS(FakeGCS):
                def __init__(self):
                    super().__init__()
                    self.downloaded = []
                def download(self, key, destination, **kwargs):
                    self.downloaded.append(key)
                    return super().download(key, destination, **kwargs)
            fake_gcs = TrackingFakeGCS()
            monkeypatch.setattr(gcs_archive, "google_cloud_storage_backend",
                lambda _source_settings: fake_gcs)
            stdout_router, stderr_router = _install_cli_output_routers(monkeypatch)
            cli_boundary = _ActualCliPopenBoundary(stdout_router, stderr_router,
                run_clock=lifecycle_clock, original_popen=subprocess.Popen,
                guest_execution_root=tmp_path / "day-native-guests")
            monkeypatch.setattr(subprocess, "Popen", cli_boundary)
            # The offline audit forbids OS process creation. Validate the exact
            # production guest_archive argv/paths in the existing boundary, then
            # execute the staged CLI module under a private package name.
            import contextlib
            import importlib.util
            import io
            import threading
            import types
            import sys as system_module
            from types import SimpleNamespace
            from tests.support import reduced_guest_archive_transport as guest_transport
            guest_archive_lock = threading.RLock()
            def run_actual_guest_archive(argv, *, cwd, env, capture_output, text, timeout, check):
                assert capture_output is True and text is True and check is False
                cli_boundary._validate_guest_archive(argv, cwd=cwd, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, kwargs={"env": env, "stdin": None, "shell": False,
                        "executable": None})
                helper_root = Path(env["PYTHONPATH"])
                with guest_archive_lock:
                    stdout, stderr = io.StringIO(), io.StringIO()
                    package_name = f"_cnb_guest_archive_{threading.get_ident()}"
                    module_name = package_name + ".guest_archive"
                    closed_name = package_name + ".closed_archive"
                    prior_modules = {name: system_module.modules.get(name)
                        for name in (package_name, module_name, closed_name)}
                    previous_stdout, previous_stderr = system_module.stdout, system_module.stderr
                    previous_argv, previous_path = system_module.argv, list(system_module.path)
                    package = types.ModuleType(package_name)
                    package.__path__ = [str(helper_root / "cloud_network_benchmark")]
                    package.__package__ = package_name
                    system_module.modules[package_name] = package
                    spec = importlib.util.spec_from_file_location(module_name,
                        helper_root / "cloud_network_benchmark" / "guest_archive.py")
                    if spec is None or spec.loader is None:
                        raise AssertionError("staged guest archive CLI is unavailable")
                    module = importlib.util.module_from_spec(spec)
                    system_module.modules[module_name] = module
                    try:
                        system_module.argv = list(argv)
                        spec.loader.exec_module(module)
                        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                            try:
                                returncode = int(module.main(argv[4:]))
                            except (OSError, ValueError) as exc:
                                print(f"guest archive failed: {type(exc).__name__}: {exc}", file=stderr)
                                returncode = 2
                    finally:
                        system_module.stdout, system_module.stderr = previous_stdout, previous_stderr
                        system_module.argv = previous_argv
                        system_module.path[:] = previous_path
                        for name, previous in prior_modules.items():
                            if previous is None:
                                system_module.modules.pop(name, None)
                            else:
                                system_module.modules[name] = previous
                    output, error_output = stdout.getvalue(), stderr.getvalue()
                    with (tmp_path / "day-guest-archive-process.log").open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps({"argv": argv, "returncode": returncode,
                            "stdout": output, "stderr": error_output}, sort_keys=True) + "\n")
                    return SimpleNamespace(returncode=returncode,
                        stdout=output, stderr=error_output)
            monkeypatch.setattr(guest_transport, "subprocess",
                SimpleNamespace(run=run_actual_guest_archive))
            original_runtime_loader = lifecycle_cli.load_runtime_config
            def runtime_loader(*args, **kwargs):
                loaded = original_runtime_loader(*args, **kwargs)
                loaded["sleep"] = lifecycle_clock.sleep
                if lifetime_profile:
                    bootstrap = loaded["access"]["bootstrap"]
                    assert bootstrap.prebuilt_bundle.sha256 == synthetic_bundle["sha256"]
                    router.cal_bootstrap_config = bootstrap
                return loaded
            monkeypatch.setattr(lifecycle_cli, "load_runtime_config", runtime_loader)
            def forbidden_review(*_args, **_kwargs):
                raise AssertionError("source-bound DAY called manual plan review")
            monkeypatch.setattr(terraform_plan, "await_review", forbidden_review)
            launched = CampaignDriver._launch_lifecycle(
                activated["entries"][0], activated)
            cli_boundary.join_all(timeout=180.0)
            for index, process in enumerate(cli_boundary.processes):
                (tmp_path / f"day-lifecycle-process-{index}.txt").write_text(
                    getattr(process, "output", ""), encoding="utf-8")
            (tmp_path / "day-lifecycle-summary.txt").write_text(
                repr({"launched": launched,
                    "processes": [(process.command, process.returncode,
                        getattr(process, "output", "")) for process in cli_boundary.processes],
                    "router_errors": router.boundary_errors}),
                encoding="utf-8")
            assert cli_boundary.guest_archive_commands, {
                "launched_status": launched.get("status"),
                "provider_results": launched.get("provider_results"),
                "router_errors": router.boundary_errors,
                "router_requests": [(row.action_id, row.action_type) for row in router.requests],
                "processes": [(process.command, process.returncode, getattr(process, "output", "")) for process in cli_boundary.processes],
            }
            assert not router.boundary_errors, router.boundary_errors
            if lifetime_profile == DAY_27H_PROFILE:
                free_requests = [row for row in router.requests
                    if row.action_id.startswith("f09-day-guest-free-space-")]
                assert len(free_requests) == 6
                assert {row.action_id.rsplit("-", 1)[-1] for row in free_requests} == {"vm_a", "vm_b"}
                assert all(row.argv[-1].startswith("df -B1 --output=avail -- ")
                    for row in free_requests)
                recovery = json.loads(Path(activated["entries"][0]["private_root"],
                    "lifecycle-recovery.json").read_text(encoding="utf-8"))
                for row in recovery["providers"]:
                    witness = row["guest_free_space_evidence"]
                    assert witness["status"] == "passed"
                    assert witness["required_free_bytes"] == 17_381_195_776
                    assert {item["role"] for item in witness["roles"]} == {"vm_a", "vm_b"}
                    assert all(item["free_bytes"] >= witness["required_free_bytes"]
                        and item["observed_at"] and item["action"]["request"]["action_id"]
                        for item in witness["roles"])
            decision_paths = list((private_root / "machine-plan-decisions").glob("*/*.json"))
            assert len(decision_paths) == (5 if tamper_gcp_plan else 6)
            decision_receipts = [json.loads(path.read_text(encoding="utf-8"))
                for path in decision_paths]
            assert {path.parent.name for path in decision_paths} == {"aws", "azure", "gcp"}
            assert all(isinstance(row.get("binding"), dict)
                and len(row["binding"].get("plan_sha256", "")) == 64
                and len(row["binding"].get("json_sha256", "")) == 64
                and Path(row["binding"].get("root", "")).is_absolute()
                for row in decision_receipts)
            decisions = [row["decision"] for row in decision_receipts]
            if tamper_gcp_plan:
                assert len(rejected_day_plan_scopes) == 1, rejected_day_plan_scopes
                rejected = rejected_day_plan_scopes[0]
                assert rejected["provider"] == "gcp" and rejected["root"] == "pair"
                assert "resource address scope" in rejected["reason"]
                assert "google_compute_instance.cnb_day_unsafe_extra" in rejected["addresses"]
                assert len(rejected["json_sha256"]) == 64
                assert len(decision_paths) == 5
                assert all(row["decision_type"] == "day_machine_plan_scope_admission"
                    and row["decision"] == "approved" for row in decisions)
                assert any(row.action_id.startswith("gcp-") and row.action_id.endswith("-plan")
                    and "pair" in row.action_id for row in router.requests)
                assert any(row.action_id.startswith("gcp-") and row.action_id.endswith("-show")
                    and "pair" in row.action_id for row in router.requests)
                assert not any(row.action_id.startswith("gcp-") and "pair" in row.action_id
                    and row.action_id.endswith("-apply") and "apply" in row.argv
                    for row in router.requests)
                dispatch_evidence.update(decision=SimpleNamespace(state="reserved"),
                    run_ids=dict(activated["entries"][0]["run_ids"]),
                    campaign_id=paid_request.campaign_id, actual_lifecycle=launched,
                    actual_plan_tamper=rejected,
                    activation_financial_binding_sha256=activated["authorization_binding_sha256"])
                return {"supervisor": "synthetic-offline-actual-lifecycle-cli",
                    "lifecycle_status": launched["status"]}
            assert all(row["decision_type"] == "day_machine_plan_scope_admission"
                and row["decision"] == "approved" for row in decisions)
            providers = launched["provider_results"]
            assert set(providers) == {"aws", "azure", "gcp"}
            assert providers["aws"]["execution_state"] == "failed"
            failed_aws_measurement = providers["aws"]["measurement_failure_evidence"]
            assert failed_aws_measurement["outcome"] == "failed"
            assert any(row["category"] == "tcp_failure"
                and "diagnostic TCP exited 2" in row["message"]
                for row in failed_aws_measurement["guest_failures"])
            assert len(failed_aws_measurement["outcome_source"]["source_sha256"]) == 64
            assert providers["aws"]["archive_status"]["status"] == "not_configured"
            checkpoint_summaries = {}
            for checkpoint_provider in ("aws", "azure", "gcp"):
                responder = router._remotes[(checkpoint_provider,
                    entry["run_ids"][checkpoint_provider],
                    entry["run_ids"][checkpoint_provider] + "-deployment")]
                checkpoint_summary = responder.day_checkpoint_state
                checkpoint_summaries[checkpoint_provider] = checkpoint_summary
                assert checkpoint_summary["published_before_terminal"] is True
                assert 0 < checkpoint_summary["progress_bytes"] <= 628000
                if checkpoint_provider == "aws":
                    assert checkpoint_summary["lost_guest_source"] is True
                    assert checkpoint_summary["recovered_after_source_loss"][
                        "vm_b/server-logs/iperf3-server.jsonl"] > 0
                else:
                    assert checkpoint_summary["lost_guest_source"] is False
                (tmp_path / f"day-checkpoint-summary-{checkpoint_provider}.json").write_text(
                    json.dumps(checkpoint_summary, sort_keys=True, indent=2) + "\n",
                    encoding="utf-8")
            from cloud_network_benchmark.measurement import iperf3_argv, sockperf_argv
            from cloud_network_benchmark.lifecycle_guest import GuestRequest
            from cloud_network_benchmark.observer_publisher import GuestObserverProgress, validate_guest_progress
            full_progress_responder = router._remotes[("azure",
                entry["run_ids"]["azure"], entry["run_ids"]["azure"] + "-deployment")]
            full_guest_request = GuestRequest.model_validate_json(full_progress_responder.guest_request)
            full_day_unit = next(unit for unit in full_guest_request.observation.measurement_units
                if str(getattr(unit.kind, "value", unit.kind)) == "continuous_day")
            full_progress_path = tmp_path / "full-day-288-chunk-observer-progress.json"
            full_writer = GuestObserverProgress(full_progress_path,
                deployment_id=full_progress_responder.deployment_id,
                observation=full_guest_request.observation)
            full_base = lifecycle_clock.utc_now()
            full_boot_id = "12345678-1234-4234-8234-123456789abc"
            full_tcp_argv = iperf3_argv("10.0.0.2", full_day_unit.streams or 1, 86400, day=True)
            full_tcp_argv[0] = "/var/lib/cnb/install/bin/iperf3"
            full_writer({"event": "started", "kind": "tcp_client",
                "action_id": "iperf3-diagnostic-day", "unit_id": full_day_unit.unit_id,
                "pid": 5000, "boot_id": full_boot_id, "start_ticks": 20000,
                "path": "measurements/day/iperf3-client.jsonl", "timeout_seconds": 86430.0,
                "requested_seconds": 86400, "finalization_grace_seconds": 15.0,
                "phase": str(getattr(full_day_unit.phase, "value", full_day_unit.phase)),
                "streams": full_day_unit.streams, "trial_index": full_day_unit.trial_index,
                "parent_unit_id": full_day_unit.parent_unit_id, "streaming_output": True,
                "argv": full_tcp_argv,
                "started_at": (full_base - timedelta(seconds=86400)).isoformat(),
                "started_monotonic": 0.0})
            for index in range(288):
                chunk_id = f"probe-chunk-{index + 1:06d}"
                relative_path = f"measurements/day/probes/{chunk_id}.csv"
                (tmp_path / relative_path).parent.mkdir(parents=True, exist_ok=True)
                (tmp_path / relative_path).write_bytes(b"synthetic completed Sockperf CSV chunk\n")
                started = full_base - timedelta(seconds=86400 - index * 300)
                finished = started + timedelta(seconds=300)
                chunk_argv = sockperf_argv("10.0.0.1", Path(relative_path), 300)
                chunk_argv[0] = "/var/lib/cnb/install/bin/sockperf"
                fields = {"kind": "producer", "action_id": f"sockperf-{chunk_id}",
                    "unit_id": chunk_id, "pid": 6000 + index, "boot_id": full_boot_id,
                    "start_ticks": 30000 + index, "path": relative_path,
                    "timeout_seconds": 310.0, "requested_seconds": 300,
                    "finalization_grace_seconds": 10.0,
                    "phase": str(getattr(full_day_unit.phase, "value", full_day_unit.phase)),
                    "streams": full_day_unit.streams, "trial_index": None,
                    "parent_unit_id": full_day_unit.unit_id, "streaming_output": False,
                    "argv": chunk_argv, "started_at": started.isoformat(),
                    "started_monotonic": float(index * 300)}
                full_writer({"event": "started", **fields})
                full_writer({"event": "completed", **fields, "exit_code": 0,
                    "finished_at": finished.isoformat(),
                    "finished_monotonic": float((index + 1) * 300)})
            full_progress_raw = full_progress_path.read_bytes()
            full_progress = validate_guest_progress(json.loads(full_progress_raw),
                deployment_id=full_progress_responder.deployment_id)
            assert len(full_progress["sockperf_chunks"]) == 288
            assert len(full_progress["command_journal"]) == 289
            assert len(full_progress_raw) <= 628000
            if lifetime_profile == DAY_27H_PROFILE:
                from cloud_network_benchmark.lifecycle_adapters import _compact_successful_day_poll
                from cloud_network_benchmark.access import _action
                from cloud_network_benchmark.contracts.execution import CommandResult
                from cloud_network_benchmark.contracts.common import CommandOutcome
                full_progress_text = full_progress_raw.decode("utf-8").rstrip("\n")
                original_poll_stdout = "CNB_STATUS=running\nCNB_OBSERVER_PROGRESS=" + full_progress_text
                poll_request = next(row for row in router.requests
                    if row.action_id.startswith("f09-guest-status-")
                    and any("CNB_OBSERVER_PROGRESS" in arg for arg in row.argv))
                poll_time = datetime.now(timezone.utc)
                poll_result = CommandResult(action_id=poll_request.action_id,
                    outcome=CommandOutcome.SUCCEEDED, started_at=poll_time, finished_at=poll_time,
                    duration_seconds=0.0, exit_code=0, stdout=original_poll_stdout, stderr="")
                compact_result = _compact_successful_day_poll(poll_result,
                    progress_sha256=hashlib.sha256(full_progress_text.encode("utf-8")).hexdigest())
                synthetic_vm = type("SyntheticVM", (), {"host": "synthetic-day-vm",
                    "role": "vm_a", "authentication_reference": None, "host_key_reference": None})()
                assert compact_result.stdout == ("CNB_STATUS=running\n"
                    + "CNB_OBSERVER_PROGRESS_EVIDENCE="
                    + json.dumps({"original_stdout_bytes": len(original_poll_stdout.encode("utf-8")),
                        "original_stdout_sha256": hashlib.sha256(original_poll_stdout.encode("utf-8")).hexdigest(),
                        "observer_progress_sha256": hashlib.sha256(full_progress_text.encode("utf-8")).hexdigest()},
                        sort_keys=True, separators=(",", ":")) + "\n")
                assert poll_result.stdout == original_poll_stdout
                durable_poll = _action(poll_request.action_id, poll_request.action_type,
                    synthetic_vm, poll_request, compact_result).model_dump(mode="json")
                compact_stdout = durable_poll["result"]["stdout"]
                assert len(compact_stdout.encode("utf-8")) <= 4096
                serialized_action_bytes = len((json.dumps(
                    durable_poll, sort_keys=True, indent=2) + "\n").encode("utf-8"))
                assert serialized_action_bytes <= 4096
                compact_evidence = json.loads(compact_stdout.split(
                    "CNB_OBSERVER_PROGRESS_EVIDENCE=", 1)[1])
                assert compact_evidence == {
                    "original_stdout_bytes": len(original_poll_stdout.encode("utf-8")),
                    "original_stdout_sha256": hashlib.sha256(
                        original_poll_stdout.encode("utf-8")).hexdigest(),
                    "observer_progress_sha256": hashlib.sha256(
                        full_progress_text.encode("utf-8")).hexdigest()}
                assert compact_stdout.startswith("CNB_STATUS=running\n")
            (tmp_path / "day-checkpoint-full-progress-size.json").write_text(json.dumps({
                "progress_bytes": len(full_progress_raw), "sockperf_chunks": len(full_progress["sockperf_chunks"]),
                "command_journal_rows": len(full_progress["command_journal"]),
                "maximum_progress_bytes": 628000,
                **({"compact_status_action_bytes": serialized_action_bytes,
                    "compact_status_stdout_bytes": len(compact_stdout.encode("utf-8")),
                    "original_status_stdout_bytes": len(original_poll_stdout.encode("utf-8")),
                    "original_status_stdout_sha256": compact_evidence["original_stdout_sha256"],
                    "progress_sha256": compact_evidence["observer_progress_sha256"]}
                    if lifetime_profile == DAY_27H_PROFILE else {})},
                sort_keys=True) + "\n", encoding="utf-8")
            for provider in ("azure", "gcp"):
                assert providers[provider]["execution_state"] == "succeeded", providers[provider]
                assert providers[provider]["cleanup_state"] == "succeeded", providers[provider]
                assert providers[provider]["archive_status"]["status"] == "verified", providers[provider]
                client_path = next((tmp_path / "day-native-guests").glob(
                    f"{entry['run_ids'][provider]}/{entry['run_ids'][provider]}-deployment/vm_a/measurements/day/iperf3-client.jsonl"))
                client_events = [json.loads(line) for line in client_path.read_text(encoding="utf-8").splitlines()]
                client_start = next(row["data"] for row in client_events if row.get("event") == "start")
                client_end = next(row["data"] for row in client_events if row.get("event") == "end")
                assert client_start["test_start"]["duration"] == 86400
                assert client_end["sum_received"]["seconds"] == 86400
            failed_client_path = next((tmp_path / "day-native-guests").glob(
                f"{entry['run_ids']['aws']}/{entry['run_ids']['aws']}-deployment/vm_a/measurements/day/iperf3-client.jsonl"))
            failed_client_events = [json.loads(line) for line in failed_client_path.read_text(encoding="utf-8").splitlines()]
            failed_client_start = next(row["data"] for row in failed_client_events if row.get("event") == "start")
            failed_client_end = next(row["data"] for row in failed_client_events if row.get("event") == "end")
            assert failed_client_start["test_start"]["duration"] == 86400
            assert failed_client_end["sum_received"]["seconds"] == 2
            assert all(any(provider in key.lower() or entry["run_ids"][provider] in key
                for key in fake_gcs.downloaded) for provider in ("azure", "gcp")), fake_gcs.downloaded
            assert any(entry["run_ids"]["aws"] in path.as_posix()
                for path in (tmp_path / "day-native-guests").rglob("*.csv"))
            state = BudgetLedger(activated["ledger_path"], scope_id=activated["scope_id"],
                utc_now=lifecycle_clock.utc_now, monotonic_now=lifecycle_clock.monotonic,
                controller_session_id=activated["controller_session_id"]).inspect()
            current = [row for row in state["reservations"].values()
                if row.get("request", {}).get("campaign_id") == paid_request.campaign_id]
            assert len(current) == 1 and current[0]["cleanup_open"] is False
            from types import SimpleNamespace
            dispatch_evidence.update(decision=SimpleNamespace(state="reserved"),
                run_ids=dict(activated["entries"][0]["run_ids"]),
                campaign_id=paid_request.campaign_id, actual_lifecycle=launched,
                actual_plan_decisions=decisions, downloaded_archives=fake_gcs.downloaded,
                activation_financial_binding_sha256=activated["authorization_binding_sha256"])
            return {"supervisor": "synthetic-offline-actual-lifecycle-cli",
                "lifecycle_status": launched["status"]}
        from cloud_network_benchmark.admission import _validate_paid_acceptance_evidence
        from cloud_network_benchmark.contracts.admission import ExpiryEvidence, ExpiryRequest, Evidence, Provider, StructuredEvidence
        from cloud_network_benchmark.contracts.execution import CommandRequest, CommandResult
        from cloud_network_benchmark.lifecycle_runtime import build_runtime
        from cloud_network_benchmark.orchestration import ProviderHooks, ProviderStageOutcome, SavedLifecycleRecovery, run_lifecycle
        runtime, parent, children, request_obj, plan_obj = load_entry(
            activated, activated["entries"][0], repository_root)
        _validate_paid_acceptance_evidence(plan_obj.prerequisites["paid_acceptance"], plan_obj.resolved_campaign)
        expected_allowance = (PROFILE_SPECS[selected_day_profile]["allowance"] if lifetime_profile else {
            "measurement_seconds": 86409, "measurement_shutdown_seconds": 1,
            "cleanup_seconds": 20, "retrieval_seconds": 20,
            "provider_leads_seconds": {"aws": 360, "azure": 60, "gcp": 30}})
        for name in ("measurement_seconds", "measurement_shutdown_seconds", "cleanup_seconds",
                "retrieval_seconds", "provider_leads_seconds"):
            assert getattr(plan_obj.allowance, name) == expected_allowance[name]
        assert request_obj.lifetime_cap_seconds == (PROFILE_SPECS[selected_day_profile]["cap_seconds"] if lifetime_profile else 87600)
        assert request_obj.schedule_entry_id.value
        if lifetime_profile:
            assert runtime["workflow_profile"] == selected_day_profile
            assert runtime["provider_registration_timeout_seconds"] == 300
            profile_binding = next(row for row in plan_obj.costs.payload["workflow_profiles"]
                if row["profile_id"] == selected_day_profile)
            assert profile_binding["coordination_reserve_seconds"] == 60
            assert profile_binding["provider_registration_timeout_seconds"] == 300
        assert plan_obj.allowance.stabilization_seconds == 60
        assert str(plan_obj.resolved_campaign.mode) == "diagnostic_day"
        assert not plan_obj.allowance.completed_stages

        class AdvancingClock:
            def __init__(self, base):
                self.base = base
                self.elapsed = 0.0
            def utc_now(self):
                return self.base + timedelta(seconds=self.elapsed)
            def monotonic(self):
                return 100.0 + self.elapsed
            def advance(self, seconds):
                assert seconds > 0 and seconds < float("inf")
                self.elapsed += seconds

        class SyntheticCommandBoundary:
            def __init__(self, clock, recovery_path):
                self.clock = clock
                self.recovery_path = recovery_path
                self.requests = []
                self.recovery_rows_at_request = []
            def run(self, command):
                assert command.action_type == "terraform_plan"
                assert command.argv[:2] == ["terraform", "plan"]
                saved = SavedLifecycleRecovery.validate_unique(
                    json.loads(self.recovery_path.read_text(encoding="utf-8")))
                assert all(row.cleanup_open for row in saved.providers)
                self.requests.append(command)
                self.recovery_rows_at_request.append(saved)
                now = self.clock.utc_now()
                return CommandResult(action_id=command.action_id, outcome="succeeded",
                    started_at=now, finished_at=now, duration_seconds=0, exit_code=0,
                    stdout="synthetic plan response; no provider call", stderr="")
            def run_bounded_copy(self, *_args):
                raise AssertionError("synthetic DAY boundary must not transfer result data")

        lifecycle_clock = AdvancingClock(driver.clock.utc_now())
        recovery_path = Path(activated["entries"][0]["private_root"]) / "lifecycle-recovery.json"
        runner = SyntheticCommandBoundary(lifecycle_clock, recovery_path)
        built = build_runtime(campaign=plan_obj.resolved_campaign, parent=parent,
            children=children, costs=load_cost_inputs(Path(activated["cost_input_path"])),
            runtime=runtime, controller_session_id=activated["controller_session_id"],
            runner=runner, clock=lifecycle_clock, private_root=Path(activated["entries"][0]["private_root"]),
            repository_root=repository_root)
        assert built["request"].campaign_id == request_obj.campaign_id
        assert {provider: child.run_id for provider, child in children.items()} == entry["run_ids"]
        assert built["allowance"].cleanup_seconds == plan_obj.allowance.cleanup_seconds

        own_revalidations = []
        actual_revalidation_records = []
        import cloud_network_benchmark.admission as admission
        from cloud_network_benchmark.financial_controls import (FinancialError, check_shared_finances,
            revalidate_financial_record as real_revalidate)
        def record_actual_revalidation(record, *, state, **kwargs):
            actual_revalidation_records.append(record)
            own = state["reservations"].get(record.get("reservation_id"))
            if own is None:
                own = next((row for row in state["reservations"].values()
                    if row.get("request", {}).get("campaign_id") == request_obj.campaign_id), None)
            if own is not None:
                observation = {"cleanup_open": own.get("cleanup_open"),
                    "cal_approval_present": own.get("financial", {}).get("cal_approval") is not None,
                    "elapsed_seconds": lifecycle_clock.elapsed}
            else:
                observation = {"cleanup_open": None, "cal_approval_present": None,
                    "elapsed_seconds": lifecycle_clock.elapsed}
            try:
                result = real_revalidate(record, state=state, **kwargs)
            except Exception as exc:
                observation["outcome"] = getattr(exc, "reason", type(exc).__name__)
                own_revalidations.append(observation)
                raise
            observation["outcome"] = "passed"
            own_revalidations.append(observation)
            return result
        monkeypatch.setattr(admission, "revalidate_financial_record", record_actual_revalidation)

        fit_checks = []
        original_check_stage_fit = built["ledger"].check_stage_fit
        def record_stage_fit(reservation_id, *, stage, remaining):
            decision = original_check_stage_fit(reservation_id, stage=stage, remaining=remaining)
            fit_checks.append({"stage": stage, "eligible": decision.eligible,
                "reason_codes": decision.reason_codes, "remaining": remaining,
                "elapsed_seconds": lifecycle_clock.elapsed})
            return decision
        built["ledger"].check_stage_fit = record_stage_fit

        def synthetic_workflow_factory(reservation):
            # run_lifecycle calls this only after reserving and writing the real
            # cleanup-open recovery journal.
            saved = SavedLifecycleRecovery.validate_unique(
                json.loads(recovery_path.read_text(encoding="utf-8")))
            assert saved.reservation_id == reservation.reservation_id.value
            assert all(row.cleanup_open for row in saved.providers)
            from jsonschema import Draft202012Validator
            from cloud_network_benchmark.contracts.deployment import ProviderDeploymentInput
            observations = {str(getattr(row.provider, "value", row.provider)): row
                for row in plan_obj.resolved_campaign.observations}
            child_refs = {str(getattr(row.provider, "value", row.provider)): row
                for row in parent.child_runs}
            for provider, child in children.items():
                child_ref = child_refs[provider]
                child_result_path = Path(child_ref.result_path)
                if not child_result_path.is_absolute():
                    child_result_path = repository_root / child_result_path
                deployment = ProviderDeploymentInput.from_observation(observations[provider],
                    campaign_id=parent.campaign_id, run_id=child.run_id,
                    observation_id=child.observation_id, deployment_id=child.deployment_id,
                    bootstrap_template=str(runtime["providers"][provider]["bootstrap_template"]),
                    terraform_directory=str(runtime["providers"][provider]["terraform_directory"]),
                    child_result_path=str(child_result_path),
                    config_sha256=child.config_provenance.sha256,
                    resolved_sha256=child.config_provenance.resolved_snapshot_sha256,
                    implementation_git_commit=child.config_provenance.implementation_git_commit,
                    design_git_commit=child.config_provenance.design_git_commit,
                    reservation=Evidence(value=reservation))
                assert deployment.admission.workflow_profile == lifetime_profile
                Draft202012Validator(ProviderDeploymentInput.model_json_schema()).validate(
                    deployment.model_dump(mode="json"))
            ledger_state = built["ledger"].inspect()
            record = ledger_state["reservations"][reservation.reservation_id.value]
            allowance = built["allowance"]
            trigger_cap = min(float(record["cap_seconds"]),
                float(record["provider_trigger_monotonic"] - record["cap_start_monotonic"]))
            if timing_case == "enough_after_reserve":
                elapsed = 5.0
            else:
                # Leave only five seconds for the profile's pending workflow at
                # the cap boundary while allowing the earlier context fit guard
                # to reach the actual provider-trigger/F11 stage-fit boundary.
                elapsed = (float(record["cap_seconds"]) - allowance.registration_seconds - 1.0
                    if lifetime_profile else trigger_cap - 5.0)
            lifecycle_clock.advance(elapsed)
            expiry_requests, expiry_evidence = [], []
            for provider in ("aws", "azure", "gcp"):
                child = children[provider]
                action = "deallocate" if provider == "azure" else "stop"
                requested_expiry = reservation.expires_at.value - timedelta(
                    seconds=float(allowance.provider_leads_seconds[provider]))
                selector = f"synthetic-selected-target-{provider}"
                expiry_requests.append(ExpiryRequest(schema_version=2, run_id=child.run_id,
                    deployment_id=child.deployment_id, provider=Provider(provider), action=action,
                    expires_at=Evidence[datetime](value=requested_expiry),
                    reservation_id=Evidence[str](value=reservation.reservation_id.value),
                    resource_namespace=built["plan"].namespaces[provider], target_selector=selector))
                expiry_evidence.append(ExpiryEvidence(schema_version=2, run_id=child.run_id,
                    deployment_id=child.deployment_id, provider=Provider(provider), action=action,
                    state="registered", registration_id=Evidence[str](value=f"synthetic-{provider}-expiry"),
                    registered_at=Evidence[datetime](value=lifecycle_clock.utc_now()),
                    expires_at=Evidence[datetime](value=requested_expiry), target_selector=selector,
                    provider_metadata=StructuredEvidence(value={"synthetic_non_authorizing": True})))
            rebound = {}
            for provider in ("aws", "azure", "gcp"):
                def fake_protect(provider=provider):
                    command = CommandRequest(action_id=f"synthetic-day-plan-{provider}",
                        action_type="terraform_plan", argv=["terraform", "plan", "-input=false", "-no-color"],
                        cwd=str(repository_root), timeout_seconds=1, environment_classification="non_secret")
                    runner.run(command)
                    return expiry_evidence[("aws", "azure", "gcp").index(provider)]
                def actual_claim(provider=provider):
                    return built["ledger"].claim_creation(reservation.reservation_id.value,
                        provider=Provider(provider), expiry_requests=expiry_requests,
                        expiry_evidence=expiry_evidence)
                rebound[provider] = ProviderHooks(provider=provider, protect=fake_protect,
                    claim=actual_claim,
                    create=lambda provider=provider: ProviderStageOutcome("create", False,
                        {"synthetic": True, "provider_call": False}),
                    prepare=lambda: None, stabilize=lambda: None, measure=lambda: None,
                    close=lambda: None, retrieve=lambda: None,
                    cleanup=lambda: ProviderStageOutcome("cleanup", True,
                        {"synthetic": True, "provider_call": False}))
            return rebound

        lifecycle = run_lifecycle(ledger=built["ledger"], reservation_request=built["request"],
            admission_plan=built["plan"], allowance=built["allowance"],
            workflow_factory=synthetic_workflow_factory, clock=lifecycle_clock,
            recovery_path=built["recovery_path"], recovery_factory=built["recovery_factory"],
            max_workers=1)
        reservation_id = lifecycle.reservation_evidence.reservation_id.value
        reserved_row = built["ledger"].inspect()["reservations"][reservation_id]
        assert lifecycle.admission_status == "reserved"
        assert reserved_row["cleanup_open"] is True
        if lifetime_profile:
            try:
                check_shared_finances(built["ledger"].inspect(), reserved_row["financial"],
                    remaining_usd=Decimal("0"))
            except FinancialError as exc:
                assert exc.reason == "financial_day_grant_consumed"
            else:
                pytest.fail("a second original DAY under the same direct grant must be rejected")
        assert reserved_row["cap_seconds"] == plan_obj.resolved_campaign.admission.lifetime_cap_seconds
        assert lifecycle.reservation_evidence.workflow_profile == lifetime_profile
        assert built["allowance"].cleanup_seconds == plan_obj.allowance.cleanup_seconds
        assert fit_checks and all(item["remaining"].cleanup_seconds == built["allowance"].cleanup_seconds
            for item in fit_checks)
        if timing_case == "enough_after_reserve":
            assert lifecycle_clock.elapsed == 5.0, (lifecycle.primary_failure,
                lifecycle.admission_reasons, fit_checks)
            assert len(runner.requests) == 3, (lifecycle.primary_failure, lifecycle.admission_reasons,
                {name: value.stage_diagnostics for name, value in lifecycle.provider_results.items()}, fit_checks)
            assert all(item["eligible"] for item in fit_checks)
            assert own_revalidations and all(item["cleanup_open"] is True for item in own_revalidations)
            assert all(item["cal_approval_present"] is False for item in own_revalidations)
            assert all(value.values["claim"].creation_granted for value in lifecycle.provider_results.values())
            reason_codes = sorted({reason for value in lifecycle.provider_results.values()
                for reason in getattr(value.values.get("claim"), "reason_codes", ())})
            assert "financial_outstanding_liability" not in reason_codes
        else:
            assert lifecycle_clock.elapsed > 0, (lifecycle.primary_failure,
                lifecycle.admission_reasons, fit_checks)
            assert not runner.requests
            assert any(not item["eligible"] and "workflow_time_insufficient" in item["reason_codes"]
                for item in fit_checks), (lifecycle.primary_failure, lifecycle.admission_reasons, fit_checks)
            assert own_revalidations and all(item["outcome"] == "passed" for item in own_revalidations)
            assert all(item["cleanup_open"] is True and item["cal_approval_present"] is False
                for item in own_revalidations)
        archive_boundary = None
        if lifetime_profile and timing_case == "enough_after_reserve":
            advance_by = 25 * 60 * 60 - lifecycle_clock.elapsed
            lifecycle_clock.advance(advance_by)
            late_now = lifecycle_clock.utc_now()
            late_end = lifecycle.reservation_evidence.expires_at.value
            late_state = built["ledger"].inspect()
            assert late_state["reservations"][reservation_id]["cleanup_open"] is True
            assert actual_revalidation_records
            real_revalidate(actual_revalidation_records[-1], state=late_state, now=late_now,
                end=late_end, existing_retrieval=True)
            from cloud_network_benchmark.financial_controls import FinancialError, validate_authority
            financial = reserved_row["financial"]
            try:
                original_validate_authority({"source_path": financial["authority"]["path"],
                    "source_sha256": financial["authority"]["sha256"]},
                    binding=financial["binding"], scope_id=financial["scope_id"],
                    now=late_now, end=late_end,
                    quote_freshness_at=late_now, existing_authorization=True)
            except FinancialError as exc:
                assert exc.reason == "financial_quote_stale"
            else:
                pytest.fail("a fresh DAY reservation at 25h must fail the 24h quote freshness rule")
            archive_boundary = {"elapsed_seconds": lifecycle_clock.elapsed,
                "cap_seconds": reserved_row["cap_seconds"],
                "fresh_reservation_reason": "financial_quote_stale",
                "existing_reservation_revalidation": "passed",
                "quote_freshness_anchor": actual_revalidation_records[-1].get(
                    "creation_quote_checked_at"),
                "cleanup_open": late_state["reservations"][reservation_id]["cleanup_open"]}
        dispatch_evidence.update(lifecycle=lifecycle, decision=lifecycle.reservation_evidence,
            campaign_id=request_obj.campaign_id,
            run_ids={provider: child.run_id for provider, child in children.items()},
            elapsed_seconds=lifecycle_clock.elapsed, fit_checks=fit_checks,
            revalidations=own_revalidations, fake_request_count=len(runner.requests),
            activation_financial_binding_sha256=activated["authorization_binding_sha256"],
            archive_boundary=archive_boundary)
        allowance_fields = {name: getattr(built["allowance"], name) for name in (
            "registration_seconds", "provision_seconds", "readiness_seconds",
            "stabilization_seconds", "measurement_seconds", "measurement_shutdown_seconds",
            "retrieval_seconds", "cleanup_seconds")}
        evidence_path = tmp_path / f"synthetic-day-post-reserve-{timing_case}.json"
        evidence_path.write_text(json.dumps({"scope": "synthetic offline test only; nonauthorizing",
            "timing_case": timing_case, "campaign_id": request_obj.campaign_id,
            "workflow_profile": lifetime_profile,
            "run_ids": dispatch_evidence["run_ids"],
            "reservation_id": reservation_id, "cap_seconds": reserved_row["cap_seconds"],
            "cap_started_at_utc": lifecycle.reservation_evidence.cap_started_at.value.isoformat(),
            "cap_expires_at_utc": lifecycle.reservation_evidence.expires_at.value.isoformat(),
            "provider_trigger_seconds_from_cap_start": reserved_row["provider_trigger_monotonic"] - reserved_row["cap_start_monotonic"],
            "elapsed_seconds_after_reserve_before_factory_boundary": lifecycle_clock.elapsed,
            "allowance_seconds": allowance_fields,
            "coordination_reserve_seconds": (PROFILE_SPECS[selected_day_profile]["barrier_seconds"]
                if lifetime_profile else 0),
            "provider_registration_timeout_seconds": runtime.get("provider_registration_timeout_seconds"),
            "cleanup_reserve_seconds": built["allowance"].cleanup_seconds,
            "fake_plan_requests": [{"action_id": row.action_id, "action_type": row.action_type,
                "argv": row.argv, "provider_call_occurred": False} for row in runner.requests],
            "provider_request_reached": bool(runner.requests),
            "own_reservation_financial_revalidation": own_revalidations,
            "archive_boundary": archive_boundary,
            "stage_fit_checks": [{"stage": row["stage"], "eligible": row["eligible"],
                "reason_codes": list(row["reason_codes"]),
                "elapsed_seconds": row["elapsed_seconds"],
                "cleanup_reserve_seconds": row["remaining"].cleanup_seconds}
                for row in fit_checks],
            "claim_results": {provider: {"eligible": result.values.get("claim").eligible,
                "creation_granted": result.values.get("claim").creation_granted,
                "reason_codes": list(result.values.get("claim").reason_codes)}
                for provider, result in lifecycle.provider_results.items()
                if result.values.get("claim") is not None}}, sort_keys=True) + "\n", encoding="utf-8")
        dispatch_evidence["timing_evidence_path"] = str(evidence_path)
        return {"supervisor": "synthetic-no-provider-call", "lifecycle_admission": lifecycle.admission_status}
    driver_clock = Clock()
    expected_stage_id = None
    exclusion_path = repository_root / ".git" / "info" / "exclude"
    if lifetime_profile and (exclusion_path.is_symlink() or not exclusion_path.is_file()
            or (repository_root / ".git").is_symlink()):
        raise AssertionError("DAY joined fixture requires the owning repository's regular Git exclude file")
    real_uuid_module = inputs.uuid
    if lifetime_profile:
        class StageUuidProxy:
            registered = False
            def __getattr__(self, name):
                return getattr(real_uuid_module, name)
            def uuid4(self):
                nonlocal expected_stage_id
                value = real_uuid_module.uuid4()
                if not self.registered:
                    self.registered = True
                    expected_stage_id = (f"day-{driver_clock.now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}-"
                        f"{value.hex[:8]}")
                    generated_results = results_root / expected_stage_id
                    if generated_results.exists() or generated_results.is_symlink():
                        raise AssertionError("generated DAY results path already exists")
                    exact_exclusion = f"/results/{expected_stage_id}/"
                    original_exclude = exclusion_path.read_bytes()
                    if exact_exclusion.encode() in original_exclude.splitlines():
                        raise AssertionError("fresh generated DAY results exclusion unexpectedly exists")
                    with exclusion_path.open("ab") as stream:
                        if original_exclude and not original_exclude.endswith(b"\n"):
                            stream.write(b"\n")
                        stream.write(exact_exclusion.encode("ascii") + b"\n")
                        stream.flush()
                        os.fsync(stream.fileno())
                    def restore_day_exclusion():
                        exclusion_path.write_bytes(original_exclude)
                    request.addfinalizer(restore_day_exclusion)
                    request.addfinalizer(lambda: shutil.rmtree(generated_results, ignore_errors=True))
                return value
        inputs.uuid = StageUuidProxy()
    driver = CampaignDriver(clock=driver_clock, dispatch=fake_dispatch)
    import builtins
    import io
    import sys
    import cloud_network_benchmark.campaign_cli as campaign_cli_module
    from cloud_network_benchmark.campaign_cli import main as campaign_cli_main
    def campaign_command(argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        had_print = "print" in vars(campaign_cli_module)
        previous_print = getattr(campaign_cli_module, "print", builtins.print)
        def capture_campaign_print(*args, **kwargs):
            target = kwargs.get("file")
            if target is None:
                kwargs["file"] = stdout
            elif target is sys.stderr:
                kwargs["file"] = stderr
            return previous_print(*args, **kwargs)
        campaign_cli_module.print = capture_campaign_print
        try:
            exit_code = campaign_cli_main(argv, driver=driver)
        finally:
            if had_print:
                campaign_cli_module.print = previous_print
            else:
                del campaign_cli_module.print
        parsed = json.loads(stdout.getvalue()) if stdout.getvalue().strip().startswith("{") else None
        (tmp_path / "day-campaign-command-last.txt").write_text(json.dumps({
            "argv": list(argv), "exit_code": exit_code, "parsed": parsed,
            "stdout": stdout.getvalue(), "stderr": stderr.getvalue()}, sort_keys=True, default=str),
            encoding="utf-8")
        return exit_code, parsed, stderr.getvalue()
    try:
        draft_exit, result, draft_error = campaign_command([
            "draft", "--plan", str(plan_path), "--settings", str(settings_path),
            "--output", str(output)])
    finally:
        if lifetime_profile:
            inputs.uuid = real_uuid_module
    assert draft_exit == 0, draft_error
    if lifetime_profile:
        assert result["stages"][0]["stage_id"] == expected_stage_id
        assert Path(result["stages"][0]["results_root"]).resolve() == results_root / expected_stage_id
        assert exclusion_path.read_bytes().splitlines().count(
            f"/results/{expected_stage_id}/".encode()) == 1
        request.addfinalizer(lambda: shutil.rmtree(results_root / expected_stage_id,
            ignore_errors=True))
    stage = result["stages"][0]
    if lifetime_profile:
        driver_clock.now = datetime.fromisoformat(stage["entries"][0]["launch_at"]).astimezone(timezone.utc)
    register_generated_cleanup(stage, request)
    request.addfinalizer(lambda: output.unlink(missing_ok=True))
    assert result["status"] == "DRAFT_UNAPPROVED"
    if lifetime_profile == DAY_27H_PROFILE:
        draft_settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
        for gate in ("paid_authorization", "quota_review"):
            assert draft_settings["approvals"][gate]["confirmed"] is False
            assert not Path(draft_settings["approvals"][gate]["source"]).exists()
        assert not finance_path.exists()
    assert result["plan"]["batch_id"] == "diagnostic-day-v1"
    assert len(result["stages"]) == 1 and stage["stage"] == "day"
    assert len(stage["entries"]) == 1 and stage["entries"][0]["entry_id"] == "DAY"
    assert set(stage["entries"][0]["run_ids"]) == {"aws", "azure", "gcp"}
    assert len(set(stage["entries"][0]["run_ids"].values())) == 3
    assert stage["entries"][0]["schedule_path"]
    frozen = load_and_verify_draft(output)
    assert frozen["draft_sha256"] == result["draft_sha256"]
    assert frozen["stage_identities"][0]["entries"] == stage["entries"]
    assert not stage["approval_files_created"]
    entry = stage["entries"][0]
    runtime = load_runtime_config(Path(entry["runtime_config_path"]),
        selected_providers=set(entry["run_ids"]), allow_missing_approval_evidence=True)
    generated_config = yaml.safe_load(Path(entry["config_path"]).read_text())
    assert generated_config["admission"]["lifetime_cap_seconds"] == (PROFILE_SPECS[selected_day_profile]["cap_seconds"] if lifetime_profile else 87600)
    assert generated_config["admission"]["requires_schedule"] is True
    assert generated_config["admission"].get("workflow_profile") == lifetime_profile
    if lifetime_profile:
        assert runtime["day_plan_authority_source"] == settings["day_plan_authority_source"]
        assert runtime["day_manual_review_fallback"] is False
        assert runtime["measurement_start_barrier"]["start_policy"] == "independent_ready"
        assert len(runtime["measurement_start_barrier"]["expected_participants"]) == 3
    runtime["approval_evidence"] = {"paid_authorization": {"source_path": str(finance_path),
        "source_sha256": "0" * 64}}
    config_path = Path(entry["config_path"])
    schedule_entry = None
    if entry.get("schedule_path"):
        schedule_rows = load_schedule(Path(entry["schedule_path"]),
            config_paths={yaml.safe_load(config_path.read_text())["config_id"]: config_path},
            repository_root=repository_root)
        schedule_matches = [row for row in schedule_rows if row.entry_id == entry.get("row_id")]
        assert len(schedule_matches) == 1
        schedule_entry = schedule_matches[0]
    parent, children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
        repository_root=repository_root, config_path=config_path,
        schedule_path=Path(entry["schedule_path"]) if entry.get("schedule_path") else None)
    campaign, _ = resolve_campaign(config_path, repository_root, schedule_entry=schedule_entry)
    costs = load_cost_inputs(Path(entry["cost_inputs_path"]))
    paid_request, paid_plan = build_admission_request(campaign=campaign, parent=parent,
        children=children, costs=costs, runtime=runtime,
        controller_session_id=stage["controller_session_id"])
    from cloud_network_benchmark.financial_controls import digest, financial_binding
    now = driver.clock.utc_now().replace(microsecond=0)
    valid_until = now + timedelta(days=3)
    finance_card.update(batch_id="diagnostic-day-v1", stage_id=stage["stage_id"],
        ledger_scope_id=stage["scope_id"], approved_by="SYNTHETIC-OFFLINE-TEST",
        approved_at=(datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc).isoformat()
            if selected_day_profile == DAY_27H_PROFILE else
            datetime(2026, 11, 30, 7, 44, 19, 962000, tzinfo=timezone.utc).isoformat()),
        valid_from=(datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc).isoformat()
            if selected_day_profile == DAY_27H_PROFILE else
            datetime(2026, 11, 30, 7, 44, 19, 962000, tzinfo=timezone.utc).isoformat()),
        valid_until=valid_until.isoformat(), approved_run_count=3,
        entries=[financial_binding(paid_plan, paid_request)])
    finance_card["caps"].update(project_eur="300", working_eur="240", protected_eur="60",
        personal_cash_eur="240", run_eur="10", batch_eur="240", stage_eur="240",
        providers_eur={provider: "75" for provider in entry["run_ids"]})
    price_payload = json.loads(Path(entry["cost_inputs_path"]).read_text())
    price_checked = datetime.fromisoformat(price_payload["prices_checked_on"]).replace(tzinfo=timezone.utc)
    finance_card["price"] = {"path": str(entry["cost_inputs_path"]),
        "sha256": hashlib.sha256(Path(entry["cost_inputs_path"]).read_bytes()).hexdigest(),
        "official_urls": ["https://example.invalid/SYNTHETIC-DAY-PRICE"],
        "checked_at": price_checked.isoformat(), "valid_until": valid_until.isoformat()}
    finance_card["fx"].update(checked_at=now.isoformat(), valid_until=valid_until.isoformat())
    fx_payload = json.loads(Path(finance_card["fx"]["path"]).read_text())
    fx_payload.update(checked_at=now.isoformat(), valid_until=valid_until.isoformat())
    Path(finance_card["fx"]["path"]).write_text(json.dumps(fx_payload, sort_keys=True) + "\n")
    finance_card["fx"]["sha256"] = hashlib.sha256(Path(finance_card["fx"]["path"]).read_bytes()).hexdigest()
    finance_card["external_liabilities"].update(checked_at=now.isoformat(), valid_until=valid_until.isoformat())
    external_payload = json.loads(Path(finance_card["external_liabilities"]["path"]).read_text())
    archive_cost_eur = "0.25" if lifetime_profile else "0"
    external_total_eur = (Decimal("0.06") + Decimal(archive_cost_eur)
        if lifetime_profile else Decimal(archive_cost_eur))
    external_payload.update(ledger_scope_id=stage["scope_id"], currency="EUR",
        gross_eur=str(external_total_eur), personal_cash_eur=str(external_total_eur),
        excludes_this_ledger=True)
    finance_card["other_gross_eur"] = str(external_total_eur)
    finance_card["other_personal_cash_eur"] = str(external_total_eur)
    Path(finance_card["external_liabilities"]["path"]).write_text(json.dumps(external_payload, sort_keys=True) + "\n")
    finance_card["external_liabilities"]["sha256"] = hashlib.sha256(
        Path(finance_card["external_liabilities"]["path"]).read_bytes()).hexdigest()
    rejected_exit, _rejected_result, _rejected_error = campaign_command([
        "activate", "--draft", str(output), "--stage-id", stage["stage_id"],
        "--settings", str(settings_path), "--execute"])
    assert rejected_exit == 2
    assert not (Path(stage["state_root"]) / stage["stage_id"] / "activated-stage.json").exists()
    assert all(not Path(path).exists() for path in stage["approval_refs"].values())
    assert not dispatch_evidence
    if lifetime_profile:
        from dataclasses import replace
        from cloud_network_benchmark.financial_controls import (
            Source, digest, provider_liability)
        rate = Decimal(finance_card["fx"]["conservative_eur_per_unit"]) * (
            Decimal("1") + Decimal(finance_card["fx_card_fee_rate"]))
        provider_costs = {provider: str(provider_liability(
            paid_plan.cost_envelopes[provider]["components"], rate,
            Decimal(finance_card["fixed_fees_eur"])))
            for provider in ("aws", "azure", "gcp")}
        archive = Decimal(archive_cost_eur)
        case_total = sum((Decimal(value) for value in provider_costs.values()), Decimal("0")) + archive
        source_rows = settings["pricing"]["day_financial_sources"]
        scope_path = day_finance_root / "SYNTHETIC-DAY-operator-scope.json"
        scope_payload = {"schema_version": 1, "kind": "operator-finalized-day-financial-scope",
            "grant_identity_sha256": __import__("cloud_network_benchmark.financial_controls",
                fromlist=["_DAY_DIRECTIVE_TEXT_SHA256"])._DAY_DIRECTIVE_TEXT_SHA256,
            "instruction_source_sha256": source_rows["directive"]["sha256"],
            "standing_policy_text_sha256": __import__("cloud_network_benchmark.financial_controls",
                fromlist=["_DAY_STANDING_POLICY_TEXT_SHA256"])._DAY_STANDING_POLICY_TEXT_SHA256,
            "ceiling_source_sha256": source_rows["o32_ceiling"]["sha256"],
            "binding_sha256": digest(financial_binding(paid_plan, paid_request)),
            "profile_id": selected_day_profile,
            "case_limit_eur": ("90" if selected_day_profile == DAY_27H_PROFILE else "85"),
            "provider_costs_eur": provider_costs, "archive_cost_eur": str(archive),
            "case_total_eur": str(case_total), "archive_in_other_liabilities": True,
            "scope_id": stage["scope_id"], "stage_id": stage["stage_id"],
            "batch_id": finance_card["batch_id"], "campaign_id": paid_request.campaign_id,
            "config_id": paid_request.config_id, "run_ids": dict(entry["run_ids"]),
            "operator_finalized_at_utc": now.isoformat(),
            **({"numeric_agreement_source_sha256": numeric_agreement_ref["sha256"],
                "agreed_expected_case_eur": "34.96"}
                if selected_day_profile == DAY_27H_PROFILE else {})}
        scope_path.write_text(json.dumps(scope_payload, sort_keys=True) + "\n")
        scope_ref = {"path": str(scope_path),
            "sha256": hashlib.sha256(scope_path.read_bytes()).hexdigest()}
        finance_card.update(day_directive_source=source_rows["directive"],
            day_scope_source=scope_ref, day_o9_budget_source=source_rows["o9_budget"],
            day_o16_ceiling_source=source_rows["o16_ceiling"],
            day_o32_ceiling_source=source_rows["o32_ceiling"],
            shared_history_snapshot=source_rows["shared_history"],
            **({"day_numeric_agreement_source": numeric_agreement_ref}
                if selected_day_profile == DAY_27H_PROFILE else {}))
        day_case_limit = "90" if selected_day_profile == DAY_27H_PROFILE else "85"
        finance_card["caps"].update(project_eur="1000", working_eur="1000",
            protected_eur="0", personal_cash_eur="1000", run_eur=day_case_limit,
            batch_eur=day_case_limit, stage_eur=day_case_limit,
            providers_eur={provider: "1000" for provider in entry["run_ids"]})
        if lifetime_profile:
            from copy import deepcopy
            from cloud_network_benchmark.financial_controls import FinancialError, validate_authority
            def assert_day_card_rejected(label, mutate, *, scope_update=None):
                candidate = deepcopy(finance_card)
                if scope_update is not None:
                    candidate_scope = dict(scope_payload)
                    candidate_scope.update(scope_update)
                    candidate_scope_path = day_finance_root / f"SYNTHETIC-DAY-invalid-{label}.json"
                    candidate_scope_path.write_text(json.dumps(candidate_scope, sort_keys=True) + "\n")
                    candidate["day_scope_source"] = {"path": str(candidate_scope_path),
                        "sha256": hashlib.sha256(candidate_scope_path.read_bytes()).hexdigest()}
                mutate(candidate)
                candidate_path = day_finance_root / f"SYNTHETIC-DAY-invalid-card-{label}.json"
                candidate_path.write_text(json.dumps(candidate, sort_keys=True) + "\n")
                candidate_ref = {"source_path": str(candidate_path),
                    "source_sha256": hashlib.sha256(candidate_path.read_bytes()).hexdigest()}
                try:
                    validate_authority(candidate_ref, binding=financial_binding(paid_plan, paid_request),
                        scope_id=stage["scope_id"], now=now,
                        end=now + timedelta(seconds=paid_request.lifetime_cap_seconds))
                except FinancialError:
                    return
                pytest.fail(f"invalid synthetic DAY card unexpectedly passed: {label}")
            assert_day_card_rejected("missing-directive",
                lambda card: card.update(day_directive_source=None))
            assert_day_card_rejected("o32-only",
                lambda card: card.update(day_directive_source=None, day_scope_source=None))
            assert_day_card_rejected("cal-reuse",
                lambda card: card.update(cal_prior_budget_amendment=source_rows["o9_budget"]))
            assert_day_card_rejected("scope-source-tamper",
                lambda card: card["day_scope_source"].update(sha256="0" * 64))
            assert_day_card_rejected("over-case", lambda _card: None,
                scope_update={"case_total_eur": str(Decimal(day_case_limit) + Decimal("0.01"))})
            assert_day_card_rejected("over-project",
                lambda card: card["caps"].update(project_eur="1000.01"))
            assert_day_card_rejected("over-cash",
                lambda card: card["caps"].update(personal_cash_eur="1000.01"))
    finance_path.write_text(json.dumps(finance_card, sort_keys=True) + "\n")
    if lifetime_profile:
        authority_sha = hashlib.sha256(finance_path.read_bytes()).hexdigest()
        paid_plan = replace(paid_plan, prerequisites={**paid_plan.prerequisites,
            "paid_authorization": {"source_path": str(finance_path),
                "source_sha256": authority_sha}})
        review_path = day_finance_root / "SYNTHETIC-DAY-cost-review.txt"
        review_path.write_text("SYNTHETIC NONAUTHORIZING reviewed DAY price input\n")
        cost_input = load_cost_inputs(Path(entry["cost_inputs_path"]))
        review = {"evidence_id": "SYNTHETIC-DAY-COST-REVIEW",
            "source_path": str(review_path),
            "source_sha256": hashlib.sha256(review_path.read_bytes()).hexdigest(),
            "reviewed_payload_sha256": cost_input.payload_sha256,
            "scope_id": stage["scope_id"], "status": "reviewed"}
        from cloud_network_benchmark.financial_controls import validate_paid_financial_plan
        external_snapshot = validate_paid_financial_plan(paid_plan, paid_request,
            scope_id=stage["scope_id"], now=now)
        assert external_snapshot["external_gross_eur"] == str(external_total_eur)
        day_finance_book.utc_now = driver_clock.utc_now
        reconciled = day_finance_book.reconcile_cost_source(cost_input, review,
            day_financial_amendment={"operator_scope_source": scope_ref,
                "expected_closed_ledger": day_finance_baseline,
                "financial_authorization_sha256": authority_sha,
                "normalized_cost_sha256": cost_input.payload_sha256},
            financial_plans=[(paid_plan, paid_request)])
        assert reconciled["funding_remaining"]["primary"] != "0.001"
        assert reconciled["reservations"][prior_reservation_id]["cleanup_open"] is False
        if selected_day_profile == DAY_27H_PROFILE:
            remaining_usd = sum((Decimal(value) for value in
                reconciled["funding_remaining"].values()), Decimal("0"))
            spent_usd = sum((Decimal(row.get("incurred_usd", "0")) for row in
                reconciled["reservations"].values()), Decimal("0"))
            active_usd = sum((max(Decimal(row["reserved_cost_usd"])
                - Decimal(row.get("incurred_usd", "0"))
                - Decimal(row.get("released_usd", "0")), Decimal("0"))
                for row in reconciled["reservations"].values()), Decimal("0"))
            commitment_usd = active_usd + spent_usd + remaining_usd
            assert Decimal(paid_request.estimated_cost_usd.value).quantize(
                Decimal("0.0001")) == Decimal("66.8102")
            assert {key: Decimal(value) for key, value in paid_plan.funding.items()} == {
                "primary": Decimal("51.39238131943406957333333333"),
                "uncertainty": Decimal("15.417714395830220872"),
                "tax": Decimal("0")}
            assert remaining_usd == Decimal("66.81009571526429044533333333")
            assert commitment_usd == Decimal("847.3793578483842904453333333")
            from cloud_network_benchmark.financial_controls import (
                has_day_financial_authority, legacy_usd_budget_exceeded)
            assert has_day_financial_authority(external_snapshot, now=driver_clock.utc_now())
            assert not legacy_usd_budget_exceeded(commitment_usd, external_snapshot,
                now=driver_clock.utc_now())
            altered = dict(external_snapshot)
            altered["day_grant_identity_sha256"] = "0" * 64
            assert not has_day_financial_authority(altered, now=driver_clock.utc_now())
            assert legacy_usd_budget_exceeded(commitment_usd, altered,
                now=driver_clock.utc_now())
            foreign_scope = dict(external_snapshot)
            foreign_scope["scope_id"] = "SYNTHETIC-FOREIGN-LEDGER"
            assert not has_day_financial_authority(foreign_scope, now=driver_clock.utc_now())
            stale_binding = dict(external_snapshot)
            stale_binding["binding"] = {**external_snapshot["binding"],
                "stage_id": "SYNTHETIC-OTHER-STAGE"}
            assert not has_day_financial_authority(stale_binding, now=driver_clock.utc_now())
            stale_history = dict(external_snapshot)
            stale_history["shared_history_snapshot"] = {"kind": "changed"}
            assert not has_day_financial_authority(stale_history, now=driver_clock.utc_now())
            assert legacy_usd_budget_exceeded(commitment_usd, None,
                now=driver_clock.utc_now())
            assert not has_day_financial_authority(external_snapshot,
                now=driver_clock.utc_now() + timedelta(days=4))
            assert legacy_usd_budget_exceeded(commitment_usd, external_snapshot,
                now=driver_clock.utc_now() + timedelta(days=4))
        assert reconciled["reservations"][prior_reservation_id]["provider_billing"] == (
            baseline_state["reservations"][prior_reservation_id]["provider_billing"])
        assert external_snapshot["external_gross_eur"] == "0.31"
        assert hashlib.sha256(json.dumps(reconciled["reservations"][prior_reservation_id],
            sort_keys=True, separators=(",", ":")).encode()).hexdigest() == prior_record_sha
        assert reconciled["source_history"][-1]["day_current_history_funding"][
            "no_reserve_release_or_hold_reset"] is True
        from cloud_network_benchmark.financial_controls import FinancialError, check_shared_finances
        tampered_history = deepcopy(reconciled)
        tampered_history["source_history"][0]["sha256"] = "0" * 64
        with pytest.raises(FinancialError) as stale_history:
            check_shared_finances(tampered_history, external_snapshot, remaining_usd=Decimal("0"))
        assert stale_history.value.reason == "financial_shared_history_stale"
        replay_state = day_finance_book.inspect()
        replay = day_finance_book.reconcile_cost_source(cost_input, review,
            day_financial_amendment={"operator_scope_source": scope_ref,
                "expected_closed_ledger": day_finance_baseline,
                "financial_authorization_sha256": authority_sha,
                "normalized_cost_sha256": cost_input.payload_sha256},
            financial_plans=[(paid_plan, paid_request)])
        assert replay == replay_state
        assert len(replay["source_history"]) == len(replay_state["source_history"])
        assert hashlib.sha256(json.dumps(replay["reservations"][prior_reservation_id],
            sort_keys=True, separators=(",", ":")).encode()).hexdigest() == prior_record_sha
    import cloud_network_benchmark.financial_controls as financial_controls
    original_validate_authority = financial_controls.validate_authority
    def inspect_authority(reference, **kwargs):
        try:
            return original_validate_authority(reference, **kwargs)
        except financial_controls.FinancialError as exc:
            actual = kwargs["binding"]
            approved = json.loads(finance_path.read_text())["entries"][0]
            differences = {key: (approved.get(key), actual.get(key)) for key in set(approved) | set(actual)
                if approved.get(key) != actual.get(key)}
            raise AssertionError(f"synthetic financial binding mismatch {exc}: {differences}") from exc
    monkeypatch.setattr(financial_controls, "validate_authority", inspect_authority)
    request.addfinalizer(lambda: Path(output.with_suffix(output.suffix + f".{stage['stage_id']}.consumed.json")).unlink(missing_ok=True))
    if lifetime_profile == DAY_27H_PROFILE:
        cleanup_scope_ref = stage["azure_auxiliary_cleanup_scope"]
        cleanup_scope_path = Path(cleanup_scope_ref["path"])
        cleanup_scope = json.loads(cleanup_scope_path.read_text(encoding="utf-8"))
        assert cleanup_scope["profile"] == "diagnostic_day_27h"
        assert {owner["entry_id"] for owner in cleanup_scope["owners"]} == {"DAY"}
        cleanup_decision = tmp_path / "SYNTHETIC-DAY-azure-cleanup-decision.txt"
        cleanup_decision.write_text(
            "SYNTHETIC NONAUTHORIZING offline fixture for exact DAY-owned auxiliary cleanup\n",
            encoding="utf-8")
        cleanup_card_path = Path(cleanup_scope_ref["card_path"])
        cleanup_now = datetime.now(timezone.utc).replace(microsecond=0)
        cleanup_card = {"schema_version": 1, "approval_status": "approved",
            "action": "delete_exact_auto_created_network_watcher_and_empty_parent",
            "profile": cleanup_scope["profile"], "cohort_id": cleanup_scope["cohort_id"],
            "subscription_id": cleanup_scope["subscription_id"], "region": cleanup_scope["region"],
            "resource_group_id": cleanup_scope["resource_group_id"],
            "watcher_id": cleanup_scope["watcher_id"],
            "cohort_manifest_path": str(cleanup_scope_path),
            "cohort_manifest_sha256": cleanup_scope_ref["sha256"],
            "owners": cleanup_scope["owners"],
            "expected_watcher_create_caller": "00000000-0000-0000-0000-000000000001",
            "expected_owned_write_caller": "00000000-0000-0000-0000-000000000002",
            "maximum_leaf_deletes": 1, "maximum_group_deletes": 1,
            "source_path": str(cleanup_scope_path), "source_sha256": cleanup_scope_ref["sha256"],
            "decision_source_path": str(cleanup_decision),
            "decision_source_sha256": hashlib.sha256(cleanup_decision.read_bytes()).hexdigest(),
            "approved_by": "synthetic-offline-test", "approved_at_utc": cleanup_now.isoformat(),
            "not_before_utc": (cleanup_now - timedelta(minutes=1)).isoformat(),
            "not_after_utc": (cleanup_now + timedelta(days=30)).isoformat()}
        cleanup_card_path.write_text(json.dumps(cleanup_card, sort_keys=True) + "\n",
            encoding="utf-8")
    if lifetime_profile == DAY_27H_PROFILE:
        settings["approvals"]["paid_authorization"] = {"confirmed": True,
            "source": str(finance_path)}
        settings["approvals"]["quota_review"] = final_quota_review
        settings_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    activate_exit, activated, activate_error = campaign_command([
        "activate", "--draft", str(output), "--stage-id", stage["stage_id"],
        "--settings", str(settings_path), "--execute"])
    assert activate_exit == 0, activate_error
    assert isinstance(activated, dict), (activate_error,
        (tmp_path / "day-campaign-command-last.txt").read_text(encoding="utf-8"))
    assert activated["status"] == "dispatched"
    assert dispatch_evidence["decision"].state == "reserved"
    assert dispatch_evidence["run_ids"] == entry["run_ids"]
    persisted = json.loads((Path(stage["state_root"]) / stage["stage_id"] / "prepared-stage.json").read_text(encoding="utf-8"))
    assert persisted["entries"][0]["run_ids"] == stage["entries"][0]["run_ids"]
    assert persisted["entries"][0]["runtime_config_sha256"] == stage["entries"][0]["runtime_config_sha256"]
    assert dispatch_evidence["activation_financial_binding_sha256"] == persisted["authorization_binding_sha256"]
    activated_runtime, activated_parent, activated_children, activated_request, activated_plan = load_entry(
        persisted, persisted["entries"][0], repository_root)
    assert {provider: child.run_id for provider, child in activated_children.items()} == entry["run_ids"]
    assert activated_request.campaign_id == dispatch_evidence["campaign_id"]
    assert activated_plan.resolved_campaign.mode == "diagnostic_day"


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
    assert Path(stage['cost_input_path']).parent == Path(settings['state_root'])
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


def test_source_bound_calibration_independent_ready_disables_peer_archive_barrier(
        repository_root, tmp_path, monkeypatch, request):
    """The opted-in CAL route keeps archive work local to each provider."""
    import cloud_network_benchmark.calibration_plan_authority as cal_authority
    from cloud_network_benchmark.lifecycle_remote import build_provider_remote_stages
    from cloud_network_benchmark.validation_profiles import CALIBRATION_PROFILE

    source = {"kind": "genuine-human-CAL-replacement-automatic-plan-and-independent-start-decision",
        "does_not_apply_funding_or_launch": True,
        "bounded_operator_interpretation": {"replacement_paid_CAL_executions": 1,
            "same_all_cloud_S1_profile": True, "resource_lifetime_seconds": 5100,
            "provider_case_max_eur": "8", "new_archive_max_eur": "1.44",
            "complete_case_max_eur": "9.44", "total_and_cumulative_cash_ceiling_eur": "1000",
            "new_reserve_release_eur": "0", "automatic_saved_plan_checks_for_exact_CAL_scope": True,
            "deterministic_saved_plan_checks_required_for_future_launches": True,
            "manual_or_chat_review_fallback_allowed": False,
            "independently_ready_protected_CAL_clouds_may_start": True,
            "prior_CAL09_liabilities_remain_unknown_and_retained": True}}
    source_path = tmp_path / "genuine-CAL-instruction-fixture.json"
    source_path.write_text(json.dumps(source, sort_keys=True), encoding="utf-8")
    source_sha = hashlib.sha256(source_path.read_bytes()).hexdigest()
    monkeypatch.setattr(cal_authority, "SOURCE_SHA256", source_sha)
    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    lower = (now + timedelta(days=2)).isoformat()
    window = {"not_before_utc": lower,
        "not_after_utc": (datetime.fromisoformat(lower) + timedelta(hours=5)).isoformat()}
    settings["stage_inputs"]["calibration"].update(workflow_profile=CALIBRATION_PROFILE,
        execution_window_utc=window, dispatch_window_utc=dict(window),
        start_policy="independent_ready")
    settings["stage_inputs"]["calibration"].pop("allowance", None)
    settings["pricing"]["workflow_profiles"] = [CALIBRATION_PROFILE]
    settings["calibration_plan_authority_source"] = {"path": str(source_path), "sha256": source_sha}
    stage = prepare_stage({"stage": "calibration"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    register_generated_cleanup(stage, request)
    entry = stage["entries"][0]
    runtime = load_runtime_config(Path(entry["runtime_config_path"]),
        allow_missing_approval_evidence=True)
    assert runtime["measurement_start_barrier"]["start_policy"] == "independent_ready"
    assert runtime["calibration_manual_review_fallback"] is False
    assert runtime["calibration_plan_authority_source"] == settings["calibration_plan_authority_source"]
    runtime_path = Path(entry["runtime_config_path"])
    frozen_runtime = runtime_path.read_text(encoding="utf-8")
    changed_runtime = json.loads(frozen_runtime)
    changed_runtime["calibration_manual_review_fallback"] = True
    runtime_path.write_text(json.dumps(changed_runtime), encoding="utf-8")
    with pytest.raises(ValueError, match="fallback to be explicitly disabled"):
        load_runtime_config(runtime_path, allow_missing_approval_evidence=True)
    runtime_path.write_text(frozen_runtime, encoding="utf-8")

    parent, children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
        repository_root=repository_root, config_path=Path(entry["config_path"]))
    campaign, _ = resolve_campaign(Path(entry["config_path"]), repository_root)
    import cloud_network_benchmark.post_measurement_barrier as barriers
    def forbidden_cross_cloud_barrier(_spec):
        raise AssertionError("CAL replacement created a cross-cloud start/archive barrier")
    monkeypatch.setattr(barriers, "PostMeasurementBarrier", forbidden_cross_cloud_barrier)
    runtime["calibration_plan_authority"] = {"authority_type": cal_authority.AUTHORITY_TYPE}
    for provider in children:
        stages = build_provider_remote_stages(provider=provider, campaign=campaign,
            parent=parent, children=children, runtime=runtime, ledger=None,
            reservation=None, runner=None, clock=Clock(), repository_root=repository_root,
            recovery_path=tmp_path / f"replacement-{provider}-recovery.json",
            archive_sink={"archive_root": str(tmp_path / "replacement-archive")})
        assert callable(stages.measure) and callable(stages.close) and callable(stages.retrieve)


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


def test_cal_s1_generates_one_non_authorizing_frozen_parent_with_separate_700_path(
        repository_root, tmp_path, monkeypatch, request):
    import cloud_network_benchmark.financial_controls as fc
    from cloud_network_benchmark.campaign_inputs import activate_prepared_stage
    from cloud_network_benchmark.validation_profiles import CALIBRATION_PROFILE, PROFILE_SPECS

    settings=operator_settings(tmp_path,repository_root,monkeypatch)
    now=datetime.now(timezone.utc).replace(microsecond=0)
    lower=(now+timedelta(days=2)).isoformat()
    window={'not_before_utc':lower,
        'not_after_utc':(datetime.fromisoformat(lower)+timedelta(hours=5)).isoformat()}
    _configure_fixed_calibration_profile(settings, window)
    settings['approvals']['calibration_authorized']['fields']={
        'execution_window_utc':window,'dispatch_window_utc':dict(window)}
    settings['pricing']['funding'].update(primary='330',total_limit='300',working_limit='250',protected_buffer='50')
    settings['pricing'].update(
        cal_total_ceiling_amendment={'path':str(tmp_path/'synthetic-O32.json'),
            'sha256':'096d67c88343457cd31a8918d8f3ecdbe53c8d4ec40fcce9d2101c370928015c'},
        cal_ceiling_amendment={'path':str(tmp_path/'synthetic-O16.json'),
            'sha256':'b2708f3ebd23291006404f52bf93b79058c06c5bdcf20d391c1e8b43324c41e8'},
        cal_prior_budget_amendment={'path':str(tmp_path/'synthetic-O9.json'),
            'sha256':'ef76e9f7d1ee5473e69dd37b2d04ab163e519da8a6d4473dcc7d549a96866305'},
        cal_s1_scope={'batch_id':'SYNTHETIC-CAL-S1','scope_id':settings['ledger']['scope_id']})
    monkeypatch.setattr(fc,'validate_o9_budget_amendment_source',lambda *_a,**_k:None)
    monkeypatch.setattr(fc,'validate_o16_ceiling_amendment_source',lambda *_a,**_k:None)
    monkeypatch.setattr(fc,'validate_o32_total_ceiling_amendment_source',lambda *_a,**_k:None)
    stage=prepare_stage({'stage':'calibration'},settings,repository_root,
        Path(settings['state_root']),Path(settings['results_root']),Clock(),draft=True)
    register_generated_cleanup(stage,request)
    assert stage['status']=='DRAFT_UNAPPROVED'
    assert len(stage['entries'])==1
    entry=stage['entries'][0]
    assert entry['entry_id']=='CAL-S1' and set(entry['run_ids'])=={'aws','azure','gcp'}
    assert all(len(set(entry['run_ids'].values()))==3 for _ in [0])
    config=yaml.safe_load(Path(entry['config_path']).read_text())
    assert config['config_id']=='exp-001-calibration'
    assert config['admission']['workflow_profile']==CALIBRATION_PROFILE
    assert config['admission']['lifetime_cap_seconds']==PROFILE_SPECS[CALIBRATION_PROFILE]['cap_seconds']
    from cloud_network_benchmark.admission import load_cost_inputs
    cost_input=load_cost_inputs(Path(stage['cost_input_path']))
    profile_binding=cost_input.payload['workflow_profiles'][0]
    assert profile_binding['profile_id']==CALIBRATION_PROFILE
    assert profile_binding['lifetime_cap_seconds']==PROFILE_SPECS[CALIBRATION_PROFILE]['cap_seconds']
    assert profile_binding['allowance']==PROFILE_SPECS[CALIBRATION_PROFILE]['allowance']
    assert Path(stage['cost_input_path']).parent.name==stage['stage_id']
    assert not any(Path(path).exists() for path in stage['approval_refs'].values())
    with pytest.raises(ValueError,match='draft prerequisites remain incomplete'):
        activate_prepared_stage(stage,settings,repository_root,
            preflight=lambda *_a,**_k:pytest.fail('unapproved CAL reached financial preflight'))


def test_cal_s1_frozen_activation_reaches_f11_with_synthetic_sources_only(
        repository_root,tmp_path,monkeypatch,request):
    import cloud_network_benchmark.financial_controls as fc
    from cloud_network_benchmark.campaign_inputs import activate_prepared_stage
    from cloud_network_benchmark.financial_controls import digest, financial_binding
    from cloud_network_benchmark.validation_profiles import CALIBRATION_PROFILE
    from cloud_network_benchmark.admission import BudgetLedger, load_cost_inputs
    from cloud_network_benchmark.contracts.admission import ExpiryEvidence, ExpiryRequest
    from cloud_network_benchmark.contracts.common import Evidence, Provider, StructuredEvidence

    settings=operator_settings(tmp_path,repository_root,monkeypatch)
    now=datetime.now(timezone.utc).replace(microsecond=0)
    start=now+timedelta(minutes=3)
    window={'not_before_utc':start.isoformat(),
        'not_after_utc':(start+timedelta(hours=5)).isoformat()}
    _configure_fixed_calibration_profile(settings, window)
    settings['approvals']['calibration_authorized']['fields']={
        'execution_window_utc':window,'dispatch_window_utc':dict(window)}
    settings['pricing']['funding']['primary']='330'
    o16={'path':str(tmp_path/'synthetic-O16.json'),
        'sha256':'b2708f3ebd23291006404f52bf93b79058c06c5bdcf20d391c1e8b43324c41e8'}
    o9={'path':str(tmp_path/'synthetic-O9.json'),
        'sha256':'ef76e9f7d1ee5473e69dd37b2d04ab163e519da8a6d4473dcc7d549a96866305'}
    o32_path=tmp_path/'SYNTHETIC-nonauthorizing-O32-fixture.json'
    o32_path.write_text(json.dumps({'kind':'SYNTHETIC-NONAUTHORIZING-O32-TEST-FIXTURE',
        'authorization':False},sort_keys=True))
    o32={'path':str(o32_path),'sha256':hashlib.sha256(o32_path.read_bytes()).hexdigest()}
    settings['pricing'].update(cal_ceiling_amendment=o16,cal_prior_budget_amendment=o9,
        cal_total_ceiling_amendment=o32,
        cal_s1_scope={'batch_id':'SYNTHETIC-CAL-S1','scope_id':settings['ledger']['scope_id']})
    monkeypatch.setattr(fc,'validate_o9_budget_amendment_source',lambda *_a,**_k:None)
    monkeypatch.setattr(fc,'validate_o16_ceiling_amendment_source',lambda *_a,**_k:None)
    monkeypatch.setattr(fc,'validate_o32_total_ceiling_amendment_source',lambda *_a,**_k:None)
    stage=prepare_stage({'stage':'calibration'},settings,repository_root,
        Path(settings['state_root']),Path(settings['results_root']),Clock(),draft=True)
    register_generated_cleanup(stage,request)
    entry=stage['entries'][0]
    _runtime,_parent,_children,admission,plan=load_entry(stage,entry,repository_root,
        allow_missing_approval_evidence=True)
    binding=financial_binding(plan,admission)
    caps={'project_eur':'700','working_eur':'600','protected_eur':'100',
        'personal_cash_eur':'600','run_eur':'8','batch_eur':'9.44','stage_eur':'9.44',
        'providers_eur':{'aws':'8','azure':'8','gcp':'8'}}
    valid_until=(now+timedelta(hours=8)).isoformat()
    official=['https://example.invalid/SYNTHETIC-NONAUTHORIZING']
    price={'path':entry['cost_inputs_path'],'sha256':binding['cost_sha256'],
        'official_urls':official,'checked_at':now.isoformat(),'valid_until':valid_until}
    fx_path=tmp_path/'SYNTHETIC-cal-fx.json'
    fx_data={'checked_at':now.isoformat(),'valid_until':valid_until,'official_urls':official,
        'currency':'USD','budget_currency':'EUR','conservative_eur_per_unit':'1.01'}
    fx_path.write_text(json.dumps(fx_data,sort_keys=True))
    fx={**fx_data,'path':str(fx_path),'sha256':hashlib.sha256(fx_path.read_bytes()).hexdigest()}
    external_path=tmp_path/'SYNTHETIC-cal-external.json'
    external_data={'checked_at':now.isoformat(),'valid_until':valid_until,'official_urls':official,
        'ledger_scope_id':settings['ledger']['scope_id'],'currency':'EUR','gross_eur':'50',
        'personal_cash_eur':'50','excludes_this_ledger':True}
    external_path.write_text(json.dumps(external_data,sort_keys=True))
    external=_checked_source_reference(external_path,official,now.isoformat(),valid_until)
    o32={'path':str(o32_path),'sha256':hashlib.sha256(o32_path.read_bytes()).hexdigest()}
    card={'schema_version':1,'kind':'explicit-human-paid-approval',
        'evidence_id':'SYNTHETIC-CAL-DECISION-NOT-REAL','approved_by':'SYNTHETIC-TEST-ONLY',
        'approved_at':now.isoformat(),'valid_from':now.isoformat(),'valid_until':valid_until,
        'currency':'EUR','ledger_scope_id':settings['ledger']['scope_id'],
        'batch_id':'SYNTHETIC-CAL-S1','stage_id':stage['stage_id'],'approved_run_count':3,
        'entries':[binding],'caps':caps,'price':price,'fx':fx,'external_liabilities':external,
        'cal_ceiling_amendment':o16,'cal_prior_budget_amendment':o9,
        'continuation_total_ceiling_amendment':o32,
        'other_gross_eur':'50','other_personal_cash_eur':'50','fx_card_fee_rate':'0.01',
        'fixed_fees_eur':'0.01','funding_treatment':'full-personal-cash-no-offsets'}
    approval={'schema_version':1,'kind':'genuine-human-cal-s1-paid-approval',
        'approved_by':'Katya','evidence_id':card['evidence_id'],
        'approved_at':card['approved_at'],'valid_from':card['valid_from'],'valid_until':card['valid_until'],
        'dispatch_performed':False,'funding_applied':False,'ledger_mutated':False,
        'reserve_release_eur':'0','case_max_eur':'9.44',
        'o16_ceiling_amendment_sha256':o16['sha256'],
        'o9_prior_budget_sha256':o9['sha256'],
        'o32_total_ceiling_amendment_sha256':o32['sha256'],
        'scope':{'batch_id':card['batch_id'],'stage_id':card['stage_id'],
            'ledger_scope_id':card['ledger_scope_id'],'entry':binding,'approved_run_count':3,
            'provider_runs':3,'vms_per_provider':2,'one_parent':True,'one_attempt':True,
            'workflow_profile':CALIBRATION_PROFILE,'mode':'calibration','config_id':'exp-001-calibration',
            'lifetime_seconds':5100,'execution_window_utc':window,'dispatch_window_utc':window,
            'no_acceptance_day_week_or_failure_scope':True},'caps':caps,
        'no_new_reserve_or_hold_reset':True}
    approval_path=tmp_path/'SYNTHETIC-cal-approval.json'
    approval_path.write_text(json.dumps(approval,sort_keys=True))
    card['cal_approval']={'path':str(approval_path),
        'sha256':hashlib.sha256(approval_path.read_bytes()).hexdigest()}
    card_path=tmp_path/'SYNTHETIC-cal-card.json'
    card_path.write_text(json.dumps(card,sort_keys=True))
    assert binding['config_id']=='exp-001-calibration',binding
    assert binding['workflow_profile']==CALIBRATION_PROFILE,binding
    assert set(binding['run_ids'])=={'aws','azure','gcp'} and len(set(binding['run_ids'].values()))==3
    assert card['caps']['project_eur']=='700' and card['batch_id']!='fixed-pre-day-v1'
    settings['approvals']['paid_authorization']={'confirmed':True,'source':str(card_path),
        'sha256':hashlib.sha256(card_path.read_bytes()).hexdigest()}
    from cloud_network_benchmark.campaign_inputs import _reserve_release_policy
    _reserve_release_policy(settings,'calibration',draft=False,now=now)

    reserved=[]
    def preflight(candidate,*,runtime_configs):
        assert candidate['status']=='READY_FOR_ADMISSION'
        assert set(runtime_configs)=={'CAL-S1'}
        _rt,_p,_c,req,p=load_entry(stage,entry,repository_root,
            allow_missing_approval_evidence=True)
        fake_refs=dict(p.prerequisites)
        for key in ('f10_offline','quota_review','paid_acceptance','calibration_authorized'):
            fake_refs[key]={'evidence_id':'SYNTHETIC-NONAUTHORIZING','status':'synthetic only'}
        fake_refs['paid_authorization']={'source_path':str(card_path),
            'source_sha256':hashlib.sha256(card_path.read_bytes()).hexdigest()}
        p=__import__('dataclasses').replace(p,prerequisites=fake_refs)
        cost_input=load_cost_inputs(Path(stage['cost_input_path']))
        baseline_cost=load_cost_inputs(repository_root/'tests/fixtures/f11/cost-inputs.json')
        snapshot_book=BudgetLedger(tmp_path/'SYNTHETIC-closed-source-ledger.json',
            scope_id=stage['scope_id'],utc_now=lambda:now,monotonic_now=lambda:100.,
            controller_session_id='SYNTHETIC-CLOSED-SNAPSHOT')
        snapshot_book.initialize(baseline_cost)
        snapshot_bytes=snapshot_book.path.read_bytes()
        book=BudgetLedger(Path(stage['ledger_path']),scope_id=stage['scope_id'],
            utc_now=lambda:now,monotonic_now=lambda:100.,controller_session_id=stage['controller_session_id'])
        _copy_snapshot_to_initialized_temp_ledger(book,cost_input,snapshot_bytes)
        before=book.inspect()
        assert before['reservations']=={} and before['claims']=={} and before['events']=={}
        review_payload={'kind':'SYNTHETIC-TEMP-ONLY-COST-SOURCE-REVIEW',
            'reviewed_payload_sha256':cost_input.payload_sha256,'scope_id':stage['scope_id']}
        review_path=tmp_path/'SYNTHETIC-cal-source-review.json'
        review_path.write_text(json.dumps(review_payload,sort_keys=True))
        review={'evidence_id':'SYNTHETIC-TEMP-ONLY','source_path':str(review_path),
            'source_sha256':hashlib.sha256(review_path.read_bytes()).hexdigest(),
            'reviewed_payload_sha256':cost_input.payload_sha256,'scope_id':stage['scope_id'],
            'status':'reviewed'}
        reconciled=book.reconcile_cost_source(cost_input,review)
        assert reconciled['source_history'][:len(before['source_history'])]==before['source_history']
        assert reconciled['reservations']==before['reservations']
        monkeypatch.setattr(BudgetLedger,'_validate_gate_evidence',staticmethod(lambda *_a,**_k:None))
        monkeypatch.setattr('cloud_network_benchmark.admission._validate_paid_acceptance_evidence',lambda *_a,**_k:None)
        fc.validate_paid_financial_plan(p,req,scope_id=stage['scope_id'],now=now)
        result=book.reserve(req,plan=p)
        assert result.status=='reserved',result
        reservation_id=result.evidence.reservation_id.value
        registration_fit=book.check_stage_fit(reservation_id,stage='registration',remaining=p.allowance)
        assert registration_fit.eligible,registration_fit
        expiry_requests=[]
        expiry_evidence=[]
        for provider,run_id in p.child_identities.items():
            provider_enum=Provider(provider)
            trigger=result.evidence.expires_at.value-timedelta(
                seconds=p.allowance.provider_leads_seconds[provider])
            action='deallocate' if provider_enum is Provider.AZURE else 'stop'
            expiry_request=ExpiryRequest(schema_version=2,run_id=run_id,
                deployment_id=f'{run_id}-deployment',provider=provider_enum,action=action,
                expires_at=Evidence[datetime](value=trigger),
                reservation_id=Evidence[str](value=reservation_id),
                resource_namespace=p.namespaces[provider],target_selector=f'SYNTHETIC-{provider}')
            expiry_requests.append(expiry_request)
            expiry_evidence.append(ExpiryEvidence(schema_version=2,run_id=run_id,
                deployment_id=expiry_request.deployment_id,provider=provider_enum,action=action,
                state='registered',registration_id=Evidence[str](value=f'SYNTHETIC-{provider}-expiry'),
                registered_at=Evidence[datetime](value=now),expires_at=Evidence[datetime](value=trigger),
                target_selector=expiry_request.target_selector,
                provider_metadata=StructuredEvidence(value={'fixture':'synthetic registration boundary'})))
        creation_fit=book.claim_creation(reservation_id,provider=Provider.AWS,
            expiry_requests=expiry_requests,expiry_evidence=expiry_evidence)
        assert creation_fit.eligible and creation_fit.creation_granted,creation_fit
        retained_state=book.inspect()
        retained_record=retained_state['reservations'][reservation_id]
        assert retained_record['creation_claims']==['aws']
        current_financial=retained_record['financial']
        shared_snapshot={**current_financial,'gross_eur':'0','cash_eur':'0',
            'providers_eur':dict.fromkeys(current_financial['providers_eur'],'0')}
        from decimal import Decimal
        remaining_usd=sum((Decimal(value) for value in retained_state['funding_remaining'].values()),Decimal('0'))
        with pytest.raises(fc.FinancialError,match='financial_outstanding_liability'):
            fc.check_shared_finances({**retained_state,
                'cleanup_open':['SYNTHETIC-UNRELATED-PREDECESSOR']},shared_snapshot,
                remaining_usd=remaining_usd,current_reservation_id=reservation_id)
        with pytest.raises(fc.FinancialError,match='financial_outstanding_liability'):
            fc.check_shared_finances({**retained_state,
                'cleanup_blocked':['SYNTHETIC-UNRELATED-PREDECESSOR']},shared_snapshot,
                remaining_usd=remaining_usd,current_reservation_id=reservation_id)
        with pytest.raises(fc.FinancialError,match='financial_amendment_batch_consumed'):
            fc.check_shared_finances({**retained_state,'cleanup_open':[]},shared_snapshot,
                remaining_usd=remaining_usd)
        reserved.append((book,result))
    activated=activate_prepared_stage(stage,settings,repository_root,preflight=preflight)
    assert activated['status']=='READY_FOR_ADMISSION'
    assert len(reserved)==1 and len(reserved[0][0].inspect()['reservations'])==1
    assert reserved[0][0].inspect()['funding_remaining']=={'primary':'329.79','tax':'20','uncertainty':'25','replacements':'0'}


def test_precreation_cleanup_scope_includes_only_frozen_calibration_profile():
    from cloud_network_benchmark.precreation_cleanup import _entry, _supported_entry_scope

    assert _entry({"stages": [{"stage_id": "cal-1", "stage": "calibration",
        "entries": [{"entry_id": "CAL-S1"}]}]}, "cal-1", "CAL-S1")["entry_id"] == "CAL-S1"
    assert _supported_entry_scope(entry_id="CAL-S1", mode="calibration",
        scenario="same_zone", workflow_profile="all_cloud_calibration_v1",
        cap_seconds=5100, selected={"aws", "azure", "gcp"})
    for kwargs in (
            {"cap_seconds": 5101},
            {"workflow_profile": "other"},
            {"scenario": "cross_zone"},
            {"selected": {"aws", "gcp"}},
            {"entry_id": "V-S1"}):
        actual = {"entry_id": "CAL-S1", "mode": "calibration", "scenario": "same_zone",
            "workflow_profile": "all_cloud_calibration_v1", "cap_seconds": 5100,
            "selected": {"aws", "azure", "gcp"}}
        actual.update(kwargs)
        assert not _supported_entry_scope(**actual)
    with pytest.raises(ValueError, match="frozen S1/S3 acceptance or CAL-S1"):
        _entry({"stages": [{"stage_id": "cal-1", "stage": "acceptance",
            "entries": [{"entry_id": "CAL-S1"}]}]}, "cal-1", "CAL-S1")


def test_generated_week_freezes_the_bounded_source_hashed_pair_policy(repository_root, tmp_path, monkeypatch, request):
    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    settings["stage_inputs"]["week"]["first_day_utc"] = (
        datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()
    settings["stage_inputs"]["week"]["workflow_lifetime_cap_seconds"] = 1500
    settings["stage_inputs"]["week"]["allowance"]["provision_seconds"] = 600
    settings["pricing"]["components"] = {key: settings["pricing"]["components"][key] for key in ("s1", "s3")}
    settings["pricing"]["result_transfer"] = {key: settings["pricing"]["result_transfer"][key] for key in ("s1", "s3")}
    settings["pricing"]["workflow_profiles"] = ["all_cloud_calibration_v1"]
    settings["pricing"]["week_workflow_lifetime_cap_seconds"] = 1500
    settings["providers"]["aws"]["ami_ids"].update({
        "eu-north-1": "ami-084df9e6ad4622caf", "eu-west-2": "ami-0123456789abcdef1"})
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
    import yaml
    assert {yaml.safe_load(Path(entry["config_path"]).read_text())["admission"]["lifetime_cap_seconds"]
        for entry in stage["entries"]} == {1500}
    cost_payload = json.loads(Path(stage["cost_input_path"]).read_text())
    assert cost_payload["workflow_lifetime_cap_seconds"] == 1500
    assert set(cost_payload["provider_run_envelope_templates"]) == {"exp-001-short", "exp-003-short"}
    assert "workflow_profiles" not in cost_payload
    missing_selected = {**settings, "pricing": {**settings["pricing"],
        "components": {"s1": settings["pricing"]["components"]["s1"]},
        "result_transfer": {"s1": settings["pricing"]["result_transfer"]["s1"]}}}
    from cloud_network_benchmark.campaign_inputs import _cost_payload
    with pytest.raises(ValueError, match="pricing.components.s3"):
        _cost_payload(missing_selected, repository_root, stage="week")
    from cloud_network_benchmark.week_plan_authority import campaign_scope
    default_scope = campaign_scope(stage)
    assert default_scope["workflow_lifetime_cap_seconds"] == 1500
    for scoped_entry in default_scope["entries"]:
        parent_ref = scoped_entry["artifacts"]["parent_manifest_path"]
        parent = json.loads(Path(parent_ref["path"]).read_text())
        assert scoped_entry["campaign_id"] == parent["campaign_id"]
        prepared_entry = next(row for row in stage["entries"] if row["entry_id"] == scoped_entry["entry_id"])
        assert prepared_entry["frozen_parent_campaign_id"] == parent["campaign_id"]
    target_config = Path(stage["entries"][0]["config_path"])
    original_config_bytes = target_config.read_bytes()
    altered_config = yaml.safe_load(original_config_bytes)
    altered_config["admission"]["lifetime_cap_seconds"] = 1501
    target_config.write_text(yaml.safe_dump(altered_config, sort_keys=False))
    with pytest.raises(ValueError, match="exact explicit source-bound WEEK marker"):
        campaign_scope(stage)
    target_config.write_bytes(original_config_bytes)
    original_launches = {entry["entry_id"]: entry["launch_at"] for entry in stage["entries"]}
    ordered_slots = sorted({entry["launch_at"] for entry in stage["entries"]})
    next_slot = [entry for entry in stage["entries"] if entry["launch_at"] == ordered_slots[1]]
    too_close = (datetime.fromisoformat(ordered_slots[0].replace("Z", "+00:00"))
        + timedelta(seconds=1400)).isoformat()
    for entry in next_slot:
        entry["launch_at"] = too_close
    with pytest.raises(ValueError, match="overlaps an adjacent original launch window"):
        campaign_scope(stage)
    for entry in stage["entries"]:
        entry["launch_at"] = original_launches[entry["entry_id"]]


def test_rolling_dec9_week_generates_exact_future_56_and_binds_calendar_scope(repository_root, tmp_path, monkeypatch, request):
    from cloud_network_benchmark.campaign_inputs import ROLLING_DEC9_CALENDAR
    from cloud_network_benchmark.week_plan_authority import campaign_scope

    frozen_now = datetime(2026, 12, 1, 0, tzinfo=timezone.utc)
    settings = operator_settings(tmp_path, repository_root, monkeypatch, clock_now=frozen_now)
    settings["stage_inputs"]["week"]["first_day_utc"] = "2026-12-02"
    settings["stage_inputs"]["week"]["windows_utc"] = {
        "night": "00:00:00", "morning": "06:00:00",
        "afternoon": "12:00:00", "evening": "18:00:00"}
    settings["stage_inputs"]["week"]["workflow_lifetime_cap_seconds"] = 4200
    settings["stage_inputs"]["week"]["allowance"]["provision_seconds"] = 600
    settings["pricing"]["components"] = {key: settings["pricing"]["components"][key] for key in ("s1", "s3")}
    settings["pricing"]["result_transfer"] = {key: settings["pricing"]["result_transfer"][key] for key in ("s1", "s3")}
    settings["pricing"]["workflow_profiles"] = ["all_cloud_calibration_v1"]
    settings["pricing"]["week_workflow_lifetime_cap_seconds"] = 4200
    settings["providers"]["aws"]["ami_ids"].update({
        "eu-north-1": "ami-084df9e6ad4622caf", "eu-west-2": "ami-0123456789abcdef1"})
    settings_path = tmp_path / "rolling-operator.yaml"
    settings_path.write_text(yaml.safe_dump(settings, sort_keys=False))
    plan_path = repository_root / "plans" / "week-dec9-rolling.yaml"
    plan = yaml.safe_load(plan_path.read_text())
    assert plan["calendar_variant"] == ROLLING_DEC9_CALENDAR
    stage = prepare_stage(plan, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(frozen_now), draft=True)
    register_generated_cleanup(stage, request)
    stage["plan_source"] = {"path": str(plan_path),
        "sha256": hashlib.sha256(plan_path.read_bytes()).hexdigest()}
    stage["settings_source"] = {"path": str(settings_path),
        "sha256": hashlib.sha256(settings_path.read_bytes()).hexdigest(), "approval_sources": {}}
    assert stage["calendar_variant"] == ROLLING_DEC9_CALENDAR
    assert len(stage["entries"]) == 56
    assert len({run for entry in stage["entries"] for run in entry["run_ids"].values()}) == 168
    prepared_snapshot = json.loads((Path(stage["state_root"]) / stage["stage_id"] / "prepared.json").read_text())
    ids = {entry["entry_id"] for entry in stage["entries"]}
    assert not {f"M-S{scenario}-D1-{band}" for scenario in (1, 3) for band in ("NIGHT", "MORNING")} & ids
    assert {f"M-S{scenario}-D8-{band}" for scenario in (1, 3) for band in ("NIGHT", "MORNING")} <= ids
    starts = {entry["entry_id"]: entry["scheduled_start"] for entry in stage["entries"]}
    assert starts["M-S1-D1-AFTERNOON"] == "2026-12-02T12:00:00+00:00"
    assert starts["M-S3-D7-EVENING"] == "2026-12-08T18:00:00+00:00"
    assert starts["M-S1-D8-NIGHT"] == "2026-12-09T00:00:00+00:00"
    assert starts["M-S3-D8-MORNING"] == "2026-12-09T06:00:00+00:00"
    scope = campaign_scope(stage)
    assert scope["calendar_variant"] == ROLLING_DEC9_CALENDAR
    assert scope["first_day_utc"] == "2026-12-02" and scope["last_day_utc"] == "2026-12-09"
    assert len(scope["slots"]) == 28
    for scoped_entry in scope["entries"]:
        parent_ref = scoped_entry["artifacts"]["parent_manifest_path"]
        parent = json.loads(Path(parent_ref["path"]).read_text())
        assert scoped_entry["campaign_id"] == parent["campaign_id"]
        prepared_entry = next(row for row in stage["entries"] if row["entry_id"] == scoped_entry["entry_id"])
        snapshot_entry = next(row for row in prepared_snapshot["entries"] if row["entry_id"] == scoped_entry["entry_id"])
        assert prepared_entry["frozen_parent_campaign_id"] == parent["campaign_id"]
        assert snapshot_entry["frozen_parent_campaign_id"] == parent["campaign_id"]
    mutable_row = next(row for row in stage["entries"] if row["entry_id"] == "M-S1-D8-NIGHT")
    mutable_parent = Path(mutable_row["parent_manifest_path"])
    from cloud_network_benchmark.contracts.common import LifecycleEvent
    from cloud_network_benchmark.manifests import CampaignManifest
    original_parent = CampaignManifest.model_validate_json(mutable_parent.read_bytes())
    changed_at = original_parent.updated_at + timedelta(seconds=1)
    lifecycle_parent = original_parent.model_copy(update={
        "aggregate_state": "active", "updated_at": changed_at,
        "lifecycle_events": [*original_parent.lifecycle_events, LifecycleEvent(
            state_domain="campaign", state="active", occurred_at=changed_at,
            detail="synthetic offline lifecycle progression") ]})
    mutable_parent.write_text(lifecycle_parent.model_dump_json(indent=2) + "\n")
    assert campaign_scope(stage) == scope
    tampered_parent = json.loads(mutable_parent.read_text())
    tampered_parent["campaign_id"] = "different-campaign-identity"
    mutable_parent.write_text(json.dumps(tampered_parent, indent=2, sort_keys=True) + "\n")
    with pytest.raises(ValueError, match="campaign identity changed"):
        campaign_scope(stage)
    mutable_parent.write_text(original_parent.model_dump_json(indent=2) + "\n")
    night = next(entry for entry in stage["entries"] if entry["entry_id"] == "M-S1-D8-NIGHT")
    original_start = night["scheduled_start"]
    night["scheduled_start"] = "2026-12-09T12:00:00+00:00"
    with pytest.raises(ValueError, match="exact date/band"):
        campaign_scope(stage)
    night["scheduled_start"] = original_start
    night["entry_id"] = night["row_id"] = "M-S1-D8-AFTERNOON"
    with pytest.raises(ValueError, match="exact 56 future entries"):
        campaign_scope(stage)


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
    import subprocess as subprocess_module

    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    # Keep the synthetic schedule's first setup lead in the future when this
    # test is run late in the day; production calendars remain source-bound.
    first_test_day = (datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()
    settings["stage_inputs"]["week"]["first_day_utc"] = first_test_day
    settings["stage_inputs"]["week"]["start_utc"] = f"{first_test_day}T06:00:00+00:00"
    from tests.unit.test_build_bundle import make_bundle
    synthetic_bundle_root = tmp_path / "synthetic-week-prebuilt-bundle"
    synthetic_bundle_root.mkdir()
    _bundle_sources, synthetic_bundle_path, synthetic_bundle = make_bundle(synthetic_bundle_root)
    settings["prebuilt_bundle"] = {"path": str(synthetic_bundle_path),
        "sha256": synthetic_bundle["sha256"]}
    # This is a proposed synthetic WEEK vector from the existing conservative
    # all-cloud setup/cleanup source profile. WEEK remains short_study with no
    # acceptance profile; only its complete measurement allowance and cap are
    # bound here. This is not a measured duration or spending approval.
    from cloud_network_benchmark.validation_profiles import ACCEPTANCE_PROFILE, profile_allowance
    week_cap = 4200
    week_allowance = profile_allowance(ACCEPTANCE_PROFILE, {"aws", "azure", "gcp"})
    week_allowance["measurement_seconds"] = 240
    settings["stage_inputs"]["week"]["allowance"] = week_allowance
    settings["stage_inputs"]["week"]["workflow_lifetime_cap_seconds"] = week_cap
    settings["pricing"]["week_workflow_lifetime_cap_seconds"] = week_cap
    # A realistic synthetic source fixture: paid catalog unit rates are mapped
    # to frozen quantities, tax is an explicit zero declaration, uncertainty is
    # 30% of source-priced components, and only the GCP support item is included.
    for alias in ("s1", "s3"):
        for provider, components in settings["pricing"]["components"][alias].items():
            for name, row in components.items():
                row["amount_usd"] = "0" if name == "tax" or (
                    provider == "gcp" and name == "expiry_cleanup_support") else "0.01"
                if name == "uncertainty":
                    row["amount_usd"] = "0"
            basis = sum(float(row["amount_usd"]) for name, row in components.items()
                if name not in {"tax", "uncertainty"})
            components["uncertainty"]["amount_usd"] = str(basis * 0.30)
    # The joined next-day slot uses the same bounded source-shaped archive
    # fixture as the reduced three-provider operator path.
    from tests.support.reduced_archive_protocol import synthetic_archive_sink_settings
    settings["results_root"] = str(repository_root / "results")
    Path(settings["results_root"]).mkdir(parents=True, exist_ok=True)
    settings["minimum_free_bytes"] = 40_000_000
    size_review = settings["approvals"]["size_export_review"]["fields"]
    size_review.update(capsule_state_manifest_bytes=32_000_000, controller_reserve_bytes=16_384,
        expected_concurrent_archive_part_count=2, maximum_archive_part_bytes=2_000_000,
        maximum_guest_archive_bytes=2_000_000, max_guest_raw_bytes=2_000_000,
        measured_guest_free_bytes=5_000_000, guest_headroom_bytes=100_000,
        controller_quota_free_bytes=64_000_000)
    settings["archive_sink"] = synthetic_archive_sink_settings(tmp_path / "synthetic-week-archive-inputs")
    # The v3 source observation retains raw pages. The explicit test-only
    # archive envelope includes the bounded large-catalog fixture below.
    settings["archive_sink"].update(maximum_capsule_bytes=32_000_000,
        maximum_archive_bytes=32_000_000, maximum_staging_bytes=32_000_000)
    quota_path = Path(settings["archive_sink"]["controller_quota_evidence_path"])
    quota_evidence = json.loads(quota_path.read_text())
    from datetime import date as date_type, timedelta as delta_type
    quota_day = date_type.fromisoformat(settings["stage_inputs"]["week"]["first_day_utc"]) + delta_type(days=1)
    quota_evidence.update(metadata_headroom_bytes=1_000_000,
        projected_other_growth_bytes=1_000_000, reserve_bytes=1_000_000,
        measured_at=f"{quota_day.isoformat()}T05:57:00+00:00")
    quota_path.write_text(json.dumps(quota_evidence, sort_keys=True) + "\n")
    settings["archive_sink"]["controller_quota_evidence_sha256"] = hashlib.sha256(
        quota_path.read_bytes()).hexdigest()
    settings["archive_sink"]["restore_path"] = str(tmp_path / "synthetic-week-archive-restore")
    Path(settings["archive_sink"]["restore_path"]).mkdir(mode=0o700)
    quota_mount = str(tmp_path.resolve())
    quota_paths = {
        str(Path(settings["state_root"]).absolute()),
        str(Path(settings["results_root"]).absolute()),
        str((Path(repository_root) / "results").absolute()),
        str(Path(settings["archive_sink"]["archive_root"]).absolute()),
        str(Path(settings["archive_sink"]["staging_directory"]).absolute()),
        str(Path(settings["archive_sink"]["restore_path"]).absolute()),
        quota_mount,
    }
    settings["archive_sink"]["replay_quota_refresh"] = {
        "user": "brek", "uid": 25357,
        "device": "synthetic-week-quota-device", "mountpoint": quota_mount,
        "filesystem_paths": sorted(quota_paths),
        "minimum_available_bytes": (2 * size_review["maximum_archive_part_bytes"]
            + size_review["capsule_state_manifest_bytes"]
            + size_review["controller_reserve_bytes"]),
    }
    from cloud_network_benchmark import replay_quota
    monkeypatch.setattr(replay_quota, "QUOTA_BINARY", Path("/usr/bin/quota"))
    monkeypatch.setattr(replay_quota, "_current_identity", lambda: (25357, 25357, "brek"))
    synthetic_free_kib = 52_428_800
    quota_output = ("Disk quotas for user brek (uid 25357):\n"
        "     Filesystem  blocks   quota   limit   grace   files   quota   limit   grace\n"
        f"synthetic-week-quota-device {quota_mount} 20 {synthetic_free_kib} "
        f"{synthetic_free_kib} 0 10 0 0 0\n")
    monkeypatch.setattr(replay_quota, "_run_quota", lambda _argv, **_kwargs:
        subprocess.CompletedProcess(args="/usr/bin/quota", returncode=0,
            stdout=quota_output.encode("utf-8"), stderr=b""))
    size_review.update(controller_quota_evidence_path=settings["archive_sink"]["controller_quota_evidence_path"],
        controller_quota_evidence_sha256=settings["archive_sink"]["controller_quota_evidence_sha256"])
    for category in settings["pricing"]["result_transfer"].values():
        for transfer in category.values():
            transfer["payload_limit_bytes"] = 16 * 1024 * 1024
            transfer["protocol_overhead_allowance_bytes"] = 1024 * 1024
    settings["providers"]["aws"]["ami_ids"].update({
        "eu-north-1": "ami-084df9e6ad4622caf", "eu-west-2": "ami-0123456789abcdef1"})
    Path(settings["providers"]["azure"]["ssh_public_key_path"]).write_text(
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIE9F4huSqss0wx3n6f5+WJiEpePM3oXTbuOzBLRR5NCc offline-test-only\n")
    design_root = tmp_path / "synthetic-week-design"
    design_root.mkdir(mode=0o700)
    (design_root / "DESIGN.md").write_text(
        "Synthetic offline WEEK design provenance fixture; not an approved study protocol.\n")
    for command in (
            ["git", "init", "-q", str(design_root)],
            ["git", "-C", str(design_root), "config", "user.name", "Offline WEEK Fixture"],
            ["git", "-C", str(design_root), "config", "user.email", "offline-week@example.invalid"],
            ["git", "-C", str(design_root), "add", "DESIGN.md"],
            ["git", "-C", str(design_root), "commit", "-q", "-m", "Add synthetic WEEK design provenance"],
    ):
        subprocess_module.run(command, check=True, capture_output=True, text=True)
    monkeypatch.setenv("THESIS_ROOT", str(design_root))
    stage = prepare_stage({"stage": "week"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    register_generated_cleanup(stage, request)
    entries = stage["entries"]
    assert len(entries) == 56
    # Supply per-config synthetic acceptance gate evidence. The two original
    # WEEK scenarios use different config IDs, and the real F11 validator checks
    # each request against its matching source rather than accepting a shared
    # generic PASS marker.
    for row in entries:
        runtime_path = Path(row["runtime_config_path"])
        runtime = json.loads(runtime_path.read_text())
        payload_path = tmp_path / f"{row['entry_id']}-synthetic-acceptance-payload.txt"
        payload_path.write_text(f"SYNTHETIC OFFLINE ONLY: {row['entry_id']}\n")
        gate_path = tmp_path / f"{row['entry_id']}-synthetic-acceptance.json"
        gate_path.write_text(json.dumps({"evidence_id": f"SYNTHETIC-{row['entry_id']}",
            "source_path": str(payload_path),
            "source_sha256": hashlib.sha256(payload_path.read_bytes()).hexdigest(),
            "status": "completed", "mode": "acceptance",
            "config_id": "exp-001-short" if row["entry_id"].startswith("M-S1-")
                else "exp-003-short",
            "providers": ["aws", "azure", "gcp"]}, sort_keys=True) + "\n")
        runtime["approval_refs"]["paid_acceptance"] = str(gate_path)
        runtime_path.write_text(json.dumps(runtime, sort_keys=True) + "\n")
        row["runtime_config_sha256"] = hashlib.sha256(runtime_path.read_bytes()).hexdigest()
    # Exercise the same authority schema and saved-plan machine decision used by
    # campaign activation and provider Terraform. All sources and commands stay
    # synthetic/local; the runner below only materializes a fake saved plan.
    from tests.financial_helpers import synthetic_finances
    from tests.unit.test_terraform_plan_review import SavedPlanRunner, plan_document, scope
    from cloud_network_benchmark.week_plan_authority import validate_campaign_authority
    from cloud_network_benchmark.terraform_plan import reviewed_apply
    from cloud_network_benchmark.contracts.execution import CommandRequest
    synthetic_finance_root = tmp_path / "synthetic-finance"
    synthetic_finance_root.mkdir()
    _, _, finance_card, finance_path = synthetic_finances(synthetic_finance_root, count=56, paid=True)
    finance_card.update(stage_id=stage["stage_id"], batch_id="paired-week-full-v1",
        ledger_scope_id=stage["scope_id"], approved_run_count=168)
    finance_card["entries"] = []
    from cloud_network_benchmark.financial_controls import digest, financial_binding
    synthetic_entry_costs = []
    synthetic_fx_rate = Decimal(finance_card["fx"]["conservative_eur_per_unit"])
    synthetic_fx_rate *= Decimal("1") + Decimal(finance_card["fx_card_fee_rate"])
    for row in entries:
        _runtime, _parent, _children, paid_request, paid_plan = load_entry(
            stage, row, repository_root, allow_missing_approval_evidence=True)
        binding = financial_binding(paid_plan, paid_request)
        finance_card["entries"].append(binding)
        from cloud_network_benchmark.financial_controls import provider_liability
        entry_provider_costs = {provider: str(provider_liability(envelope["components"],
            synthetic_fx_rate, Decimal(finance_card["fixed_fees_eur"])))
            for provider, envelope in paid_plan.cost_envelopes.items()}
        synthetic_entry_costs.append({"entry_id": row["entry_id"],
            "campaign_id": paid_request.campaign_id, "config_id": paid_request.config_id,
            "config_sha256": paid_plan.resolved_campaign.config_source.sha256,
            "binding_sha256": digest(binding),
            "provider_costs_eur": dict(sorted(entry_provider_costs.items()))})
    finance_card["caps"].update(project_eur="1000", working_eur="940", protected_eur="60",
        stage_eur="940", batch_eur="940", personal_cash_eur="1000")
    # Keep the original quote source older than 24 hours. The future authority
    # explicitly permits only same-value source refresh receipts, which are
    # validated again at machine plan admission.
    now = datetime.now(timezone.utc).replace(microsecond=0)
    original_price_payload = json.loads(Path(stage["cost_input_path"]).read_text())
    old_checked = datetime.fromisoformat(original_price_payload["prices_checked_on"]).replace(
        tzinfo=timezone.utc)
    valid_until = now + timedelta(days=60)
    # The synthetic frozen authorization covers the full original week;
    # freshness of each later use is separately guarded by its receipt.
    finance_card["valid_until"] = valid_until.isoformat()
    finance_card["price"].update(path=stage["cost_input_path"],
        sha256=stage["cost_input_sha256"],
        checked_at=old_checked.isoformat(), valid_until=valid_until.isoformat())
    external_payload = json.loads(Path(finance_card["external_liabilities"]["path"]).read_text())
    external_payload["ledger_scope_id"] = stage["scope_id"]
    # Keep the prior €5 synthetic liability distinct from the new archive
    # allowance. The card's external total includes each exactly once.
    external_payload["gross_eur"] = "5.25"
    external_payload["personal_cash_eur"] = "5.25"
    external_path = tmp_path / "synthetic-week-external-liabilities.json"
    external_path.write_text(json.dumps(external_payload, sort_keys=True) + "\n")
    finance_card["external_liabilities"].update(path=str(external_path),
        sha256=hashlib.sha256(external_path.read_bytes()).hexdigest())
    finance_card["other_gross_eur"] = "5.25"
    finance_card["other_personal_cash_eur"] = "5.25"
    original_fx = json.loads(Path(finance_card["fx"]["path"]).read_text())
    original_fx.update(checked_at=old_checked.isoformat(), valid_until=valid_until.isoformat())
    original_fx_path = tmp_path / "synthetic-week-old-fx.json"
    original_fx_path.write_text(json.dumps(original_fx, sort_keys=True) + "\n")
    finance_card["fx"].update(path=str(original_fx_path),
        sha256=hashlib.sha256(original_fx_path.read_bytes()).hexdigest(),
        checked_at=old_checked.isoformat(), valid_until=valid_until.isoformat())
    finance_card["external_liabilities"].update(checked_at=old_checked.isoformat(),
        valid_until=valid_until.isoformat())
    # This production-shaped generated payload is paired with an injected
    # no-call transport whose HTTPS fixture endpoints are explicitly invalid.
    from tests.support.week_cost_payload_observer_fixture import derive_fixture
    observer_fixture = derive_fixture(original_price_payload, original_fx)
    assert max(map(len, observer_fixture["responses"].values())) > 8 * 1024 * 1024
    finance_card["price"]["official_urls"] = observer_fixture["price_official_urls"]
    finance_card["fx"]["official_urls"] = observer_fixture["fx_official_urls"]
    original_fx["official_urls"] = observer_fixture["fx_official_urls"]
    original_fx_path.write_text(json.dumps(original_fx, sort_keys=True) + "\n")
    finance_card["fx"]["sha256"] = hashlib.sha256(original_fx_path.read_bytes()).hexdigest()
    settings["week_financial_observation"] = {key: observer_fixture[key] for key in (
        "price_sources", "price_derivations", "included_components", "fx_source")}
    settings_path = tmp_path / "synthetic-week-operator-settings.yaml"
    settings_path.write_text(yaml.safe_dump(settings, sort_keys=False))
    stage["settings_source"] = {"path": str(settings_path),
        "sha256": hashlib.sha256(settings_path.read_bytes()).hexdigest(),
        "approval_sources": {}}
    from cloud_network_benchmark.campaign_draft import _canonical_digest, _repository_sources
    stage["implementation_source_sha256"] = _canonical_digest(_repository_sources([stage]))
    from cloud_network_benchmark.week_plan_authority import campaign_scope
    machine_scope = campaign_scope(stage)
    assert len(machine_scope["entries"]) == 56
    assert len(machine_scope["slots"]) == 28
    assert all(len(pair) == 2 for pair in machine_scope["slots"].values())
    # Initialize only the disposable pytest ledger and freeze its actual
    # canonical empty-history snapshot for this synthetic campaign.
    from cloud_network_benchmark.financial_controls import frozen_shared_history_payload
    week_book = BudgetLedger(Path(stage["ledger_path"]), scope_id=stage["scope_id"],
        utc_now=lambda: now, monotonic_now=lambda: 1.0,
        controller_session_id=stage["controller_session_id"])
    week_book.initialize(load_cost_inputs(Path(stage["cost_input_path"])))
    history_path = tmp_path / "synthetic-week-base-history.json"
    history_path.write_text(json.dumps(frozen_shared_history_payload(week_book.inspect()),
        sort_keys=True) + "\n")
    finance_card["shared_history_snapshot"] = {"path": str(history_path),
        "sha256": hashlib.sha256(history_path.read_bytes()).hexdigest()}
    provider_stage_costs = {provider: sum((Decimal(row["provider_costs_eur"][provider])
        for row in synthetic_entry_costs), Decimal("0"))
        for provider in finance_card["caps"]["providers_eur"]}
    provider_stage_total = sum(provider_stage_costs.values(), Decimal("0"))
    archive_allowance = Decimal("0.25")
    case_total = provider_stage_total + archive_allowance
    scope_payload = {"schema_version": 1, "kind": "week-financial-scope-v1",
        "stage_id": stage["stage_id"], "batch_id": finance_card["batch_id"],
        "scope_id": stage["scope_id"], "campaign_scope_sha256": hashlib.sha256(json.dumps(
            machine_scope, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest(),
        "cost_input_sha256": stage["cost_input_sha256"],
        "external_liabilities_sha256": finance_card["external_liabilities"]["sha256"],
        "prior_external_gross_eur": "5.00", "new_week_archive_eur": str(archive_allowance),
        "external_gross_eur": "5.25",
        "provider_stage_costs_eur": {key: str(value) for key, value in provider_stage_costs.items()},
        "provider_stage_total_eur": str(provider_stage_total),
        "case_total_eur": str(case_total), "case_limit_eur": "940.00",
        "entry_costs": sorted(synthetic_entry_costs, key=lambda row: row["entry_id"])}
    scope_source_path = tmp_path / "synthetic-week-financial-scope.json"
    scope_source_path.write_text(json.dumps(scope_payload, sort_keys=True) + "\n")
    finance_card["week_scope_source"] = {"path": str(scope_source_path),
        "sha256": hashlib.sha256(scope_source_path.read_bytes()).hexdigest()}
    finance_path.write_text(json.dumps(finance_card, sort_keys=True) + "\n")
    finance_sha = hashlib.sha256(finance_path.read_bytes()).hexdigest()
    # Bind the WEEK authority to an actual production frozen-draft digest rather
    # than a plausible-looking placeholder. This lets activation exercise the
    # same source check as a real prepared campaign.
    from cloud_network_benchmark.campaign_draft import create_draft_bundle, load_and_verify_draft
    draft_path = Path(stage["state_root"]) / "synthetic-week-frozen-draft.json"
    create_draft_bundle(plan={"batch_id": "paired-week-full-v1"}, stages=[stage],
        output_path=draft_path, missing_prerequisites={stage["stage_id"]: ["paid_authorization"]},
        preparer=prepare_stage)
    frozen_draft = load_and_verify_draft(draft_path)
    draft_sha = frozen_draft["draft_sha256"]
    decision_source = tmp_path / "synthetic-week-decision.json"
    receipt_directory = Path(stage["state_root"]) / stage["stage_id"] / "financial-receipts"
    receipt_directory.mkdir(parents=True, exist_ok=True)
    freshness_policy = {"policy_id": "week-financial-freshness-provenance-v3",
        "max_age_seconds": 86400, "quote_change_policy": "same-price-values-conservative-fx-v1",
        "receipt_directory": str(receipt_directory),
        "price_sources": observer_fixture["price_sources"],
        "price_derivations": observer_fixture["price_derivations"],
        "included_components": observer_fixture["included_components"],
        "fx_source": observer_fixture["fx_source"]}
    first = entries[0]
    schedule_sha = hashlib.sha256(Path(first["schedule_path"]).read_bytes()).hexdigest()
    first_launch = datetime.fromisoformat(first["launch_at"].replace("Z", "+00:00"))
    final_cleanup = max(datetime.fromisoformat(row["launch_at"].replace("Z", "+00:00"))
        + timedelta(seconds=week_cap) for row in entries)
    authority = {"schema_version": 2, "authority_type": "paired-week-full-campaign-v2",
        "approval_status": "approved", "authority_id": "SYNTHETIC-NONAUTHORIZING",
        "decision_source_path": str(decision_source),
        "stage_id": stage["stage_id"], "draft_sha256": draft_sha,
        "campaign_scope_sha256": hashlib.sha256(json.dumps(machine_scope, sort_keys=True,
            separators=(",", ":"), ensure_ascii=False).encode()).hexdigest(),
        "financial_source_sha256": finance_sha, "cost_input_sha256": stage["cost_input_sha256"],
        "validity_utc": {"not_before_utc": (now - timedelta(days=1)).isoformat(),
            "not_after_utc": (final_cleanup + timedelta(days=1)).isoformat()},
        "plan_policy_id": "strict-fresh-create-only-v1", "approved_total_cost_eur": 940,
        "approved_cash_eur": 1000, "approved_project_ceiling_eur": 1000,
        "workflow_lifetime_cap_seconds": week_cap, "campaign_entries": machine_scope["entries"],
        "financial_freshness_policy": freshness_policy,
        "week_financial_scope": {"source": finance_card["week_scope_source"],
            "prior_external_gross_eur": "5.00", "new_week_archive_eur": str(archive_allowance),
            "external_gross_eur": "5.25", "provider_stage_total_eur": str(provider_stage_total),
            "case_total_eur": str(case_total), "case_limit_eur": "940.00"}}
    decision_source.write_text(json.dumps({"decision": "approved", "authority_id": "SYNTHETIC-NONAUTHORIZING",
        "stage_id": stage["stage_id"], "draft_sha256": draft_sha,
        "approved_project_ceiling_eur": 1000, "workflow_lifetime_cap_seconds": week_cap,
        "financial_freshness_policy": freshness_policy,
        "week_financial_scope": authority["week_financial_scope"]}, sort_keys=True) + "\n")
    authority["decision_source_sha256"] = hashlib.sha256(decision_source.read_bytes()).hexdigest()
    authority_path = tmp_path / "synthetic-week-authority.json"
    authority_path.write_text(json.dumps(authority, sort_keys=True) + "\n")
    authority_sha = hashlib.sha256(authority_path.read_bytes()).hexdigest()
    checked = validate_campaign_authority(path=authority_path, sha256=authority_sha, stage=stage,
        draft_sha256=draft_sha, financial_source_path=finance_path,
        financial_source_sha256=finance_sha, batch_id="paired-week-full-v1", now=datetime.now(timezone.utc))
    # Run real static activation preflight. Dynamic receipts below and in the
    # selected original pair are produced only through the public observer.
    from cloud_network_benchmark.campaign import CampaignDriver
    from cloud_network_benchmark.campaign_inputs import activate_prepared_stage
    settings["approvals"]["paid_authorization"] = {"confirmed": True,
        "source": str(finance_path), "sha256": finance_sha}
    settled_preflight_authority = {**checked, "path": str(authority_path), "sha256": authority_sha}
    activation_driver = CampaignDriver(settings_loader=lambda _path: settings,
        activate_prepared=activate_prepared_stage,
        dispatch=lambda _stage: {"supervisor": "synthetic-no-call"}, clock=Clock(),
        week_financial_transport=observer_fixture["transport"])
    activated = activation_driver.activate_frozen_draft(draft_path,
        stage_id=stage["stage_id"], settings_path=settings_path,
        root=repository_root, execute=True, week_authority_path=authority_path)
    settings["approvals"].pop("paid_authorization", None)
    assert activated["status"] == "dispatched"
    activated_stage = json.loads((Path(stage["state_root"]) / stage["stage_id"] /
        "activated-stage.json").read_text())
    assert activated_stage["week_plan_authority_ref"]["draft_sha256"] == draft_sha
    assert len(activated_stage["entries"]) == 56
    from cloud_network_benchmark.week_financial_freshness import produce_week_financial_freshness_receipt
    from cloud_network_benchmark.week_plan_authority import entry_cleanup_horizon
    first_receipt = produce_week_financial_freshness_receipt(
        activated_stage=activated_stage,
        authority_ref=activated_stage["week_plan_authority_ref"], entry_id=first["entry_id"],
        clock=lambda: first_launch,
        end=entry_cleanup_horizon(authority, first["entry_id"]),
        public_transport=observer_fixture["transport"])
    receipt_path = Path(first_receipt["path"])
    receipt_sha = first_receipt["sha256"]
    entry_runtime = json.loads(Path(first["runtime_config_path"]).read_text())
    project = entry_runtime["providers"]["gcp"]["options"]["project_id"]
    variables, _ = scope("gcp", "pair")
    approved_entry = next(row for row in machine_scope["entries"] if row["entry_id"] == first["entry_id"])
    approved_binding = approved_entry["plan_identity_bindings"]["gcp"]["pair"]
    variables.update(approved_binding["exact"])
    variables.update(template_a=approved_binding["template_paths"]["template_a"] + "?uniqueId=101",
        template_b=approved_binding["template_paths"]["template_b"] + "?uniqueId=102")
    _, resources = scope("gcp", "pair")
    resources["terraform_data.scope_guard"]["input"] = project
    for role in ("a", "b"):
        resource = resources[f"google_compute_instance_from_template.vm_{role}"]
        resource.update(project=project, zone=variables[f"zone_{role}"],
            name=variables[f"name_{role}"], source_instance_template=variables[f"template_{role}"])
    def replace_project(value):
        if isinstance(value, dict):
            return {key: replace_project(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace_project(item) for item in value]
        return project if value == "review-project" else value
    resources = replace_project(resources)
    vars_path = tmp_path / "synthetic-week-provider-vars.json"
    vars_path.write_text(json.dumps(variables, sort_keys=True))
    private_state = Path(first["private_root"]) / "gcp"
    private_state.mkdir(parents=True, exist_ok=True)
    state_path = private_state / "machine.tfstate"
    terraform_root = Path(entry_runtime["providers"]["gcp"]["terraform_directory"]) / "pair"
    request = CommandRequest(action_id="synthetic-week-gcp-apply", action_type="provider_control",
        argv=["terraform", f"-chdir={terraform_root}", "apply", "-input=false", "-auto-approve",
            f"-state={state_path}", f"-var-file={vars_path}"], cwd=str(tmp_path), timeout_seconds=30)
    runner = SavedPlanRunner(plan_document(variables, resources, "gcp"))
    machine_ref = {**activated_stage["week_plan_authority_ref"],
        "authority_type": "paired-week-full-campaign-v2",
        "private_root": str(private_state),
        "stage_id": stage["stage_id"], "entry_id": first["entry_id"],
        "config_sha256": first["config_sha256"], "runtime_sha256": first["runtime_config_sha256"],
        "schedule_sha256": schedule_sha, "scheduled_start": first["scheduled_start"],
        "campaign_scope_sha256": checked["scope_sha256"], "draft_sha256": draft_sha,
        "financial_source_path": str(finance_path), "financial_source_sha256": finance_sha,
        "cost_input_sha256": stage["cost_input_sha256"],
        "financial_freshness_policy": freshness_policy,
        "financial_freshness_receipt_path": str(receipt_path),
        "financial_freshness_receipt_sha256": receipt_sha,
        "financial_end_utc": entry_cleanup_horizon(authority, first["entry_id"]).isoformat()}
    class FirstEntryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls.fromisoformat(first_launch.isoformat())
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)
    from cloud_network_benchmark import terraform_plan as terraform_plan_module
    from cloud_network_benchmark import week_plan_authority as week_authority_module
    with monkeypatch.context() as due_slot:
        due_slot.setattr(terraform_plan_module, "datetime", FirstEntryClock)
        due_slot.setattr(week_authority_module, "datetime", FirstEntryClock)
        assert reviewed_apply(request, runner.run, machine_authority=machine_ref).outcome == "succeeded"
    assert [call.argv[2] for call in runner.requests] == ["plan", "show", "apply"]
    review_dir = next(tmp_path.glob("synthetic-week-gcp-apply-review-*"))
    machine_record = json.loads((review_dir / "machine-plan-decision.json").read_text())
    assert machine_record["decision"] == "approved"
    assert machine_record["campaign_scope_sha256"] == checked["scope_sha256"]
    assert not (review_dir / "accepted-review.json").exists()
    from cloud_network_benchmark.week_plan_authority import machine_decision
    from cloud_network_benchmark.terraform_plan import source_hash
    # Select a later original complete pair. The real campaign driver below
    # will produce both receipts at the due-slot boundary immediately before
    # either child can reserve or launch.
    later_entry = next(row for row in entries
        if datetime.fromisoformat(row["launch_at"].replace("Z", "+00:00"))
            >= first_launch + timedelta(hours=25))
    later_now = datetime.fromisoformat(later_entry["launch_at"].replace("Z", "+00:00"))
    later_pair = [row for row in entries if row["launch_at"] == later_entry["launch_at"]]
    assert len(later_pair) == 2
    following_entry = next(row for row in entries
        if datetime.fromisoformat(row["launch_at"].replace("Z", "+00:00"))
            > datetime.fromisoformat(later_entry["launch_at"].replace("Z", "+00:00")))
    following_pair = [row for row in entries if row["launch_at"] == following_entry["launch_at"]]
    assert len(following_pair) == 2
    later_partner = next(row for row in later_pair if row["entry_id"] != later_entry["entry_id"])

    # Join two consecutive original pairs to real supervisor, CLI, F11
    # admission, provider workflows, cleanup, GCS publishing, replay and
    # reconciliation. The first pair has one bounded native-data failure; its
    # healthy sibling and the next original pair must still settle normally.
    import subprocess
    import time
    import traceback
    from cloud_network_benchmark import campaign as campaign_module, lifecycle_cli, gcs_archive, archive_replay
    from cloud_network_benchmark import lifecycle_projection
    from cloud_network_benchmark.campaign import CampaignDriver
    from cloud_network_benchmark.plan_disclosure import _provider_mirror_snapshot
    from tests.integration import test_f09_multi_provider_factory as lifecycle_fixture
    from tests.integration import test_f09_aws_runtime_factory as aws_fixture
    from tests.support.reduced_command_router import ReducedCommandRouter
    from tests.support.reduced_plan_protocol import ReducedPlanProtocol
    from tests.unit.test_gcs_archive import FakeGCS
    from tests.integration.test_reduced_operator_chain import (
        _ActualCliPopenBoundary, _install_cli_output_routers)

    # Re-run the production static full-week finance preflight as though the
    # previous source transition had settled these four entries. Their child
    # files are finalized, while the remaining 52 retain fresh initialized
    # manifests. Settled exposure comes from the authenticated card bindings
    # and actual ledger hold rows; the loader must touch only future entries.
    from cloud_network_benchmark.financial_controls import digest, financial_binding
    from cloud_network_benchmark.lifecycle_runtime import load_runtime_config
    from cloud_network_benchmark import lifecycle_runtime, week_financial_freshness, week_source_transition
    from decimal import ROUND_CEILING
    settled_entries = [*later_pair, *following_pair]
    settled_ids = {row["entry_id"] for row in settled_entries}
    settled_records = {}
    settled_history = []
    for settled_index, row in enumerate(settled_entries):
        _runtime, _parent, _children, paid_request, paid_plan = load_entry(
            activated_stage, row, repository_root, allow_missing_approval_evidence=True)
        binding = financial_binding(paid_plan, paid_request)
        approved_binding_sha256 = digest(binding)
        if settled_index >= 2:
            initialized_commit = binding["runtime"].get("initialized_revisions", [None])[0]
            binding["runtime"].update(implementation_revision="2" * 40,
                execution_source_transition={"path": str(tmp_path / "prior-transition.json"),
                    "sha256": "a" * 64, "plan_sha256": "b" * 64,
                    "execution_source_sha256": "2" * 64, "execution_revision": "2" * 40,
                    "initialized_revision": initialized_commit})
            for source_row in binding["runtime"].get("sources", []):
                source_path = Path(source_row.get("path", ""))
                try:
                    source_path.relative_to(repository_root / "src" / "cloud_network_benchmark")
                except ValueError:
                    continue
                if source_path.suffix == ".py":
                    source_row["sha256"] = "f" * 64
        per_provider_usd = sum((sum((Decimal(component["amount_usd"])
            for component in envelope["components"].values()), Decimal("0")).quantize(
                Decimal("0.0001"), rounding=ROUND_CEILING)
            for envelope in paid_plan.cost_envelopes.values()), Decimal("0"))
        reservation_id = f"settled-{row['entry_id']}"
        record = {"reservation_id": reservation_id, "reserved_cost_usd": str(per_provider_usd),
            "cleanup_open": False, "lifecycle_terminal": True,
            "provider_cleanup": {provider: True for provider in binding["run_ids"]},
            "financial": {"binding": binding}, "child_identities": binding["run_ids"],
            "request": {"campaign_id": paid_request.campaign_id,
                "config_id": paid_request.config_id},
            "plan": {"cost_envelopes": dict(paid_plan.cost_envelopes)}}
        record_sha = digest(record)
        settled_records[reservation_id] = record
        history_row = {"entry_id": row["entry_id"],
            "financial_binding_sha256": digest(binding), "reservation_holds": [{
                "reservation_id": reservation_id, "record_sha256": record_sha,
                "reserved_cost_usd": str(per_provider_usd),
                "financial_binding_sha256": digest(binding)}]}
        if digest(binding) != approved_binding_sha256:
            history_row["approved_financial_binding_sha256"] = approved_binding_sha256
        settled_history.append(history_row)
    plan_sha = "c" * 64
    transition_plan = {"plan_sha256": plan_sha,
        "future_entry_ids": [row["entry_id"] for row in activated_stage["entries"]
            if row["entry_id"] not in settled_ids],
        "settled_history": settled_history,
        "replacement": {"financial_card": {"path": str(finance_path), "sha256": finance_sha},
            "authority": {"path": activated_stage["week_plan_authority_ref"]["path"],
                "sha256": activated_stage["week_plan_authority_ref"]["sha256"]}}}
    transition_path = tmp_path / "synthetic-settled-week-transition.json"
    transition_path.write_text(json.dumps({"plan_sha256": plan_sha}, sort_keys=True) + "\n")
    settled_stage = dict(activated_stage,
        week_source_transition_plan_ref={"path": str(transition_path),
            "sha256": hashlib.sha256(transition_path.read_bytes()).hexdigest()},
        week_source_transition_plan_sha256=plan_sha)
    old_children = {}
    for row in settled_entries:
        parent_doc = json.loads(Path(row["parent_manifest_path"]).read_text())
        for reference in parent_doc["child_runs"]:
            child_path = repository_root / reference["manifest_path"]
            old_children[child_path] = child_path.read_bytes()
            child_doc = json.loads(old_children[child_path])
            child_doc["execution_state"] = "succeeded"
            child_doc["actual_started_at"] = child_doc["created_at"]
            child_doc["actual_finished_at"] = child_doc["updated_at"]
            child_doc["lifecycle_events"].append({"state_domain": "execution",
                "state": "succeeded", "occurred_at": child_doc["updated_at"],
                "detail": "synthetic settled-child static-finance regression"})
            child_path.write_text(json.dumps(child_doc, sort_keys=True) + "\n")
    settings["approvals"]["paid_authorization"] = {"confirmed": True,
        "source": str(finance_path), "sha256": finance_sha}
    settled_runtime_configs = {row["entry_id"]: load_runtime_config(
        Path(row["runtime_config_path"]), selected_providers=set(row["run_ids"]))
        for row in activated_stage["entries"]}
    loaded_initialized_ids = []
    original_loader = lifecycle_runtime.load_initialized_campaign
    entry_by_parent = {str(Path(row["parent_manifest_path"])): row["entry_id"]
        for row in activated_stage["entries"]}
    def track_future_initialized_load(parent_path, **kwargs):
        entry_id = entry_by_parent[str(Path(parent_path))]
        assert entry_id not in settled_ids
        loaded_initialized_ids.append(entry_id)
        return original_loader(parent_path, **kwargs)
    finance_state = {"reservations": settled_records, "funding_remaining": {"primary": "1000000"}}
    with monkeypatch.context() as settled_preflight:
        settled_preflight.setattr(week_source_transition, "validate_transition_plan",
            lambda *_args, **_kwargs: transition_plan)
        settled_preflight.setattr(week_financial_freshness, "_validate_current_history",
            lambda *_args, **_kwargs: (finance_state, "synthetic", 0, 0))
        settled_preflight.setattr(BudgetLedger, "inspect", lambda _self: finance_state)
        settled_preflight.setattr("cloud_network_benchmark.financial_controls.check_shared_finances",
            lambda *_args, **_kwargs: None)
        settled_preflight.setattr(lifecycle_runtime, "load_initialized_campaign", track_future_initialized_load)
        try:
            static_result = activation_driver._validate_activated_stage_finances(
                settled_stage, frozen_draft, settings, repository_root,
                runtime_configs=settled_runtime_configs,
                week_authority=settled_preflight_authority)
        finally:
            for child_path, original_bytes in old_children.items():
                child_path.write_bytes(original_bytes)
    assert len(static_result["validated_entries"]) == 56
    assert len(loaded_initialized_ids) == 52 and not (set(loaded_initialized_ids) & settled_ids)
    assert sum("approved_financial_binding_sha256" in row for row in settled_history) == 2
    settings["approvals"].pop("paid_authorization", None)
    if os.environ.get("CNB_WEEK_SETTLED_PREFLIGHT_ONLY") == "1":
        return

    active_now = datetime.fromisoformat(later_now.isoformat())
    monkeypatch.setattr(lifecycle_fixture, "NOW", active_now)
    monkeypatch.setattr(aws_fixture, "NOW", active_now)
    lifecycle_clock = lifecycle_fixture.Clock()
    real_monotonic = time.monotonic
    lifecycle_clock.utc_now = lambda: active_now + timedelta(seconds=lifecycle_clock._offset())
    lifecycle_clock.monotonic = lambda: real_monotonic() + lifecycle_clock._offset()
    original_sleep = lifecycle_clock.sleep
    def bounded_sleep(seconds):
        original_sleep(seconds)
        time.sleep(min(max(float(seconds), 0.0), 0.005))
    lifecycle_clock.sleep = bounded_sleep
    lifecycle_fixture._bridge_gcp_monotonic(monkeypatch, lifecycle_clock)

    class LaterEntryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls.fromisoformat(lifecycle_clock.utc_now().isoformat())
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

    native_clock_utc_now = lifecycle_clock.utc_now
    lifecycle_clock.utc_now = lambda: LaterEntryClock.fromisoformat(native_clock_utc_now().isoformat())

    monkeypatch.setattr(campaign_module, "datetime", LaterEntryClock)
    monkeypatch.setattr(lifecycle_cli, "datetime", LaterEntryClock)
    monkeypatch.setattr(archive_replay, "datetime", LaterEntryClock)
    monkeypatch.setattr(lifecycle_projection, "datetime", LaterEntryClock)
    monkeypatch.setattr(replay_quota, "datetime", LaterEntryClock)
    from cloud_network_benchmark import terraform_plan as terraform_plan_module
    from cloud_network_benchmark import week_plan_authority as week_authority_module
    monkeypatch.setattr(terraform_plan_module, "datetime", LaterEntryClock)
    monkeypatch.setattr(week_authority_module, "datetime", LaterEntryClock)
    mirror_dir = tmp_path / "synthetic-week-provider-mirror"
    mirror_dir.mkdir(mode=0o700)
    mirror_config = tmp_path / "synthetic-week-terraform.rc"
    mirror_config.write_text(
        f'provider_installation {{\n filesystem_mirror {{\n  path = "{mirror_dir}"\n }}\n}}\n',
        encoding="utf-8")
    monkeypatch.setenv("TF_CLI_CONFIG_FILE", str(mirror_config))
    mirror_snapshot = _provider_mirror_snapshot()
    assert mirror_snapshot is not None and mirror_snapshot[0] == str(mirror_config)

    router = ReducedCommandRouter(remote_root=tmp_path / "week-native-guest-fixtures",
        repository_root=repository_root, clock=lifecycle_clock)
    # Preserve the real Azure cleanup failure details before the campaign
    # projection reduces them to a generic provider cleanup status. This is a
    # test-only diagnostic wrapper; it returns the exact production result and
    # never changes provider cleanup behavior.
    from cloud_network_benchmark import azure_provider as azure_provider_module
    original_azure_destroy = azure_provider_module.destroy
    azure_cleanup_diagnostics = []
    azure_cleanup_diagnostic_path = tmp_path / "synthetic-week-azure-cleanup-diagnostics.json"
    def capture_azure_cleanup(deployment, options, runner, **kwargs):
        recovery_path = Path(options.attempt_root) / "recovery.json"
        before = None
        if recovery_path.is_file() and not recovery_path.is_symlink():
            try:
                before = json.loads(recovery_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                before = {"read_error": "unavailable or malformed"}
        row = {"run_id": deployment.run_id, "deployment_id": deployment.deployment_id,
            "phase": "entered", "journal_before": before}
        azure_cleanup_diagnostics.append(row)
        def persist():
            row["journal_after_exists"] = recovery_path.is_file() and not recovery_path.is_symlink()
            azure_cleanup_diagnostic_path.write_text(json.dumps(azure_cleanup_diagnostics,
                sort_keys=True, indent=2) + "\n", encoding="utf-8")
        persist()
        def update(**values):
            row.update(values)
            persist()
        try:
            result = original_azure_destroy(deployment, options, runner, **kwargs)
        except BaseException as exc:
            update(phase="raised", exception_type=type(exc).__name__,
                exception_message=str(exc)[:2000], traceback=traceback.format_exc()[-8000:])
            try:
                update(actions_so_far=[item.model_dump(mode="json")
                    if hasattr(item, "model_dump") else str(item)[:1000]
                    for item in getattr(runner, "actions", ())])
            except BaseException as diagnostic_error:
                update(action_capture_error=f"{type(diagnostic_error).__name__}: {str(diagnostic_error)[:500]}")
            raise
        try:
            state = getattr(result, "cleanup_state", None)
            update(phase="returned", cleanup_state=str(getattr(state, "value", state)),
                launch_blocked=getattr(result, "launch_blocked", None),
                failure_count=len(getattr(result, "failures", ())),
                action_count=len(getattr(result, "actions", ())),
                resources_type=type(getattr(result, "resources", None)).__name__,
                resource_count=len(getattr(result, "resources", ())))
        except BaseException:
            # Diagnostics must never replace a successful provider cleanup.
            pass
        return result
    monkeypatch.setattr(azure_provider_module, "destroy", capture_azure_cleanup)
    from cloud_network_benchmark import lifecycle_adapters
    router.install_hook_observers(monkeypatch, lifecycle_adapters)
    failed_entry_id = later_entry["entry_id"]
    first_gcp_run_ids = {later_entry["run_ids"]["gcp"]}
    class FirstPairTcpFailureIds(set):
        def __contains__(self, action_id):
            return isinstance(action_id, str) and action_id.startswith("iperf3-")
    original_remote_for = router._remote_for
    def inject_one_pair_native_failure(provider, run_id, deployment_id):
        responder = original_remote_for(provider, run_id, deployment_id)
        if provider == "gcp" and run_id in first_gcp_run_ids:
            responder.failed_action_ids = FirstPairTcpFailureIds()
        original_responder_run = responder.run
        responder.command_failures = []
        def capture_responder_failure(request):
            try:
                return original_responder_run(request)
            except BaseException as exc:
                responder.command_failures.append({
                    "action_id": request.action_id,
                    "config_bound": getattr(responder, "cal_bootstrap_config", None) is not None,
                    "exception_type": type(exc).__name__,
                    "exception_message": str(exc)[:500],
                })
                raise
        responder.run = capture_responder_failure
        return responder
    router._remote_for = inject_one_pair_native_failure
    router.install_plan_protocol(ReducedPlanProtocol(repository_root))
    router.install_command_boundary(monkeypatch)
    fake_gcs = FakeGCS()
    def offline_gcs_factory(source_settings):
        if (source_settings.get("bucket") != settings["archive_sink"]["bucket"]
                or source_settings.get("controller_quota_evidence_sha256")
                    != settings["archive_sink"]["controller_quota_evidence_sha256"]):
            raise AssertionError("WEEK lifecycle archive source differs from its frozen synthetic settings")
        return fake_gcs
    monkeypatch.setattr(gcs_archive, "google_cloud_storage_backend", offline_gcs_factory)
    original_runtime_loader = lifecycle_cli.load_runtime_config
    def runtime_loader(*args, **kwargs):
        runtime = original_runtime_loader(*args, **kwargs)
        runtime["sleep"] = lifecycle_clock.sleep
        assert runtime["access"]["bootstrap"].prebuilt_bundle.sha256 == synthetic_bundle["sha256"]
        return runtime
    monkeypatch.setattr(lifecycle_cli, "load_runtime_config", runtime_loader)

    stdout_router, stderr_router = _install_cli_output_routers(monkeypatch)
    cli_boundary = _ActualCliPopenBoundary(stdout_router, stderr_router,
        run_clock=lifecycle_clock, original_popen=subprocess.Popen,
        guest_execution_root=tmp_path / "week-native-guest-fixtures")
    monkeypatch.setattr(subprocess, "Popen", cli_boundary)
    manual_review_calls = []
    def reject_manual_week_review(directory, _binding, _deadline):
        manual_review_calls.append(str(directory))
        raise AssertionError("frozen WEEK machine authority must decide this original plan")
    monkeypatch.setattr(terraform_plan_module, "await_review", reject_manual_week_review)
    original_machine_decision = week_authority_module.machine_decision
    machine_decisions = []
    def record_machine_decision(**kwargs):
        decision = original_machine_decision(**kwargs)
        machine_decisions.append({"decision": decision["decision"],
            "provider": kwargs["provider"], "entry_id": kwargs["entry_id"]})
        return decision
    monkeypatch.setattr(week_authority_module, "machine_decision", record_machine_decision)

    # The source-bound authority still validates the complete frozen56-entry
    # campaign. The supervisor invocation uses two consecutive original pairs
    # without replaying the other 26 slots.
    full_activated_stage = activated_stage
    original_validate_week = campaign_module._validate_week_plan_authority
    def validate_full_original_stage(_selected_stage, validation_now):
        return original_validate_week(full_activated_stage, validation_now)
    monkeypatch.setattr(campaign_module, "_validate_week_plan_authority", validate_full_original_stage)
    selected_entries = [*later_pair, *following_pair]
    selected_stage = dict(full_activated_stage, entries=selected_entries)
    selected_prepared_path = Path(stage["state_root"]) / stage["stage_id"] / "prepared-stage.json"
    selected_prepared_path.write_text(json.dumps(selected_stage, sort_keys=True) + "\n")
    driver = CampaignDriver(clock=lifecycle_clock, sleep=lifecycle_clock.sleep,
        week_financial_transport=observer_fixture["transport"])
    # Activation's no-call dispatcher initialized the full-campaign journal.
    # This offline regression deliberately selects one original later pair, so
    # initialize a fresh journal through the production helper for that exact
    # selected prepared input while retaining the full-campaign authority check.
    journal_path = Path(stage["state_root"]) / stage["stage_id"] / "campaign-journal.json"
    journal_path.unlink(missing_ok=True)
    driver._load_or_create_journal(selected_stage, journal_path)
    original_reserve = BudgetLedger.reserve
    admission_diagnostics = []
    def capture_reserve_decision(self, request, *, plan=None):
        decision = original_reserve(self, request, plan=plan)
        admission_diagnostics.append({"status": decision.status, "reasons": decision.reasons})
        return decision
    monkeypatch.setattr(BudgetLedger, "reserve", capture_reserve_decision)
    def require_identity_denial(root_name, candidate_variables, provider="gcp"):
        root_path = Path(entry_runtime["providers"][provider]["terraform_directory"]) / root_name
        provider_private = Path(first["private_root"]) / provider
        provider_private.mkdir(parents=True, exist_ok=True)
        candidate_binding = {"root": str(root_path),
            "state": str(provider_private / f"{root_name}-identity-probe.tfstate"),
            "source_sha256": source_hash(root_path), "scope": []}
        with pytest.raises(ValueError):
            machine_decision(authority_ref=machine_ref, binding=candidate_binding,
                variables=candidate_variables, provider=provider, entry_id=first["entry_id"],
                stage_id=stage["stage_id"], now=first_launch)

    for mutation, replacement in (("name_a", "wrong-approved-child-a"),
            ("zone_a", "europe-west3-a"),
            ("template_a", "projects/offline-project/global/instanceTemplates/other-child-a?uniqueId=991")):
        wrong = dict(variables)
        wrong[mutation] = replacement
        require_identity_denial("pair", wrong)
    for value in (
            "//foreign-host/compute/v1/projects/offline-project/global/instanceTemplates/"
                + approved_binding["template_paths"]["template_a"].rsplit("/", 1)[-1] + "?uniqueId=101",
            approved_binding["template_paths"]["template_a"] + "?uniqueId=101#foreign"):
        wrong = dict(variables, template_a=value)
        require_identity_denial("pair", wrong)
    missing_required = dict(variables)
    missing_required.pop("name_a")
    require_identity_denial("pair", missing_required)

    protection_binding = approved_entry["plan_identity_bindings"]["gcp"]["protection"]
    protection_variables = dict(protection_binding["exact"])
    original_reservation_expiry = datetime.fromisoformat(first["launch_at"].replace("Z", "+00:00")) + timedelta(
        seconds=yaml.safe_load(Path(first["config_path"]).read_text())["admission"]["lifetime_cap_seconds"])
    expected_trigger = original_reservation_expiry - timedelta(
        seconds=protection_binding["provider_lead_seconds"])
    protection_variables["expiry_time"] = expected_trigger.isoformat().replace("+00:00", "Z")
    protection_ref = {**machine_ref,
        "reservation_id": "synthetic-original-reservation",
        "reservation_expires_at": original_reservation_expiry.isoformat(),
        "expected_expiry_time": expected_trigger.isoformat()}
    machine_ref.update({key: protection_ref[key] for key in (
        "reservation_id", "reservation_expires_at", "expected_expiry_time")})
    protection_root = Path(entry_runtime["providers"]["gcp"]["terraform_directory"]) / "protection"
    protection_private = Path(first["private_root"]) / "gcp"
    protection_private.mkdir(parents=True, exist_ok=True)
    protection_candidate = {"root": str(protection_root),
        "state": str(protection_private / "protection-identity-probe.tfstate"),
        "source_sha256": source_hash(protection_root), "scope": []}
    accepted_protection = machine_decision(authority_ref=protection_ref,
        binding=protection_candidate, variables=protection_variables, provider="gcp",
        entry_id=first["entry_id"], stage_id=stage["stage_id"], now=first_launch)
    assert accepted_protection["decision"] == "approved"
    for shifted in (expected_trigger + timedelta(seconds=1),
            expected_trigger + timedelta(seconds=60)):
        bad_expiry = dict(protection_variables,
            expiry_time=shifted.isoformat().replace("+00:00", "Z"))
        with pytest.raises(ValueError, match="original reservation"):
            machine_decision(authority_ref=protection_ref, binding=protection_candidate,
                variables=bad_expiry, provider="gcp", entry_id=first["entry_id"],
                stage_id=stage["stage_id"], now=first_launch)
    bad_labels = dict(protection_variables, labels={**protection_variables["labels"], "cnb-run": "foreign-child"})
    require_identity_denial("protection", bad_labels)
    missing_project = dict(protection_variables)
    missing_project.pop("project_id")
    require_identity_denial("protection", missing_project)

    aws_pair_binding = approved_entry["plan_identity_bindings"]["aws"]["pair"]
    wrong_aws_namespace = dict(aws_pair_binding["exact"], resource_namespace="cnb-foreign-child")
    require_identity_denial("pair", wrong_aws_namespace, provider="aws")
    wrong_aws_deployment = dict(aws_pair_binding["exact"], deployment_id="foreign-deployment")
    require_identity_denial("pair", wrong_aws_deployment, provider="aws")
    azure_pair_binding = approved_entry["plan_identity_bindings"]["azure"]["pair"]
    wrong_azure_group = dict(azure_pair_binding["exact"], resource_group_name="foreign-child-group")
    require_identity_denial("pair", wrong_azure_group, provider="azure")
    missing_azure_deployment = dict(azure_pair_binding["exact"])
    missing_azure_deployment.pop("deployment_id")
    require_identity_denial("pair", missing_azure_deployment, provider="azure")
    for mutation, replacement in (("create_peering", True), ("create_ppg", True),
            ("private_a", "10.70.9.4"), ("private_b", "10.70.9.5"),
            ("selected_image", "Canonical:foreign:ubuntu-24_04:latest")):
        wrong_azure = dict(azure_pair_binding["exact"], **{mutation: replacement})
        require_identity_denial("pair", wrong_azure, provider="azure")

    aws_safety = approved_entry["plan_identity_bindings"]["aws"]["safety"]
    assert "expiry_role_permissions_boundary_arn" not in aws_safety["exact"]
    assert "expiry_role_permissions_boundary_arn" not in aws_safety["required"]
    aws_nonnull_safety = dict(aws_safety["exact"],
        expiry_role_permissions_boundary_arn="arn:aws:iam::123456789012:policy/offline-boundary")
    assert aws_nonnull_safety["expiry_role_permissions_boundary_arn"].startswith("arn:aws:iam::")

    out_of_scope = {**machine_ref, "entry_id": "M-S-OUT-OF-SCOPE"}
    denied_runner = SavedPlanRunner(plan_document(variables, resources, "gcp"))
    denied_request = request.model_copy(update={"action_id": "synthetic-week-gcp-out-of-scope"})
    from cloud_network_benchmark.terraform_plan import PlanReviewError
    with pytest.raises(PlanReviewError, match="machine authority denied"):
        reviewed_apply(denied_request, denied_runner.run, machine_authority=out_of_scope)
    assert [call.argv[2] for call in denied_runner.requests] == ["plan", "show"]
    denied_dir = next(tmp_path.glob("synthetic-week-gcp-out-of-scope-review-*"))
    denied_record = json.loads((denied_dir / "machine-plan-decision.json").read_text())
    assert denied_record["decision"] == "denied"
    assert not (denied_dir / "accepted-review.json").exists()
    assert json.loads((review_dir / "machine-plan-decision.json").read_text())["decision"] == "approved"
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
    policy = activated_stage["dispatch_policy"]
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
    # Activation has already verified the real disposable shared ledger. Reuse
    # it read-only here; resetting a post-activation WEEK ledger would erase
    # history and conceal the regression under test.
    book.inspect()
    for entry in entries[:2]:
        _, _, _, request, plan = load_entry(stage, entry, repository_root)
        denied = book.reserve(request, plan=plan)
        assert denied.status == "rejected"
        assert denied.reasons == ("financial_week_authority_required",)
        # An empirical acceptance stub cannot override missing financial authority.
        with monkeypatch.context() as approval_boundary:
            approval_boundary.setattr("cloud_network_benchmark.admission._validate_paid_acceptance_evidence", lambda *_: None)
            admitted = book.reserve(request, plan=plan)
        assert admitted.status == "rejected"
        assert admitted.reasons == ("financial_week_authority_required",)
    assert len(book.inspect()["reservations"]) == 0
    assert {row["session"] for row in book.inspect()["reservations"].values()} == set()

    # Run last: the pristine source-bound CLI identities above must be checked
    # before the real synthetic lifecycle consumes and updates their manifests.
    lifecycle_error = None
    outcome = None
    try:
        outcome = driver.run(selected_stage)
    except BaseException as exc:
        lifecycle_error = exc
    cli_boundary.join_all(timeout=150.0)
    if lifecycle_error is not None:
        raise lifecycle_error
    if manual_review_calls:
        raise AssertionError({"manual_review_calls": manual_review_calls})
    assert outcome is not None and outcome["counts"].get("complete") == 3 \
        and outcome["counts"].get("failed") == 1, {
        "outcome": outcome, "admission_diagnostics": admission_diagnostics,
        "responder_command_failures": {key: value.command_failures
            for key, value in router._remotes.items()
            if getattr(value, "command_failures", None)},
        "azure_cleanup_diagnostics": azure_cleanup_diagnostics,
        "azure_cleanup_diagnostic_path": str(azure_cleanup_diagnostic_path)}
    assert len(cli_boundary.processes) == 4
    assert all(process.returncode == 0 for process in cli_boundary.processes)
    assert len(machine_decisions) >= 12, machine_decisions
    assert {row["provider"] for row in machine_decisions} == {"aws", "azure", "gcp"}
    assert {row["entry_id"] for row in machine_decisions} == {
        row["entry_id"] for row in selected_entries}
    assert {row["decision"] for row in machine_decisions} == {"approved"}
    assert router.requests, "actual provider lifecycle did not reach the source-shaped fake runner"
    assert {row["provider"] for row in router.routed_requests} == {"aws", "azure", "gcp"}
    journal_after = json.loads(journal_path.read_text())
    assert all(journal_after["entries"][row["entry_id"]]["result"]["cleanup_open"] is False
        for row in selected_entries)
    assert sorted(journal_after["entries"][row["entry_id"]]["state"] for row in later_pair) == [
        "complete", "failed"]
    assert all(journal_after["entries"][row["entry_id"]]["result"]["archive_validation"] == "valid"
        for row in selected_entries if row["entry_id"] != failed_entry_id)
    failed_record = journal_after["entries"][failed_entry_id]
    assert failed_record["result"]["status"] == "failed"
    assert failed_record["result"].get("archive_validation") != "valid"
    assert all(journal_after["entries"][row["entry_id"]]["state"] == "complete"
        for row in following_pair)
    assert fake_gcs.objects
    ledger_after = BudgetLedger(Path(stage["ledger_path"]), scope_id=stage["scope_id"],
        utc_now=lifecycle_clock.utc_now, monotonic_now=lifecycle_clock.monotonic,
        controller_session_id=stage["controller_session_id"]).inspect()
    reservation_ids = set()
    for row in selected_entries:
        replay_capsule = journal_after["entries"][row["entry_id"]]["result"]["replay_capsule"]
        capsule_bytes = Path(replay_capsule["path"]).read_bytes()
        assert hashlib.sha256(capsule_bytes).hexdigest() == replay_capsule["sha256"]
        capsule_reservation = json.loads(capsule_bytes)["reservation"]
        reservation_ids.add(capsule_reservation["reservation_id"]["value"])
    assert len(reservation_ids) == 4 and reservation_ids <= set(ledger_after["reservations"])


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


_CAL_COPY_INPUTS = {
    'CNB_CAL_INPUT_MANIFEST', 'CNB_CAL_PRICE_SELECTION',
}
_CAL_NATIVE_INPUTS = {'CNB_CAL_NATIVE_SETTINGS_PATH'}
_CAL_COMMON_INPUTS = {
    'CNB_CAL_CLOSED_LEDGER_PATH', 'CNB_CAL_ACCEPTED_COST_INPUTS',
    'CNB_CAL_AWS_SUPPORT', 'CNB_CAL_PRICE_SOURCE', 'CNB_CAL_O16_SOURCE',
    'CNB_CAL_O9_SOURCE', 'CNB_CAL_O32_SOURCE',
}


def _cal_protected_input_mode(environ):
    """Select one explicit test-only input route; reject partial or mixed inputs."""
    mode = environ.get('CNB_CAL_INPUT_MODE')
    known = _CAL_COPY_INPUTS | _CAL_NATIVE_INPUTS | _CAL_COMMON_INPUTS | {'CNB_CAL_INPUT_MODE'}
    unknown = {name for name, value in environ.items()
        if name.startswith('CNB_CAL_') and value and name not in known}
    assert not unknown, f'unrecognized protected CAL inputs: {sorted(unknown)}'
    protected = _CAL_COPY_INPUTS | _CAL_NATIVE_INPUTS | _CAL_COMMON_INPUTS
    supplied = {name for name in protected if environ.get(name)}
    if mode is None and not supplied:
        return None
    if mode not in {'copy', 'native'}:
        raise AssertionError('set CNB_CAL_INPUT_MODE=copy or native for protected CAL inputs')
    required = _CAL_COMMON_INPUTS | (_CAL_COPY_INPUTS if mode == 'copy' else _CAL_NATIVE_INPUTS)
    forbidden = _CAL_NATIVE_INPUTS if mode == 'copy' else _CAL_COPY_INPUTS
    assert not (supplied & forbidden), f'mixed CAL input modes: {sorted(supplied & forbidden)}'
    assert required <= supplied, f'partial {mode} protected CAL environment: missing {sorted(required - supplied)}'
    assert supplied <= required, f'unrecognized {mode} protected CAL inputs: {sorted(supplied - required)}'
    assert environ.get('THESIS_ROOT'), 'THESIS_ROOT is required for protected CAL qualification'
    return mode


def _cal_selection_from_original_settings(raw_settings, source_settings_sha256,
        expected_recipe_sha256):
    """Build the existing whitelisted CAL recipe in memory without exporting settings."""
    pricing = raw_settings['pricing']
    selected = {
        'components.calibration': pricing['components']['calibration'],
        'result_transfer.calibration': pricing['result_transfer']['calibration'],
    }
    for key in ('expiry', 'provider_support', 'fixed_fees_eur', 'fx_card_fee_rate'):
        if key in pricing:
            selected[key] = pricing[key]
    wrapper = {
        'kind': 'whitelisted_retained_calibration_cost_recipe_only',
        'no_CAL_paid_authority': True,
        'no_full_settings_or_approval_or_credentials': True,
        'selected_pricing': selected,
        'source_settings_sha256': source_settings_sha256,
    }
    serialized = json.dumps(wrapper, sort_keys=True, indent=2) + '\n'
    assert hashlib.sha256(serialized.encode()).hexdigest() == expected_recipe_sha256
    return wrapper


def _configure_fixed_calibration_profile(settings, window):
    """Use the registered profile vector and ready-triggered windows in CAL fixtures."""
    from cloud_network_benchmark.validation_profiles import CALIBRATION_PROFILE, profile_allowance

    settings['stage_inputs']['calibration'].update(workflow_profile=CALIBRATION_PROFILE,
        execution_window_utc=window, dispatch_window_utc=dict(window),
        allowance=profile_allowance(CALIBRATION_PROFILE, {'aws', 'azure', 'gcp'}))
    settings['pricing']['workflow_profiles'] = [CALIBRATION_PROFILE]


def _copy_snapshot_to_initialized_temp_ledger(book, initial_costs, snapshot_bytes):
    """Seed only a pytest TEMP ledger after production creates its scoped lock."""
    import os
    from cloud_network_benchmark.admission import _release_ledger_lock

    book.initialize(initial_costs)
    lock_fd = book._lock()
    try:
        payload_fd = os.open(book.path, os.O_WRONLY | os.O_TRUNC
            | getattr(os, 'O_NOFOLLOW', 0))
        try:
            os.fchmod(payload_fd, 0o600)
            view = memoryview(snapshot_bytes)
            while view:
                written = os.write(payload_fd, view)
                if written <= 0:
                    raise OSError('short write while seeding disposable TEMP ledger')
                view = view[written:]
            os.fsync(payload_fd)
        finally:
            os.close(payload_fd)
    finally:
        _release_ledger_lock(lock_fd)
    assert book.path.stat().st_mode & 0o777 == 0o600
    assert book.lock_path.stat().st_mode & 0o777 == 0o600
    assert json.loads(book.lock_path.read_text()) == {
        'schema_version': 1, 'scope_id': book.scope_id}


def _checked_source_reference(path, official_urls, checked_at, valid_until):
    """Keep CheckedSource payload fields in its referenced JSON, not in the card."""
    return {'path':str(path), 'sha256':hashlib.sha256(Path(path).read_bytes()).hexdigest(),
        'official_urls':list(official_urls), 'checked_at':checked_at,
        'valid_until':valid_until}


def test_cal_protected_input_mode_is_explicit_and_exclusive():
    base = {name: '/protected/' + name for name in _CAL_COMMON_INPUTS}
    base['THESIS_ROOT'] = '/protected/thesis'
    assert _cal_protected_input_mode({'THESIS_ROOT': base['THESIS_ROOT']}) is None
    assert _cal_protected_input_mode({**base, 'CNB_CAL_INPUT_MODE':'native',
        'CNB_CAL_NATIVE_SETTINGS_PATH':'/protected/settings'}) == 'native'
    assert _cal_protected_input_mode({**base, 'CNB_CAL_INPUT_MODE':'copy',
        'CNB_CAL_INPUT_MANIFEST':'/protected/manifest',
        'CNB_CAL_PRICE_SELECTION':'/protected/selection'}) == 'copy'
    for env in (
        {**base, 'CNB_CAL_INPUT_MODE':'unknown', 'CNB_CAL_NATIVE_SETTINGS_PATH':'/protected/settings'},
        {**base, 'CNB_CAL_INPUT_MODE':'native'},
        {**base, 'CNB_CAL_INPUT_MODE':'native', 'CNB_CAL_NATIVE_SETTINGS_PATH':'/protected/settings',
            'CNB_CAL_INPUT_MANIFEST':'/protected/manifest'},
        {**base, 'CNB_CAL_INPUT_MODE':'copy', 'CNB_CAL_INPUT_MANIFEST':'/protected/manifest'},
        {'CNB_CAL_NATIVE_SETTING_PATH':'/protected/settings'},
        {**base, 'CNB_CAL_INPUT_MODE':'native',
            'CNB_CAL_NATIVE_SETTINGS_PATH':'/protected/settings',
            'CNB_CAL_NATIVE_SETTING_PATH':'/protected/typo'},
    ):
        with pytest.raises(AssertionError):
            _cal_protected_input_mode(env)


def test_cal_selection_from_settings_is_only_a_whitelisted_projection():
    settings = {'pricing': {'components': {'calibration': {'aws': {'synthetic':'x'}},
            'acceptance': {'must_not_copy':'y'}},
        'result_transfer': {'calibration': {'aws': {'synthetic':'z'}}},
        'expiry': {'synthetic':'expiry'}, 'provider_support': {'synthetic':'support'},
        'fixed_fees_eur':'0', 'fx_card_fee_rate':'0', 'unrelated_secret':'must_not_copy'},
        'approvals': {'must_not_copy':'approval'}}
    settings_sha256 = 'synthetic-source-hash-not-authenticated'
    selected = {
        'components.calibration': settings['pricing']['components']['calibration'],
        'result_transfer.calibration': settings['pricing']['result_transfer']['calibration'],
    }
    for key in ('expiry', 'provider_support', 'fixed_fees_eur', 'fx_card_fee_rate'):
        if key in settings['pricing']:
            selected[key] = settings['pricing'][key]
    serialized = json.dumps({'kind':'whitelisted_retained_calibration_cost_recipe_only',
        'no_CAL_paid_authority':True,
        'no_full_settings_or_approval_or_credentials':True,
        'selected_pricing':selected,'source_settings_sha256':settings_sha256},
        sort_keys=True,indent=2)+'\n'
    projected = _cal_selection_from_original_settings(settings, settings_sha256,
        hashlib.sha256(serialized.encode()).hexdigest())
    selected = projected['selected_pricing']
    assert set(selected) == {'components.calibration', 'result_transfer.calibration',
        'expiry', 'provider_support', 'fixed_fees_eur', 'fx_card_fee_rate'}
    assert 'approvals' not in projected and 'unrelated_secret' not in selected


def _exercise_cal_s1_retained_fixture(repository_root, tmp_path, monkeypatch, request, *,
        paths, closed_raw, closed, accepted, selection, source_quote,
        o16_hash, o9_hash, o16, o9, o32, o32_hash):
    """Run the same complete post-verification CAL exercise for protected and synthetic inputs."""
    import copy
    from decimal import Decimal
    from cloud_network_benchmark.admission import BudgetLedger, check_shared_finances, load_cost_inputs
    from cloud_network_benchmark.contracts.common import Evidence
    from cloud_network_benchmark.financial_controls import FinancialError
    from cloud_network_benchmark.campaign import CampaignDriver
    from cloud_network_benchmark.campaign_draft import create_draft_bundle
    from cloud_network_benchmark.financial_controls import financial_binding
    from cloud_network_benchmark.validation_profiles import CALIBRATION_PROFILE, PROFILE_SPECS
    import cloud_network_benchmark.campaign_inputs as campaign_inputs_module
    recorded_checked_at = source_quote.get('checked_at')
    if recorded_checked_at is None:
        # A timestamp-free historical source contributes only its accepted
        # date; midnight UTC is a deterministic, explicitly synthetic clock.
        now = datetime.fromisoformat(f"{accepted['prices_checked_on']}T00:00:00+00:00")
    else:
        now = datetime.fromisoformat(recorded_checked_at.replace('Z', '+00:00'))
        if now.tzinfo is None:
            raise AssertionError('source checked_at must retain its explicit UTC offset')
        now = now.astimezone(timezone.utc)
        assert accepted['prices_checked_on'] == now.date().isoformat()
    settings = operator_settings(tmp_path, repository_root, monkeypatch, clock_now=now)
    fixture_now = now
    class HistoricalFixtureDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return fixture_now.replace(tzinfo=None)
            return fixture_now.astimezone(tz)
    monkeypatch.setattr(campaign_inputs_module, 'datetime', HistoricalFixtureDateTime)
    provider_calls = []
    def no_provider(name):
        return lambda *_args, **_kwargs: provider_calls.append(name)
    import cloud_network_benchmark.providers.aws as aws_driver
    import cloud_network_benchmark.providers.gcp as gcp_driver
    import cloud_network_benchmark.azure_provider as azure_driver
    monkeypatch.setattr(aws_driver.AwsProviderDriver, 'provision', no_provider('aws'))
    monkeypatch.setattr(gcp_driver.GcpProviderDriver, 'provision', no_provider('gcp'))
    monkeypatch.setattr(azure_driver, 'provision', no_provider('azure'))
    settings['ledger']['scope_id'] = closed['scope_id']
    start = now + timedelta(minutes=3)
    window = {'not_before_utc': start.isoformat(),
        'not_after_utc': (start + timedelta(hours=5)).isoformat()}
    _configure_fixed_calibration_profile(settings, window)
    settings['approvals']['calibration_authorized']['fields'] = {
        'execution_window_utc': window, 'dispatch_window_utc': dict(window)}
    settings['pricing'].update(reviewed=True, id=accepted['cost_input_id'],
        source=str(paths['CNB_CAL_PRICE_SOURCE']), checked_on=accepted['prices_checked_on'],
        funding=accepted['funding'], expiry=selection['selected_pricing']['expiry'],
        cal_ceiling_amendment=o16, cal_prior_budget_amendment=o9,
        cal_total_ceiling_amendment=o32,
        cal_s1_scope={'batch_id':'SYNTHETIC-CAL-RETAINED-931','scope_id':closed['scope_id']})
    settings['pricing']['components']['calibration'] = selection['selected_pricing']['components.calibration']
    settings['pricing']['result_transfer']['calibration'] = selection['selected_pricing']['result_transfer.calibration']
    # Apply the existing finite cost-source reconciliation pattern: reconstruct
    # the prior source total from retained remaining+unreleased allocations,
    # then add only this generated CAL envelope. No hold reset or reserve release.
    retained_consumed = {}
    for row in closed['reservations'].values():
        for bucket, amount in row.get('funding_moves', {}).items():
            released = Decimal(row.get('released_by_bucket', {}).get(bucket, '0'))
            retained_consumed[bucket] = retained_consumed.get(bucket, Decimal('0')) + max(
                Decimal(amount) - released, Decimal('0'))
    funding_buckets = ('primary','replacements','tax','uncertainty')
    native_funding_base = {bucket: Decimal(closed['funding_remaining'].get(bucket, '0'))
        + retained_consumed.get(bucket, Decimal('0')) for bucket in funding_buckets}
    candidate_payload = __import__('cloud_network_benchmark.campaign_inputs',
        fromlist=['_cost_payload'])._cost_payload(settings, repository_root,
            stage='calibration', draft=True)
    candidate_additions = dict.fromkeys(funding_buckets, Decimal('0'))
    for provider_row in candidate_payload['provider_run_envelope_templates']['exp-001-calibration'].values():
        for component in provider_row['components'].values():
            bucket = component['funding_bucket']
            assert bucket in candidate_additions, f'unconfigured CAL funding bucket {bucket}'
            candidate_additions[bucket] += Decimal(component['amount_usd'])
    native_funding_totals = {bucket: native_funding_base[bucket] + candidate_additions[bucket]
        for bucket in funding_buckets}
    assert candidate_additions['primary'] <= Decimal('5.8142')
    assert candidate_additions['uncertainty'] <= Decimal('1.7443')
    assert candidate_additions['tax'] == 0 and candidate_additions['replacements'] == 0
    assert sum(candidate_additions.values(), Decimal('0')) <= Decimal('7.5585')
    settings['pricing']['funding'].update({bucket: str(value)
        for bucket, value in native_funding_totals.items()})
    settings['pricing']['funding'].update(total_limit='300',working_limit='250',protected_buffer='50')
    stage = prepare_stage({'stage':'calibration'}, settings, repository_root,
        Path(settings['state_root']), Path(settings['results_root']), Clock(now), draft=True)
    register_generated_cleanup(stage, request)
    assert stage['status'] == 'DRAFT_UNAPPROVED'
    assert len(stage['entries']) == 1 and stage['entries'][0]['entry_id'] == 'CAL-S1'
    entry = stage['entries'][0]
    generated_config = yaml.safe_load(Path(entry['config_path']).read_text())
    assert generated_config['admission']['workflow_profile'] == CALIBRATION_PROFILE
    assert generated_config['admission']['lifetime_cap_seconds'] == PROFILE_SPECS[
        CALIBRATION_PROFILE]['cap_seconds']
    cost_input = load_cost_inputs(Path(stage['cost_input_path']))
    source_checked_at = now.isoformat()
    assert cost_input.prices_checked_on == accepted['prices_checked_on']
    assert {key: Decimal(value) for key, value in cost_input.payload['funding'].items()
        if key in funding_buckets} == native_funding_totals
    assert (cost_input.payload['funding']['total_limit'],
        cost_input.payload['funding']['working_limit'],
        cost_input.payload['funding']['protected_buffer']) == ('300', '250', '50')
    assert cost_input.payload['provider_support']['aws']['sha256'] == hashlib.sha256(
        (json.dumps(json.loads(paths['CNB_CAL_AWS_SUPPORT'].read_text()), indent=2, sort_keys=True)+'\n').encode()).hexdigest()
    assert cost_input.payload['provider_run_envelope_templates']['exp-001-calibration']['aws']['components'] == selection['selected_pricing']['components.calibration']['aws']
    _runtime, _parent, _children, admission, plan = load_entry(stage, entry, repository_root,
        allow_missing_approval_evidence=True)
    binding = financial_binding(plan, admission)
    assert binding['config_id'] == 'exp-001-calibration'
    assert binding['workflow_profile'] == CALIBRATION_PROFILE
    assert binding['lifetime_cap_seconds'] == 5100
    assert len(set(binding['run_ids'].values())) == 3

    caps = {'project_eur':'1000','working_eur':'1000','protected_eur':'0',
        'personal_cash_eur':'1000','run_eur':'8','batch_eur':'9.44','stage_eur':'9.44',
        'providers_eur':{'aws':'1000','azure':'1000','gcp':'1000'}}
    valid_until = (now + timedelta(hours=8)).isoformat()
    official_urls = source_quote.get('official_urls') or ['https://example.invalid/SYNTHETIC-NONAUTHORIZING']
    price = {'path':entry['cost_inputs_path'],'sha256':binding['cost_sha256'],
        'official_urls':official_urls,'checked_at':source_checked_at,
        'valid_until':valid_until}
    fx_data = {'checked_at':now.isoformat(),'valid_until':valid_until,
        'official_urls':['https://example.invalid/SYNTHETIC-NONAUTHORIZING'],
        'currency':'USD','budget_currency':'EUR','conservative_eur_per_unit':'1'}
    fx_path = tmp_path/'SYNTHETIC-nonauthorizing-fx.json'
    fx_path.write_text(json.dumps(fx_data,sort_keys=True))
    fx = {**fx_data,'path':str(fx_path),'sha256':hashlib.sha256(fx_path.read_bytes()).hexdigest()}
    external_data = {'checked_at':now.isoformat(),'valid_until':valid_until,
        'official_urls':['https://example.invalid/SYNTHETIC-NONAUTHORIZING'],
        'ledger_scope_id':closed['scope_id'],'currency':'EUR','gross_eur':'5',
        'personal_cash_eur':'5','excludes_this_ledger':True}
    external_path = tmp_path/'SYNTHETIC-nonauthorizing-external-liabilities.json'
    external_path.write_text(json.dumps(external_data,sort_keys=True))
    external = _checked_source_reference(external_path,external_data['official_urls'],
        external_data['checked_at'],external_data['valid_until'])
    assert set(external)=={'path','sha256','official_urls','checked_at','valid_until'}
    decision_id = 'SYNTHETIC-CAL-DECISION-NOT-AUTHORITY'
    card = {'schema_version':1,'kind':'explicit-human-paid-approval',
        'evidence_id':decision_id,'approved_by':'Katya','approved_at':now.isoformat(),
        'valid_from':now.isoformat(),'valid_until':valid_until,'currency':'EUR',
        'ledger_scope_id':closed['scope_id'],'batch_id':'SYNTHETIC-CAL-RETAINED-931',
        'stage_id':stage['stage_id'],'approved_run_count':3,'entries':[binding],
        'caps':caps,'price':price,'fx':fx,'external_liabilities':external,
        'cal_ceiling_amendment':o16,'cal_prior_budget_amendment':o9,
        'continuation_total_ceiling_amendment':o32,
        'other_gross_eur':'5','other_personal_cash_eur':'5','fx_card_fee_rate':'0',
        'fixed_fees_eur':'0','funding_treatment':'full-personal-cash-no-offsets'}
    approval = {'schema_version':1,'kind':'genuine-human-cal-s1-paid-approval',
        'approved_by':'Katya','evidence_id':decision_id,'approved_at':now.isoformat(),
        'valid_from':now.isoformat(),'valid_until':valid_until,'dispatch_performed':False,
        'funding_applied':False,'ledger_mutated':False,'reserve_release_eur':'0',
        'case_max_eur':'9.44',
        'o16_ceiling_amendment_sha256':o16_hash,'o9_prior_budget_sha256':o9_hash,
        'o32_total_ceiling_amendment_sha256':o32_hash,
        'scope':{'batch_id':card['batch_id'],'stage_id':card['stage_id'],
            'ledger_scope_id':closed['scope_id'],'entry':binding,'approved_run_count':3,
            'provider_runs':3,'vms_per_provider':2,'one_parent':True,'one_attempt':True,
            'workflow_profile':CALIBRATION_PROFILE,'mode':'calibration',
            'config_id':'exp-001-calibration','lifetime_seconds':5100,
            'execution_window_utc':window,'dispatch_window_utc':window,
            'no_acceptance_day_week_or_failure_scope':True},'caps':caps,
        'no_new_reserve_or_hold_reset':True}
    approval_path = tmp_path/'SYNTHETIC-CAL-nonauthorizing-decision.json'
    approval_path.write_text(json.dumps(approval,sort_keys=True))
    card['cal_approval'] = {'path':str(approval_path),
        'sha256':hashlib.sha256(approval_path.read_bytes()).hexdigest()}
    card_path = tmp_path/'SYNTHETIC-CAL-nonauthorizing-card.json'
    card_path.write_text(json.dumps(card,sort_keys=True))
    settings['approvals']['paid_authorization'] = {'confirmed':True,'source':str(card_path),
        'sha256':hashlib.sha256(card_path.read_bytes()).hexdigest()}

    ledger_path = Path(stage['ledger_path'])
    clock = Clock(now)
    book = BudgetLedger(ledger_path, scope_id=closed['scope_id'], utc_now=lambda:now,
        monotonic_now=clock.monotonic, controller_session_id=stage['controller_session_id'])
    _copy_snapshot_to_initialized_temp_ledger(book, cost_input, closed_raw)
    before = json.loads(ledger_path.read_text())
    assert hashlib.sha256(ledger_path.read_bytes()).hexdigest() == hashlib.sha256(closed_raw).hexdigest()
    review_payload = {'kind':'SYNTHETIC-TEMP-COST-SOURCE-RECONCILIATION-NOT-AUTHORITY',
        'reviewed_payload_sha256':cost_input.payload_sha256,'scope_id':closed['scope_id']}
    review_path = tmp_path/'SYNTHETIC-cost-source-review.json'
    review_path.write_text(json.dumps(review_payload,sort_keys=True))
    review = {'evidence_id':'SYNTHETIC-TEMP-ONLY','source_path':str(review_path),
        'source_sha256':hashlib.sha256(review_path.read_bytes()).hexdigest(),
        'reviewed_payload_sha256':cost_input.payload_sha256,'scope_id':closed['scope_id'],
        'status':'reviewed'}
    reconciled = book.reconcile_cost_source(cost_input,review)
    assert reconciled['reservations'] == before['reservations']
    assert reconciled['claims'] == before['claims'] and reconciled['events'] == before['events']
    assert reconciled['source_history'][:len(before['source_history'])] == before['source_history']
    expected_reconciled_funding = {bucket: str(Decimal(before['funding_remaining'].get(bucket, '0'))
        + candidate_additions[bucket]) for bucket in funding_buckets
        if bucket in before['funding_remaining'] or candidate_additions[bucket] > 0}
    assert {bucket: Decimal(value) for bucket, value in reconciled['funding_remaining'].items()} == {
        bucket: Decimal(value) for bucket, value in expected_reconciled_funding.items()}

    from cloud_network_benchmark.campaign_inputs import _reserve_release_policy
    _reserve_release_policy(settings,'calibration',draft=False,now=now)
    _rt,_parent,_children,request_row,plan_row = load_entry(stage,entry,repository_root,
        allow_missing_approval_evidence=True)
    request_row = request_row.model_copy(update={
        'incurred_cost_usd':Evidence[float](unavailable_reason='TEMP test uses retained F11 ledger'),
        'active_reserved_usd':Evidence[float](unavailable_reason='TEMP test uses retained F11 ledger')})
    fake_refs = dict(plan_row.prerequisites)
    for key in ('f10_offline','quota_review','paid_acceptance','calibration_authorized'):
        fake_refs[key] = {'evidence_id':'SYNTHETIC-NONAUTHORIZING','source_path':str(review_path),
            'source_sha256':review['source_sha256']}
    fake_refs['paid_authorization'] = {'source_path':str(card_path),
        'source_sha256':hashlib.sha256(card_path.read_bytes()).hexdigest()}
    plan_row = __import__('dataclasses').replace(plan_row,prerequisites=fake_refs)
    financial = __import__('cloud_network_benchmark.financial_controls',fromlist=['validate_paid_financial_plan']).validate_paid_financial_plan(
        plan_row,request_row,scope_id=closed['scope_id'],now=now)
    modeled_total = Decimal(financial['gross_eur']) + Decimal(financial['external_gross_eur'])
    assert modeled_total <= Decimal('1000')
    fc = __import__('cloud_network_benchmark.financial_controls',fromlist=['provider_liability'])
    with monkeypatch.context() as amount_probe:
        amount_probe.setattr(fc, 'provider_liability', lambda *_args, **_kwargs: Decimal('3.15'))
        with pytest.raises(FinancialError, match='financial_scope_ceiling_exceeded'):
            fc.validate_paid_financial_plan(plan_row,request_row,scope_id=closed['scope_id'],now=now)
    retained_state = book.inspect()
    from cloud_network_benchmark.admission import _validate_cost_envelopes
    envelope_total, _envelope_buckets, _envelope_support = _validate_cost_envelopes(
        plan_row, request_row)
    remaining_usd = max(sum((Decimal(value) for value in
        retained_state['funding_remaining'].values()), Decimal('0')) - envelope_total,
        Decimal('0'))
    # Exercise the same full retained-history, external-liability, candidate
    # and post-reservation-funding formula used by BudgetLedger.reserve.
    check_shared_finances(retained_state, financial, remaining_usd=remaining_usd)
    over = {**financial,'gross_eur':'1000','cash_eur':'1000',
        'providers_eur':{'aws':'334','azure':'333','gcp':'333'}}
    with pytest.raises(FinancialError):
        check_shared_finances(retained_state,over,remaining_usd=0)
    open_history = copy.deepcopy(retained_state)
    open_history['cleanup_open'] = ['SYNTHETIC-OPEN-PREDECESSOR']
    with pytest.raises(FinancialError,match='financial_outstanding_liability'):
        check_shared_finances(open_history,financial,remaining_usd=0)

    monkeypatch.setattr(BudgetLedger,'_validate_gate_evidence',staticmethod(lambda *_a,**_k:None))
    monkeypatch.setattr('cloud_network_benchmark.admission._validate_paid_acceptance_evidence',lambda *_a,**_k:None)
    # Freeze exactly the generated CAL stage through the existing bundle API.
    # This avoids CampaignDriver.draft's intentional two-stage CLI contract,
    # while retaining production stage preparation, source hashing and frozen
    # activation. The synthetic dispatch callback never invokes a provider.
    plan_path = tmp_path/'SYNTHETIC-CAL-plan.yaml'
    plan_path.write_text(yaml.safe_dump({'stage':'calibration','settings':str(tmp_path/'SYNTHETIC-CAL-settings.yaml')}))
    settings_path = tmp_path/'SYNTHETIC-CAL-settings.yaml'
    settings_path.write_text(yaml.safe_dump(settings, sort_keys=True))
    draft_path = Path(settings['state_root'])/'SYNTHETIC-CAL-draft.json'
    frozen = create_draft_bundle(plan={'plans':[{'path':str(plan_path),'stage':'calibration',
        'plan':{'stage':'calibration'}}], 'batch_id':card['batch_id']}, stages=[stage],
        output_path=draft_path,
        missing_prerequisites={stage['stage_id']:stage.get('pending_prerequisites',[])},
        preparer=prepare_stage)
    assert len(frozen['stages']) == 1
    assert frozen['stages'][0]['stage'] == 'calibration'
    assert len(set(frozen['stages'][0]['entries'][0]['run_ids'].values())) == 3
    reserved = []
    def synthetic_no_provider_dispatch(_stage):
        decision = book.reserve(request_row,plan=plan_row)
        assert decision.status=='reserved',decision
        reserved.append(decision)
        return {'supervisor':'SYNTHETIC-NO-PROVIDER'}
    driver = CampaignDriver(settings_loader=lambda _path: settings,
        dispatch=synthetic_no_provider_dispatch, clock=clock)
    result = driver.activate_frozen_draft(draft_path, stage_id=stage['stage_id'],
        settings_path=settings_path, root=repository_root, execute=True)
    assert result['status'] == 'dispatched'
    assert result['dispatch']['supervisor'] == 'SYNTHETIC-NO-PROVIDER'
    assert len(reserved)==1
    after = book.inspect()
    assert len(after['reservations'])==len(before['reservations'])+1
    assert len(after['claims'])==len(before['claims'])+1
    assert len(after['events'])==len(before['events'])
    assert {bucket: Decimal(value) for bucket, value in after['funding_remaining'].items()} == {
        bucket: Decimal(value) for bucket, value in before['funding_remaining'].items()}
    assert after['source_history'][:len(before['source_history'])]==before['source_history']
    for reservation_id, prior in before['reservations'].items():
        assert after['reservations'][reservation_id] == prior
    assert hashlib.sha256(paths['CNB_CAL_CLOSED_LEDGER_PATH'].read_bytes()).hexdigest() == hashlib.sha256(closed_raw).hexdigest()
    assert provider_calls == []


@pytest.mark.parametrize('with_observation_timestamp', [True, False],
    ids=['prior-day-observed-source', 'legacy-source-without-checked-at'])
def test_cal_s1_shared_protected_tail_with_synthetic_closed_snapshot(
        repository_root, tmp_path, monkeypatch, request, with_observation_timestamp):
    """Run the exact protected post-verification tail with explicit synthetic source seams."""
    import cloud_network_benchmark.financial_controls as fc
    from cloud_network_benchmark.admission import BudgetLedger, load_cost_inputs
    from cloud_network_benchmark.campaign_inputs import _support_payloads

    synthetic_wall_now = datetime.now(timezone.utc).replace(microsecond=0)
    synthetic_source_date = synthetic_wall_now.date() - timedelta(days=2)
    if with_observation_timestamp:
        synthetic_checked_at = datetime.fromisoformat(
            f"{synthetic_source_date.isoformat()}T12:00:00+00:00").isoformat()
        synthetic_checked_on = datetime.fromisoformat(synthetic_checked_at).date().isoformat()
        synthetic_now = datetime.fromisoformat(synthetic_checked_at)
    else:
        synthetic_checked_at = None
        synthetic_checked_on = synthetic_source_date.isoformat()
        synthetic_now = datetime.fromisoformat(f"{synthetic_checked_on}T00:00:00+00:00")
    settings = operator_settings(tmp_path, repository_root, monkeypatch, clock_now=synthetic_now)
    settings['ledger']['scope_id'] = 'SYNTHETIC-CLOSED-SCOPE'
    settings['pricing']['source'] = str(tmp_path / 'SYNTHETIC-price-source.json')
    price_path = Path(settings['pricing']['source'])
    synthetic_valid_until = (synthetic_now + timedelta(hours=8)).isoformat()
    synthetic_price = {'official_urls':['https://example.invalid/SYNTHETIC'],
        'valid_until':synthetic_valid_until}
    if synthetic_checked_at is not None:
        synthetic_price['checked_at'] = synthetic_checked_at
    price_path.write_text(json.dumps(synthetic_price))
    settings['pricing']['id'] = 'SYNTHETIC-CAL-COST-INPUT'
    settings['pricing']['funding'].update(primary='100', replacements='0', tax='20',
        uncertainty='25')
    settings['pricing']['checked_on'] = synthetic_checked_on
    if with_observation_timestamp:
        assert settings['pricing']['checked_on'] != synthetic_wall_now.date().isoformat()
    assert (synthetic_wall_now.date() - datetime.fromisoformat(
        settings['pricing']['checked_on']).date()).days >= 2
    o16_path, o9_path = tmp_path/'SYNTHETIC-O16.json', tmp_path/'SYNTHETIC-O9.json'
    o16_path.write_text('{"synthetic_only":true}')
    o9_path.write_text('{"synthetic_only":true}')
    o16_hash = 'b2708f3ebd23291006404f52bf93b79058c06c5bdcf20d391c1e8b43324c41e8'
    o9_hash = 'ef76e9f7d1ee5473e69dd37b2d04ab163e519da8a6d4473dcc7d549a96866305'
    monkeypatch.setattr(fc, 'validate_o16_ceiling_amendment_source', lambda *_a, **_k: None)
    monkeypatch.setattr(fc, 'validate_o9_budget_amendment_source', lambda *_a, **_k: None)
    o32_hash = '096d67c88343457cd31a8918d8f3ecdbe53c8d4ec40fcce9d2101c370928015c'
    import os
    o32_path = Path(os.environ.get('CAL_TEST_O32_SOURCE', os.environ.get('CNB_CAL_O32_SOURCE', '')))
    use_genuine_o32 = o32_path.is_file() and hashlib.sha256(o32_path.read_bytes()).hexdigest() == o32_hash
    if not use_genuine_o32:
        o32_path = tmp_path/'SYNTHETIC-O32.json'
        o32_path.write_text('{"synthetic_only":true}')
        monkeypatch.setattr(fc, 'validate_o32_total_ceiling_amendment_source', lambda *_a, **_k: None)
    o32 = {'path':str(o32_path),'sha256':o32_hash}

    baseline = load_cost_inputs(repository_root/'tests/fixtures/f11/cost-inputs.json')
    source_book = BudgetLedger(tmp_path/'SYNTHETIC-closed-source.json',
        scope_id=settings['ledger']['scope_id'], utc_now=lambda:synthetic_now,
        monotonic_now=lambda:100.0, controller_session_id='SYNTHETIC-CLOSED-SNAPSHOT')
    source_book.initialize(baseline)
    closed_path = tmp_path/'SYNTHETIC-closed-ledger.json'
    closed_path.write_bytes(source_book.path.read_bytes())
    closed_raw = closed_path.read_bytes()
    closed = json.loads(closed_raw)
    assert closed['revision'] == 1 and not closed['reservations'] and not closed['claims']
    assert not closed['cleanup_open'] and not closed['cleanup_blocked']

    support_path = tmp_path/'SYNTHETIC-aws-support.json'
    support_path.write_text(json.dumps(_support_payloads(settings)['aws'], indent=2, sort_keys=True)+'\n')
    paths = {'CNB_CAL_PRICE_SOURCE':price_path, 'CNB_CAL_AWS_SUPPORT':support_path,
        'CNB_CAL_CLOSED_LEDGER_PATH':closed_path, 'CNB_CAL_O16_SOURCE':o16_path,
        'CNB_CAL_O9_SOURCE':o9_path,'CNB_CAL_O32_SOURCE':o32_path}
    accepted = {'cost_input_id':settings['pricing']['id'],
        'prices_checked_on':settings['pricing']['checked_on'], 'funding':dict(settings['pricing']['funding']),
        'source_scope':[str(price_path)], 'source_sha256':hashlib.sha256(price_path.read_bytes()).hexdigest()}
    selected_components = json.loads(json.dumps(settings['pricing']['components']['calibration']))
    for provider_costs in selected_components.values():
        for component in provider_costs.values():
            component['amount_usd'] = str(__import__('decimal').Decimal(component['amount_usd']))
    selection = {'selected_pricing':{
        'components.calibration':selected_components,
        'result_transfer.calibration':settings['pricing']['result_transfer']['calibration'],
        'expiry':settings['pricing']['expiry']}}
    _exercise_cal_s1_retained_fixture(repository_root, tmp_path, monkeypatch, request,
        paths=paths, closed_raw=closed_raw, closed=closed, accepted=accepted,
        selection=selection, source_quote=json.loads(price_path.read_text()),
        o16_hash=o16_hash, o9_hash=o9_hash,
        o16={'path':fc._O16_CEILING_AMENDMENT_PATH,'sha256':o16_hash},
        o9={'path':str(o9_path),'sha256':o9_hash}, o32=o32, o32_hash=o32_hash)


def test_cal_s1_generated_frozen_preflight_with_closed931_and_real_o16_o9(
        repository_root, tmp_path, monkeypatch, request):
    """Opt-in protected TEMP qualification; all CAL decision evidence is synthetic."""
    import os

    mode = _cal_protected_input_mode(os.environ)
    if mode is None:
        pytest.skip('protected closed-ledger/source inputs not configured')
    common_names = sorted(_CAL_COMMON_INPUTS)
    route_names = sorted(_CAL_COPY_INPUTS if mode == 'copy' else _CAL_NATIVE_INPUTS)
    names = (*common_names, *route_names, 'THESIS_ROOT')
    configured = {name: os.environ.get(name) for name in names}
    paths = {name: Path(value).resolve() for name, value in configured.items()}
    assert all(path.is_file() for key, path in paths.items() if key != 'THESIS_ROOT')
    assert (paths['THESIS_ROOT'] / 'advisor/docs/design_document.md').is_file()
    assert (paths['THESIS_ROOT'] / 'DECISIONS.md').is_file()

    def verified(name, sha256):
        raw = paths[name].read_bytes()
        assert hashlib.sha256(raw).hexdigest() == sha256, name
        return json.loads(raw)

    if mode == 'copy':
        manifest = verified('CNB_CAL_INPUT_MANIFEST',
            '9569ec07dbc7ee699992a8674ab0e33c12bf4db6bc7d7d9d545586191eea6160')
        assert manifest['CAL_launch_authority'] is False
        assert manifest['active_ledger_or_card_copied'] is False
        assert manifest['credentials_copied'] is False
    closed_raw = paths['CNB_CAL_CLOSED_LEDGER_PATH'].read_bytes()
    assert hashlib.sha256(closed_raw).hexdigest() == 'cfb022017544a414de8450b6a2a84a805c5d1a4def57b1ae9b51da839d24139d'
    closed = json.loads(closed_raw)
    assert (closed['revision'], closed['scope_id']) == (931, 'thesis-primary')
    assert (len(closed['reservations']), len(closed['claims']), len(closed['events'])) == (143, 143, 352)
    assert closed['cleanup_open'] == [] and closed['cleanup_blocked'] == []
    accepted = verified('CNB_CAL_ACCEPTED_COST_INPUTS',
        'c50b192c47cdf9d3b81f24129933efd4352ef7c66bf3bde8e988f43fa44eeba0')
    if mode == 'copy':
        selection = verified('CNB_CAL_PRICE_SELECTION',
            'e9f79d38a91408e34a481a207c76f2c946057bce1ba147ad382e1650ede5f5b9')
    else:
        settings_raw = paths['CNB_CAL_NATIVE_SETTINGS_PATH'].read_bytes()
        settings_sha256 = hashlib.sha256(settings_raw).hexdigest()
        assert str(paths['CNB_CAL_NATIVE_SETTINGS_PATH']) == (
            '/etc/cloud-network-benchmark/unbound-evidence/unbound-case/'
            'operator-case/reviewed-evidence/unbound-case/'
            'operator-settings-O25-PREAUTH-01.json')
        assert settings_sha256 == 'a8bcbf21631d6d5e016efeda0bc81ed6368719a1b0a6d670436f453ec7e44b00'
        selection = _cal_selection_from_original_settings(json.loads(settings_raw), settings_sha256,
            'e9f79d38a91408e34a481a207c76f2c946057bce1ba147ad382e1650ede5f5b9')
    aws_support = verified('CNB_CAL_AWS_SUPPORT',
        '283e6f5b8d9380aeca47858b9a89fa3b5e3258bed9418c58d713b248b65187a7')
    source_quote = json.loads(paths['CNB_CAL_PRICE_SOURCE'].read_text())
    assert str(paths['CNB_CAL_PRICE_SOURCE']) == accepted['source_scope'][0]
    assert hashlib.sha256(paths['CNB_CAL_PRICE_SOURCE'].read_bytes()).hexdigest() == accepted['source_sha256']
    o16_hash = hashlib.sha256(paths['CNB_CAL_O16_SOURCE'].read_bytes()).hexdigest()
    o9_hash = hashlib.sha256(paths['CNB_CAL_O9_SOURCE'].read_bytes()).hexdigest()
    o32_hash = hashlib.sha256(paths['CNB_CAL_O32_SOURCE'].read_bytes()).hexdigest()
    assert o16_hash == 'b2708f3ebd23291006404f52bf93b79058c06c5bdcf20d391c1e8b43324c41e8'
    assert o9_hash == 'ef76e9f7d1ee5473e69dd37b2d04ab163e519da8a6d4473dcc7d549a96866305'
    assert o32_hash == '096d67c88343457cd31a8918d8f3ecdbe53c8d4ec40fcce9d2101c370928015c'
    o16 = {'path': str(paths['CNB_CAL_O16_SOURCE']), 'sha256': o16_hash}
    o9 = {'path': str(paths['CNB_CAL_O9_SOURCE']), 'sha256': o9_hash}
    o32 = {'path': str(paths['CNB_CAL_O32_SOURCE']), 'sha256': o32_hash}

    _exercise_cal_s1_retained_fixture(repository_root, tmp_path, monkeypatch, request,
        paths=paths, closed_raw=closed_raw, closed=closed, accepted=accepted,
        selection=selection, source_quote=source_quote, o16_hash=o16_hash, o9_hash=o9_hash,
        o16=o16, o9=o9, o32=o32, o32_hash=o32_hash)
