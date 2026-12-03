"""Synthetic standing-allocation authority tests; never human approval."""
import hashlib
import json
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

import cloud_network_benchmark.admission as admission
from cloud_network_benchmark import financial_controls as fc
from cloud_network_benchmark.admission import (BudgetLedger, _funding_remaining_after_pair,
    _release_ledger_lock, load_cost_inputs)


def _source(path, value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    path.write_bytes(raw)
    return fc.Source(path=str(path), sha256=hashlib.sha256(raw).hexdigest())


def _payload():
    return {
        "schema_version": 1,
        "kind": "genuine-human-standing-S1-S3-working-allocation",
        "whole_thesis_and_cumulative_cash_ceiling_eur": "1000",
        "pair_working_funding_max_usd": {
            "primary": "11.6284", "uncertainty": "3.4885", "tax": "0",
            "replacements": "0", "optional": "0", "total": "15.1169"},
        "parent_cap_eur": "8", "stage_cap_eur": "16",
        "new_reserve_release_eur": "0",
        "predecessor_terminal_and_cleanup_closed_required": True,
        "stop_after_first_verified_pair": True,
        "normal_all_cloud_S1_S3_only": True,
        "DAY_or_WEEK_or_pilot_authority": False,
        "dispatch_by_this_record": False,
        "ledger_or_funding_mutation_by_this_record": False,
        "current_closed_ledger": dict(fc._CONTINUATION_WORKING_ALLOCATION_LEDGER),
        "source_message": {"role": "user", "raw_line_sha256": "a" * 64},
    }


def _chain():
    return {
        "total_ceiling_amendment": fc.Source(path="/unused/O32.json", sha256="1" * 64),
        "prior_budget_amendment": fc.Source(path="/unused/O9.json", sha256="2" * 64),
        "prior_ceiling_amendment": fc.Source(path="/unused/O16.json", sha256="3" * 64),
    }


def test_standing_allocation_production_pin_rejects_unmatched_source(tmp_path):
    assert fc._CONTINUATION_WORKING_ALLOCATION_SHA256 == (
        "d56e3b1c0c80835c3329689deeaedf2c2ea1346123cb77ccb6b73b60e92b8d59")
    ref = _source(tmp_path / "SYNTHETIC-standing.json", _payload())
    with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
        fc.validate_continuation_working_allocation_source(ref, **_chain())


@pytest.mark.parametrize("drop_from", ["card", "snapshot"])
def test_existing_o32_history_rejects_missing_or_unpaired_standing_source(drop_from, monkeypatch):
    o32 = fc.Source(path="/unused/O32.json", sha256="1" * 64)
    budget = fc.Source(path="/unused/O9.json", sha256="2" * 64)
    ceiling = fc.Source(path="/unused/O16.json", sha256="3" * 64)
    standing = fc.Source(path="/unused/standing.json", sha256="4" * 64)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    card_source = None if drop_from == "card" else standing
    stored_source = None if drop_from == "snapshot" else standing.model_dump(mode="json")
    card = SimpleNamespace(continuation_total_ceiling_amendment=o32,
        continuation_budget_amendment=budget, continuation_ceiling_amendment=ceiling,
        continuation_working_allocation_amendment=card_source)
    financial = {"continuation_total_ceiling_amendment": o32.model_dump(mode="json"),
        "continuation_working_allocation_amendment": stored_source}
    with pytest.raises(fc.FinancialError, match="financial_continuation_history_invalid"):
        fc.validate_o32_financial_snapshot_binding(financial, card)


def test_synthetic_standing_source_requires_exact_scope_and_amounts(tmp_path, monkeypatch):
    ref = _source(tmp_path / "SYNTHETIC-standing.json", _payload())
    monkeypatch.setattr(fc, "_CONTINUATION_WORKING_ALLOCATION_SHA256", ref.sha256)
    # The previous source chain is deliberately represented by test-only refs;
    # the real validator, payload checks and production pin check remain active.
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    assert fc.validate_continuation_working_allocation_source(ref, **_chain()) == ref


def _dynamic_payload(tmp_path):
    instruction_path = tmp_path / "SYNTHETIC-current-instruction.json"
    instruction_ref = _source(instruction_path, {
        "kind": "genuine-human-current-ledger-correction-and-next-S1-S3",
        "source_message": {"role": "user", "raw_line_sha256": "b" * 64}})
    instruction_sha = instruction_ref.sha256
    approval = _source(tmp_path / "SYNTHETIC-correction-approval.json", {
        "idempotency_key": "TEMP-CORRECTION-BATCH"})
    evidence = _source(tmp_path / "SYNTHETIC-correction-evidence.json", {
        "fixture_scope": "SYNTHETIC_TEST_ONLY"})
    pre = dict(fc._CONTINUATION_WORKING_ALLOCATION_LEDGER)
    post = {"revision": pre["revision"] + 1, "sha256": "d" * 64}
    event_id = "partial-liability-revaluation:reservation-temp:" + hashlib.sha256(
        b"TEMP-CORRECTION-BATCH:reservation-temp").hexdigest()[:16]
    event_payload = {
        "event_type": "partial_liability_revalued",
        "reservation_id": "reservation-temp",
        "expected_ledger_sha256": pre["sha256"],
        "approval_source": approval.model_dump(mode="json"),
        "evidence_source": evidence.model_dump(mode="json"),
        "removed_by_bucket": {"primary": "1.25"},
        "prior_released_usd": "0", "prior_released_by_bucket": {},
        "funding_disposition": "return_to_remaining",
        "batch_idempotency_key": "TEMP-CORRECTION-BATCH",
    }
    event_digest = hashlib.sha256(json.dumps(event_payload, sort_keys=True).encode()).hexdigest()
    receipt_path = tmp_path / "SYNTHETIC-correction-receipt.json"
    receipt_ref = _source(receipt_path, {
        "schema_version": 1,
        "kind": "partial-liability-revaluation-correction-receipt",
        "current_instruction_sha256": instruction_sha,
        "scope_id": "thesis-primary",
        "pre_correction_closed_ledger": pre,
        "post_correction_closed_ledger": post,
        "pre_correction_funding_remaining": {"primary": "0", "uncertainty": "0",
            "tax": "0", "replacements": "0", "optional": "0"},
        "post_correction_funding_remaining": {"primary": "1.25", "uncertainty": "0",
            "tax": "0", "replacements": "0", "optional": "0"},
        "events": [{"event_id": event_id, "digest": event_digest,
            "reservation_id": "reservation-temp"}],
    })
    payload = _payload()
    payload.update({
        "current_instruction_source": {"path": str(instruction_path), "sha256": instruction_sha},
        "correction_receipt": receipt_ref.model_dump(mode="json"),
        "current_closed_ledger": post,
        "source_message": {"role": "user",
            "raw_line_sha256": "b" * 64},
    })
    state = {
        "scope_id": "thesis-primary", "revision": post["revision"],
        "cleanup_open": [], "cleanup_blocked": [], "budget_blocked": [],
        "funding_remaining": {"primary": "1.25", "uncertainty": "0",
            "tax": "0", "replacements": "0", "optional": "0"},
        "events": {event_id: {"digest": event_digest, "payload": event_payload}},
        "reservations": {"reservation-temp": {
            "partial_liability_revaluation": {"event_id": event_id, "payload": event_payload},
            "cleanup_open": False, "lifecycle_terminal": True,
            "creation_claims": [], "expiry_registered": False,
            "released_usd": "1.25", "released_by_bucket": {"primary": "1.25"},
            "provider_billing": {p: {"final": False} for p in ("aws", "azure", "gcp")},
        }},
    }
    return payload, instruction_path, state, post


def test_corrected_baseline_requires_pinned_instruction_and_receipt_event_chain(tmp_path, monkeypatch):
    payload, instruction_path, state, post = _dynamic_payload(tmp_path)
    monkeypatch.setattr(fc, "_CURRENT_LEDGER_NEXT_INSTRUCTION_PATH", str(instruction_path))
    monkeypatch.setattr(fc, "_CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256",
        payload["current_instruction_source"]["sha256"])
    monkeypatch.setattr(fc, "_CURRENT_LEDGER_NEXT_RAW_LINE_SHA256", "b" * 64)
    monkeypatch.setattr(fc, "_CONTINUATION_WORKING_ALLOCATION_SHA256", None)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    ref = _source(tmp_path / "SYNTHETIC-standing-corrected.json", payload)
    monkeypatch.setattr(fc, "_CONTINUATION_WORKING_ALLOCATION_SHA256", ref.sha256)
    assert fc.validate_continuation_working_allocation_source(ref, **_chain()) == ref
    with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
        fc.validate_continuation_working_allocation_baseline(ref, state=state,
            raw_sha256="e" * 64, scope_id="thesis-primary")
    open_state = {**state, "cleanup_open": ["unexpected"]}
    with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
        fc.validate_continuation_working_allocation_baseline(ref, state=open_state,
            raw_sha256=post["sha256"], scope_id="thesis-primary")
    wrong_free = json.loads(json.dumps(state))
    wrong_free["funding_remaining"]["primary"] = "1.26"
    with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
        fc.validate_continuation_working_allocation_baseline(ref, state=wrong_free,
            raw_sha256=post["sha256"], scope_id="thesis-primary")
    unknown_state = json.loads(json.dumps(state))
    unknown_state["events"]["unknown-correction"] = {
        "digest": "f" * 64, "payload": {"event_type": "partial_liability_revalued",
            "expected_ledger_sha256": fc._CONTINUATION_WORKING_ALLOCATION_LEDGER["sha256"]}}
    with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
        fc.validate_continuation_working_allocation_baseline(ref, state=unknown_state,
            raw_sha256=post["sha256"], scope_id="thesis-primary")
    receipt_path = Path(payload["correction_receipt"]["path"])
    original_receipt = receipt_path.read_bytes()
    try:
        receipt_path.write_bytes(original_receipt + b" ")
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(ref, **_chain())
    finally:
        receipt_path.write_bytes(original_receipt)


def _successor_working_allocation_fixture(tmp_path, monkeypatch):
    prior_payload, instruction_path, _old_state, prior_baseline = _dynamic_payload(tmp_path)
    monkeypatch.setattr(fc, "_CURRENT_LEDGER_NEXT_INSTRUCTION_PATH", str(instruction_path))
    monkeypatch.setattr(fc, "_CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256",
        prior_payload["current_instruction_source"]["sha256"])
    monkeypatch.setattr(fc, "_CURRENT_LEDGER_NEXT_RAW_LINE_SHA256", "b" * 64)
    monkeypatch.setattr(fc, "_CONTINUATION_WORKING_ALLOCATION_SHA256", None)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    prior_ref = _source(tmp_path / "SYNTHETIC-prior-standing.json", prior_payload)
    monkeypatch.setattr(fc, "_CONTINUATION_WORKING_ALLOCATION_SHA256", prior_ref.sha256)
    successor_revision = prior_baseline["revision"] + 1
    snapshot = _source(tmp_path / "SYNTHETIC-successor-ledger.json", {
        "schema_version": 1, "scope_id": "thesis-primary", "revision": successor_revision,
        "cleanup_open": [], "cleanup_blocked": []})
    successor_baseline = {"revision": successor_revision, "sha256": snapshot.sha256}
    monkeypatch.setattr(fc, "_CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_LEDGER", successor_baseline)
    intent = {"source_sha256": prior_ref.sha256, "stage_id": "TEMP-O33-STAGE",
        "authority_sha256": "c" * 64, "cost_source_sha256": "d" * 64,
        "reservation_ids": ["TEMP-P0", "TEMP-P1"]}
    entry_ids = ["TEMP-O33-S1", "TEMP-O33-S3"]
    absence_rows = [{"index": i, "argv": ["synthetic-absence-check", str(i)],
        "exit_code": 0, "seconds": 0.01, "result": ([] if i < 5 else False),
        "passed": True, "parse_error": None, "stderr": ""} for i in range(6)]
    absence = _source(tmp_path / "SYNTHETIC-independent-absence.json", {
        "kind": "synthetic-independent-absence-readback", "stage_id": intent["stage_id"],
        "begin_utc": "2026-11-29T10:00:00Z", "end_utc": "2026-11-29T10:01:00Z",
        "expected_children": 6, "expected_groups": 2, "rows": absence_rows,
        "status": "PASS", "GCS_calls": 0, "ledger_writes": 0,
        "provider_resource_mutations": 0})
    entries = {}
    journal_entries = {}
    for entry_id in entry_ids:
        entries[entry_id] = {"state": "failed", "cleanup_open": False,
            "provider_results": {p: {"cleanup_state": "succeeded"}
                for p in ("aws", "azure", "gcp")}}
        journal_entries[entry_id] = {"state": "failed", "result": {"cleanup_open": False}}
    journal = _source(tmp_path / "SYNTHETIC-original-journal.json", {"entries": journal_entries})
    original_closeout = _source(tmp_path / "SYNTHETIC-original-terminal-closeout.json", {
        "kind": "O33-terminal-failed-cleanup-closed", "source_revision": "a" * 40,
        "source_tree": "b" * 40, "stage_id": intent["stage_id"],
        "journal_sha256": journal.sha256, "entries": entries,
        "independent_absence": {**absence.model_dump(mode="json"), "status": "PASS", "checks": 6},
        "ledger": {"revision": successor_baseline["revision"],
            "sha256": successor_baseline["sha256"],
            "snapshot": snapshot.path,
            "cleanup_open": [], "cleanup_blocked": []},
        "native_acceptance_valid": False})
    # The closeout retains the original report's numeric check count and hash.
    original_payload = original_closeout.json()
    original_payload["independent_absence"] = {
        "path": absence.path, "sha256": absence.sha256, "status": "PASS", "checks": 6}
    original_closeout = _source(tmp_path / "SYNTHETIC-original-terminal-closeout.json", original_payload)
    closeout = _source(tmp_path / "SYNTHETIC-predecessor-closeout.json", {
        "kind": "standing-S1-S3-predecessor-closeout",
        "original_closeout": original_closeout.model_dump(mode="json"),
        "original_journal": journal.model_dump(mode="json"),
        "independent_absence": absence.model_dump(mode="json"),
        "ledger_snapshot": snapshot.model_dump(mode="json")})
    instruction_ref = prior_payload["current_instruction_source"]
    payload = {
        **_payload(),
        "kind": "genuine-human-standing-S1-S3-successor-working-allocation",
        "current_closed_ledger": successor_baseline,
        "current_instruction_source": instruction_ref,
        "prior_working_allocation_source": prior_ref.model_dump(mode="json"),
        "predecessor_closeout": closeout.model_dump(mode="json"),
        "predecessor_intent": intent,
        "source_message": {"role": "user", "raw_line_sha256": "b" * 64},
    }
    ref = _source(tmp_path / "SYNTHETIC-successor-standing.json", payload)
    monkeypatch.setattr(fc, "_CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256", ref.sha256)
    predecessor_record = {"cleanup_open": False, "lifecycle_terminal": True,
        "provider_cleanup": {p: True for p in ("aws", "azure", "gcp")},
        "financial": {"stage_id": intent["stage_id"],
            "authority": {"sha256": intent["authority_sha256"]}}}
    state = {
        "scope_id": "thesis-primary", "revision": successor_baseline["revision"],
        "cleanup_open": [], "cleanup_blocked": [], "budget_blocked": [],
        "reservations": {"TEMP-P0": dict(predecessor_record),
            "TEMP-P1": dict(predecessor_record)},
        "source_history": [{"continuation_working_allocation": {
            "source_sha256": intent["source_sha256"],
            "cost_source_sha256": intent["cost_source_sha256"],
            "intent": {"stage_id": intent["stage_id"],
                "authority_sha256": intent["authority_sha256"]}}}],
    }
    return ref, state, successor_baseline


def _next_successor_candidate(tmp_path, monkeypatch):
    consumed, state, baseline = _successor_working_allocation_fixture(tmp_path, monkeypatch)
    original_pin = fc._CONTINUATION_WORKING_ALLOCATION_SHA256
    consumed_pin = fc._CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256
    payload = consumed.json()
    intent = dict(payload["predecessor_intent"])
    intent["source_sha256"] = consumed.sha256
    payload.update(prior_working_allocation_source=consumed.model_dump(mode="json"),
        predecessor_intent=intent)
    ref = _source(tmp_path / "SYNTHETIC-next-successor.json", payload)
    monkeypatch.setattr(fc, "_CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_SHA256", ref.sha256)
    monkeypatch.setattr(fc, "_CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_LEDGER", baseline)
    # The new candidate must preserve both earlier production pins verbatim.
    assert fc._CONTINUATION_WORKING_ALLOCATION_SHA256 == original_pin
    assert fc._CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256 == consumed_pin == consumed.sha256
    assert ref.sha256 not in (original_pin, consumed_pin)
    state["source_history"] = [{"continuation_working_allocation": {
        "source_sha256": consumed.sha256,
        "cost_source_sha256": intent["cost_source_sha256"],
        "intent": {"stage_id": intent["stage_id"],
            "authority_sha256": intent["authority_sha256"]}}}]
    return ref, state, baseline


def test_next_successor_is_separately_pinned_after_consumed_successor(tmp_path, monkeypatch):
    ref, state, baseline = _next_successor_candidate(tmp_path, monkeypatch)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    assert fc.validate_continuation_working_allocation_source(ref, **_chain()) == ref
    fc.validate_continuation_working_allocation_baseline(ref, state=state,
        raw_sha256=baseline["sha256"], scope_id="thesis-primary")


@pytest.mark.parametrize("change", ["pin", "baseline", "prior_source", "intent", "bytes"])
def test_next_successor_rejects_stale_or_changed_bindings(tmp_path, monkeypatch, change):
    ref, _state, baseline = _next_successor_candidate(tmp_path, monkeypatch)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    if change == "pin":
        monkeypatch.setattr(fc, "_CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_SHA256", None)
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(ref, **_chain())
    elif change == "baseline":
        monkeypatch.setattr(fc, "_CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_LEDGER",
            {**baseline, "revision": baseline["revision"] + 1})
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(ref, **_chain())
    elif change == "bytes":
        Path(ref.path).write_bytes(Path(ref.path).read_bytes() + b" ")
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(ref, **_chain())
    else:
        payload = ref.json()
        if change == "prior_source":
            payload["prior_working_allocation_source"]["sha256"] = "f" * 64
        else:
            payload["predecessor_intent"]["source_sha256"] = "f" * 64
        changed = _source(tmp_path / f"SYNTHETIC-next-{change}.json", payload)
        monkeypatch.setattr(fc, "_CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_SHA256",
            changed.sha256)
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(changed, **_chain())


def test_next_successor_production_pins_default_unset():
    assert fc._CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_SHA256 is None
    assert fc._CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_LEDGER is None


def _fourth_successor_candidate(tmp_path, monkeypatch):
    prior, state, old_baseline = _next_successor_candidate(tmp_path, monkeypatch)
    prior_payload = prior.json()
    baseline_snapshot = _source(tmp_path / "SYNTHETIC-fourth-ledger.json", {
        "schema_version": 1, "scope_id": "thesis-primary",
        "revision": old_baseline["revision"] + 1,
        "cleanup_open": [], "cleanup_blocked": []})
    baseline = {"revision": old_baseline["revision"] + 1,
        "sha256": baseline_snapshot.sha256}
    intent = {"source_sha256": prior.sha256, "stage_id": "TEMP-O35-STAGE",
        "authority_sha256": "e" * 64, "cost_source_sha256": "d" * 64,
        "reservation_ids": ["TEMP-O35-P0", "TEMP-O35-P1"]}

    closeout_ref = fc.Source.model_validate(prior_payload["predecessor_closeout"])
    closeout = closeout_ref.json()
    original_ref = fc.Source.model_validate(closeout["original_closeout"])
    original = original_ref.json()
    original["stage_id"] = intent["stage_id"]
    original["ledger"].update(revision=baseline["revision"], sha256=baseline["sha256"],
        snapshot=baseline_snapshot.path, cleanup_open=[], cleanup_blocked=[])
    original["entries"] = {"TEMP-O35-S1": original["entries"][next(iter(original["entries"]))],
        "TEMP-O35-S3": original["entries"][next(iter(original["entries"]))]}
    journal_ref = fc.Source.model_validate(closeout["original_journal"])
    journal = journal_ref.json()
    journal["entries"] = {key: {"state": "failed", "result": {"cleanup_open": False}}
        for key in original["entries"]}
    journal_source = _source(tmp_path / "SYNTHETIC-fourth-journal.json", journal)
    original["journal_sha256"] = journal_source.sha256
    absence_ref = fc.Source.model_validate(closeout["independent_absence"])
    absence = absence_ref.json()
    absence["stage_id"] = intent["stage_id"]
    absence_source = _source(tmp_path / "SYNTHETIC-fourth-absence.json", absence)
    original["independent_absence"] = {"path": absence_source.path,
        "sha256": absence_source.sha256, "status": "PASS",
        "checks": len(absence["rows"])}
    original_source = _source(tmp_path / "SYNTHETIC-fourth-closeout.json", original)
    closeout.update(original_closeout=original_source.model_dump(mode="json"),
        original_journal=journal_source.model_dump(mode="json"),
        independent_absence=absence_source.model_dump(mode="json"),
        ledger_snapshot=baseline_snapshot.model_dump(mode="json"))
    payload = {**prior_payload, "current_closed_ledger": baseline,
        "prior_working_allocation_source": prior.model_dump(mode="json"),
        "predecessor_intent": intent,
        "predecessor_closeout": _source(
            tmp_path / "SYNTHETIC-fourth-predecessor.json", closeout).model_dump(mode="json")}
    ref = _source(tmp_path / "SYNTHETIC-fourth-successor.json", payload)
    monkeypatch.setattr(fc, "_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256", ref.sha256)
    monkeypatch.setattr(fc, "_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER", baseline)
    state.update(revision=baseline["revision"], cleanup_open=[], cleanup_blocked=[],
        budget_blocked=[], reservations={key: {"cleanup_open": False,
            "lifecycle_terminal": True,
            "provider_cleanup": {p: True for p in ("aws", "azure", "gcp")},
            "financial_terminal_state": None,
            "financial": {"stage_id": intent["stage_id"],
                "authority": {"sha256": intent["authority_sha256"]}}}
            for key in intent["reservation_ids"]},
        source_history=[{"continuation_working_allocation": {
            "source_sha256": prior.sha256, "cost_source_sha256": intent["cost_source_sha256"],
            "intent": {"stage_id": intent["stage_id"],
                "authority_sha256": intent["authority_sha256"]}}}])
    return ref, state, baseline


def test_fourth_successor_validates_against_consumed_next_source_and_closed_baseline(
        tmp_path, monkeypatch):
    ref, state, baseline = _fourth_successor_candidate(tmp_path, monkeypatch)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    assert fc.validate_continuation_working_allocation_source(ref, **_chain()) == ref
    fc.validate_continuation_working_allocation_baseline(ref, state=state,
        raw_sha256=baseline["sha256"], scope_id="thesis-primary")


@pytest.mark.parametrize("change", ["source", "baseline", "prior", "history", "open",
    "baseline_binding", "open_predecessor", "missing_parent", "replayed_intent"])
def test_fourth_successor_rejects_stale_source_or_predecessor(tmp_path, monkeypatch, change):
    ref, state, baseline = _fourth_successor_candidate(tmp_path, monkeypatch)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    if change == "source":
        monkeypatch.setattr(fc, "_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256", None)
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(ref, **_chain())
    elif change == "prior":
        payload = ref.json()
        payload["predecessor_intent"]["source_sha256"] = "f" * 64
        changed = _source(tmp_path / "SYNTHETIC-fourth-wrong-prior.json", payload)
        monkeypatch.setattr(fc, "_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256",
            changed.sha256)
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(changed, **_chain())
    elif change == "baseline_binding":
        payload = ref.json()
        payload["current_closed_ledger"] = {**baseline, "revision": baseline["revision"] + 1}
        changed = _source(tmp_path / "SYNTHETIC-fourth-wrong-baseline.json", payload)
        monkeypatch.setattr(fc, "_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256",
            changed.sha256)
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(changed, **_chain())
    elif change == "open_predecessor":
        payload = ref.json()
        closeout = fc.Source.model_validate(payload["predecessor_closeout"]).json()
        original = fc.Source.model_validate(closeout["original_closeout"]).json()
        original["entries"][next(iter(original["entries"]))]["provider_results"]["azure"][
            "cleanup_state"] = "unknown"
        closeout["original_closeout"] = _source(
            tmp_path / "SYNTHETIC-fourth-open-closeout.json", original).model_dump(mode="json")
        payload["predecessor_closeout"] = _source(
            tmp_path / "SYNTHETIC-fourth-open-parent.json", closeout).model_dump(mode="json")
        changed = _source(tmp_path / "SYNTHETIC-fourth-open-source.json", payload)
        monkeypatch.setattr(fc, "_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256",
            changed.sha256)
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(changed, **_chain())
    else:
        if change == "baseline":
            state["revision"] += 1
        elif change == "history":
            state["source_history"] = []
        elif change == "missing_parent":
            state["reservations"].pop("TEMP-O35-P1")
        elif change == "replayed_intent":
            state["source_history"].append(state["source_history"][0])
        else:
            state["cleanup_open"] = ["TEMP-O35-P1"]
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_baseline(ref, state=state,
                raw_sha256=baseline["sha256"], scope_id="thesis-primary")


def test_fourth_successor_production_pins_remain_unset():
    assert fc._CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256 is None
    assert fc._CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER is None


def _successor_after_candidate(tmp_path, prior, previous_baseline, generation):
    """Build one closed synthetic pair descendant without production pins."""
    label = f"O{generation}"
    stage = f"TEMP-{label}-STAGE"
    reservation_ids = [f"TEMP-{label}-P0", f"TEMP-{label}-P1"]
    entry_ids = [f"TEMP-{label}-S1", f"TEMP-{label}-S3"]
    prior_payload = prior.json()
    snapshot = _source(tmp_path / f"SYNTHETIC-{label}-ledger.json", {
        "schema_version": 1, "scope_id": "thesis-primary",
        "revision": previous_baseline["revision"] + 1,
        "cleanup_open": [], "cleanup_blocked": []})
    baseline = {"revision": previous_baseline["revision"] + 1,
        "sha256": snapshot.sha256}
    intent = {"source_sha256": prior.sha256, "stage_id": stage,
        "authority_sha256": "e" * 64,
        "cost_source_sha256": "d" * 64, "reservation_ids": reservation_ids}
    closeout = fc.Source.model_validate(prior_payload["predecessor_closeout"]).json()
    original = fc.Source.model_validate(closeout["original_closeout"]).json()
    original["stage_id"] = stage
    original["ledger"].update(revision=baseline["revision"], sha256=baseline["sha256"],
        snapshot=snapshot.path, cleanup_open=[], cleanup_blocked=[])
    entry_template = deepcopy(next(iter(original["entries"].values())))
    original["entries"] = {entry_id: deepcopy(entry_template) for entry_id in entry_ids}
    journal = fc.Source.model_validate(closeout["original_journal"]).json()
    journal["entries"] = {entry_id: {"state": "failed",
        "result": {"cleanup_open": False}} for entry_id in entry_ids}
    journal_source = _source(tmp_path / f"SYNTHETIC-{label}-journal.json", journal)
    original["journal_sha256"] = journal_source.sha256
    absence = fc.Source.model_validate(closeout["independent_absence"]).json()
    absence["stage_id"] = stage
    absence_source = _source(tmp_path / f"SYNTHETIC-{label}-absence.json", absence)
    original["independent_absence"] = {"path": absence_source.path,
        "sha256": absence_source.sha256, "status": "PASS",
        "checks": len(absence["rows"])}
    original_source = _source(tmp_path / f"SYNTHETIC-{label}-closeout.json", original)
    closeout.update(original_closeout=original_source.model_dump(mode="json"),
        original_journal=journal_source.model_dump(mode="json"),
        independent_absence=absence_source.model_dump(mode="json"),
        ledger_snapshot=snapshot.model_dump(mode="json"))
    payload = {**prior_payload, "current_closed_ledger": baseline,
        "prior_working_allocation_source": prior.model_dump(mode="json"),
        "predecessor_intent": intent,
        "predecessor_closeout": _source(
            tmp_path / f"SYNTHETIC-{label}-predecessor.json", closeout).model_dump(mode="json")}
    candidate = _source(tmp_path / f"SYNTHETIC-{label}-successor.json", payload)
    parent_record = {"cleanup_open": False, "lifecycle_terminal": True,
        "provider_cleanup": {p: True for p in ("aws", "azure", "gcp")},
        "financial_terminal_state": None,
        "financial": {"stage_id": stage, "authority": {"sha256": intent["authority_sha256"]}}}
    state = {"scope_id": "thesis-primary", "revision": baseline["revision"],
        "cleanup_open": [], "cleanup_blocked": [], "budget_blocked": [],
        "reservations": {reservation_id: deepcopy(parent_record)
            for reservation_id in reservation_ids},
        "source_history": [{"continuation_working_allocation": {
            "source_sha256": prior.sha256, "cost_source_sha256": intent["cost_source_sha256"],
            "intent": {"stage_id": stage, "authority_sha256": intent["authority_sha256"]}}}]}
    return candidate, state, baseline


def _fifth_successor_candidate(tmp_path, monkeypatch):
    next_source, _state, next_baseline = _next_successor_candidate(tmp_path, monkeypatch)
    fourth, _fourth_state, fourth_baseline = _successor_after_candidate(
        tmp_path, next_source, next_baseline, 34)
    monkeypatch.setattr(fc, "_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256",
        fourth.sha256)
    monkeypatch.setattr(fc, "_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER",
        fourth_baseline)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    assert fc.validate_continuation_working_allocation_source(fourth, **_chain()) == fourth
    fifth, fifth_state, fifth_baseline = _successor_after_candidate(
        tmp_path, fourth, fourth_baseline, 35)
    monkeypatch.setattr(fc, "_CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_SHA256",
        fifth.sha256)
    monkeypatch.setattr(fc, "_CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER",
        fifth_baseline)
    return fifth, fifth_state, fifth_baseline, (next_source, fourth)


def test_fifth_successor_uses_fourth_pin_and_closed_baseline(tmp_path, monkeypatch):
    fifth, state, baseline, prior_generations = _fifth_successor_candidate(tmp_path, monkeypatch)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    assert fifth.json()["prior_working_allocation_source"]["sha256"] == prior_generations[1].sha256
    assert fc.validate_continuation_working_allocation_source(fifth, **_chain()) == fifth
    fc.validate_continuation_working_allocation_baseline(fifth, state=state,
        raw_sha256=baseline["sha256"], scope_id="thesis-primary")


@pytest.mark.parametrize("change", ["fifth_pin", "wrong_predecessor", "wrong_baseline",
    "open_predecessor", "duplicate_intent", "missing_second_parent"])
def test_fifth_successor_fails_closed_on_unbound_or_ineligible_chain(
        tmp_path, monkeypatch, change):
    fifth, state, baseline, _prior_generations = _fifth_successor_candidate(tmp_path, monkeypatch)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    if change == "fifth_pin":
        monkeypatch.setattr(fc, "_CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_SHA256", None)
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(fifth, **_chain())
    elif change == "wrong_predecessor":
        payload = fifth.json()
        payload["predecessor_intent"]["source_sha256"] = "f" * 64
        changed = _source(tmp_path / "SYNTHETIC-O35-wrong-predecessor.json", payload)
        monkeypatch.setattr(fc, "_CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_SHA256",
            changed.sha256)
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(changed, **_chain())
    elif change == "wrong_baseline":
        state["revision"] += 1
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_baseline(fifth, state=state,
                raw_sha256=baseline["sha256"], scope_id="thesis-primary")
    elif change == "open_predecessor":
        state["cleanup_open"] = ["TEMP-O35-P1"]
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_baseline(fifth, state=state,
                raw_sha256=baseline["sha256"], scope_id="thesis-primary")
    elif change == "duplicate_intent":
        state["source_history"].append(deepcopy(state["source_history"][0]))
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_baseline(fifth, state=state,
                raw_sha256=baseline["sha256"], scope_id="thesis-primary")
    else:
        state["reservations"].pop("TEMP-O35-P1")
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_baseline(fifth, state=state,
                raw_sha256=baseline["sha256"], scope_id="thesis-primary")


def test_fifth_successor_pin_defaults_unset_and_keeps_prior_pins():
    assert fc._CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256 is None
    assert fc._CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER is None
    assert fc._CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_SHA256 is None
    assert fc._CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER is None


def _sixth_recovered_cleanup_candidate(tmp_path, monkeypatch):
    fifth, _state, fifth_baseline, _earlier = _fifth_successor_candidate(tmp_path, monkeypatch)
    sixth, state, baseline = _successor_after_candidate(
        tmp_path, fifth, fifth_baseline, 36)
    payload = sixth.json()
    closeout = fc.Source.model_validate(payload['predecessor_closeout']).json()
    original = fc.Source.model_validate(closeout['original_closeout']).json()
    entry_ids = ['V-S1', 'V-S3']
    providers = ('aws', 'azure', 'gcp')
    original_provider_results = {provider: {'cleanup_state': 'failed',
        'execution_state': 'failed'} for provider in providers}
    original_failed_journal = _source(
        tmp_path / 'SYNTHETIC-O37-original-failed-journal.json', {
            'entries': {entry_id: {'state': 'failed',
                'result': {'primary_failure': 'synthetic-provider-failure',
                    'cleanup_open': True, 'provider_results': original_provider_results}}
                for entry_id in entry_ids}})
    current_journal = _source(tmp_path / 'SYNTHETIC-O37-cleanup-only-journal.json', {
        'entries': {entry_id: {'state': 'failed',
            'result': {'primary_failure': 'synthetic-provider-failure',
                'cleanup_open': False, 'reconciliation': 'cleanup_complete',
                'cleanup_acceptance_failed': False, 'execution': 'not_resumed',
                'cleanup_report': {'status': 'complete'},
                'provider_results': original_provider_results}}
            for entry_id in entry_ids}})
    snapshot = fc.Source.model_validate(closeout['ledger_snapshot']).json()
    snapshot['reservations'] = {f'TEMP-O37-reservation-{i}': {} for i in range(167)}
    snapshot_ref = _source(tmp_path / 'SYNTHETIC-O37-ledger-snapshot.json', snapshot)
    baseline['sha256'] = snapshot_ref.sha256
    payload['current_closed_ledger'] = baseline
    absence_rows = [{'index': i, 'argv': ['synthetic-absence-check', str(i)],
        'exit_code': 0, 'seconds': 0.01, 'result': ([] if i < 10 else False),
        'passed': True, 'parse_error': None, 'stderr': ''} for i in range(11)]
    absence = _source(tmp_path / 'SYNTHETIC-O37-independent-absence.json', {
        'kind': 'synthetic-independent-absence-readback', 'stage_id': original['stage_id'],
        'begin_utc': '2026-11-29T10:00:00Z', 'end_utc': '2026-11-29T10:01:00Z',
        'expected_children': {entry_id: {provider: f'TEMP-O37-{entry_id}-{provider}-RUN'
            for provider in providers} for entry_id in entry_ids},
        'expected_groups': list(entry_ids), 'rows': absence_rows,
        'status': 'PASS', 'GCS_calls': 0, 'ledger_writes': 0,
        'provider_resource_mutations': 0})
    original['kind'] = 'O37-terminal-failed-data-partial-with-recovered-cleanup'
    original.pop('entries', None)
    original.pop('source_revision', None)
    original.pop('source_tree', None)
    original.pop('journal_sha256', None)
    original.pop('native_acceptance_valid', None)
    original['measurement_source'] = 'a' * 40
    original['measurement_tree'] = 'a' * 40
    original['original_failed_journal'] = original_failed_journal.model_dump(mode='json')
    original['journal'] = current_journal.model_dump(mode='json')
    original['current_cleanup_closed'] = True
    original['native_validation_complete_and_valid'] = False
    original['original_failure_and_late_timing_preserved'] = True
    original['paid_success_claimed'] = False
    original['liabilities_released'] = False
    original['ledger'].update(reservation_count=len(snapshot['reservations']),
        event_count=433, source_history_count=271, snapshot=snapshot_ref.path,
        revision=baseline['revision'], sha256=snapshot_ref.sha256)
    original['independent_absence'] = {'path': absence.path, 'sha256': absence.sha256}
    provider_evidence = {}
    for entry_id in entry_ids:
        saved = _source(tmp_path / f'SYNTHETIC-O37-{entry_id}-saved-recovery.json', {
            'schema_version': 1, 'attempt_id': f'TEMP-{entry_id}-ATTEMPT',
            'controller_session_id': 'TEMP-O37-RECOVERY',
            'reservation_id': 'TEMP-O37-RESERVATION',
            'ledger_path': snapshot_ref.path, 'ledger_scope_id': 'thesis-primary',
            'providers': [{'provider': provider, 'deployment_id': f'TEMP-{provider}',
                'journal_reference': f'TEMP-{provider}-JOURNAL',
                'expiry_registered': True, 'creation_may_have_started': True,
                'cleanup_open': False} for provider in providers],
            'retry_consumed_ids': [], 'initialization_failure': 'synthetic-failure'})
        provider_evidence[entry_id] = {
            'saved_recovery': saved.model_dump(mode='json'),
            'current_provider_cleanup_closed': {p: True for p in providers},
            'original_provider_outcomes': original_provider_results}
    reconciliation = _source(tmp_path / 'SYNTHETIC-O37-cleanup-reconciliation.json', {
        'kind': 'O37-supported-cleanup-only-campaign-reconciliation', 'stage_id': original['stage_id'],
        'measurement_not_resumed': True,
        'original_failed_journal': original_failed_journal.model_dump(mode='json'),
        'journal_sha256': current_journal.sha256,
        'entries': {entry_id: {'state': 'failed', 'cleanup_open': False,
            'execution': 'not_resumed', 'reconciliation': 'cleanup_complete'}
            for entry_id in entry_ids},
        'result': {'cleanup_complete': True}})
    original['cleanup_reconciliation'] = reconciliation.model_dump(mode='json')
    original['provider_evidence'] = provider_evidence
    original_ref = _source(tmp_path / 'SYNTHETIC-O37-original-closeout.json', original)
    closeout.update(original_closeout=original_ref.model_dump(mode='json'),
        original_failed_journal=original_failed_journal.model_dump(mode='json'),
        journal=current_journal.model_dump(mode='json'),
        cleanup_reconciliation=reconciliation.model_dump(mode='json'),
        independent_absence=absence.model_dump(mode='json'),
        ledger_snapshot=snapshot_ref.model_dump(mode='json'))
    closeout_ref = _source(tmp_path / 'SYNTHETIC-O37-recovered-closeout.json', closeout)
    payload['predecessor_closeout'] = closeout_ref.model_dump(mode='json')
    sixth = _source(tmp_path / 'SYNTHETIC-O38-recovered-successor.json', payload)
    monkeypatch.setattr(fc, '_CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_SHA256',
        sixth.sha256)
    monkeypatch.setattr(fc, '_CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER',
        baseline)
    return sixth, state, baseline


def test_sixth_successor_accepts_only_hash_bound_recovered_cleanup(tmp_path, monkeypatch):
    sixth, state, baseline = _sixth_recovered_cleanup_candidate(tmp_path, monkeypatch)
    monkeypatch.setattr(fc, 'validate_o32_total_ceiling_amendment_source',
        lambda *args, **kwargs: args[0])
    assert fc.validate_continuation_working_allocation_source(sixth, **_chain()) == sixth
    fc.validate_continuation_working_allocation_baseline(sixth, state=state,
        raw_sha256=baseline['sha256'], scope_id='thesis-primary')


@pytest.mark.parametrize('change', ['cleanup_open', 'missing_recovery',
    'missing_absence_check', 'rewritten_original_outcome', 'wrong_prior',
    'duplicate_intent', 'predecessor_open', 'duplicate_absence_run',
    'duplicate_absence_group'])
def test_sixth_successor_rejects_incomplete_or_rewritten_recovery(
        tmp_path, monkeypatch, change):
    sixth, _state, _baseline = _sixth_recovered_cleanup_candidate(tmp_path, monkeypatch)
    monkeypatch.setattr(fc, 'validate_o32_total_ceiling_amendment_source',
        lambda *args, **kwargs: args[0])
    payload = sixth.json()
    closeout = fc.Source.model_validate(payload['predecessor_closeout']).json()
    if change == 'wrong_prior':
        payload['prior_working_allocation_source'] = _source(
            tmp_path / 'SYNTHETIC-O37-wrong-prior.json', {'kind': 'wrong-prior'}
        ).model_dump(mode='json')
    elif change == 'duplicate_intent':
        payload['predecessor_intent']['reservation_ids'][1] = (
            payload['predecessor_intent']['reservation_ids'][0])
    elif change == 'predecessor_open':
        original = fc.Source.model_validate(closeout['original_closeout']).json()
        original['ledger']['cleanup_open'] = ['TEMP-open-liability']
        closeout['original_closeout'] = _source(
            tmp_path / 'SYNTHETIC-O37-open-predecessor.json', original).model_dump(mode='json')
    elif change == 'cleanup_open':
        original = fc.Source.model_validate(closeout['original_closeout']).json()
        original['provider_evidence']['V-S1']['current_provider_cleanup_closed']['azure'] = False
        closeout['original_closeout'] = _source(
            tmp_path / 'SYNTHETIC-O37-open-provider-closeout.json', original).model_dump(mode='json')
        reconciliation = fc.Source.model_validate(closeout['cleanup_reconciliation']).json()
        reconciliation['entries']['V-S1']['cleanup_open'] = True
        closeout['cleanup_reconciliation'] = _source(
            tmp_path / 'SYNTHETIC-O37-open-reconciliation.json', reconciliation).model_dump(mode='json')
    elif change == 'missing_recovery':
        original = fc.Source.model_validate(closeout['original_closeout']).json()
        original['provider_evidence'].pop(next(iter(original['provider_evidence'])))
        closeout['original_closeout'] = _source(
            tmp_path / 'SYNTHETIC-O37-missing-recovery.json', original).model_dump(mode='json')
    elif change == 'missing_absence_check':
        absence = fc.Source.model_validate(closeout['independent_absence']).json()
        absence['rows'].pop()
        absence['checks'] = 10
        absence_ref = _source(tmp_path / 'SYNTHETIC-O37-ten-absence.json', absence)
        closeout['independent_absence'] = absence_ref.model_dump(mode='json')
        original = fc.Source.model_validate(closeout['original_closeout']).json()
        original['independent_absence'] = {'path': absence_ref.path,
            'sha256': absence_ref.sha256, 'status': 'PASS', 'checks': 10}
        closeout['original_closeout'] = _source(
            tmp_path / 'SYNTHETIC-O37-ten-absence-closeout.json', original).model_dump(mode='json')
    elif change in ('duplicate_absence_run', 'duplicate_absence_group'):
        absence = fc.Source.model_validate(closeout['independent_absence']).json()
        if change == 'duplicate_absence_run':
            row = absence['expected_children']['V-S1']
            row['azure'] = row['aws']
        else:
            absence['expected_groups'][1] = absence['expected_groups'][0]
        absence_ref = _source(tmp_path / f'SYNTHETIC-O37-{change}.json', absence)
        closeout['independent_absence'] = absence_ref.model_dump(mode='json')
        original = fc.Source.model_validate(closeout['original_closeout']).json()
        original['independent_absence'] = {'path': absence_ref.path,
            'sha256': absence_ref.sha256}
        closeout['original_closeout'] = _source(
            tmp_path / f'SYNTHETIC-O37-{change}-closeout.json', original).model_dump(mode='json')
    else:
        original = fc.Source.model_validate(closeout['original_closeout']).json()
        original['provider_evidence']['V-S1']['original_provider_outcomes'] = {}
        closeout['original_closeout'] = _source(
            tmp_path / 'SYNTHETIC-O37-rewritten-outcome-closeout.json', original).model_dump(mode='json')
    changed = _source(tmp_path / f'SYNTHETIC-O37-invalid-{change}.json', {
        **payload, 'predecessor_closeout': _source(
            tmp_path / f'SYNTHETIC-O37-invalid-closeout-{change}.json', closeout
        ).model_dump(mode='json')})
    monkeypatch.setattr(fc, '_CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_SHA256',
        changed.sha256)
    with pytest.raises(fc.FinancialError, match='financial_amendment_invalid'):
        fc.validate_continuation_working_allocation_source(changed, **_chain())


def test_sixth_successor_production_pins_default_unset_and_keeps_prior_pins():
    assert fc._CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_SHA256 is None
    assert fc._CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER is None
    assert fc._CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_SHA256 is None
    assert fc._CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER is None


def test_successor_source_is_separately_pinned_and_binds_latest_closed_predecessor(
        tmp_path, monkeypatch):
    ref, state, baseline = _successor_working_allocation_fixture(tmp_path, monkeypatch)
    assert fc.validate_continuation_working_allocation_source(ref, **_chain()) == ref
    fc.validate_continuation_working_allocation_baseline(ref, state=state,
        raw_sha256=baseline["sha256"], scope_id="thesis-primary")


def test_successor_validator_readonly_source_views_preserve_public_copy_and_scope_hashes(
        tmp_path, monkeypatch):
    ref, _state, _baseline = _successor_working_allocation_fixture(tmp_path, monkeypatch)
    original_bytes = Path(ref.path).read_bytes()
    expected = json.loads(original_bytes)

    token = fc._begin_ledger_source_validation_scope()
    try:
        cached_view = ref._json_for_validation()
        deepcopy_calls = []
        original_deepcopy = fc.deepcopy
        def counted_deepcopy(value):
            deepcopy_calls.append(None)
            return original_deepcopy(value)
        monkeypatch.setattr(fc, "deepcopy", counted_deepcopy)
        assert fc.validate_continuation_working_allocation_source(ref, **_chain()) == ref
        assert deepcopy_calls == []
        assert ref._json_for_validation() is cached_view
        assert cached_view == expected

        public_copy = ref.json()
        assert len(deepcopy_calls) == 1
        public_copy["predecessor_intent"]["stage_id"] = "caller-mutation"
        assert cached_view == expected
        assert fc.validate_continuation_working_allocation_source(ref, **_chain()) == ref
        assert len(deepcopy_calls) == 1
        assert cached_view == expected
        assert Path(ref.path).read_bytes() == original_bytes
    finally:
        fc._end_ledger_source_validation_scope(token)

    Path(ref.path).write_bytes(original_bytes + b" ")
    token = fc._begin_ledger_source_validation_scope()
    try:
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(ref, **_chain())
    finally:
        fc._end_ledger_source_validation_scope(token)


@pytest.mark.parametrize("change", ["baseline", "cleanup", "blocked", "predecessor_success",
    "provider_cleanup", "history", "cost_lineage", "reservation_ids", "report_tamper"])
def test_successor_baseline_fails_closed_on_stale_or_ineligible_predecessor(
        tmp_path, monkeypatch, change):
    ref, state, baseline = _successor_working_allocation_fixture(tmp_path, monkeypatch)
    if change == "baseline":
        baseline = {**baseline, "sha256": "f" * 64}
    elif change == "cleanup":
        state["reservations"]["TEMP-P1"]["cleanup_open"] = True
    elif change == "blocked":
        state["budget_blocked"] = ["TEMP-P1"]
    elif change == "predecessor_success":
        payload = ref.json()
        closeout_ref = fc.Source.model_validate(payload["predecessor_closeout"])
        closeout = closeout_ref.json()
        report_ref = fc.Source.model_validate(closeout["original_closeout"])
        report = report_ref.json()
        report["entries"][next(iter(report["entries"]))]["state"] = "complete"
        report["native_acceptance_valid"] = True
        closeout["original_closeout"] = _source(
            tmp_path / "SYNTHETIC-success-original-closeout.json", report).model_dump(mode="json")
        payload["predecessor_closeout"] = _source(
            tmp_path / "SYNTHETIC-success-closeout.json", closeout).model_dump(mode="json")
        ref = _source(tmp_path / "SYNTHETIC-successor-success.json", payload)
        monkeypatch.setattr(fc, "_CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256", ref.sha256)
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(ref, **_chain())
        return
    elif change == "provider_cleanup":
        payload = ref.json()
        closeout_ref = fc.Source.model_validate(payload["predecessor_closeout"])
        closeout = closeout_ref.json()
        report_ref = fc.Source.model_validate(closeout["original_closeout"])
        report = report_ref.json()
        first_entry = next(iter(report["entries"].values()))
        first_entry["provider_results"]["azure"]["cleanup_state"] = "unknown"
        closeout["original_closeout"] = _source(
            tmp_path / "SYNTHETIC-open-provider-cleanup.json", report).model_dump(mode="json")
        payload["predecessor_closeout"] = _source(
            tmp_path / "SYNTHETIC-open-provider-closeout.json", closeout).model_dump(mode="json")
        ref = _source(tmp_path / "SYNTHETIC-open-provider-successor.json", payload)
        monkeypatch.setattr(fc, "_CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256", ref.sha256)
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(ref, **_chain())
        return
    elif change == "history":
        state["source_history"].clear()
    elif change == "cost_lineage":
        state["source_history"][0]["continuation_working_allocation"]["cost_source_sha256"] = "f" * 64
    elif change == "reservation_ids":
        payload = ref.json()
        payload["predecessor_intent"]["reservation_ids"] = ["TEMP-P0", "TEMP-FOREIGN"]
        ref = _source(tmp_path / "SYNTHETIC-successor-foreign-rows.json", payload)
        monkeypatch.setattr(fc, "_CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256", ref.sha256)
    elif change == "report_tamper":
        payload = ref.json()
        closeout_ref = fc.Source.model_validate(payload["predecessor_closeout"])
        closeout = closeout_ref.json()
        report_ref = fc.Source.model_validate(closeout["original_closeout"])
        report_path = Path(report_ref.path)
        report_path.write_bytes(report_path.read_bytes() + b" ")
        with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
            fc.validate_continuation_working_allocation_source(ref, **_chain())
        return
    with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
        fc.validate_continuation_working_allocation_baseline(ref, state=state,
            raw_sha256=baseline["sha256"], scope_id="thesis-primary")


def test_successor_source_production_pin_remains_unset(tmp_path):
    ref = _source(tmp_path / "SYNTHETIC-unpinned-successor.json", {
        "kind": "genuine-human-standing-S1-S3-successor-working-allocation"})
    assert fc._CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256 is None
    with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
        fc.validate_continuation_working_allocation_source(ref, **_chain())


def test_successor_public_reconcile_replay_foreign_intent_and_cleanup_refusal(tmp_path, monkeypatch):
    original = load_cost_inputs(Path(__file__).parents[1] / "fixtures/f11/cost-inputs.json")
    ledger = BudgetLedger(tmp_path / "successor-reconcile.json", scope_id="thesis-primary",
        utc_now=lambda: datetime(2026, 11, 29, tzinfo=timezone.utc),
        monotonic_now=lambda: 1.0, controller_session_id="successor-reconcile-temp")
    ledger.initialize(original)
    initial_sha = hashlib.sha256(ledger.path.read_bytes()).hexdigest()
    changed = json.loads(json.dumps(original.payload))
    changed["funding"].update(primary="11", replacements="0", tax="0",
        uncertainty="3.4", optional="0")
    cost_path = tmp_path / "successor-reconcile-costs.json"
    cost_path.write_text(json.dumps(changed, sort_keys=True), encoding="utf-8")
    updated_costs = load_cost_inputs(cost_path)
    review = {"evidence_id": "SYNTHETIC-REVIEW", "source_path": "synthetic/review.json",
        "source_sha256": "b" * 64, "reviewed_payload_sha256": updated_costs.payload_sha256,
        "scope_id": "thesis-primary", "status": "reviewed"}
    source, successor_state, successor_baseline = _successor_working_allocation_fixture(
        tmp_path, monkeypatch)
    pair_snapshot = {"authority": {"sha256": "a" * 64}, "stage_id": "TEMP-NEXT-STAGE"}
    monkeypatch.setattr(admission, "_validated_continuation_working_allocation",
        lambda *_args, **_kwargs: (source, SimpleNamespace(), pair_snapshot))
    real_baseline_validator = fc.validate_continuation_working_allocation_baseline
    baseline_calls = []
    def check_baseline(_ref, *, state, raw_sha256, scope_id):
        baseline_calls.append(raw_sha256)
        if scope_id != "thesis-primary" or state.get("cleanup_open") or raw_sha256 != initial_sha:
            raise fc.FinancialError("financial_amendment_invalid")
    monkeypatch.setattr(fc, "validate_continuation_working_allocation_baseline", check_baseline)
    monkeypatch.setattr(admission, "_validate_cost_envelopes",
        lambda *_args: (Decimal("14.4"),
            {"primary": Decimal("5.5"), "uncertainty": Decimal("1.7")}, {}))
    monkeypatch.setattr(fc, "check_shared_finances", lambda *_args, **_kwargs: None)
    plans = [(SimpleNamespace(), SimpleNamespace()), (SimpleNamespace(), SimpleNamespace())]
    first = ledger.reconcile_cost_source(updated_costs, review,
        continuation_working_allocation_amendment=source.model_dump(mode="json"),
        financial_plans=plans)
    committed = ledger.path.read_bytes()
    history = first["source_history"][-1]["continuation_working_allocation"]
    assert history["intent"] == {"authority_sha256": "a" * 64, "stage_id": "TEMP-NEXT-STAGE"}
    assert history["incremental_funding_usd"]["primary"] == "0"
    assert history["unused_funding_withdrawn_usd"]["uncertainty"] == "21.60"
    replay = ledger.reconcile_cost_source(updated_costs, review,
        continuation_working_allocation_amendment=source.model_dump(mode="json"),
        financial_plans=plans)
    assert replay == first and ledger.path.read_bytes() == committed
    pair_snapshot["stage_id"] = "TEMP-FOREIGN-STAGE"
    with pytest.raises(ValueError, match="ledger snapshot changed or correction receipt is invalid"):
        ledger.reconcile_cost_source(updated_costs, review,
            continuation_working_allocation_amendment=source.model_dump(mode="json"),
            financial_plans=plans)
    assert ledger.path.read_bytes() == committed
    pair_snapshot["stage_id"] = "TEMP-NEXT-STAGE"
    before_cleanup_rejection = ledger.path.read_bytes()
    monkeypatch.setattr(admission, "_validated_continuation_working_allocation",
        lambda *_args, **_kwargs: (source, SimpleNamespace(), pair_snapshot))
    # A fresh book with an open cleanup marker must fail before its first write.
    cleanup_path = tmp_path / "successor-cleanup-negative.json"
    cleanup_book = BudgetLedger(cleanup_path, scope_id="thesis-primary",
        utc_now=lambda: datetime(2026, 11, 29, tzinfo=timezone.utc),
        monotonic_now=lambda: 1.0, controller_session_id="successor-cleanup-temp")
    cleanup_book.initialize(original)
    cleanup_before = cleanup_path.read_bytes()
    def require_predecessor_cleanup_closed(_ref, *, state, raw_sha256, scope_id):
        open_predecessor = dict(successor_state)
        open_predecessor["cleanup_open"] = ["TEMP-P1"]
        return real_baseline_validator(source, state=open_predecessor,
            raw_sha256=successor_baseline["sha256"], scope_id=scope_id)
    monkeypatch.setattr(fc, "validate_continuation_working_allocation_baseline",
        require_predecessor_cleanup_closed)
    with pytest.raises(ValueError, match="ledger snapshot changed or correction receipt is invalid"):
        cleanup_book.reconcile_cost_source(updated_costs, review,
            continuation_working_allocation_amendment=source.model_dump(mode="json"),
            financial_plans=plans)
    assert cleanup_path.read_bytes() == cleanup_before
    assert ledger.path.read_bytes() == before_cleanup_rejection
    assert baseline_calls == [initial_sha, hashlib.sha256(committed).hexdigest()]


@pytest.mark.parametrize("bad_result", [0, None, "resource-present"])
def test_successor_source_rejects_nonempty_or_ambiguous_absence_rows(
        tmp_path, monkeypatch, bad_result):
    ref, _state, _baseline = _successor_working_allocation_fixture(tmp_path, monkeypatch)
    payload = ref.json()
    closeout_ref = fc.Source.model_validate(payload["predecessor_closeout"])
    closeout = closeout_ref.json()
    original_ref = fc.Source.model_validate(closeout["original_closeout"])
    original = original_ref.json()
    absence_ref = fc.Source.model_validate(closeout["independent_absence"])
    absence = absence_ref.json()
    absence["rows"][0]["result"] = bad_result
    new_absence = _source(tmp_path / "SYNTHETIC-invalid-absence.json", absence)
    original["independent_absence"]["path"] = new_absence.path
    original["independent_absence"]["sha256"] = new_absence.sha256
    new_original = _source(tmp_path / "SYNTHETIC-closeout-with-invalid-absence.json", original)
    closeout["original_closeout"] = new_original.model_dump(mode="json")
    closeout["independent_absence"] = new_absence.model_dump(mode="json")
    payload["predecessor_closeout"] = _source(
        tmp_path / "SYNTHETIC-invalid-absence-closeout.json", closeout).model_dump(mode="json")
    ref = _source(tmp_path / "SYNTHETIC-invalid-absence-successor.json", payload)
    monkeypatch.setattr(fc, "_CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256", ref.sha256)
    with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
        fc.validate_continuation_working_allocation_source(ref, **_chain())


@pytest.mark.parametrize("counter", ["GCS_calls", "ledger_writes", "provider_resource_mutations"])
def test_successor_source_rejects_absence_report_side_effect_counters(
        tmp_path, monkeypatch, counter):
    ref, _state, _baseline = _successor_working_allocation_fixture(tmp_path, monkeypatch)
    payload = ref.json()
    closeout = fc.Source.model_validate(payload["predecessor_closeout"]).json()
    absence_ref = fc.Source.model_validate(closeout["independent_absence"])
    absence = absence_ref.json()
    absence[counter] = 1
    changed_absence = _source(tmp_path / "SYNTHETIC-side-effect-absence.json", absence)
    original_ref = fc.Source.model_validate(closeout["original_closeout"])
    original = original_ref.json()
    original["independent_absence"].update(path=changed_absence.path,
        sha256=changed_absence.sha256)
    closeout["original_closeout"] = _source(
        tmp_path / "SYNTHETIC-side-effect-closeout.json", original).model_dump(mode="json")
    closeout["independent_absence"] = changed_absence.model_dump(mode="json")
    payload["predecessor_closeout"] = _source(
        tmp_path / "SYNTHETIC-side-effect-binding.json", closeout).model_dump(mode="json")
    ref = _source(tmp_path / "SYNTHETIC-side-effect-successor.json", payload)
    monkeypatch.setattr(fc, "_CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256", ref.sha256)
    with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
        fc.validate_continuation_working_allocation_source(ref, **_chain())


@pytest.mark.parametrize("bucket, value", [
    ("primary", "11.6284001"), ("uncertainty", "3.4885001"),
    ("tax", "0.0001"), ("replacements", "0.0001"), ("optional", "0.0001"),
])
def test_standing_pair_funding_rejects_bucket_overage(bucket, value):
    with pytest.raises(fc.FinancialError, match="financial_funding_limit_exceeded"):
        fc.validate_continuation_working_allocation_funding({bucket: value})


def test_standing_pair_funding_accepts_exact_caps_and_rejects_total_overage():
    fc.validate_continuation_working_allocation_funding({
        "primary": "11.6284", "uncertainty": "3.4885", "tax": "0", "replacements": "0"})
    with pytest.raises(fc.FinancialError, match="financial_funding_limit_exceeded"):
        fc.validate_continuation_working_allocation_funding({
            "primary": "11.6284", "uncertainty": "3.4886"})


def test_actual_fractional_pair_recipe_is_not_rounded_up_or_cross_bucket_netted():
    primary = "11.628330266525296171428572"
    uncertainty = "3.488499079957588851428572"
    fc.validate_continuation_working_allocation_funding({
        "primary": primary, "uncertainty": uncertainty})
    assert sum((fc.amount(primary), fc.amount(uncertainty))) < fc.amount("15.1169")
    assert _funding_remaining_after_pair(
        {"primary": primary, "uncertainty": uncertainty},
        {"primary": primary, "uncertainty": uncertainty}) == {
            "primary": fc.amount("0"), "replacements": fc.amount("0"),
            "tax": fc.amount("0"), "uncertainty": fc.amount("0"), "optional": fc.amount("0")}
    with pytest.raises(ValueError, match="exact pair funding is insufficient"):
        _funding_remaining_after_pair(
            {"primary": "15.116829346482885022857144"},
            {"primary": primary, "uncertainty": uncertainty})


def test_standing_reconciliation_history_records_pre_withdrawal_balance(tmp_path, monkeypatch):
    original = load_cost_inputs(Path(__file__).parents[1] / "fixtures/f11/cost-inputs.json")
    ledger = BudgetLedger(tmp_path / "standing-withdrawal-history.json",
        scope_id="thesis-primary", utc_now=lambda: datetime(2026, 11, 29, tzinfo=timezone.utc),
        monotonic_now=lambda: 1.0, controller_session_id="standing-withdrawal-temp")
    ledger.initialize(original)
    fd = ledger._lock()
    try:
        state = ledger._read()
        state["funding_remaining"] = {"primary": "15", "replacements": "0",
            "tax": "0", "uncertainty": "0", "optional": "0"}
        ledger._write(state)
    finally:
        _release_ledger_lock(fd)
    original_ledger_sha = hashlib.sha256(ledger.path.read_bytes()).hexdigest()

    changed = json.loads(json.dumps(original.payload))
    changed["funding"].update(primary="11", replacements="0", tax="0",
        uncertainty="3.4", optional="0")
    cost_path = tmp_path / "standing-withdrawal-costs.json"
    cost_path.write_text(json.dumps(changed, sort_keys=True), encoding="utf-8")
    updated_costs = load_cost_inputs(cost_path)
    source = _source(tmp_path / "SYNTHETIC-standing-source.json", _payload())
    pair_snapshot = {"authority": {"sha256": "a" * 64}, "stage_id": "TEMP-STAGE"}
    baseline_checks = []
    monkeypatch.setattr(admission, "_validated_continuation_working_allocation",
        lambda *args, **kwargs: (source, SimpleNamespace(), pair_snapshot))
    def require_original_baseline(_ref, *, state, raw_sha256, scope_id):
        baseline_checks.append(raw_sha256)
        if raw_sha256 != original_ledger_sha or scope_id != "thesis-primary":
            raise fc.FinancialError("financial_amendment_invalid")
    monkeypatch.setattr(fc, "validate_continuation_working_allocation_baseline",
        require_original_baseline)
    monkeypatch.setattr(admission, "_validate_cost_envelopes",
        lambda *_args: (Decimal("14.4"),
            {"primary": Decimal("11"), "uncertainty": Decimal("3.4")}, {}))
    monkeypatch.setattr(fc, "check_shared_finances", lambda *_args, **_kwargs: None)
    review = {"evidence_id": "SYNTHETIC-REVIEW", "source_path": "synthetic/review.json",
        "source_sha256": "b" * 64, "reviewed_payload_sha256": updated_costs.payload_sha256,
        "scope_id": "thesis-primary", "status": "reviewed"}

    reconciled = ledger.reconcile_cost_source(updated_costs, review,
        continuation_working_allocation_amendment=source.model_dump(mode="json"),
        financial_plans=[(SimpleNamespace(), SimpleNamespace())])
    record = reconciled["source_history"][-1]["continuation_working_allocation"]
    assert record["funding_before_usd"] == {"primary": "15", "replacements": "0",
        "tax": "0", "uncertainty": "0", "optional": "0"}
    assert record["funding_after_reconciliation_usd"] == {"primary": "11",
        "replacements": "0", "tax": "0", "uncertainty": "3.4", "optional": "0"}
    assert record["unused_funding_withdrawn_usd"] == {"primary": "4",
        "replacements": "0", "tax": "0", "uncertainty": "0", "optional": "0"}
    committed_bytes = ledger.path.read_bytes()
    pair_snapshot["stage_id"] = "WRONG-TEMP-STAGE"
    with pytest.raises(ValueError, match="ledger snapshot changed or correction receipt is invalid"):
        ledger.reconcile_cost_source(updated_costs, review,
            continuation_working_allocation_amendment=source.model_dump(mode="json"),
            financial_plans=[(SimpleNamespace(), SimpleNamespace())])
    assert ledger.path.read_bytes() == committed_bytes
    pair_snapshot["stage_id"] = "TEMP-STAGE"
    replay = ledger.reconcile_cost_source(updated_costs, review,
        continuation_working_allocation_amendment=source.model_dump(mode="json"),
        financial_plans=[(SimpleNamespace(), SimpleNamespace())])
    assert replay == reconciled
    assert ledger.path.read_bytes() == committed_bytes
    assert baseline_checks == [original_ledger_sha, hashlib.sha256(committed_bytes).hexdigest()]


def test_o32_descended_positive_topup_without_standing_source_is_atomic_rejection(
        tmp_path, monkeypatch):
    fixture = Path(__file__).parents[1] / "fixtures/f11/cost-inputs.json"
    original = load_cost_inputs(fixture)
    book = BudgetLedger(tmp_path / "standing-source-ledger.json", scope_id="offline-scope",
        utc_now=lambda: datetime(2026, 11, 29, tzinfo=timezone.utc),
        monotonic_now=lambda: 1.0, controller_session_id="standing-source-temp")
    book.initialize(original)
    fd = book._lock()
    try:
        state = book._read()
        state["source_history"][-1]["o32_financial_amendment"] = {"synthetic_test_marker": True}
        book._write(state)
    finally:
        _release_ledger_lock(fd)
    changed = json.loads(json.dumps(original.payload))
    changed["funding"]["primary"] = str(fc.amount(changed["funding"]["primary"]) + 1)
    changed_path = tmp_path / "standing-source-costs.json"
    changed_path.write_text(json.dumps(changed, sort_keys=True), encoding="utf-8")
    fresh = load_cost_inputs(changed_path)
    evidence = {"evidence_id": "synthetic-review", "source_path": "synthetic/review.json",
        "source_sha256": "a" * 64, "reviewed_payload_sha256": fresh.payload_sha256,
        "scope_id": "offline-scope", "status": "reviewed"}
    before = book.path.read_bytes()
    with pytest.raises(ValueError, match="O32-descended funding requires a standing Source"):
        book.reconcile_cost_source(fresh, evidence)
    assert book.path.read_bytes() == before


@pytest.mark.parametrize("field, value", [
    ("whole_thesis_and_cumulative_cash_ceiling_eur", "1001"),
    ("parent_cap_eur", "9"), ("stage_cap_eur", "17"),
    ("new_reserve_release_eur", "0.01"),
    ("predecessor_terminal_and_cleanup_closed_required", False),
    ("stop_after_first_verified_pair", False),
    ("normal_all_cloud_S1_S3_only", False),
    ("DAY_or_WEEK_or_pilot_authority", True),
])
def test_synthetic_standing_source_rejects_scope_or_ceiling_changes(
        tmp_path, monkeypatch, field, value):
    payload = _payload()
    payload[field] = value
    ref = _source(tmp_path / f"SYNTHETIC-{field}.json", payload)
    monkeypatch.setattr(fc, "_CONTINUATION_WORKING_ALLOCATION_SHA256", ref.sha256)
    monkeypatch.setattr(fc, "validate_o32_total_ceiling_amendment_source",
        lambda *args, **kwargs: args[0])
    with pytest.raises(fc.FinancialError, match="financial_amendment_invalid"):
        fc.validate_continuation_working_allocation_source(ref, **_chain())
