"""Synthetic-only coverage for the read-only O29 exposure calculator."""
import pytest

from scripts.o29_financial_preview import (
    EXPECTED_O29_RESERVATION_IDS,
    EXPECTED_SOURCE_COMMIT,
    EXPECTED_SOURCE_TREE,
    EXPECTED_STAGE_ID,
    _assert_closeout_binding,
    calculate_preview,
)


def _row(reservation_id, gross, reserved, funding, *, terminal=None):
    row = {
        "reservation_id": reservation_id,
        "reserved_cost_usd": str(reserved),
        "incurred_usd": "0",
        "released_usd": "0",
        "released_by_bucket": {},
        "funding_moves": {"primary": str(funding)},
        "cleanup_open": False,
        "lifecycle_terminal": True,
        "financial": {
            "rate": "1",
            "gross_eur": str(gross),
            "cash_eur": str(gross),
            "external_gross_eur": "0",
            "external_cash_eur": "0",
        },
    }
    if terminal is not None:
        row["financial_terminal_state"] = terminal
    return row


def _pair_row(reservation_id):
    row = _row(reservation_id, "0.50", "0.50", "0.50")
    row["plan"] = {"cost_envelopes": {
        provider: {"components": {"compute": {"funding_bucket": "primary",
            "amount_usd": amount}}}
        for provider, amount in (("aws", "0.20"), ("azure", "0.20"), ("gcp", "0.10"))}}
    return row


def test_synthetic_calculator_separates_restoration_from_next_candidate_and_keeps_other_terminal():
    pair_ids = ("synthetic-o29-a", "synthetic-o29-b")
    ledger = {
        "funding_remaining": {"primary": "0.25"},
        "reservations": {
            pair_ids[0]: _pair_row(pair_ids[0]),
            pair_ids[1]: _pair_row(pair_ids[1]),
            "synthetic-other-terminal": _row("synthetic-other-terminal", "0.25", "0.25", "0",
                terminal="recovery_review"),
        },
    }
    result = calculate_preview(ledger, pair_ids)

    assert result["status"] == "read_only_preview"
    assert result["exact_o29_restoration_usd"]["primary"] == "1.00"
    assert result["candidate_shortfall_usd"]["primary"] == "0"
    assert result["gross_commitment_before_eur"] == "1.25"
    assert result["gross_commitment_after_hypothetical_cancel_eur"] == "0.25"
    assert result["total_exposure_before_eur"] == result[
        "total_exposure_after_hypothetical_cancel_and_restoration_eur"] == "1.50"
    assert result["total_exposure_after_hypothetical_cancel_then_identical_candidate_eur"] == "1.50"
    assert result["authorization_or_mutation"] is False


def test_synthetic_calculator_does_not_mutate_input_ledger():
    pair_ids = ("synthetic-o29-a", "synthetic-o29-b")
    ledger = {"funding_remaining": {"primary": "0"}, "reservations": {
        pair_ids[0]: _pair_row(pair_ids[0]), pair_ids[1]: _pair_row(pair_ids[1])}}
    before = repr(ledger)
    calculate_preview(ledger, pair_ids)
    assert repr(ledger) == before


def test_synthetic_closeout_binding_requires_exact_pair_stage_and_source_tree():
    rows = [{"reservation_id": rid, "cleanup_open": False, "lifecycle_terminal": True,
        "provider_cleanup": {"aws": True, "azure": True, "gcp": True}}
        for rid in EXPECTED_O29_RESERVATION_IDS]
    closeout = {"stage_id": EXPECTED_STAGE_ID, "source_revision": EXPECTED_SOURCE_COMMIT,
        "source_tree": EXPECTED_SOURCE_TREE, "reservation_rows": rows}
    reservations = {rid: {"financial": {"stage_id": EXPECTED_STAGE_ID},
        "cleanup_open": False, "lifecycle_terminal": True,
        "provider_cleanup": {"aws": True, "azure": True, "gcp": True}}
        for rid in EXPECTED_O29_RESERVATION_IDS}

    _assert_closeout_binding(closeout, reservations)
    with pytest.raises(ValueError, match="stage/source/tree"):
        _assert_closeout_binding({**closeout, "source_tree": "0" * 40}, reservations)
    wrong_pair = [{**rows[0]}, {**rows[1], "reservation_id": "other"}]
    with pytest.raises(ValueError, match="reservation pair"):
        _assert_closeout_binding({**closeout, "reservation_rows": wrong_pair}, reservations)


