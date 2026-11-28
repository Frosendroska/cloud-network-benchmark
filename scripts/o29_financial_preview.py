#!/usr/bin/env python3
"""Read-only O29 ledger exposure/funding preview; no authority or ledger writes."""
from __future__ import annotations

import argparse
import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from cloud_network_benchmark.financial_controls import amount, liability


EXPECTED_LEDGER_SHA256 = "855925002c4d2507a136df5c1ff9732e3501513c28b029211b4c015163274b3c"
EXPECTED_CLOSEOUT_SHA256 = "f4a2edfadf6fba9b20846b26bf99d7427147cbba1111848206f4ec33aabb0820"
EXPECTED_O29_RESERVATION_IDS = (
    "532df16ff48090ee1b542faf2f61afcb",
    "1f6933ca1b753a0f3ea379a73a912279",
)
EXPECTED_SOURCE_COMMIT = "27dee5e829e18d81585fcd6280f13ab21920ff5e"
EXPECTED_SOURCE_TREE = "d6f9ddbc0763c7a7fc3c79dd6ff679af50cce754"
EXPECTED_STAGE_ID = "acceptance-20261128T153451Z-8a8ba8d6"
EXPECTED_COUNTS = {
    "reservations": 151,
    "claims": 151,
    "campaign_claims": 151,
    "events": 376,
    "source_history": 247,
}
BUCKETS = ("primary", "replacements", "tax", "uncertainty", "optional")


