"""SYNTHETIC TEST ONLY: partial residual transactions on disposable ledgers."""
from __future__ import annotations

import copy
import hashlib
import json
from decimal import Decimal, ROUND_CEILING
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cloud_network_benchmark.admission import BudgetLedger, Reconciliation
from cloud_network_benchmark.financial_controls import (FinancialError, amount, liability,
    derive_record_exposures_eur, check_shared_finances, partial_revaluation_identity_sha256)
from cloud_network_benchmark import financial_controls
from tests.financial_helpers import synthetic_finances


def _save(path: Path, value: dict) -> dict:
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _fixture(tmp_path: Path, *, open_cleanup: bool = False, insufficient: bool = False,
             template_source: bool = False):
    """Create a funded, never-launched, wholly synthetic reservation in TEMP."""
    book, plans, _card, _card_path = synthetic_finances(tmp_path, paid=True)
    request, plan = plans[0]
    assert book.reserve(request, plan=plan).status == "reserved"
    state = book.inspect()
    rid, record = next(iter(state["reservations"].items()))
    record["cleanup_open"] = open_cleanup
    record["lifecycle_terminal"] = not open_cleanup
    record["provider_cleanup"] = {provider: not open_cleanup for provider in ("aws", "azure", "gcp")}
    record["creation_claims"] = []
    record.pop("expiry_fingerprint", None)
    record.pop("expiry_registered", None)
    record["provider_billing"] = {provider: {"actual_usd": None, "estimate_usd": None,
        "final": False, "event_id": None, "history": []} for provider in ("aws", "azure", "gcp")}
    if insufficient:
        record["funding_moves"] = {"primary": "0.01"}
    if not template_source:
        components_source = {provider: {"components": copy.deepcopy(envelope["components"])}
            for provider, envelope in record["plan"]["cost_envelopes"].items()}
        source_ref = _save(tmp_path / "SYNTHETIC-partial-components.json",
            {"schema_version": 1, "fixture_scope": "synthetic-test-only",
             "provider_run_envelopes": components_source})
        for envelope in record["plan"]["cost_envelopes"].values():
            envelope["source_path"] = source_ref["path"]
            envelope["source_sha256"] = source_ref["sha256"]
            envelope["source_kind"] = "synthetic-test-only"
        record["execution_scope"] = "offline_simulation"
    state["cleanup_open"] = [rid] if open_cleanup else []
    book._write(state)
    return book, rid


def _approval(book: BudgetLedger, rid: str, tmp_path: Path, *, disposition="withdraw_from_commitment"):
    state = book.inspect()
    record = state["reservations"][rid]
    expected = hashlib.sha256(book.path.read_bytes()).hexdigest()
    identity = partial_revaluation_identity_sha256(record)
    removed_by_provider = {provider: {"compute": record["plan"]["cost_envelopes"][provider]
        ["components"]["compute"]["amount_usd"]} for provider in ("aws", "azure", "gcp")}
    removed_by_bucket = {"primary": sum((amount(row["compute"]) for row in removed_by_provider.values()), Decimal(0))}
    no_vm = {}
    fees = {}
    for provider in ("aws", "azure", "gcp"):
        no_vm[provider] = _save(tmp_path / f"SYNTHETIC-{provider}-no-vm.json", {
            "reservation_id": rid, "provider": provider, "no_vm_proved": True,
            "expiry_unregistered": True, "framework_dispatch_excluded": True,
            "fixture_scope": "SYNTHETIC_TEST_ONLY"})
        fees[provider] = _save(tmp_path / f"SYNTHETIC-{provider}-fees.json", {
            "reservation_id": rid, "provider": provider, "fee_bound": True,
            "maximum_fee_eur": "0", "fixture_scope": "SYNTHETIC_TEST_ONLY"})
    evidence_ref = _save(tmp_path / "SYNTHETIC-partial-evidence.json", {
        "schema_version": 1, "kind": "verified-no-vm-partial-revaluation-evidence",
        "scope_id": book.scope_id, "reservation_id": rid, "expected_ledger_sha256": expected,
        "reservation_identity_sha256": identity, "no_creation_proved": True,
        "expiry_unregistered": True, "framework_dispatch_excluded": True, "cleanup_closed": True,
        "provider_no_vm_sources": no_vm, "provider_fee_sources": fees,
        "removed_components_by_provider": removed_by_provider,
        "fixture_scope": "SYNTHETIC_TEST_ONLY"})
    residual = {}
    for provider in ("aws", "azure", "gcp"):
        components = record["plan"]["cost_envelopes"][provider]["components"]
        original_usd = sum((amount(component["amount_usd"]) for component in components.values()), Decimal(0))
        residual_usd = (original_usd - amount(components["compute"]["amount_usd"])).quantize(
            Decimal(".0001"), rounding=ROUND_CEILING)
        original_eur = amount(record["financial"]["providers_eur"][provider])
        margin = max(original_eur - liability(original_usd * amount(record["financial"]["rate"])), Decimal(0))
        residual[provider] = str(liability(residual_usd * amount(record["financial"]["rate"])) + margin)
    approval_ref = _save(tmp_path / "SYNTHETIC-explicit-human-authority.json", {
        "schema_version": 1, "kind": "explicit-human-partial-liability-revaluation",
        "decision": "approved", "authorization_id": "SYNTHETIC_TEST_ONLY",
        "approved_by": "SYNTHETIC_TEST_ONLY", "approved_at_utc": "2026-11-10T00:00:00Z",
        "valid_from_utc": "2026-11-10T00:00:00Z", "valid_until_utc": "2026-11-11T00:00:00Z",
        "scope_id": book.scope_id,
        "reservation_id": rid, "expected_ledger_sha256": expected,
        "reservation_identity_sha256": identity, "idempotency_key": "SYNTHETIC-ONE-APPLICATION",
        "funding_disposition": disposition, "funding_by_bucket": {k: str(v) for k,v in removed_by_bucket.items()},
        "residual_providers_eur": residual, "evidence_source": evidence_ref,
        "fixture_scope": "SYNTHETIC_TEST_ONLY"})
    return approval_ref, expected


