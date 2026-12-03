import copy
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cloud_network_benchmark.week_plan_authority import (
    FINANCIAL_FRESHNESS_POLICY,
    MAX_FINANCIAL_SOURCE_AGE_SECONDS,
    validate_financial_freshness_receipt,
)


NOW = datetime(2026, 11, 10, tzinfo=timezone.utc)


def _write(path: Path, value) -> dict:
    path.write_text(json.dumps(value, sort_keys=True) + "\n")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _receipt_fixture(tmp_path):
    from tests.financial_helpers import synthetic_finances
    from cloud_network_benchmark.financial_controls import frozen_shared_history_payload
    from cloud_network_benchmark.week_plan_authority import _amount_usd_pointers, _ledger_source_identity

    (tmp_path / "finance").mkdir(parents=True)
    book, plans, card, card_path = synthetic_finances(tmp_path / "finance", count=1, paid=True)
    # This fixture exercises WEEK's short-study financial-binding contract.
    from cloud_network_benchmark.financial_controls import financial_binding
    plans = [(request.model_copy(update={"mode": "short_study"}), plan)
        for request, plan in plans]
    card["entries"] = [financial_binding(plan, request) for request, plan in plans]
    end = NOW + timedelta(days=2, seconds=1200)
    card["valid_until"] = (NOW + timedelta(days=10)).isoformat()
    for name in ("price", "fx", "external_liabilities"):
        card[name]["valid_until"] = (NOW + timedelta(days=10)).isoformat()
    base_snapshot_path = tmp_path / "frozen-shared-history.json"
    base_snapshot_ref = _write(base_snapshot_path, frozen_shared_history_payload(book.inspect()))
    card["shared_history_snapshot"] = base_snapshot_ref
    original_fx_path = Path(card["fx"]["path"])
    original_fx = json.loads(original_fx_path.read_text())
    original_fx.update(checked_at=card["fx"]["checked_at"], valid_until=card["fx"]["valid_until"])
    original_fx_path.write_text(json.dumps(original_fx, sort_keys=True) + "\n")
    card["fx"]["sha256"] = hashlib.sha256(original_fx_path.read_bytes()).hexdigest()
    card_ref = _write(card_path, card)
    receipt_directory = tmp_path / "state" / "week" / "financial-receipts"
    sources_directory = receipt_directory / "sources" / "M-S01"
    sources_directory.mkdir(parents=True)
    cost_payload_path = Path(card["price"]["path"])
    cost_payload = json.loads(cost_payload_path.read_text())
    price_url = card["price"]["official_urls"][0]
    price_source_document = {"effectiveDate": "2020-04-03T00:00:00Z", "currency": "USD",
        "rates": {}, "units": {}}
    mappings = []
    derivations = []
    pointers = sorted(_amount_usd_pointers(cost_payload))
    def pointer_value(value, pointer):
        current = value
        for token in pointer[1:].split("/"):
            token = token.replace("~1", "/").replace("~0", "~")
            current = current[int(token)] if isinstance(current, list) else current[token]
        return current
    for index, pointer in enumerate(pointers):
        amount = pointer_value(cost_payload, pointer)
        component = pointer.split("/")[-2]
        if component in {"tax", "uncertainty"}:
            basis = pointer.rsplit("/", 2)[0] + "/compute/amount_usd"
            if basis == pointer:
                raise AssertionError("synthetic local derivation cannot use itself as a basis")
            ratio = str(__import__("decimal").Decimal(str(amount)) /
                __import__("decimal").Decimal(str(pointer_value(cost_payload, basis))))
            derivations.append({"cost_pointer": pointer, "basis_cost_pointers": [basis],
                "multiplier": ratio, "rounding": "ceil-0.0001"})
            continue
        rate_key = str(index)
        price_source_document["rates"][rate_key] = str(amount)
        price_source_document["units"][rate_key] = "USD/workflow-component"
        mappings.append({"cost_pointer": pointer, "source_pointer": f"/rates/{rate_key}",
            "source_currency": "USD", "source_currency_pointer": "/currency",
            "source_unit": "USD/workflow-component", "source_unit_pointer": f"/units/{rate_key}",
            "quantity": "1", "quantity_unit": "workflow-component",
            "quantity_conversion": "1", "rounding": "exact"})
    price_source = {"source_url": price_url, "date_pointer": "/effectiveDate", "mappings": mappings}
    fx_source = {"source_url": card["fx"]["official_urls"][0],
        "date_pointer": "/date", "rate_pointer": "/rate",
        "base_currency_pointer": "/base", "quote_currency_pointer": "/quote",
        "quote_direction": "EUR_PER_USD", "max_asof_age_seconds": 5 * 86_400}
    policy = {"policy_id": FINANCIAL_FRESHNESS_POLICY,
        "max_age_seconds": MAX_FINANCIAL_SOURCE_AGE_SECONDS,
        "quote_change_policy": "same-price-values-conservative-fx-v1",
        "receipt_directory": str(receipt_directory), "price_sources": [price_source],
        "price_derivations": derivations, "included_components": [], "fx_source": fx_source}
    runtime_path = tmp_path / "runtime.json"
    runtime_ref = _write(runtime_path, {"ledger": {"path": str(book.path), "scope_id": card["ledger_scope_id"]}})
    campaign_entry = {"entry_id": "M-S01", "launch_at": (NOW + timedelta(days=2)).isoformat(),
        "workflow_lifetime_cap_seconds": 1200, "providers": {
        "aws": {"identity": "123456789012"}, "azure": {"identity": "sub-synthetic"},
        "gcp": {"identity": "project-synthetic"}},
        "artifacts": {"runtime_config_path": runtime_ref}}
    decision_path = tmp_path / "decision.json"
    decision = {"decision": "approved", "authority_id": "synthetic-authority",
        "stage_id": "WEEK-SYNTHETIC", "draft_sha256": "c" * 64,
        "approved_project_ceiling_eur": int(card["caps"]["project_eur"]),
        "workflow_lifetime_cap_seconds": 1200,
        "financial_freshness_policy": policy,
        "validity_utc": {"not_before_utc": (NOW - timedelta(days=1)).isoformat(),
            "not_after_utc": (NOW + timedelta(days=10)).isoformat()}}
    decision_path.write_text(json.dumps(decision, sort_keys=True) + "\n")
    authority_path = tmp_path / "authority.json"
    authority = {"schema_version": 2, "authority_type": "paired-week-full-campaign-v2",
        "approval_status": "approved", "authority_id": "synthetic-authority", "stage_id": "WEEK-SYNTHETIC",
        "draft_sha256": "c" * 64, "campaign_scope_sha256": "b" * 64,
        "financial_source_sha256": card_ref["sha256"],
        "cost_input_sha256": card["price"]["sha256"],
        "approved_project_ceiling_eur": int(card["caps"]["project_eur"]),
        "workflow_lifetime_cap_seconds": 1200,
        "financial_freshness_policy": policy,
        "validity_utc": {"not_before_utc": (NOW - timedelta(days=1)).isoformat(),
            "not_after_utc": (NOW + timedelta(days=10)).isoformat()},
        "decision_source_path": str(decision_path),
        "decision_source_sha256": hashlib.sha256(decision_path.read_bytes()).hexdigest(),
        "campaign_entries": [campaign_entry]}
    authority_path.write_text(json.dumps(authority, sort_keys=True) + "\n")
    authority_source_sha = hashlib.sha256(authority_path.read_bytes()).hexdigest()
    authority_ref = {"path": str(authority_path),
        "sha256": authority_source_sha,
        "stage_id": "WEEK-SYNTHETIC", "entry_id": "M-S01", "campaign_scope_sha256": "b" * 64,
        "draft_sha256": "c" * 64, "financial_source_path": card_ref["path"],
        "financial_source_sha256": card_ref["sha256"], "cost_input_sha256": card["price"]["sha256"],
        "approved_project_ceiling_eur": int(card["caps"]["project_eur"]),
        "workflow_lifetime_cap_seconds": 1200,
        "financial_freshness_policy": policy, "financial_end_utc": end.isoformat(),
        "ledger_source_identity": _ledger_source_identity(str(book.path), card["ledger_scope_id"])}
    original_cost_path = Path(card["price"]["path"])
    fresh_cost = json.loads(original_cost_path.read_text())
    fresh_cost["prices_checked_on"] = (NOW + timedelta(days=1)).date().isoformat()
    from cloud_network_benchmark.week_financial_freshness import _set_price_date_metadata
    _set_price_date_metadata(fresh_cost, fresh_cost["prices_checked_on"])
    observation_valid_until = NOW + timedelta(days=2, minutes=30)
    fresh_cost_ref = _write(tmp_path / "fresh-cost-inputs.json", fresh_cost)
    price = {**fresh_cost_ref, "official_urls": card["price"]["official_urls"],
        "checked_at": (NOW + timedelta(days=1, minutes=30)).isoformat(),
        "valid_until": observation_valid_until.isoformat()}
    old_fx_path = Path(card["fx"]["path"])
    fresh_fx = json.loads(old_fx_path.read_text())
    fresh_fx.update(checked_at=(NOW + timedelta(days=1, minutes=30)).isoformat(),
        valid_until=observation_valid_until.isoformat())
    fresh_fx_ref = _write(tmp_path / "fresh-fx.json", fresh_fx)
    fx = {**fresh_fx_ref, "official_urls": card["fx"]["official_urls"],
        "checked_at": fresh_fx["checked_at"], "valid_until": fresh_fx["valid_until"],
        "currency": card["fx"]["currency"], "budget_currency": card["fx"]["budget_currency"],
        "conservative_eur_per_unit": card["fx"]["conservative_eur_per_unit"]}
    external = card["external_liabilities"]
    price_response = _write(sources_directory / "price-0.response", price_source_document)
    fx_response_payload = {"date": (NOW + timedelta(days=1)).date().isoformat(),
        "rate": card["fx"]["conservative_eur_per_unit"], "base": "USD", "quote": "EUR"}
    fx_response = _write(sources_directory / "fx.response", fx_response_payload)
    ledger_state = book.inspect()
    ledger_response = _write(sources_directory / "shared-ledger.state", ledger_state)
    observed_at = (NOW + timedelta(days=1, minutes=30)).isoformat()
    receipt = {"schema_version": 2, "receipt_type": "week-financial-freshness-v2",
        "authority_sha256": authority_ref["sha256"], "stage_id": authority_ref["stage_id"],
        "campaign_scope_sha256": authority_ref["campaign_scope_sha256"],
        "draft_sha256": authority_ref["draft_sha256"], "entry_id": authority_ref["entry_id"],
        "financial_source_sha256": authority_ref["financial_source_sha256"],
        "cost_input_sha256": authority_ref["cost_input_sha256"],
        "campaign_entry_scope_sha256": hashlib.sha256(json.dumps(campaign_entry,
            sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "provider_identities": {"aws": "123456789012", "azure": "sub-synthetic",
            "gcp": "project-synthetic"}, "price": price, "fx": fx,
        "external_liabilities": external, "fx_card_fee_rate": card["fx_card_fee_rate"],
        "fixed_fees_eur": card["fixed_fees_eur"],
        "observations": {
            "price": {"sources": [{"source_url": price_url,
                "response_path": price_response["path"], "response_sha256": price_response["sha256"],
                "observed_at": observed_at,
                "date_basis": {"field": "/effectiveDate", "value": price_source_document["effectiveDate"]}}]},
            "fx": {"source_url": fx_source["source_url"], "response_path": fx_response["path"],
                "response_sha256": fx_response["sha256"], "observed_at": observed_at,
                "date_basis": {"field": "/date", "value": fx_response_payload["date"]},
                "rate_basis": {"field": "/rate", "value": str(fx_response_payload["rate"])}},
            "external_liabilities": {"source_url": None, "response_path": ledger_response["path"],
                "response_sha256": ledger_response["sha256"], "observed_at": observed_at,
                "date_basis": {"field": "/revision", "value": str(ledger_state["revision"])}}},
        "shared_history_snapshot": {"path": ledger_response["path"], "sha256": ledger_response["sha256"],
            "scope_id": card["ledger_scope_id"], "source_identity": authority_ref["ledger_source_identity"],
            "resolved": True, "unresolved_count": 0, "ownership_unknown_count": 0,
            "unresolved_finance_count": 0, "observed_at": observed_at,
            "base_snapshot_sha256": base_snapshot_ref["sha256"]}}
    receipt_path = receipt_directory / "M-S01.json"
    receipt_ref = _write(receipt_path, receipt)
    authority_ref.update(financial_freshness_receipt_path=receipt_ref["path"],
        financial_freshness_receipt_sha256=receipt_ref["sha256"])
    from dataclasses import replace
    plans = [(request, replace(plan, prerequisites={**plan.prerequisites,
        "paid_authorization": {"evidence_id": "SYNTHETIC", "source_path": str(card_path),
            "source_sha256": card_ref["sha256"]}})) for request, plan in plans]
    return authority_ref, receipt_ref, receipt_path, receipt, NOW + timedelta(days=2), end, book, plans


def test_legacy_v2_week_receipt_cannot_satisfy_v3_policy(tmp_path):
    authority, receipt_ref, path, _receipt, now, end, book, plans = _receipt_fixture(tmp_path)
    assert now - NOW > timedelta(hours=24)
    with pytest.raises(ValueError, match="does not permit financial freshness v3|differs from the frozen campaign entry"):
        validate_financial_freshness_receipt(receipt_path=path,
            receipt_sha256=receipt_ref["sha256"], authority_ref=authority,
            entry_id="M-S01", now=now, end=end)


def test_week_generated_financial_admission_rejects_unverified_price_origin(tmp_path):
    """The paid-admission consumer rejects an origin absent from the approved source map."""
    from dataclasses import replace
    from cloud_network_benchmark.financial_controls import FinancialError, validate_paid_financial_plan

    authority, _ref, path, receipt, now, end, _book, plans = _receipt_fixture(tmp_path)
    receipt["price"]["official_urls"] = ["https://untrusted.invalid/copied-price"]
    ref = _write(path, receipt)
    authority.update(financial_freshness_receipt_path=ref["path"],
        financial_freshness_receipt_sha256=ref["sha256"])
    request, plan = plans[0]
    plan = replace(plan, prerequisites={**plan.prerequisites,
        "week_plan_authority": authority,
        "week_financial_freshness_receipt": {**ref, "entry_id": "M-S01"}})
    with pytest.raises(FinancialError, match="financial_week_freshness_invalid"):
        validate_paid_financial_plan(plan, request,
            scope_id="SYNTHETIC-OFFLINE", now=now)
    assert receipt["price"]["official_urls"] == ["https://untrusted.invalid/copied-price"]


def test_legacy_v2_receipt_cannot_authorize_typed_1000_project_ceiling(tmp_path):
    """The v3 policy upgrade prevents an older synthesized receipt bypass."""
    from dataclasses import replace
    from cloud_network_benchmark.financial_controls import FinancialError, validate_paid_financial_plan

    authority_ref, _receipt_ref, receipt_path, receipt, now, _end, _book, plans = _receipt_fixture(tmp_path)
    request, plan = plans[0]
    request = request.model_copy(update={"mode": "short_study"})
    card_path = Path(plan.prerequisites["paid_authorization"]["source_path"])
    card = json.loads(card_path.read_text())
    card["caps"].update(project_eur="1000", working_eur="940", protected_eur="60",
        personal_cash_eur="1000")
    card["entries"][0]["mode"] = "short_study"
    card_ref = _write(card_path, card)
    authority_path = Path(authority_ref["path"])
    authority_doc = json.loads(authority_path.read_text())
    authority_doc["financial_source_sha256"] = card_ref["sha256"]
    authority_doc["approved_project_ceiling_eur"] = 1000
    decision_path = Path(authority_doc["decision_source_path"])
    decision = json.loads(decision_path.read_text())
    decision["approved_project_ceiling_eur"] = 1000
    decision_ref = _write(decision_path, decision)
    authority_doc["decision_source_sha256"] = decision_ref["sha256"]
    authority_hash = _write(authority_path, authority_doc)["sha256"]
    receipt["financial_source_sha256"] = card_ref["sha256"]
    receipt["authority_sha256"] = authority_hash
    receipt_ref = _write(receipt_path, receipt)
    authority_ref.update(sha256=authority_hash, financial_source_sha256=card_ref["sha256"],
        approved_project_ceiling_eur=1000,
        financial_freshness_receipt_path=receipt_ref["path"],
        financial_freshness_receipt_sha256=receipt_ref["sha256"])
    plan = replace(plan, prerequisites={**plan.prerequisites,
        "paid_authorization": {"evidence_id": "SYNTHETIC", "source_path": str(card_path),
            "source_sha256": card_ref["sha256"]},
        "week_plan_authority": authority_ref,
        "week_financial_freshness_receipt": {**receipt_ref, "entry_id": "M-S01"}})
    with pytest.raises(FinancialError, match="financial_week_freshness_invalid"):
        validate_paid_financial_plan(plan, request, scope_id="SYNTHETIC-OFFLINE", now=now)


@pytest.mark.parametrize("mutation", [
    "stale", "changed_account", "changed_sku", "changed_region", "changed_quantity",
    "changed_fees", "changed_fixed_fees", "unknown_component", "over_cap_cost",
    "changed_fx", "mismatched_fx_timestamp", "changed_liability", "wrong_entry",
])
def test_week_freshness_receipt_rejects_stale_or_changed_financial_scope(tmp_path, mutation):
    authority, _ref, path, receipt, now, end, _book, _plans = _receipt_fixture(tmp_path)
    changed = copy.deepcopy(receipt)
    if mutation == "stale":
        changed["price"]["checked_at"] = (now - timedelta(hours=25)).isoformat()
        changed["price"]["valid_until"] = (now + timedelta(days=1)).isoformat()
    elif mutation == "changed_account":
        changed["provider_identities"]["aws"] = "999999999999"
    elif mutation in {"changed_sku", "changed_region", "changed_quantity", "unknown_component", "over_cap_cost"}:
        source_path = Path(changed["price"]["path"])
        source = json.loads(source_path.read_text())
        if mutation == "changed_sku":
            source["provider_run_envelope_templates"][next(iter(source["provider_run_envelope_templates"]))]["aws"]["envelope_id"] = "foreign-sku"
        elif mutation == "changed_region":
            source["provider_run_envelope_templates"][next(iter(source["provider_run_envelope_templates"]))]["aws"]["regions"] = ["foreign-region"]
        elif mutation == "changed_quantity":
            source["provider_run_envelope_templates"][next(iter(source["provider_run_envelope_templates"]))]["aws"]["components"]["compute"]["quantity"] = "999999"
        elif mutation == "unknown_component":
            del source["provider_run_envelope_templates"][next(iter(source["provider_run_envelope_templates"]))]["aws"]["components"]["tax"]
        else:
            source["provider_run_envelope_templates"][next(iter(source["provider_run_envelope_templates"]))]["aws"]["components"]["compute"]["amount_usd"] = "999999"
        updated_ref = _write(source_path, source)
        changed["price"].update(path=updated_ref["path"], sha256=updated_ref["sha256"])
    elif mutation == "changed_fees":
        changed["fx_card_fee_rate"] = "0.2"
    elif mutation == "changed_fixed_fees":
        changed["fixed_fees_eur"] = "1.00"
    elif mutation == "changed_fx":
        changed["fx"]["conservative_eur_per_unit"] = "2.0"
    elif mutation == "mismatched_fx_timestamp":
        changed["fx"]["checked_at"] = (now - timedelta(hours=1)).isoformat()
    elif mutation == "changed_liability":
        source_path = Path(changed["external_liabilities"]["path"])
        source = json.loads(source_path.read_text())
        source["gross_eur"] = "500"
        updated_ref = _write(source_path, source)
        changed["external_liabilities"].update(path=updated_ref["path"], sha256=updated_ref["sha256"])
    else:
        changed["entry_id"] = "M-S99"
    ref = _write(path, changed)
    with pytest.raises(ValueError):
        validate_financial_freshness_receipt(receipt_path=path,
            receipt_sha256=ref["sha256"], authority_ref=authority,
            entry_id="M-S01", now=now, end=end)


def test_week_freshness_receipt_requires_explicit_authority_policy(tmp_path):
    authority, receipt_ref, path, _receipt, now, end, _book, _plans = _receipt_fixture(tmp_path)
    authority["financial_freshness_policy"] = None
    with pytest.raises(ValueError, match="does not permit"):
        validate_financial_freshness_receipt(receipt_path=path,
            receipt_sha256=receipt_ref["sha256"], authority_ref=authority,
            entry_id="M-S01", now=now, end=end)


def test_paid_claim_without_explicit_week_receipt_keeps_24h_default(tmp_path):
    _authority, _receipt_ref, _path, _receipt, now, _end, _book, plans = _receipt_fixture(tmp_path)
    from cloud_network_benchmark.financial_controls import FinancialError, validate_paid_financial_plan

    request, plan = plans[0]
    with pytest.raises(FinancialError, match="financial_quote_stale"):
        validate_paid_financial_plan(plan, request, scope_id="SYNTHETIC-OFFLINE", now=now)


def test_non_week_plan_cannot_use_proposed_larger_week_lifetime(tmp_path):
    """The WEEK marker is a proposal until the exact full-campaign authority is present."""
    from cloud_network_benchmark.financial_controls import FinancialError, validate_paid_financial_plan

    _authority, _receipt_ref, _receipt_path, _receipt, now, _end, book, plans = _receipt_fixture(tmp_path)
    request, plan = plans[0]
    proposed = request.model_copy(update={"lifetime_cap_seconds": 1500,
        "week_workflow_lifetime_cap_seconds": 1500})
    with pytest.raises(FinancialError, match="financial_week_authority_required"):
        validate_paid_financial_plan(plan, proposed, scope_id="SYNTHETIC-OFFLINE", now=now)
    assert book.inspect()["reservations"] == {}


def test_legacy_v2_receipt_cannot_reach_campaign_lifecycle_argv(tmp_path):
    authority_ref, receipt_ref, receipt, _receipt_payload, now, end, _book, _plans = _receipt_fixture(tmp_path)
    entry_id = authority_ref["entry_id"]
    with pytest.raises(ValueError, match="does not permit financial freshness v3|differs from the frozen campaign entry"):
        validate_financial_freshness_receipt(receipt_path=receipt,
            receipt_sha256=receipt_ref["sha256"], authority_ref=authority_ref,
            entry_id=entry_id, now=now, end=end)
    # Actual v3 lifecycle argv propagation is exercised in the joined campaign
    # integration; this legacy fixture intentionally cannot reach it.


def test_week_cleanup_horizon_uses_next_distinct_launch_and_final_approved_upper():
    from cloud_network_benchmark.week_plan_authority import entry_cleanup_horizon

    launches = ["2026-12-01T00:00:00Z", "2026-12-01T06:10:00Z",
        "2026-12-01T12:05:00Z", "2026-12-01T18:20:00Z"]
    authority = {"validity_utc": {"not_after_utc": "2026-12-02T00:00:00Z"},
        "campaign_entries": [{"entry_id": f"M-S{index}", "launch_at": launch,
            "workflow_lifetime_cap_seconds": 1200} for index, launch in enumerate(launches)]}
    assert entry_cleanup_horizon(authority, "M-S0") == datetime.fromisoformat(launches[1].replace("Z", "+00:00"))
    assert entry_cleanup_horizon(authority, "M-S2") == datetime.fromisoformat(launches[3].replace("Z", "+00:00"))
    assert entry_cleanup_horizon(authority, "M-S3") == datetime.fromisoformat("2026-12-02T00:00:00+00:00")


def test_week_actual_f11_expiry_accepts_small_latency_and_rejects_slot_overrun(tmp_path):
    from types import SimpleNamespace
    from cloud_network_benchmark.lifecycle_runtime import _bind_actual_week_reservation_expiry

    authority_path = tmp_path / "authority.json"
    authority = {"validity_utc": {"not_after_utc": "2026-12-01T12:00:00Z"},
        "campaign_entries": [{"entry_id": "M-S1", "launch_at": "2026-12-01T10:00:00Z",
            "workflow_lifetime_cap_seconds": 1200},
            {"entry_id": "M-S2", "launch_at": "2026-12-01T10:30:00Z",
             "workflow_lifetime_cap_seconds": 1200}]}
    raw = json.dumps(authority, sort_keys=True).encode()
    authority_path.write_bytes(raw)
    runtime = {"week_plan_authority": {"path": str(authority_path),
        "sha256": hashlib.sha256(raw).hexdigest(), "entry_id": "M-S1",
        "workflow_lifetime_cap_seconds": 1200}}
    start = datetime.fromisoformat("2026-12-01T10:02:00+00:00")
    end = start + timedelta(seconds=1200)
    reservation = SimpleNamespace(cap_started_at=SimpleNamespace(value=start),
        expires_at=SimpleNamespace(value=end))
    _bind_actual_week_reservation_expiry(runtime, reservation)
    assert runtime["week_plan_authority"]["financial_end_utc"] == end.isoformat()
    late_start = datetime.fromisoformat("2026-12-01T10:20:00+00:00")
    late = SimpleNamespace(cap_started_at=SimpleNamespace(value=late_start),
        expires_at=SimpleNamespace(value=late_start + timedelta(seconds=1200)))
    with pytest.raises(ValueError, match="slot cleanup horizon"):
        _bind_actual_week_reservation_expiry(runtime, late)