def _read_pinned(path: Path, expected_sha256: str, label: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be an existing regular non-symlink file")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError(f"{label} bytes do not match the supplied immutable O29 pin")
    return raw


def _dict_decimals(values: Mapping[str, Any], *, label: str) -> dict[str, Decimal]:
    if not isinstance(values, Mapping):
        raise ValueError(f"{label} must be an object")
    if set(values) - set(BUCKETS):
        raise ValueError(f"{label} contains an unknown funding bucket")
    return {bucket: amount(values.get(bucket, "0")) for bucket in BUCKETS}


def _candidate_funding(record: Mapping[str, Any]) -> dict[str, Decimal]:
    envelopes = record.get("plan", {}).get("cost_envelopes")
    if not isinstance(envelopes, Mapping) or set(envelopes) != {"aws", "azure", "gcp"}:
        raise ValueError("O29 source row lacks the exact three-provider candidate envelopes")
    totals = dict.fromkeys(BUCKETS, Decimal(0))
    for envelope in envelopes.values():
        components = envelope.get("components") if isinstance(envelope, Mapping) else None
        if not isinstance(components, Mapping) or not components:
            raise ValueError("O29 provider envelope has no priced components")
        for component in components.values():
            if not isinstance(component, Mapping):
                raise ValueError("O29 provider component is malformed")
            bucket = component.get("funding_bucket")
            if bucket not in totals:
                raise ValueError("O29 provider component has an unknown funding bucket")
            totals[bucket] += amount(component.get("amount_usd"))
    return totals


def _gross(record: Mapping[str, Any], rate: Decimal) -> Decimal:
    financial = record["financial"]
    reserved = amount(record["reserved_cost_usd"])
    incurred = amount(record.get("incurred_usd", "0"))
    original_gross = amount(financial["gross_eur"])
    return max(
        original_gross,
        liability(max(reserved, incurred) * rate)
        + max(original_gross - liability(reserved * amount(financial["rate"])), Decimal(0)),
    )


def _counts_as_prior_gross(record: Mapping[str, Any]) -> bool:
    # Match financial_controls.check_shared_finances exactly: only this
    # reviewed terminal label is removed from prior gross exposure.
    return record.get("financial_terminal_state") != "cancelled_unused"


def calculate_preview(ledger: Mapping[str, Any], pair_ids: tuple[str, str]) -> dict[str, Any]:
    """Calculate the cancellation/reuse counterfactual without changing `ledger`.

    The exposure equations use the same production `amount` and `liability`
    functions and the same preserved-rate/high-water treatment as
    `check_shared_finances`. The ledger object is treated as immutable input.
    """
    if len(set(pair_ids)) != 2:
        raise ValueError("exactly two distinct O29 reservation IDs are required")
    reservations = ledger.get("reservations")
    if not isinstance(reservations, Mapping) or any(rid not in reservations for rid in pair_ids):
        raise ValueError("both selected O29 reservations must exist in the pinned ledger")
    selected = [reservations[rid] for rid in pair_ids]
    for rid, record in zip(pair_ids, selected):
        if (record.get("reservation_id") != rid or record.get("financial_terminal_state")
                or record.get("terminal_released") or amount(record.get("incurred_usd", "0")) != 0
                or amount(record.get("released_usd", "0")) != 0
                or any(amount(value) != 0 for value in record.get("released_by_bucket", {}).values())):
            raise ValueError("O29 rows must be original, unreleased zero-incurred reservations")
        if record.get("cleanup_open") is not False or record.get("lifecycle_terminal") is not True:
            raise ValueError("O29 rows are not terminal and cleanup-closed in the pinned ledger")

    remaining = _dict_decimals(ledger.get("funding_remaining", {}), label="funding_remaining")
    restoration = dict.fromkeys(BUCKETS, Decimal(0))
    candidate = dict.fromkeys(BUCKETS, Decimal(0))
    for record in selected:
        moves = _dict_decimals(record.get("funding_moves", {}), label="funding_moves")
        required = _candidate_funding(record)
        if moves != required:
            raise ValueError("O29 funding moves differ from their exact stored provider envelopes")
        restoration = {bucket: restoration[bucket] + moves[bucket] for bucket in BUCKETS}
        candidate = {bucket: candidate[bucket] + required[bucket] for bucket in BUCKETS}

    records = list(reservations.values())
    financials = [record["financial"] for record in records]
    rate = max(amount(financial["rate"]) for financial in financials)
    external_gross = max(amount(financial.get("external_gross_eur", "0")) for financial in financials)
    external_cash = max(amount(financial.get("external_cash_eur", "0")) for financial in financials)
    pair_set = set(pair_ids)
    live_before = [record for record in records if _counts_as_prior_gross(record)]
    live_after = [record for rid, record in reservations.items()
        if rid not in pair_set and _counts_as_prior_gross(record)]
    gross_before = sum((_gross(record, rate) for record in live_before), Decimal(0))
    gross_after = sum((_gross(record, rate) for record in live_after), Decimal(0))
    candidate_gross = sum((_gross(record, rate) for record in selected), Decimal(0))
    remaining_after = {bucket: remaining[bucket] + restoration[bucket] for bucket in BUCKETS}
    remaining_after_candidate = {bucket: max(remaining_after[bucket] - candidate[bucket], Decimal(0))
        for bucket in BUCKETS}
    future_before = liability(sum(remaining.values(), Decimal(0)) * rate)
    future_after = liability(sum(remaining_after.values(), Decimal(0)) * rate)
    future_after_candidate = liability(sum(remaining_after_candidate.values(), Decimal(0)) * rate)
    total_before = external_gross + gross_before + future_before
    total_after = external_gross + gross_after + future_after
    total_after_candidate = external_gross + gross_after + candidate_gross + future_after_candidate
    cash_before = external_cash + gross_before + future_before
    cash_after = external_cash + gross_after + future_after
    cash_after_candidate = external_cash + gross_after + candidate_gross + future_after_candidate

    other_consumed = dict.fromkeys(BUCKETS, Decimal(0))
    for rid, record in reservations.items():
        if rid in pair_set:
            continue
        moves = _dict_decimals(record.get("funding_moves", {}), label="historical funding_moves")
        released = _dict_decimals(record.get("released_by_bucket", {}), label="historical released_by_bucket")
        other_consumed = {bucket: other_consumed[bucket]
            + max(moves[bucket] - released[bucket], Decimal(0)) for bucket in BUCKETS}
    shortfall = {bucket: max(candidate[bucket] - remaining_after[bucket], Decimal(0))
        for bucket in BUCKETS}
    source_total = {bucket: other_consumed[bucket] + remaining_after[bucket] + shortfall[bucket]
        for bucket in BUCKETS}
    return {
        "status": "read_only_preview",
        "cancellation_and_reuse": "conditional_unapproved_counterfactual",
        "counterfactual_scope": "restore_original_pair_funding_then_reserve_identical_pair",
        "usd_fx_high_water_eur_per_usd": str(rate),
        "current_funding_remaining_usd": {b: str(remaining[b]) for b in BUCKETS},
        "exact_o29_restoration_usd": {b: str(restoration[b]) for b in BUCKETS},
        "funding_after_hypothetical_restoration_usd": {b: str(remaining_after[b]) for b in BUCKETS},
        "identical_candidate_requirement_usd": {b: str(candidate[b]) for b in BUCKETS},
        "candidate_shortfall_usd": {b: str(shortfall[b]) for b in BUCKETS},
        "minimum_reconciled_source_total_usd": {b: str(source_total[b]) for b in BUCKETS},
        "gross_commitment_before_eur": str(gross_before),
        "gross_commitment_after_hypothetical_cancel_eur": str(gross_after),
        "external_high_water_gross_eur": str(external_gross),
        "external_high_water_cash_eur": str(external_cash),
        "future_funding_before_eur": str(future_before),
        "future_funding_after_eur": str(future_after),
        "total_exposure_before_eur": str(total_before),
        "total_exposure_after_hypothetical_cancel_and_restoration_eur": str(total_after),
        "identical_candidate_gross_eur": str(candidate_gross),
        "future_funding_after_identical_candidate_eur": str(future_after_candidate),
        "total_exposure_after_hypothetical_cancel_then_identical_candidate_eur": str(total_after_candidate),
        "cash_exposure_before_eur": str(cash_before),
        "cash_exposure_after_hypothetical_cancel_and_restoration_eur": str(cash_after),
        "cash_exposure_after_hypothetical_cancel_then_identical_candidate_eur": str(cash_after_candidate),
        "net_exposure_change_after_hypothetical_cancel_eur": str(total_after - total_before),
        "net_exposure_change_after_identical_candidate_eur": str(total_after_candidate - total_before),
        "ceiling_eur": "700",
        "after_restoration_within_700_ceiling": total_after <= Decimal("700") and cash_after <= Decimal("700"),
        "after_identical_candidate_within_700_ceiling":
            total_after_candidate <= Decimal("700") and cash_after_candidate <= Decimal("700"),
        "authorization_or_mutation": False,
    }


def _assert_closeout_binding(closeout: Any, reservations: Mapping[str, Any]) -> None:
    if (not isinstance(closeout, Mapping)
            or closeout.get("stage_id") != EXPECTED_STAGE_ID
            or closeout.get("source_revision") != EXPECTED_SOURCE_COMMIT
            or closeout.get("source_tree") != EXPECTED_SOURCE_TREE):
        raise ValueError("pinned O29 closeout stage/source/tree identity mismatch")
    closeout_rows = closeout.get("reservation_rows")
    if not isinstance(closeout_rows, list) or len(closeout_rows) != 2:
        raise ValueError("pinned O29 closeout must contain exactly two reservation rows")
    closeout_by_id = {row.get("reservation_id"): row for row in closeout_rows
        if isinstance(row, Mapping)}
    if set(closeout_by_id) != set(EXPECTED_O29_RESERVATION_IDS):
        raise ValueError("pinned O29 closeout reservation pair mismatch")
    for rid in EXPECTED_O29_RESERVATION_IDS:
        closeout_row = closeout_by_id[rid]
        if (closeout_row.get("cleanup_open") is not False
                or closeout_row.get("lifecycle_terminal") is not True
                or closeout_row.get("provider_cleanup") != dict.fromkeys(("aws", "azure", "gcp"), True)):
            raise ValueError("pinned O29 closeout row is not fully cleanup-closed")
        record = reservations[rid]
        financial = record.get("financial", {})
        if (financial.get("stage_id") != EXPECTED_STAGE_ID
                or record.get("cleanup_open") is not False
                or record.get("lifecycle_terminal") is not True
                or record.get("provider_cleanup") != dict.fromkeys(("aws", "azure", "gcp"), True)):
            raise ValueError("closed979 ledger row differs from the pinned closeout")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--closeout", required=True, type=Path)
    args = parser.parse_args()
    try:
        closeout_bytes = _read_pinned(args.closeout, EXPECTED_CLOSEOUT_SHA256, "O29 closeout receipt")
        ledger_bytes = _read_pinned(args.ledger, EXPECTED_LEDGER_SHA256, "closed979 ledger snapshot")
        closeout = json.loads(closeout_bytes)
        ledger = json.loads(ledger_bytes)
        counts = {
            "reservations": len(ledger.get("reservations", {})),
            "claims": len(ledger.get("claims", {})),
            "campaign_claims": len(ledger.get("campaign_claims", {})),
            "events": len(ledger.get("events", {})),
            "source_history": len(ledger.get("source_history", [])),
        }
        if counts != EXPECTED_COUNTS or ledger.get("cleanup_open") or ledger.get("cleanup_blocked"):
            raise ValueError("closed979 snapshot counts or cleanup state differ from the pinned closeout")
        if any(rid not in ledger.get("reservations", {}) for rid in EXPECTED_O29_RESERVATION_IDS):
            raise ValueError("pinned closed979 ledger lacks one of the exact O29 reservation IDs")
        _assert_closeout_binding(closeout, ledger["reservations"])
        report = calculate_preview(ledger, EXPECTED_O29_RESERVATION_IDS)
        report.update({"reservation_ids": list(EXPECTED_O29_RESERVATION_IDS), "ledger_sha256": EXPECTED_LEDGER_SHA256,
            "closeout_sha256": EXPECTED_CLOSEOUT_SHA256, "ledger_counts": counts})
        print(json.dumps(report, sort_keys=True, separators=(",", ":")))
        return 0
    except (OSError, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "invalid", "error": str(exc),
            "authorization_or_mutation": False}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