def _batch_fixture(tmp_path: Path, *, count=4, human_authority_source=None,
                   template_source: bool = False, scope_id="SYNTHETIC-OFFLINE"):
    book, plans, _card, _card_path = synthetic_finances(tmp_path, count=count,
        paid=True, scope_id=scope_id)
    for request, plan in plans:
        assert book.reserve(request, plan=plan).status == "reserved"
    state = book.inspect()
    if not template_source:
        component_source = {provider: {"components": copy.deepcopy(envelope["components"])}
            for provider, envelope in next(iter(state["reservations"].values()))["plan"]["cost_envelopes"].items()}
        components_ref = _save(tmp_path / "SYNTHETIC-batch-components.json",
            {"schema_version": 1, "fixture_scope": "synthetic-test-only",
             "provider_run_envelopes": component_source})
    state["cleanup_open"] = []
    for record in state["reservations"].values():
        record["cleanup_open"] = False
        record["lifecycle_terminal"] = True
        record["provider_cleanup"] = {provider: True for provider in ("aws", "azure", "gcp")}
        record["creation_claims"] = []
        record.pop("expiry_fingerprint", None)
        record.pop("expiry_registered", None)
        record["provider_billing"] = {provider: {"actual_usd": None, "estimate_usd": None,
            "final": False, "event_id": None, "history": []} for provider in ("aws", "azure", "gcp")}
        if not template_source:
            for envelope in record["plan"]["cost_envelopes"].values():
                envelope["source_path"] = components_ref["path"]
                envelope["source_sha256"] = components_ref["sha256"]
                envelope["source_kind"] = "synthetic-test-only"
            record["execution_scope"] = "offline_simulation"
    book._write(state)
    expected = hashlib.sha256(book.path.read_bytes()).hexdigest()
    entries = {}
    for rid, record in state["reservations"].items():
        identity = partial_revaluation_identity_sha256(record)
        removed = {provider: {"compute": record["plan"]["cost_envelopes"][provider]
            ["components"]["compute"]["amount_usd"]} for provider in ("aws", "azure", "gcp")}
        removed_buckets = {"primary": sum((amount(row["compute"]) for row in removed.values()), Decimal(0))}
        no_vm, fees = {}, {}
        for provider in ("aws", "azure", "gcp"):
            no_vm[provider] = _save(tmp_path / f"SYNTHETIC-{rid}-{provider}-no-vm.json", {
                "reservation_id": rid, "provider": provider, "no_vm_proved": True,
                "expiry_unregistered": True, "framework_dispatch_excluded": True})
            fees[provider] = _save(tmp_path / f"SYNTHETIC-{rid}-{provider}-fees.json", {
                "reservation_id": rid, "provider": provider, "fee_bound": True,
                "maximum_fee_eur": "0"})
        evidence_ref = _save(tmp_path / f"SYNTHETIC-{rid}-evidence.json", {
            "schema_version": 1, "kind": "verified-no-vm-partial-revaluation-evidence",
            "scope_id": book.scope_id, "reservation_id": rid, "expected_ledger_sha256": expected,
            "reservation_identity_sha256": identity, "no_creation_proved": True,
            "expiry_unregistered": True, "framework_dispatch_excluded": True, "cleanup_closed": True,
            "provider_no_vm_sources": no_vm, "provider_fee_sources": fees,
            "removed_components_by_provider": removed})
        residual = {}
        for provider in ("aws", "azure", "gcp"):
            components = record["plan"]["cost_envelopes"][provider]["components"]
            original_usd = sum((amount(component["amount_usd"]) for component in components.values()), Decimal(0))
            residual_usd = (original_usd - amount(components["compute"]["amount_usd"])).quantize(
                Decimal(".0001"), rounding=ROUND_CEILING)
            original_eur = amount(record["financial"]["providers_eur"][provider])
            margin = max(original_eur - liability(original_usd * amount(record["financial"]["rate"])), Decimal(0))
            residual[provider] = str(liability(residual_usd * amount(record["financial"]["rate"])) + margin)
        entries[rid] = {"reservation_identity_sha256": identity, "evidence_source": evidence_ref,
            "funding_disposition": "withdraw_from_commitment",
            "funding_by_bucket": {key: str(value) for key, value in removed_buckets.items()},
            "residual_providers_eur": residual, "removed_components_by_provider": removed}
    approval_document = {
        "schema_version": 1, "kind": "explicit-human-partial-liability-revaluation-batch",
        "decision": "approved", "authorization_id": "SYNTHETIC_TEST_ONLY",
        "approved_by": "SYNTHETIC_TEST_ONLY", "approved_at_utc": "2026-11-10T00:00:00Z",
        "valid_from_utc": "2026-11-10T00:00:00Z", "valid_until_utc": "2026-11-11T00:00:00Z",
        "scope_id": book.scope_id, "expected_ledger_sha256": expected,
        "idempotency_key": "SYNTHETIC-FOUR-ROW-DECISION", "entries": entries,
        "fixture_scope": "SYNTHETIC_TEST_ONLY"}
    if human_authority_source is not None:
        approval_document["human_authority_source"] = human_authority_source
    approval = _save(tmp_path / "SYNTHETIC-four-row-batch-authority.json", approval_document)
    return book, approval, expected


