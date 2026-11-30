"""Synthetic O32-descended CAL funding reconciliation; never provider or ledger live work."""
import copy
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cloud_network_benchmark.admission import (BudgetLedger, CALUnusedAllocationReplacement,
    load_cost_inputs)
from cloud_network_benchmark.financial_controls import financial_binding
from tests.integration import test_campaign_admission as campaign_fixtures


def test_cal_unused_replacement_public_cancel_rejects_unpinned_delegated_source(
        tmp_path, monkeypatch):
    import cloud_network_benchmark.admission as admission

    def source_ref(name, raw):
        path = tmp_path / name
        path.write_bytes(raw)
        return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}

    original = source_ref("synthetic-original.txt",
        b"Then prepare and start the calibration. I authorize u to do that yourself.")
    # Keep every expected phrase but deliberately give this caller-authored source
    # a digest different from the pinned genuine continuation Source.
    delegated = source_ref("synthetic-delegation.txt",
        b"Please fix this and continue with calibration, make a decision yourself, even if it is not perfect.")
    monkeypatch.setattr(admission, "_CAL_CURRENT_HISTORY_FUNDING_SOURCE_SHA256", original["sha256"])
    refs = {name: source_ref(f"{name}.bin", f"synthetic {name}".encode()) for name in (
        "paid_card", "draft", "config", "runtime", "parent_manifest", "recovery",
        "terminal_journal", "lifecycle_result", "controller_quiescence")}
    body = {"schema_version": 1, "kind": "cal-unused-allocation-replacement-v1",
        "prior": {"reservation_id": "SYNTHETIC-RID", "authority_source": original,
            "delegated_user_source": delegated, **{name: refs[name] for name in (
                "paid_card", "draft", "config", "runtime", "parent_manifest", "recovery",
                "terminal_journal", "lifecycle_result")}},
        "closure": {"ledger_path": str(tmp_path / "ledger.json"), "scope_id": "synthetic",
            "controller_session_id": "synthetic-session", "expected_revision": 0,
            "expected_ledger_sha256": "0" * 64,
            "reconcile_events": {p: f"event-{p}" for p in ("aws", "azure", "gcp")},
            "absence_receipts": {p: refs["controller_quiescence"] for p in ("aws", "azure", "gcp")},
            "controller_quiescence": refs["controller_quiescence"],
            "campaign_driver_lock": {}, "campaign_journal_lock": {}, "external_calls": 0,
            "creation_claims": [], "expiry_registration_count": 0, "incurred_usd": "0",
            "released_usd": "0", "provider_billing": {p: {} for p in ("aws", "azure", "gcp")},
            "restored_funding_by_bucket": {}},
        "replacement": {"replaces_reservation_id": "SYNTHETIC-RID",
            "candidate_binding_sha256": "a" * 64, "draft": refs["draft"], "config": refs["config"],
            "runtime": refs["runtime"], "parent_manifest": refs["parent_manifest"],
            "cost_input": refs["draft"], "stage_id": "synthetic-stage", "entry_id": "CAL-S1",
            "workflow_profile": "all_cloud_calibration_v1", "cap_seconds": 5100,
            "run_ids": {p: f"synthetic-{p}" for p in ("aws", "azure", "gcp")},
            "namespaces": {p: f"synthetic-{p}-ns" for p in ("aws", "azure", "gcp")},
            "funding_by_bucket": {}}}
    source_path = tmp_path / "synthetic-replacement.json"
    source_path.write_text(json.dumps(body, sort_keys=True))
    proof = CALUnusedAllocationReplacement(str(source_path),
        hashlib.sha256(source_path.read_bytes()).hexdigest())
    book = BudgetLedger(tmp_path / "ledger.json", scope_id="synthetic",
        utc_now=lambda: datetime(2026, 11, 30, tzinfo=timezone.utc),
        monotonic_now=lambda: 1., controller_session_id="SYNTHETIC-SESSION")
    with pytest.raises(ValueError, match="does not bind both human authorization records"):
        book.cancel_proven_unlaunched(proof)
    assert not (tmp_path / "ledger.json").exists()


