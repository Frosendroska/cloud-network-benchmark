"""Read-only project accounting readback for reported charges and stage inputs.

This report keeps account-level observations and planning inputs beside, but
outside, the authoritative admission ledger. It never imports those amounts
into reservations or assigns them to individual runs.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CURRENCIES = {"USD", "EUR"}


def _money(value: Any, name: str) -> Decimal:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a decimal string")
    try:
        amount = Decimal(value)
    except Exception as exc:
        raise ValueError(f"{name} must be a finite nonnegative decimal string") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{name} must be a finite nonnegative decimal string")
    return amount


def _private_json(path: Path) -> tuple[dict[str, Any], str]:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("accounting input must be a regular non-symlink file")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > 1_048_576:
        raise ValueError("accounting input must be private, regular, and at most 1 MiB")
    raw = path.read_bytes()
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("accounting input has duplicate JSON keys")
            result[key] = value
        return result
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("accounting input must be a JSON object")
    return value, hashlib.sha256(raw).hexdigest()


def _required_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonblank text")
    return value


def _verify_source(path_text: Any, expected_sha256: Any, name: str) -> str:
    path = Path(_required_text(path_text, f"{name}.source_path"))
    if (not path.is_absolute() or path.is_symlink()
            or any(parent.is_symlink() for parent in path.parents)
            or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024):
        raise ValueError(f"{name} source file is unavailable or unsafe")
    if not isinstance(expected_sha256, str) or not _SHA256.fullmatch(expected_sha256):
        raise ValueError(f"{name}.source_sha256 must be lowercase SHA-256")
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha256:
        raise ValueError(f"{name} source file hash does not match")
    return str(path)


def load_reported_observation(path: Path, *, expected_scope_id: str) -> dict[str, Any]:
    value, digest = _private_json(path)
    required = {"schema_version", "record_id", "scope_id", "as_of", "currency",
        "amount_type", "evidence_kind", "reported_by", "source_reference",
        "source_path", "source_sha256", "billing_period", "run_attribution", "provider_amounts", "total"}
    if set(value) != required or value.get("schema_version") != 1:
        raise ValueError("reported observation schema is invalid")
    if value["scope_id"] != expected_scope_id:
        raise ValueError("reported observation scope does not match requested project scope")
    try:
        date.fromisoformat(value["as_of"])
    except (TypeError, ValueError):
        raise ValueError("reported observation as_of must be an ISO calendar date")
    if value["currency"] not in _CURRENCIES or value["amount_type"] != "reported_actual":
        raise ValueError("reported observation currency or amount type is unsupported")
    if value["evidence_kind"] != "user_reported_console_summary":
        raise ValueError("reported observation evidence kind is unsupported")
    for key in ("record_id", "reported_by", "source_reference", "billing_period"):
        _required_text(value[key], key)
    _verify_source(value["source_path"], value["source_sha256"], "reported observation")
    if value["run_attribution"] is not None:
        raise ValueError("account-level observation must not claim per-run attribution")
    providers = value["provider_amounts"]
    if not isinstance(providers, dict) or set(providers) != {"aws", "azure", "gcp"}:
        raise ValueError("reported observation provider amounts are invalid")
    total = sum((_money(amount, f"provider_amounts.{provider}")
        for provider, amount in providers.items()), Decimal(0))
    if total != _money(value["total"], "total"):
        raise ValueError("reported observation total does not equal exact provider sum")
    return {"record": value, "record_sha256": digest}


def load_forecasts(path: Path, *, expected_scope_id: str) -> dict[str, Any]:
    value, digest = _private_json(path)
    if set(value) != {"schema_version", "scope_id", "dataset_reference", "rows"} or value.get("schema_version") != 1:
        raise ValueError("forecast input schema is invalid")
    if value["scope_id"] != expected_scope_id:
        raise ValueError("forecast scope does not match requested project scope")
    _required_text(value["dataset_reference"], "dataset_reference")
    rows = value["rows"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("forecast rows must be a nonempty list")
    seen = set()
    validated = []
    for row in rows:
        fields = {"row_id", "stage", "category", "currency", "amount", "as_of",
            "source_reference", "source_path", "source_sha256", "dataset_reference", "components", "notes"}
        if not isinstance(row, dict) or set(row) != fields:
            raise ValueError("forecast row schema is invalid")
        for key in ("row_id", "stage", "category", "source_reference", "dataset_reference", "notes"):
            _required_text(row[key], key)
        _verify_source(row["source_path"], row["source_sha256"], f"forecast row {row['row_id']}")
        if row["row_id"] in seen:
            raise ValueError("forecast row IDs must be unique")
        seen.add(row["row_id"])
        if row["category"] not in {"planned_stage_estimate", "admission_envelope", "proposed_admission_cap"}:
            raise ValueError("forecast row category is unsupported")
        if row["currency"] not in _CURRENCIES:
            raise ValueError("forecast row currency is unsupported")
        try:
            date.fromisoformat(row["as_of"])
        except (TypeError, ValueError):
            raise ValueError("forecast row as_of must be an ISO calendar date")
        amount = _money(row["amount"], "forecast amount")
        components = row["components"]
        if not isinstance(components, dict):
            raise ValueError("forecast components must be an object")
        if components:
            component_total = sum((_money(v, f"components.{k}") for k, v in components.items()), Decimal(0))
            if component_total != amount:
                raise ValueError("forecast components do not equal row amount")
        validated.append(row)
    return {"scope_id": value["scope_id"], "dataset_reference": value["dataset_reference"],
        "rows": validated, "record_sha256": digest}


def ledger_accounting_view(state: Mapping[str, Any]) -> dict[str, Any]:
    """Project the existing F11 liability formula without mutating ledger state."""
    reservations = state["reservations"]
    unallocated = sum((_money(amount, f"funding_remaining.{bucket}")
        for bucket, amount in state["funding_remaining"].items()), Decimal(0))
    incurred = Decimal(0)
    active_unspent = Decimal(0)
    unknown_final = 0
    for reservation_id, reservation in reservations.items():
        charges = _money(reservation.get("incurred_usd", "0"), f"{reservation_id}.incurred_usd")
        ceiling = _money(reservation["reserved_cost_usd"], f"{reservation_id}.reserved_cost_usd")
        released = _money(reservation.get("released_usd", "0"), f"{reservation_id}.released_usd")
        incurred += charges
        active_unspent += max(ceiling - charges - released, Decimal(0))
        bills = reservation.get("provider_billing", {})
        if any(not bill.get("final", False) for bill in bills.values()):
            unknown_final += 1
    return {"scope_id": state["scope_id"], "revision": state["revision"],
        "incurred_usd": str(incurred), "active_unspent_ceiling_usd": str(active_unspent),
        "unallocated_funding_usd": str(unallocated),
        "working_commitment_usd": str(incurred + active_unspent + unallocated),
        "reservations": len(reservations), "unresolved_billing_reservations": unknown_final,
        "cleanup_open_reservations": len(state["cleanup_open"]),
        "budget_blocked_reservations": len(state.get("budget_blocked", []))}


def build_accounting_report(state: Mapping[str, Any], observation_path: Path,
                            forecasts_path: Path, *, expected_scope_id: str) -> dict[str, Any]:
    observed = load_reported_observation(observation_path, expected_scope_id=expected_scope_id)
    forecasts = load_forecasts(forecasts_path, expected_scope_id=expected_scope_id)
    return {"schema_version": 1, "status": "read_only", "project_scope_id": expected_scope_id,
        "reported_charges": observed, "stage_forecasts": forecasts,
        "admission_ledger": ledger_accounting_view(state),
        "accounting_rules": {"reported_charges_added_to_ledger": False,
            "per_run_attribution": "unavailable", "cross_currency_conversion": "not_performed",
            "forecast_and_cap_rows_are_not_actual_charges": True}}


def render_accounting_report(report: Mapping[str, Any]) -> dict[str, Any]:
    """Return stable JSON-ready data consumed by the supported CLI readback."""
    observed = report["reported_charges"]["record"]
    return {
        "status": report["status"], "project_scope_id": report["project_scope_id"],
        "reported_charges": {"amount_type": observed["amount_type"], "as_of": observed["as_of"],
            "currency": observed["currency"], "provider_amounts": observed["provider_amounts"],
            "total": observed["total"], "billing_period": observed["billing_period"],
            "run_attribution": "unavailable", "source_reference": observed["source_reference"],
            "source_sha256": observed["source_sha256"], "record_sha256": report["reported_charges"]["record_sha256"]},
        "stage_forecasts": [{key: row[key] for key in ("row_id", "stage", "category", "currency", "amount",
            "as_of", "source_reference", "source_path", "source_sha256", "dataset_reference", "components", "notes")} for row in report["stage_forecasts"]["rows"]],
        "admission_ledger": report["admission_ledger"],
        "accounting_rules": report["accounting_rules"],
    }