def _project(state, scope_id):
    return derive_record_exposures_eur(state, scope_id=scope_id, rate=Decimal("1.0201"))[0]


@pytest.mark.parametrize("disposition", ["withdraw_from_commitment", "return_to_remaining"])
def test_synthetic_partial_transaction_reduces_shared_admission_once_and_replays_idempotently(tmp_path, disposition, monkeypatch):
    book, rid = _fixture(tmp_path)
    before_state = book.inspect()
    before_record = copy.deepcopy(before_state["reservations"][rid])
    before = _project(before_state, book.scope_id)
    history = copy.deepcopy(before_state["source_history"])
    approval, expected = _approval(book, rid, tmp_path, disposition=disposition)
    monkeypatch.setattr(financial_controls, "_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256", approval["sha256"])
    event = book.apply_partial_liability_revaluation(reservation_id=rid,
        approval_reference=approval, expected_ledger_sha256=expected)
    after_state = book.inspect()
    after = _project(after_state, book.scope_id)
    assert event["event_type"] == "partial_liability_revalued"
    assert after["partially_revalued"] and not after["settled"]
    assert after["gross_eur"] < before["gross_eur"]
    assert after_state["reservations"][rid]["reserved_cost_usd"] == before_record["reserved_cost_usd"]
    assert after_state["reservations"][rid]["provider_billing"] == before_record["provider_billing"]
    assert after_state["reservations"][rid].get("financial_terminal_state") != "cancelled_unused"
    assert after_state["reservations"][rid]["provider_billing"]["aws"]["final"] is False
    assert Decimal(after_state["reservations"][rid]["released_usd"]) == sum(
        (Decimal(value) for value in event["removed_by_bucket"].values()), Decimal(0))
    assert after_state["reservations"][rid]["released_by_bucket"] == event["removed_by_bucket"]
    assert after_state["source_history"] == history
    if disposition == "withdraw_from_commitment":
        assert after_state["funding_remaining"] == before_state["funding_remaining"]
    else:
        assert Decimal(after_state["funding_remaining"]["primary"]) == Decimal(event["net_funding_remaining_delta_usd"])
    snapshot = copy.deepcopy(after_state["reservations"][rid]["financial"])
    snapshot.update(gross_eur="0", cash_eur="0", providers_eur={p:"0" for p in ("aws","azure","gcp")})
    check_shared_finances(after_state, snapshot, remaining_usd=Decimal(0))
    provider_snapshot = copy.deepcopy(snapshot)
    provider_snapshot["caps"] = {**provider_snapshot["caps"], "providers_eur": {
        **provider_snapshot["caps"]["providers_eur"], "aws": str(after["providers_eur"]["aws"] - Decimal("0.01"))}}
    with pytest.raises(FinancialError, match="financial_provider_ceiling_exceeded"):
        check_shared_finances(after_state, provider_snapshot, remaining_usd=Decimal(0))
    revision = after_state["revision"]
    replay = book.apply_partial_liability_revaluation(reservation_id=rid,
        approval_reference=approval, expected_ledger_sha256=expected)
    assert replay == event
    assert book.inspect()["revision"] == revision