def _setup(tmp_path, repository_root, monkeypatch, request, *, primary="6.8142"):
    import cloud_network_benchmark.financial_controls as fc
    import cloud_network_benchmark.admission as admission

    tmp_path.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    settings = campaign_fixtures.operator_settings(tmp_path, repository_root, monkeypatch,
        clock_now=now)
    settings["ledger"]["scope_id"] = "thesis-primary"
    window = {"not_before_utc": (now + timedelta(minutes=3)).isoformat(),
        "not_after_utc": (now + timedelta(hours=5)).isoformat()}
    campaign_fixtures._configure_fixed_calibration_profile(settings, window)
    settings["approvals"]["calibration_authorized"]["fields"] = {
        "execution_window_utc": window, "dispatch_window_utc": dict(window)}
    settings["pricing"]["funding"].update(primary=primary, uncertainty="1.7443",
        tax="0", replacements="0")
    o9 = {"path": str(tmp_path / "SYNTHETIC-O9.json"),
        "sha256": "410ce512289aefcd8cb1bf54fa9453d76d726d191937596b9c44e294a5b4dd41"}
    o16 = {"path": str(tmp_path / "SYNTHETIC-O16.json"),
        "sha256": "7c2e23e5542316ab6e53e000595542af9912d3887d6ac340e11321e2a6c781c5"}
    o32 = {"path": str(tmp_path / "SYNTHETIC-O32.json"),
        "sha256": "cc62e400de063732df80ecd999aa71f89b4675c4350852b9e10b3b27fca99eaa"}
    settings["pricing"].update(cal_prior_budget_amendment=o9,
        cal_ceiling_amendment=o16, cal_total_ceiling_amendment=o32,
        cal_s1_scope={"batch_id": "SYNTHETIC-CAL-S1", "scope_id": "thesis-primary"})
    monkeypatch.setattr(fc, "validate_o9_budget_amendment_source", lambda *_a, **_k: None)
    monkeypatch.setattr(fc, "validate_o16_ceiling_amendment_source", lambda *_a, **_k: None)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source", lambda *_a, **_k: None)
    stage = campaign_fixtures.prepare_stage({"stage": "calibration"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), campaign_fixtures.Clock(now), draft=True)
    campaign_fixtures.register_generated_cleanup(stage, request)
    entry = stage["entries"][0]
    _runtime, _parent, _children, request_row, plan = campaign_fixtures.load_entry(stage, entry,
        repository_root, allow_missing_approval_evidence=True)
    inputs = load_cost_inputs(Path(stage["cost_input_path"]))
    binding = financial_binding(plan, request_row)
    valid_until = (now + timedelta(hours=8)).isoformat()
    urls = ["https://example.invalid/SYNTHETIC-NONAUTHORIZING"]
    fx_path = tmp_path / "SYNTHETIC-CAL-fx.json"
    fx_data = {"checked_at": now.isoformat(), "valid_until": valid_until,
        "official_urls": urls, "currency": "USD", "budget_currency": "EUR",
        "conservative_eur_per_unit": "1"}
    fx_path.write_text(json.dumps(fx_data, sort_keys=True))
    fx = {**fx_data, "path": str(fx_path),
        "sha256": hashlib.sha256(fx_path.read_bytes()).hexdigest()}
    external_path = tmp_path / "SYNTHETIC-CAL-external.json"
    external_data = {"checked_at": now.isoformat(), "valid_until": valid_until,
        "official_urls": urls, "ledger_scope_id": "thesis-primary", "currency": "EUR",
        "gross_eur": "0", "personal_cash_eur": "0", "excludes_this_ledger": True}
    external_path.write_text(json.dumps(external_data, sort_keys=True))
    external = campaign_fixtures._checked_source_reference(external_path, urls,
        external_data["checked_at"], valid_until)
    caps = {"project_eur": "1000", "working_eur": "1000", "protected_eur": "0",
        "personal_cash_eur": "1000", "run_eur": "8", "batch_eur": "9.44",
        "stage_eur": "9.44", "providers_eur": {p: "1000" for p in ("aws", "azure", "gcp")}}
    evidence_id = "SYNTHETIC-CAL-FUNDING-TEST"
    approval = {"schema_version": 1, "kind": "genuine-human-cal-s1-paid-approval",
        "approved_by": "Katya", "evidence_id": evidence_id, "approved_at": now.isoformat(),
        "valid_from": now.isoformat(), "valid_until": valid_until, "dispatch_performed": False,
        "funding_applied": False, "ledger_mutated": False, "reserve_release_eur": "0",
        "case_max_eur": "9.44", "o16_ceiling_amendment_sha256": o16["sha256"],
        "o9_prior_budget_sha256": o9["sha256"], "o32_total_ceiling_amendment_sha256": o32["sha256"],
        "scope": {"batch_id": "SYNTHETIC-CAL-S1", "stage_id": stage["stage_id"],
            "ledger_scope_id": "thesis-primary", "entry": binding, "approved_run_count": 3,
            "provider_runs": 3, "vms_per_provider": 2, "one_parent": True, "one_attempt": True,
            "workflow_profile": "all_cloud_calibration_v1", "mode": "calibration",
            "config_id": "exp-001-calibration", "lifetime_seconds": 5100,
            "execution_window_utc": window, "dispatch_window_utc": window,
            "no_acceptance_day_week_or_failure_scope": True},
        "caps": caps, "no_new_reserve_or_hold_reset": True}
    approval_path = tmp_path / "SYNTHETIC-CAL-approval.json"
    approval_path.write_text(json.dumps(approval, sort_keys=True))
    card = {"schema_version": 1, "kind": "explicit-human-paid-approval",
        "evidence_id": evidence_id, "approved_by": "Katya", "approved_at": now.isoformat(),
        "valid_from": now.isoformat(), "valid_until": valid_until, "currency": "EUR",
        "ledger_scope_id": "thesis-primary", "batch_id": "SYNTHETIC-CAL-S1",
        "stage_id": stage["stage_id"], "approved_run_count": 3, "entries": [binding],
        "caps": caps, "price": {"path": inputs.source_path, "sha256": inputs.payload_sha256,
            "official_urls": urls, "checked_at": now.isoformat(), "valid_until": valid_until},
        "fx": fx, "external_liabilities": external,
        "cal_ceiling_amendment": o16, "cal_prior_budget_amendment": o9,
        "continuation_total_ceiling_amendment": o32, "other_gross_eur": "0",
        "other_personal_cash_eur": "0", "fx_card_fee_rate": "0", "fixed_fees_eur": "0",
        "funding_treatment": "full-personal-cash-no-offsets",
        "cal_approval": {"path": str(approval_path),
            "sha256": hashlib.sha256(approval_path.read_bytes()).hexdigest()}}
    card_path = tmp_path / "SYNTHETIC-CAL-card.json"
    card_path.write_text(json.dumps(card, sort_keys=True))
    auth_ref = {"source_path": str(card_path),
        "source_sha256": hashlib.sha256(card_path.read_bytes()).hexdigest()}
    plan = __import__("dataclasses").replace(plan,
        prerequisites={**plan.prerequisites, "paid_authorization": auth_ref})

    # A low-funding prior cost source plus O32-descended source history produces
    # positive CAL-only increments through the actual reconcile calculation.
    old_payload = copy.deepcopy(dict(inputs.payload))
    old_payload["funding"] = {key: "0" for key in ("uncertainty", "tax", "replacements", "optional")}
    old_payload["funding"]["primary"] = "1"
    old_path = tmp_path / "SYNTHETIC-old-costs.json"
    old_path.write_text(json.dumps(old_payload, sort_keys=True))
    old_inputs = load_cost_inputs(old_path)
    ledger_path = Path(settings["ledger"]["path"])
    book = BudgetLedger(ledger_path, scope_id="thesis-primary", utc_now=lambda: now,
        monotonic_now=lambda: 100., controller_session_id="SYNTHETIC-CAL-RECONCILE")
    book.initialize(old_inputs)
    state = book.inspect()
    state["source_history"].append({"path": "SYNTHETIC-O32-descended-history",
        "sha256": "a" * 64, "source_sha256": "b" * 64,
        "o32_financial_amendment": {"synthetic_history_marker": True}})
    book._write(state)
    expected_ledger = {"revision": book.inspect()["revision"],
        "sha256": hashlib.sha256(ledger_path.read_bytes()).hexdigest()}
    source_path = tmp_path / "SYNTHETIC-CAL-funding-source.json"
    source_path.write_text(json.dumps({"kind": "SYNTHETIC-NONAUTHORIZING-CAL-SOURCE"}, sort_keys=True))
    source_ref = {"path": str(source_path), "sha256": hashlib.sha256(source_path.read_bytes()).hexdigest()}
    monkeypatch.setattr(admission, "_CAL_CURRENT_HISTORY_FUNDING_SOURCE_SHA256", source_ref["sha256"])
    bundle = {"source": source_ref, "expected_closed_ledger": expected_ledger,
        "financial_authorization_sha256": auth_ref["source_sha256"],
        "normalized_cost_sha256": inputs.payload_sha256}
    review_path = tmp_path / "SYNTHETIC-cost-review.json"
    review_path.write_text("SYNTHETIC REVIEW EVIDENCE")
    review = {"evidence_id": "SYNTHETIC-COST-REVIEW", "source_path": str(review_path),
        "source_sha256": hashlib.sha256(review_path.read_bytes()).hexdigest(),
        "reviewed_payload_sha256": inputs.payload_sha256, "scope_id": "thesis-primary", "status": "reviewed"}
    return book, inputs, review, bundle, (plan, request_row), now, state, card_path, approval_path


