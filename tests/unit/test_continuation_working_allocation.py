"""Synthetic standing-allocation authority tests; never human approval."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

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


def test_standing_allocation_production_pin_is_unset_and_fails_closed(tmp_path):
    assert fc._CONTINUATION_WORKING_ALLOCATION_SHA256 is None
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