@pytest.mark.parametrize("failure", ["wrong_source", "open_cleanup", "insufficient_funding"])
def test_synthetic_partial_transaction_rejects_unbound_or_unqualified_cases(tmp_path, failure, monkeypatch):
    book, rid = _fixture(tmp_path, open_cleanup=failure == "open_cleanup",
        insufficient=failure == "insufficient_funding")
    approval, expected = _approval(book, rid, tmp_path)
    if failure != "open_cleanup":
        monkeypatch.setattr(financial_controls, "_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256", approval["sha256"])
    if failure == "wrong_source":
        source_path = Path(approval["path"])
        source_path.write_text(source_path.read_text().replace("SYNTHETIC_TEST_ONLY", "CHANGED"))
        with pytest.raises(ValueError, match="approval source is invalid"):
            book.apply_partial_liability_revaluation(reservation_id=rid,
                approval_reference=approval, expected_ledger_sha256=expected)
    elif failure == "open_cleanup":
        with pytest.raises(ValueError, match="closed cleanup"):
            book.apply_partial_liability_revaluation(reservation_id=rid,
                approval_reference=approval, expected_ledger_sha256=expected)
    else:
        with pytest.raises(FinancialError, match="funding_insufficient"):
            book.apply_partial_liability_revaluation(reservation_id=rid,
                approval_reference=approval, expected_ledger_sha256=expected)
    assert "partial_liability_revaluation" not in book.inspect()["reservations"][rid]


def test_synthetic_partial_transaction_rejects_second_distinct_application(tmp_path, monkeypatch):
    book, rid = _fixture(tmp_path)
    approval, expected = _approval(book, rid, tmp_path)
    monkeypatch.setattr(financial_controls, "_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256", approval["sha256"])
    book.apply_partial_liability_revaluation(reservation_id=rid,
        approval_reference=approval, expected_ledger_sha256=expected)
    alternate, current_expected = _approval(book, rid, tmp_path)
    alternate = json.loads(Path(alternate["path"]).read_text())
    alternate["idempotency_key"] = "SYNTHETIC-SECOND-APPLICATION"
    alternate_ref = _save(tmp_path / "SYNTHETIC-second-authority.json", alternate)
    with pytest.raises(ValueError, match="cleanup, no creation/expiry"):
        book.apply_partial_liability_revaluation(reservation_id=rid,
            approval_reference=alternate_ref, expected_ledger_sha256=current_expected)


def test_self_authored_human_decision_cannot_authorize_operational_change(tmp_path):
    book, rid = _fixture(tmp_path)
    approval, expected = _approval(book, rid, tmp_path)
    assert financial_controls._PARTIAL_REVALUATION_HUMAN_DECISION_SHA256 == (
        "49fea80c2e71071c64d9448b4a320b6f0e6b94e37d374245111cb596c4ca41d6")
    with pytest.raises(FinancialError, match="human_decision_unpinned"):
        book.apply_partial_liability_revaluation(reservation_id=rid,
            approval_reference=approval, expected_ledger_sha256=expected)
    assert "partial_liability_revaluation" not in book.inspect()["reservations"][rid]


def test_four_row_single_decision_batch_binds_one_snapshot_and_writes_atomically(tmp_path, monkeypatch):
    book, approval, expected = _batch_fixture(tmp_path, count=4)
    monkeypatch.setattr(financial_controls, "_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256", approval["sha256"])
    before_state = book.inspect()
    before = [_project({**before_state, "reservations": {rid: record}}, book.scope_id)
        for rid, record in before_state["reservations"].items()]
    history = copy.deepcopy(before_state["source_history"])
    result = book.apply_partial_liability_revaluations(approval_reference=approval,
        expected_ledger_sha256=expected)
    after_state = book.inspect()
    after = derive_record_exposures_eur(after_state, scope_id=book.scope_id, rate=Decimal("1.0201"))
    assert len(result) == len(before) == len(after) == 4
    assert after_state["revision"] == before_state["revision"] + 1
    assert sum((row["gross_eur"] for row in after), Decimal(0)) < sum(
        (row["gross_eur"] for row in before), Decimal(0))
    assert after_state["source_history"] == history
    assert all(payload["expected_ledger_sha256"] == expected for payload in result.values())
    assert all(payload["approval_source"] == approval for payload in result.values())
    revision = after_state["revision"]
    assert book.apply_partial_liability_revaluations(approval_reference=approval,
        expected_ledger_sha256=expected) == result
    assert book.inspect()["revision"] == revision


