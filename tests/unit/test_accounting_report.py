import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from cloud_network_benchmark.admission import BudgetLedger, load_cost_inputs, main
from cloud_network_benchmark.accounting_report import build_accounting_report, render_accounting_report


ROOT = Path(__file__).parents[2]


def write_private(path: Path, value: dict) -> Path:
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    path.chmod(0o600)
    return path


def report_inputs(tmp_path: Path):
    price_source = tmp_path / "price-source.json"
    price_source.write_text('{"fixture":"price"}', encoding="utf-8")
    budget_source = tmp_path / "budget-rules.md"
    budget_source.write_text("synthetic budget source", encoding="utf-8")
    price_hash = hashlib.sha256(price_source.read_bytes()).hexdigest()
    budget_hash = hashlib.sha256(budget_source.read_bytes()).hexdigest()
    observation = {
        "schema_version": 1, "record_id": "reported-test", "scope_id": "thesis-test",
        "as_of": "2026-11-28", "currency": "USD", "amount_type": "reported_actual",
        "evidence_kind": "user_reported_console_summary", "reported_by": "Katya",
        "source_reference": "private test source", "source_path": str(budget_source), "source_sha256": budget_hash,
        "billing_period": "unspecified", "run_attribution": None,
        "provider_amounts": {"aws": "0.10", "azure": "0.20", "gcp": "0.30"}, "total": "0.60"}
    dataset = "https://example.invalid/dataset"
    rows = [
        {"row_id": "day", "stage": "DAY", "category": "planned_stage_estimate", "currency": "USD",
            "amount": "10.00", "as_of": "2026-10-14", "source_reference": "price input", "source_path": str(price_source), "source_sha256": price_hash,
            "dataset_reference": dataset, "components": {}, "notes": "synthetic test"},
        {"row_id": "week", "stage": "paired S1+S3 WEEK", "category": "planned_stage_estimate", "currency": "USD",
            "amount": "20.00", "as_of": "2026-10-14", "source_reference": "price input", "source_path": str(price_source), "source_sha256": price_hash,
            "dataset_reference": dataset, "components": {"S1": "9.00", "S3": "11.00"}, "notes": "synthetic test"},
        {"row_id": "cal", "stage": "CAL-S1", "category": "planned_stage_estimate", "currency": "EUR",
            "amount": "3.00", "as_of": "2026-11-28", "source_reference": "budget rules", "source_path": str(budget_source), "source_sha256": budget_hash,
            "dataset_reference": dataset,
            "components": {"provider_lifecycle": "1.00", "shared_archive_allowance_attributed_once": "2.00"},
            "notes": "shared allowance attribution counted once"},
        {"row_id": "cal-cap", "stage": "CAL-S1", "category": "proposed_admission_cap", "currency": "EUR",
            "amount": "4.00", "as_of": "2026-11-28", "source_reference": "budget rules", "source_path": str(budget_source), "source_sha256": budget_hash,
            "dataset_reference": dataset, "components": {}, "notes": "proposal only"},
        {"row_id": "verify", "stage": "next S1/S3 verification", "category": "admission_envelope", "currency": "EUR",
            "amount": "5.00", "as_of": "2026-11-28", "source_reference": "budget rules", "source_path": str(budget_source), "source_sha256": budget_hash,
            "dataset_reference": dataset, "components": {}, "notes": "admission envelope, not forecast"},
    ]
    return (write_private(tmp_path / "observation.json", observation),
        write_private(tmp_path / "forecasts.json", {"schema_version": 1, "scope_id": "thesis-test",
            "dataset_reference": dataset, "rows": rows}))