def test_o29_authority_schema_uses_only_a_test_temporary_source_pin(tmp_path, monkeypatch):
    import hashlib
    import json

    import cloud_network_benchmark.admission as admission

    monkeypatch.setattr(admission, "_O29_APPROVAL_CONVERSATION_ID", "SYNTHETIC-TEST-CONVERSATION")
    turn_id = "questionItemId:SYNTHETIC-TEST-TURN"
    question_item_id = "SYNTHETIC-TEST-TURN"
    monkeypatch.setattr(admission, "_O29_APPROVAL_TURN_ID", turn_id)
    monkeypatch.setattr(admission, "_O29_APPROVAL_QUESTION_ITEM_ID", question_item_id)
    monkeypatch.setattr(admission, "_O29_APPROVAL_ANSWER", "SYNTHETIC TEST ONLY")
    verbatim_text = json.dumps([{"questionItemId": question_item_id,
        "question": "SYNTHETIC O29 700 EUR 16 8 15.14 reuse test only",
        "answer": "SYNTHETIC TEST ONLY"}])
    message_digest = hashlib.sha256(verbatim_text.encode("utf-8")).hexdigest()
    monkeypatch.setattr(admission, "_O29_APPROVAL_MESSAGE_SHA256", message_digest)
    source = {
        "schema_version": 1,
        "kind": "genuine-human-o29-unused-accounting-cancellation",
        "evidence_id": "SYNTHETIC-TEST-ONLY",
        "approved_by": "SYNTHETIC TEST ONLY",
        "approved_at_utc": "2026-11-28T00:00:00+00:00",
        "decision": "authorize_exact_o29_pair_cancellation_and_funding_reuse",
        "source_message": {
            "verbatim_text": verbatim_text,
            "raw_message_sha256": message_digest,
            "conversation_id": "SYNTHETIC-TEST-CONVERSATION",
            "turn_id": turn_id,
        },
        "scope": {
            "reservation_ids": list(admission._O29_RESERVATION_IDS),
            "stage_id": admission._O29_STAGE_ID,
            "source_commit": admission._O29_SOURCE_COMMIT,
            "source_tree": admission._O29_SOURCE_TREE,
            "ledger_sha256": admission._O29_LEDGER_SHA256,
            "closeout_sha256": admission._O29_CLOSEOUT_SHA256,
            "terminal_journal_sha256": admission._O29_TERMINAL_JOURNAL_SHA256,
            "recovery_sha256s": admission._O29_RECOVERY_SHA256S,
        },
        "limits": {"project_eur": "700", "batch_eur": "16", "parent_eur": "8",
            "new_reserve_release_eur": "0"},
        "authorizes_new_run": False,
        "authorizes_provider_calls": False,
        "authorizes_reserve_release": False,
        "claims_invoice_zero": False,
    }
    source_path = tmp_path / "SYNTHETIC-o29-accounting-source.json"
    source_path.write_text(json.dumps(source, sort_keys=True), encoding="utf-8")
    digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
    monkeypatch.setattr(admission, "_O29_ACCOUNTING_AUTHORIZATION_PIN",
        {"path": str(source_path), "sha256": digest})
    request = admission.O29PairCancellationEvidence(
        admission._O29_LEDGER_SHA256, "/unused/original-ledger.json",
        "/unused/closeout.json", admission._O29_CLOSEOUT_SHA256,
        str(source_path), digest, ())

    assert admission._load_o29_accounting_source(request)["evidence_id"] == "SYNTHETIC-TEST-ONLY"
    source["source_message"]["verbatim_text"] = json.loads(verbatim_text)
    source_path.write_text(json.dumps(source, sort_keys=True), encoding="utf-8")
    array_digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
    monkeypatch.setattr(admission, "_O29_ACCOUNTING_AUTHORIZATION_PIN",
        {"path": str(source_path), "sha256": array_digest})
    array_request = admission.O29PairCancellationEvidence(
        admission._O29_LEDGER_SHA256, "/unused/original-ledger.json",
        "/unused/closeout.json", admission._O29_CLOSEOUT_SHA256,
        str(source_path), array_digest, ())
    with pytest.raises(ValueError, match="exact cancellation-only human decision"):
        admission._load_o29_accounting_source(array_request)
    monkeypatch.setattr(admission, "_O29_ACCOUNTING_AUTHORIZATION_PIN",
        {"path": str(source_path), "sha256": digest})
    source["source_message"]["verbatim_text"] = verbatim_text
    source["limits"]["new_reserve_release_eur"] = "1"
    source_path.write_text(json.dumps(source, sort_keys=True), encoding="utf-8")
    with pytest.raises(ValueError, match="artifact hash mismatch"):
        admission._load_o29_accounting_source(request)
    changed_digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
    monkeypatch.setattr(admission, "_O29_ACCOUNTING_AUTHORIZATION_PIN",
        {"path": str(source_path), "sha256": changed_digest})
    changed_request = admission.O29PairCancellationEvidence(
        admission._O29_LEDGER_SHA256, "/unused/original-ledger.json",
        "/unused/closeout.json", admission._O29_CLOSEOUT_SHA256,
        str(source_path), changed_digest, ())
    with pytest.raises(ValueError, match="changes an existing financial bound"):
        admission._load_o29_accounting_source(changed_request)