@pytest.mark.parametrize("disposition", ["withdraw_from_commitment", "return_to_remaining"])
def test_direct_user_authority_binds_one_atomic_primary_only_four_row_batch(
        tmp_path, monkeypatch, disposition):
    text = "SYNTHETIC TEST ONLY: one direct user instruction permits an evidence-bound ledger correction."
    text_sha = hashlib.sha256(text.encode()).hexdigest()
    raw_line_sha = hashlib.sha256(b"SYNTHETIC USER RECORD LINE").hexdigest()
    authority = _save(tmp_path / "SYNTHETIC-direct-user-authority.json", {
        "schema_version": 1,
        "kind": "genuine-human-current-ledger-correction-and-next-S1-S3",
        "decision_timestamp_utc": "2026-11-29T09:27:05.531Z",
        "exact_human_text": text,
        "source_message": {"role": "user", "line": 9916,
            "message_id": "SYNTHETIC-USER-MESSAGE", "raw_line_sha256": raw_line_sha,
            "text_sha256": text_sha},
        "record_creation_applied_funding": False,
        "record_creation_changed_ledger": False,
        "record_creation_launched_resources": False})
    monkeypatch.setattr(financial_controls,
        "_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256", authority["sha256"])
    monkeypatch.setattr(financial_controls,
        "_PARTIAL_REVALUATION_HUMAN_MESSAGE_ID", "SYNTHETIC-USER-MESSAGE")
    monkeypatch.setattr(financial_controls,
        "_PARTIAL_REVALUATION_HUMAN_RAW_LINE_SHA256", raw_line_sha)
    monkeypatch.setattr(financial_controls,
        "_PARTIAL_REVALUATION_HUMAN_TEXT_SHA256", text_sha)
    book, approval, expected = _batch_fixture(tmp_path, count=4,
        human_authority_source=authority, template_source=True, scope_id="thesis-primary")
    book.utc_now = lambda: datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    approval_document = json.loads(Path(approval["path"]).read_text())
    for entry in approval_document["entries"].values():
        entry["funding_disposition"] = disposition
    approval_document["valid_from_utc"] = "2026-11-29T09:27:05Z"
    approval_document["valid_until_utc"] = "2026-11-29T10:15:00Z"
    approval = _save(tmp_path / "SYNTHETIC-direct-user-batch.json", approval_document)
    before_state = book.inspect()
    before_revision = before_state["revision"]
    before_primary_remaining = Decimal(before_state["funding_remaining"]["primary"])
    result = book.apply_partial_liability_revaluations(approval_reference=approval,
        expected_ledger_sha256=expected)
    state = book.inspect()
    assert len(result) == 4
    assert all(payload["human_authority_source"] == authority for payload in result.values())
    assert all(set(payload["removed_by_bucket"]) == {"primary"} for payload in result.values())
    total_removed = sum((Decimal(payload["removed_by_bucket"]["primary"])
        for payload in result.values()), Decimal(0))
    net_remaining = sum((Decimal(payload["net_funding_remaining_delta_usd"])
        for payload in result.values()), Decimal(0))
    expected_remaining_delta = (total_removed if disposition == "return_to_remaining"
        else Decimal(0))
    assert net_remaining == expected_remaining_delta
    assert Decimal(state["funding_remaining"]["primary"]) == (
        before_primary_remaining + expected_remaining_delta)
    assert state["revision"] == before_revision + 1
    assert all("uncertainty" not in payload["removed_by_bucket"] for payload in result.values())
    assert book.apply_partial_liability_revaluations(approval_reference=approval,
        expected_ledger_sha256=expected) == result
    assert book.inspect()["revision"] == before_revision + 1