def test_cal_current_history_funding_reconciles_once_with_locked_finance_check(
        repository_root, tmp_path, monkeypatch, request):
    book, inputs, review, bundle, plan_request, _now, before, card_path, approval_path = _setup(
        tmp_path, repository_root, monkeypatch, request)
    result = book.reconcile_cost_source(inputs, review, cal_financial_amendment=bundle,
        financial_plans=[plan_request])
    assert {key: result["funding_remaining"][key] for key in
        ("primary", "uncertainty", "tax", "replacements")} == {
            "primary": "6.8142", "uncertainty": "1.7443", "tax": "0", "replacements": "0"}
    assert result["reservations"] == before["reservations"]
    assert result["claims"] == before["claims"] and result["events"] == before["events"]
    assert result["source_history"][1]["o32_financial_amendment"] == {"synthetic_history_marker": True}
    assert result["source_history"][-1]["cal_current_history_funding"]["incremental_funding_usd"] == {
        "primary": "5.8142", "uncertainty": "1.7443", "tax": "0", "replacements": "0", "optional": "0"}
    written = book.path.read_bytes()
    replay = book.reconcile_cost_source(inputs, review, cal_financial_amendment=bundle,
        financial_plans=[plan_request])
    assert book.path.read_bytes() == written


def test_cal_unused_replacement_full_public_chain(repository_root, tmp_path, monkeypatch, request):
    """Linux integration for one closed, proven-unused CAL allocation replacement."""
    import dataclasses
    import cloud_network_benchmark.admission as admission
    book, inputs, review, bundle, plan_request, now, _before, _card, _approval = _setup(
        tmp_path, repository_root, monkeypatch, request, primary="1.0000")
    plan, reservation_request = plan_request
    book.reconcile_cost_source(inputs, review, cal_financial_amendment=bundle,
        financial_plans=[(plan, reservation_request)])
    prerequisites = dict(plan.prerequisites)
    for key in ("f10_offline", "quota_review", "paid_acceptance", "calibration_authorized"):
        prerequisites[key] = {"evidence_id": "SYNTHETIC-TEST-ONLY", "status": "synthetic only"}
    plan = dataclasses.replace(plan, prerequisites=prerequisites)
    monkeypatch.setattr(admission.BudgetLedger, "_validate_gate_evidence", staticmethod(lambda *_a, **_k: None))
    monkeypatch.setattr("cloud_network_benchmark.admission._validate_paid_acceptance_evidence",
        lambda *_a, **_k: None)
    reserved = book.reserve(reservation_request, plan=plan)
    assert reserved.newly_reserved
    if not Path("/proc/self/stat").is_file():
        pytest.skip("replacement cancellation/claim continuation requires Linux /proc")
    assert replay["revision"] == result["revision"]

    # A second distinct typed approval cannot reuse this one-use source.
    import dataclasses
    card = json.loads(card_path.read_text())
    approval = json.loads(approval_path.read_text())
    card["evidence_id"] = approval["evidence_id"] = "SYNTHETIC-CAL-SECOND-CASE"
    approval_path.write_text(json.dumps(approval, sort_keys=True))
    card["cal_approval"]["sha256"] = hashlib.sha256(approval_path.read_bytes()).hexdigest()
    card_path.write_text(json.dumps(card, sort_keys=True))
    second_auth = hashlib.sha256(card_path.read_bytes()).hexdigest()
    second_plan, second_request = plan_request
    second_plan = dataclasses.replace(second_plan, prerequisites={**second_plan.prerequisites,
        "paid_authorization": {"source_path": str(card_path), "source_sha256": second_auth}})
    second_bundle = {**bundle, "financial_authorization_sha256": second_auth}
    with pytest.raises(ValueError, match="CAL funding source is already consumed"):
        book.reconcile_cost_source(inputs, review, cal_financial_amendment=second_bundle,
            financial_plans=[(second_plan, second_request)])
    assert book.path.read_bytes() == written