def test_readonly_report_keeps_reported_actuals_forecasts_and_admission_separate(tmp_path):
    costs = load_cost_inputs(ROOT / "tests/fixtures/f11/cost-inputs.json")
    ledger_path = tmp_path / "ledger.json"
    ledger = BudgetLedger(ledger_path, scope_id="ledger-test", utc_now=lambda: datetime(2026, 11, 28, tzinfo=timezone.utc),
        monotonic_now=lambda: 1, controller_session_id="test-session")
    ledger.initialize(costs)
    before = hashlib.sha256(ledger_path.read_bytes()).hexdigest()
    observation, forecasts = report_inputs(tmp_path)

    report = render_accounting_report(build_accounting_report(ledger.inspect(), observation, forecasts,
        expected_scope_id="thesis-test"))

    assert report["reported_charges"]["total"] == "0.60"
    assert report["reported_charges"]["run_attribution"] == "unavailable"
    assert [row["amount"] for row in report["stage_forecasts"]] == ["10.00", "20.00", "3.00", "4.00", "5.00"]
    assert report["stage_forecasts"][2]["components"] == {
        "provider_lifecycle": "1.00", "shared_archive_allowance_attributed_once": "2.00"}
    assert report["admission_ledger"]["unallocated_funding_usd"] == "147.82"
    assert report["admission_ledger"]["working_commitment_usd"] == "147.82"
    assert report["accounting_rules"]["reported_charges_added_to_ledger"] is False
    assert hashlib.sha256(ledger_path.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("mutation", ["total", "boolean", "scope", "currency"])
def test_observation_rejects_invalid_money_scope_and_currency(tmp_path, mutation):
    observation, _ = report_inputs(tmp_path)
    value = json.loads(observation.read_text())
    if mutation == "total":
        value["total"] = "0.61"
    elif mutation == "boolean":
        value["provider_amounts"]["aws"] = True
    elif mutation == "scope":
        value["scope_id"] = "other-project"
    else:
        value["currency"] = "EUR/USD"
    write_private(observation, value)
    from cloud_network_benchmark.accounting_report import load_reported_observation
    with pytest.raises(ValueError):
        load_reported_observation(observation, expected_scope_id="thesis-test")


def test_forecast_components_must_sum_exactly_and_currency_is_never_converted(tmp_path):
    observation, forecasts = report_inputs(tmp_path)
    value = json.loads(forecasts.read_text())
    value["rows"][2]["components"]["shared_archive_allowance_attributed_once"] = "1.15"
    write_private(forecasts, value)
    with pytest.raises(ValueError, match="components do not equal"):
        build_accounting_report({}, observation, forecasts, expected_scope_id="thesis-test")


def test_supported_cli_readback_is_read_only_and_emits_all_sections(tmp_path, capsys):
    costs = load_cost_inputs(ROOT / "tests/fixtures/f11/cost-inputs.json")
    ledger_path = tmp_path / "ledger.json"
    ledger = BudgetLedger(ledger_path, scope_id="ledger-test", utc_now=lambda: datetime(2026, 11, 28, tzinfo=timezone.utc),
        monotonic_now=lambda: 1, controller_session_id="session")
    ledger.initialize(costs)
    before = ledger_path.read_bytes()
    observation, forecasts = report_inputs(tmp_path)

    result = main(["accounting-report", "--ledger", str(ledger_path), "--scope-id", "ledger-test",
        "--controller-session-id", "session", "--project-scope-id", "thesis-test",
        "--reported-observation", str(observation), "--forecasts", str(forecasts)])

    output = json.loads(capsys.readouterr().out)
    assert result == 0
    assert output["reported_charges"]["total"] == "0.60"
    assert output["stage_forecasts"][0]["stage"] == "DAY"
    assert output["admission_ledger"]["revision"] == 1
    assert ledger_path.read_bytes() == before


def test_accounting_inputs_must_be_private(tmp_path):
    observation, _ = report_inputs(tmp_path)
    observation.chmod(0o644)
    from cloud_network_benchmark.accounting_report import load_reported_observation
    with pytest.raises(ValueError, match="private"):
        load_reported_observation(observation, expected_scope_id="thesis-test")


def test_source_hash_must_match_local_audit_evidence(tmp_path):
    observation, _ = report_inputs(tmp_path)
    value = json.loads(observation.read_text())
    Path(value["source_path"]).write_text("changed source", encoding="utf-8")
    from cloud_network_benchmark.accounting_report import load_reported_observation
    with pytest.raises(ValueError, match="hash does not match"):
        load_reported_observation(observation, expected_scope_id="thesis-test")