def test_corrected_standing_source_binds_real_batch_event_and_exact_returned_buckets(
        tmp_path, monkeypatch):
    text = "SYNTHETIC TEST ONLY: correction and one next pair."
    text_sha = hashlib.sha256(text.encode()).hexdigest()
    raw_line_sha = hashlib.sha256(b"SYNTHETIC CURRENT USER LINE").hexdigest()
    authority = _save(tmp_path / "SYNTHETIC-current-instruction.json", {
        "schema_version": 1,
        "kind": "genuine-human-current-ledger-correction-and-next-S1-S3",
        "decision_timestamp_utc": "2026-11-29T09:27:05.531Z",
        "exact_human_text": text,
        "source_message": {"role": "user", "line": 9916,
            "message_id": "SYNTHETIC-USER-MESSAGE", "raw_line_sha256": raw_line_sha,
            "text_sha256": text_sha},
        "record_creation_applied_funding": False,
        "record_creation_changed_ledger": False,
        "record_creation_launched_resources": False})
    for name, value in (
            ("_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256", authority["sha256"]),
            ("_PARTIAL_REVALUATION_HUMAN_MESSAGE_ID", "SYNTHETIC-USER-MESSAGE"),
            ("_PARTIAL_REVALUATION_HUMAN_RAW_LINE_SHA256", raw_line_sha),
            ("_PARTIAL_REVALUATION_HUMAN_TEXT_SHA256", text_sha),
            ("_CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256", authority["sha256"]),
            ("_CURRENT_LEDGER_NEXT_INSTRUCTION_PATH", authority["path"]),
            ("_CURRENT_LEDGER_NEXT_RAW_LINE_SHA256", raw_line_sha)):
        monkeypatch.setattr(financial_controls, name, value)

    book, approval, expected = _batch_fixture(tmp_path, count=4,
        human_authority_source=authority, template_source=True, scope_id="thesis-primary")
    book.utc_now = lambda: datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    approval_document = json.loads(Path(approval["path"]).read_text())
    for entry in approval_document["entries"].values():
        entry["funding_disposition"] = "return_to_remaining"
    approval_document["valid_from_utc"] = "2026-11-29T09:27:05Z"
    approval_document["valid_until_utc"] = "2026-11-29T10:15:00Z"
    approval = _save(tmp_path / "SYNTHETIC-corrected-standing-batch.json", approval_document)
    before_state = book.inspect()
    before_bytes = book.path.read_bytes()
    pre_free = copy.deepcopy(before_state["funding_remaining"])
    monkeypatch.setattr(financial_controls, "_CONTINUATION_WORKING_ALLOCATION_LEDGER", {
        "revision": before_state["revision"], "sha256": hashlib.sha256(before_bytes).hexdigest()})
    result = book.apply_partial_liability_revaluations(approval_reference=approval,
        expected_ledger_sha256=hashlib.sha256(before_bytes).hexdigest())
    state = book.inspect()
    post_bytes = book.path.read_bytes()
    post_free = copy.deepcopy(state["funding_remaining"])
    events = []
    for reservation_id in sorted(result):
        event_id = state["reservations"][reservation_id]["partial_liability_revaluation"]["event_id"]
        events.append({"event_id": event_id, "digest": state["events"][event_id]["digest"],
            "reservation_id": reservation_id})
    receipt = _save(tmp_path / "SYNTHETIC-correction-receipt.json", {
        "schema_version": 1,
        "kind": "partial-liability-revaluation-correction-receipt",
        "current_instruction_sha256": authority["sha256"],
        "scope_id": book.scope_id,
        "pre_correction_closed_ledger": {"revision": before_state["revision"],
            "sha256": hashlib.sha256(before_bytes).hexdigest()},
        "post_correction_closed_ledger": {"revision": state["revision"],
            "sha256": hashlib.sha256(post_bytes).hexdigest()},
        "pre_correction_funding_remaining": pre_free,
        "post_correction_funding_remaining": post_free,
        "events": events,
    })
    receipt_payload = json.loads(Path(receipt["path"]).read_text())
    allocation = {
        "schema_version": 1,
        "kind": "genuine-human-standing-S1-S3-working-allocation",
        "whole_thesis_and_cumulative_cash_ceiling_eur": "1000",
        "pair_working_funding_max_usd": {"primary": "11.6284",
            "uncertainty": "3.4885", "tax": "0", "replacements": "0",
            "optional": "0", "total": "15.1169"},
        "parent_cap_eur": "8", "stage_cap_eur": "16",
        "new_reserve_release_eur": "0",
        "predecessor_terminal_and_cleanup_closed_required": True,
        "stop_after_first_verified_pair": True,
        "normal_all_cloud_S1_S3_only": True,
        "DAY_or_WEEK_or_pilot_authority": False,
        "dispatch_by_this_record": False,
        "ledger_or_funding_mutation_by_this_record": False,
        "current_closed_ledger": receipt_payload["post_correction_closed_ledger"],
        "current_instruction_source": authority,
        "correction_receipt": receipt,
        "source_message": {"role": "user", "raw_line_sha256": raw_line_sha},
    }
    allocation_ref = _save(tmp_path / "SYNTHETIC-corrected-standing-allocation.json", allocation)
    monkeypatch.setattr(financial_controls, "_CONTINUATION_WORKING_ALLOCATION_SHA256",
        allocation_ref["sha256"])
    monkeypatch.setattr(financial_controls, "validate_o32_total_ceiling_amendment_source",
        lambda source, **_kwargs: source)
    standing_source = financial_controls.Source.model_validate(allocation_ref)
    financial_controls.validate_continuation_working_allocation_source(standing_source,
        total_ceiling_amendment=financial_controls.Source(path="/unused/O32.json", sha256="1" * 64),
        prior_budget_amendment=financial_controls.Source(path="/unused/O9.json", sha256="2" * 64),
        prior_ceiling_amendment=financial_controls.Source(path="/unused/O16.json", sha256="3" * 64))
    financial_controls.validate_continuation_working_allocation_baseline(standing_source,
        state=state, raw_sha256=hashlib.sha256(post_bytes).hexdigest(), scope_id=book.scope_id)
    assert state["revision"] == before_state["revision"] + 1
    assert Decimal(post_free["primary"]) - Decimal(pre_free["primary"]) == sum(
        (Decimal(event["payload"]["removed_by_bucket"]["primary"])
            for event in state["events"].values()
            if event["payload"].get("expected_ledger_sha256") == hashlib.sha256(before_bytes).hexdigest()),
        Decimal(0))
    assert post_free.get("uncertainty", "0") == pre_free.get("uncertainty", "0")