def test_cal_current_history_funding_rejects_stale_baseline_and_open_predecessor(
        repository_root, tmp_path, monkeypatch, request):
    book, inputs, review, bundle, plan_request, _now, _before, _card_path, _approval_path = _setup(
        tmp_path / "open", repository_root, monkeypatch, request)
    actual_read = book._read
    wrong_source_path = tmp_path / "wrong-cal-source.json"
    wrong_source_path.write_text("SYNTHETIC WRONG SOURCE")
    wrong = dict(bundle)
    wrong["source"] = {"path": str(wrong_source_path),
        "sha256": hashlib.sha256(wrong_source_path.read_bytes()).hexdigest()}
    unchanged = book.path.read_bytes()
    with pytest.raises(ValueError, match="exact typed CAL funding validation failed"):
        book.reconcile_cost_source(inputs, review, cal_financial_amendment=wrong,
            financial_plans=[plan_request])
    assert book.path.read_bytes() == unchanged
    book._read = lambda **kwargs: {**actual_read(**kwargs),
        "cleanup_open": ["SYNTHETIC-OPEN-PREDECESSOR"]}
    with pytest.raises(ValueError, match="financial_outstanding_liability"):
        book.reconcile_cost_source(inputs, review, cal_financial_amendment=bundle,
            financial_plans=[plan_request])
    book._read = actual_read
    original_bytes = book.path.read_bytes()
    fresh = dict(bundle)
    fresh["expected_closed_ledger"] = {**bundle["expected_closed_ledger"], "sha256": "0" * 64}
    with pytest.raises(ValueError, match="ledger snapshot changed"):
        book.reconcile_cost_source(inputs, review, cal_financial_amendment=fresh,
            financial_plans=[plan_request])
    assert book.path.read_bytes() == original_bytes


def test_cal_current_history_funding_rejects_increment_over_source_bound(
        repository_root, tmp_path, monkeypatch, request):
    book, inputs, review, bundle, plan_request, _now, _before, _card_path, _approval_path = _setup(
        tmp_path, repository_root, monkeypatch, request, primary="6.8143")
    with pytest.raises(ValueError, match="CAL incremental funding exceeds its exact source"):
        book.reconcile_cost_source(inputs, review, cal_financial_amendment=bundle,
            financial_plans=[plan_request])


def test_o32_descended_positive_delta_still_needs_an_authorized_path(
        repository_root, tmp_path, monkeypatch, request):
    book, inputs, review, _bundle, plan_request, _now, _before, _card_path, _approval_path = _setup(
        tmp_path, repository_root, monkeypatch, request)
    original = book.path.read_bytes()
    with pytest.raises(ValueError, match="O32-descended funding requires a standing Source"):
        book.reconcile_cost_source(inputs, review, financial_plans=[plan_request])
    assert book.path.read_bytes() == original