def test_direct_user_batch_rejects_forged_authority_source_without_writing(tmp_path, monkeypatch):
    text = "SYNTHETIC TEST ONLY: direct authority source binding fixture."
    text_sha = hashlib.sha256(text.encode()).hexdigest()
    raw_line_sha = hashlib.sha256(b"SYNTHETIC USER RECORD LINE").hexdigest()
    authority = _save(tmp_path / "SYNTHETIC-direct-user-authority.json", {
        "schema_version": 1,
        "kind": "genuine-human-current-ledger-correction-and-next-S1-S3",
        "decision_timestamp_utc": "2026-11-10T00:00:00Z",
        "exact_human_text": text,
        "source_message": {"role": "user", "line": 9916,
            "message_id": "SYNTHETIC-USER-MESSAGE", "raw_line_sha256": raw_line_sha,
            "text_sha256": text_sha},
        "record_creation_applied_funding": False,
        "record_creation_changed_ledger": False,
        "record_creation_launched_resources": False})
    monkeypatch.setattr(financial_controls,
        "_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256", authority["sha256"])
    monkeypatch.setattr(financial_controls,
        "_PARTIAL_REVALUATION_HUMAN_MESSAGE_ID", "SYNTHETIC-USER-MESSAGE")
    monkeypatch.setattr(financial_controls,
        "_PARTIAL_REVALUATION_HUMAN_RAW_LINE_SHA256", raw_line_sha)
    monkeypatch.setattr(financial_controls,
        "_PARTIAL_REVALUATION_HUMAN_TEXT_SHA256", text_sha)
    book, approval, expected = _batch_fixture(tmp_path, count=4,
        human_authority_source=authority)
    batch = json.loads(Path(approval["path"]).read_text())
    forged_authority = {**json.loads(Path(authority["path"]).read_text()),
        "record_creation_changed_ledger": True}
    forged_ref = _save(tmp_path / "SYNTHETIC-forged-direct-user-authority.json", forged_authority)
    batch["human_authority_source"] = forged_ref
    forged_batch = _save(tmp_path / "SYNTHETIC-forged-direct-user-batch.json", batch)
    before = book.inspect()
    with pytest.raises(FinancialError, match="authority_invalid"):
        book.apply_partial_liability_revaluations(approval_reference=forged_batch,
            expected_ledger_sha256=expected)
    after = book.inspect()
    assert after["revision"] == before["revision"]
    assert all("partial_liability_revaluation" not in row
        for row in after["reservations"].values())


def test_invalid_batch_member_aborts_the_entire_four_row_transaction(tmp_path, monkeypatch):
    book, approval, expected = _batch_fixture(tmp_path, count=4)
    document = json.loads(Path(approval["path"]).read_text())
    first_row = next(iter(document["entries"].values()))
    first_row["reservation_identity_sha256"] = "0" * 64
    forged = _save(tmp_path / "SYNTHETIC-four-row-invalid-member.json", document)
    monkeypatch.setattr(financial_controls, "_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256", forged["sha256"])
    before = book.inspect()
    with pytest.raises(FinancialError, match="authority_invalid"):
        book.apply_partial_liability_revaluations(approval_reference=forged,
            expected_ledger_sha256=expected)
    after = book.inspect()
    assert after["revision"] == before["revision"]
    assert all("partial_liability_revaluation" not in row for row in after["reservations"].values())


def test_follow_on_billing_release_and_final_settlement_preserve_original_partial_audit(tmp_path, monkeypatch):
    book, rid = _fixture(tmp_path)
    approval, expected = _approval(book, rid, tmp_path)
    monkeypatch.setattr(financial_controls, "_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256", approval["sha256"])
    book.apply_partial_liability_revaluation(reservation_id=rid,
        approval_reference=approval, expected_ledger_sha256=expected)
    original_event = book.inspect()["reservations"][rid]["partial_liability_revaluation"]["payload"]
    original_release = copy.deepcopy(original_event["prior_released_by_bucket"])

    state = book.inspect()
    record = state["reservations"][rid]
    partial = financial_controls._verified_partial_liability_revaluation(record, state, scope_id=book.scope_id)
    higher_rate = Decimal("2.00")
    high_fx = derive_record_exposures_eur(state, scope_id=book.scope_id, rate=higher_rate)[0]
    for provider in ("aws", "azure", "gcp"):
        components = record["plan"]["cost_envelopes"][provider]["components"]
        original_usd = sum((amount(item["amount_usd"]) for item in components.values()), Decimal(0))
        original_usd = original_usd.quantize(Decimal(".0001"), rounding=ROUND_CEILING)
        margin = max(amount(record["financial"]["providers_eur"][provider])
            - liability(original_usd * amount(record["financial"]["rate"])), Decimal(0))
        expected_floor = liability(partial["residual_usd_by_provider"][provider] * higher_rate) + margin
        assert high_fx["providers_eur"][provider] >= expected_floor
    assert high_fx["gross_eur"] > derive_record_exposures_eur(
        state, scope_id=book.scope_id, rate=Decimal("1.0201"))[0]["gross_eur"]
    higher_rate_snapshot = copy.deepcopy(record["financial"])
    higher_rate_snapshot.update(rate=str(higher_rate), gross_eur="0", cash_eur="0",
        providers_eur={provider:"0" for provider in ("aws","azure","gcp")})
    check_shared_finances(state, higher_rate_snapshot, remaining_usd=Decimal("0"))

    now = book.utc_now()
    provisional_source = _save(tmp_path / "SYNTHETIC-aws-provisional-bill.json",
        {"reservation_id": rid, "provider": "aws", "amount_usd": "0.02", "status": "provisional"})
    provisional = Reconciliation("SYNTHETIC-aws-provisional", rid, "aws",
        provisional_source["sha256"], incurred_usd=Decimal("0.02"), actual=True,
        billing_final=False, billing_amount_kind="cumulative", occurred_at=now,
        source_path=provisional_source["path"])
    book.reconcile(provisional)
    provisional_revision = book.inspect()["revision"]
    book.reconcile(provisional)
    assert book.inspect()["revision"] == provisional_revision
    after_provisional = derive_record_exposures_eur(
        book.inspect(), scope_id=book.scope_id, rate=Decimal("1.0201"))[0]
    assert after_provisional["partially_revalued"] and not after_provisional["settled"]
    assert book.inspect()["reservations"][rid]["partial_liability_revaluation"]["payload"] == original_event

    for index, provider in enumerate(("aws", "azure", "gcp")):
        source = _save(tmp_path / f"SYNTHETIC-{provider}-final-bill-cleanup.json", {
            "reservation_id": rid, "provider": provider, "amount_usd": "0.01",
            "billing_final": True, "absence": True})
        release = {"primary": Decimal("0.2699")} if provider == "gcp" else {}
        event = Reconciliation(f"SYNTHETIC-{provider}-final", rid, provider,
            source["sha256"], incurred_usd=Decimal("0.01"), actual=True,
            billing_final=True, billing_amount_kind="cumulative",
            occurred_at=now + timedelta(seconds=index + 1), source_path=source["path"],
            cleanup_verified_absent=True, billable_resources_present=False,
            absence_evidence_id=f"SYNTHETIC-{provider}-absence",
            absent_resource_ids=(f"{provider}:vm-a", f"{provider}:vm-b", f"{provider}:disk"),
            released_funding_by_bucket=release,
            release_evidence_id="SYNTHETIC-final-release" if release else None,
            release_source_path=source["path"] if release else None)
        book.reconcile(event)
    final_revision = book.inspect()["revision"]
    book.reconcile(event)
    assert book.inspect()["revision"] == final_revision
    final_state = book.inspect()
    final = derive_record_exposures_eur(final_state, scope_id=book.scope_id,
        rate=Decimal("1.0201"))[0]
    assert final["settled"] and not final["partially_revalued"]
    final_record = final_state["reservations"][rid]
    expected_actuals_and_retained_margin = Decimal(0)
    for provider in ("aws", "azure", "gcp"):
        components = final_record["plan"]["cost_envelopes"][provider]["components"]
        original_usd = sum((amount(item["amount_usd"]) for item in components.values()), Decimal(0))
        original_usd = original_usd.quantize(Decimal(".0001"), rounding=ROUND_CEILING)
        margin = max(amount(final_record["financial"]["providers_eur"][provider])
            - liability(original_usd * amount(final_record["financial"]["rate"])), Decimal(0))
        expected_actuals_and_retained_margin += liability(Decimal("0.01") * Decimal("1.0201")) + margin
    assert final["gross_eur"] == expected_actuals_and_retained_margin == Decimal("0.09")
    assert final_state["reservations"][rid]["partial_liability_revaluation"]["payload"] == original_event
    assert final_state["reservations"][rid]["partial_liability_revaluation"]["payload"][
        "prior_released_by_bucket"] == original_release
    assert Decimal(final_state["reservations"][rid]["released_by_bucket"]["primary"]) == Decimal("0.47")

    snapshot = copy.deepcopy(final_state["reservations"][rid]["financial"])
    snapshot.update(gross_eur="0", cash_eur="0", providers_eur={p:"0" for p in ("aws","azure","gcp")})
    check_shared_finances(final_state, snapshot, remaining_usd=Decimal(
        final_state["funding_remaining"]["primary"]))


def test_partial_source_resolves_saved_provider_price_template_by_config_and_provider(tmp_path):
    from cloud_network_benchmark.financial_controls import _partial_revaluation_components

    book, rid = _fixture(tmp_path, template_source=True)
    state = book.inspect()
    record = state["reservations"][rid]
    removals = {provider: {"compute": record["plan"]["cost_envelopes"][provider]
        ["components"]["compute"]["amount_usd"]} for provider in ("aws", "azure", "gcp")}
    evidence = {"removed_components_by_provider": removals}
    removed_by_bucket, _, residuals = _partial_revaluation_components(
        record, evidence, scope_id=book.scope_id)
    assert set(removed_by_bucket) == {"primary"}
    assert set(residuals) == {"aws", "azure", "gcp"}
    assert record["request"]["config_id"] == "exp-903-acceptance"

    wrong_config = copy.deepcopy(record)
    wrong_config["request"]["config_id"] = "exp-003-acceptance"
    with pytest.raises(FinancialError, match="financial_partial_revaluation_source_invalid"):
        _partial_revaluation_components(wrong_config, evidence, scope_id=book.scope_id)

    wrong_source = copy.deepcopy(record)
    wrong_source["request"]["source_sha256"] = "0" * 64
    with pytest.raises(FinancialError, match="financial_partial_revaluation_source_invalid"):
        _partial_revaluation_components(wrong_source, evidence, scope_id=book.scope_id)

    wrong_child = copy.deepcopy(record)
    wrong_child["child_identities"]["aws"] = "SYNTHETIC-WRONG-CHILD"
    with pytest.raises(FinancialError, match="financial_partial_revaluation_source_invalid"):
        _partial_revaluation_components(wrong_child, evidence, scope_id=book.scope_id)
