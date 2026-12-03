from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from cloud_network_benchmark.week_financial_source_adapters import (
    GCP_SKU_BASE,
    SourceAdapterError,
    build_week_price_source_policy,
    parse_price_source,
)


NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def _json(value):
    return json.dumps(value, separators=(",", ":")).encode()


def _azure_mapping(*, meter="meter-1", sku="sku-1", currency="USD", unit="1 Hour",
        quantity="3", tier_minimum="500", policy="maximum-published-rate"):
    selector = {"kind": "azure", "meter_id": meter, "sku_id": sku,
        "region": "swedencentral", "currency": currency, "price_type": "Consumption",
        "tier_minimum_units": tier_minimum}
    if policy is not None:
        selector["tier_policy"] = policy
    return {"cost_pointer": "/cost", "source_pointer": "/quote/rate",
        "source_currency_pointer": "/quote/currency", "source_unit_pointer": "/quote/unit",
        "source_currency": currency, "source_unit": unit, "quantity": quantity,
        "quantity_unit": "hour", "quantity_conversion": "1", "rounding": "exact",
        "selector": selector}


def _azure_body(*, rates=("0.12", "0.25"), currency="USD", unit="1 Hour",
        meter="meter-1", sku="sku-1", order=(0, 1)):
    tiers = [
        {"meterId": meter, "skuId": sku, "armRegionName": "swedencentral",
         "type": "Consumption", "currencyCode": currency, "unitOfMeasure": unit,
         "tierMinimumUnits": minimum, "retailPrice": rate}
        for minimum, rate in ((0, rates[0]), (500, rates[1]))
    ]
    return _json({"Items": [tiers[index] for index in order], "NextPageLink": None})


def _gcp_mapping(*, currency="USD", unit="h", tier_start="744", policy="maximum-published-rate"):
    selector = {"kind": "gcp", "service_id": "service-1", "sku_id": "gcp-sku-1",
        "description": "Compute core", "region": "europe-north1", "usage_unit": unit,
        "tier_start": tier_start}
    if policy is not None:
        selector["tier_policy"] = policy
    return {"cost_pointer": "/cost", "source_pointer": "/quote/rate",
        "source_currency_pointer": "/quote/currency", "source_unit_pointer": "/quote/unit",
        "source_currency": currency, "source_unit": unit, "quantity": "7",
        "quantity_unit": "hour", "quantity_conversion": "1", "rounding": "exact",
        "selector": selector}


def _gcp_body(*, high_nanos=500_000_000, currency="USD", unit="h", reverse=False):
    tiers = [
        {"startUsageAmount": "0", "unitPrice": {"currencyCode": currency, "units": "0", "nanos": 100_000_000}},
        {"startUsageAmount": "744", "unitPrice": {"currencyCode": currency, "units": "0", "nanos": high_nanos}},
    ]
    if reverse:
        tiers.reverse()
    return _json({"skus": [{"skuId": "gcp-sku-1", "description": "Compute core",
        "serviceRegions": ["europe-north1"], "pricingInfo": [{"effectiveTime": "2026-12-01T10:00:00Z",
            "pricingExpression": {"usageUnit": unit, "tieredRates": tiers}}]}], "nextPageToken": ""})


def test_azure_maximum_published_rate_accepts_actual_quantity_and_replays_changed_rate():
    mapping = _azure_mapping()
    parsed = parse_price_source("azure_retail_v1", _azure_body(), [mapping], observed_at=NOW)
    assert parsed.document["quote"] == {"rate": "0.25", "currency": "USD", "unit": "1 Hour"}
    assert parsed.selection_evidence[0]["quantity"] == "3"
    assert parsed.selection_evidence[0]["tier_policy"] == "maximum-published-rate"
    changed = parse_price_source("azure_retail_v1", _azure_body(rates=("0.12", "0.26")),
        [mapping], observed_at=NOW)
    assert changed.document["quote"]["rate"] != parsed.document["quote"]["rate"]


@pytest.mark.parametrize("mapping,body", [
    (_azure_mapping(meter="wrong"), _azure_body()),
    (_azure_mapping(currency="EUR"), _azure_body()),
    (_azure_mapping(unit="1 GB"), _azure_body()),
    (_azure_mapping(tier_minimum="0"), _azure_body()),
    (_azure_mapping(policy="quantity"), _azure_body()),
])
def test_azure_maximum_policy_rejects_identity_unit_currency_or_nonmaximum(mapping, body):
    with pytest.raises(SourceAdapterError):
        parse_price_source("azure_retail_v1", body, [mapping], observed_at=NOW)


def test_azure_maximum_policy_rejects_reordered_published_tiers():
    with pytest.raises(SourceAdapterError, match="canonical order"):
        parse_price_source("azure_retail_v1", _azure_body(order=(1, 0)),
            [_azure_mapping()], observed_at=NOW)


def test_gcp_maximum_published_rate_accepts_actual_quantity_and_checks_all_tiers():
    mapping = _gcp_mapping()
    parsed = parse_price_source("gcp_billing_sku_v1", _gcp_body(), [mapping], observed_at=NOW)
    assert parsed.document["quote"] == {"rate": "0.5", "currency": "USD", "unit": "h"}
    assert parsed.selection_evidence[0]["quantity"] == "7"
    assert parsed.selection_evidence[0]["tier_policy"] == "maximum-published-rate"
    changed = parse_price_source("gcp_billing_sku_v1", _gcp_body(high_nanos=600_000_000),
        [mapping], observed_at=NOW)
    assert changed.document["quote"]["rate"] != parsed.document["quote"]["rate"]


@pytest.mark.parametrize("mapping,body", [
    (_gcp_mapping(currency="EUR"), _gcp_body()),
    (_gcp_mapping(unit="GiBy.h"), _gcp_body()),
    (_gcp_mapping(tier_start="0"), _gcp_body()),
    (_gcp_mapping(), _gcp_body(currency="EUR")),
    (_gcp_mapping(), _gcp_body(reverse=True)),
])
def test_gcp_maximum_policy_rejects_nonmaximum_or_identity_mismatch(mapping, body):
    with pytest.raises(SourceAdapterError):
        parse_price_source("gcp_billing_sku_v1", body, [mapping], observed_at=NOW)


def test_public_week_policy_builder_freezes_opt_in_selectors_and_real_quantities(tmp_path):
    helper_path = __import__("pathlib").Path(__file__).with_name("test_week_financial_source_adapters.py")
    spec = importlib.util.spec_from_file_location("week_adapter_fixture_helpers", helper_path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    generated, sources, derivations, inclusions = helper._generated_s1_s3_source_policy(tmp_path)
    azure = next(source for source in sources if source["source_format"] == "azure_retail_v1")
    gcp = next(source for source in sources if source["source_format"] == "gcp_billing_sku_v1")
    azure_mapping = next(row for row in azure["mappings"] if "/compute/amount_usd" in row["cost_pointer"])
    gcp_mapping = next(row for row in gcp["mappings"] if "/compute/amount_usd" in row["cost_pointer"])
    azure_quantity, gcp_quantity = azure_mapping["quantity"], gcp_mapping["quantity"]
    azure_mapping["selector"]["tier_minimum_units"] = "500"
    azure_mapping["selector"]["tier_policy"] = "maximum-published-rate"
    gcp_mapping["selector"]["tier_start"] = "744"
    gcp_mapping["selector"]["tier_policy"] = "maximum-published-rate"
    built = build_week_price_source_policy(frozen_price=generated, source_policies=sources,
        price_derivations=derivations, included_components=inclusions)
    selected_azure = next(source for source in built["price_sources"]
        if source["source_format"] == "azure_retail_v1")
    selected_gcp = next(source for source in built["price_sources"]
        if source["source_format"] == "gcp_billing_sku_v1")
    assert selected_azure["mappings"]
    assert selected_gcp["mappings"]
    built_azure_mapping = next(row for row in selected_azure["mappings"]
        if row["cost_pointer"] == azure_mapping["cost_pointer"])
    built_gcp_mapping = next(row for row in selected_gcp["mappings"]
        if row["cost_pointer"] == gcp_mapping["cost_pointer"])
    assert built_azure_mapping["quantity"] == azure_quantity
    assert built_gcp_mapping["quantity"] == gcp_quantity
    assert built_azure_mapping["selector"]["tier_policy"] == "maximum-published-rate"
    assert built_gcp_mapping["selector"]["tier_policy"] == "maximum-published-rate"
    azure_selector = built_azure_mapping["selector"]
    azure_rows = []
    for minimum, rate in ((0, "0.1"), (500, "0.2")):
        azure_rows.append({"meterId": azure_selector["meter_id"], "skuId": azure_selector["sku_id"],
            "armRegionName": azure_selector["region"], "type": "Consumption", "currencyCode": "USD",
            "unitOfMeasure": built_azure_mapping["source_unit"], "tierMinimumUnits": minimum,
            "retailPrice": rate})
    parsed_azure = parse_price_source("azure_retail_v1", _json({"Items": azure_rows,
        "NextPageLink": None}), [built_azure_mapping], observed_at=NOW)
    assert parsed_azure.selection_evidence[0]["quantity"] == str(
        Decimal(azure_quantity) * Decimal(built_azure_mapping["quantity_conversion"]))
    gcp_selector = built_gcp_mapping["selector"]
    gcp_body = {"skus": [{"skuId": gcp_selector["sku_id"], "description": gcp_selector["description"],
        "serviceRegions": [gcp_selector["region"]], "pricingInfo": [{"effectiveTime": "2026-12-01T10:00:00Z",
            "pricingExpression": {"usageUnit": gcp_selector["usage_unit"], "tieredRates": [
                {"startUsageAmount": "0", "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 100000000}},
                {"startUsageAmount": "744", "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 500000000}}]}}]}],
        "nextPageToken": ""}
    parsed_gcp = parse_price_source("gcp_billing_sku_v1", _json(gcp_body), [built_gcp_mapping], observed_at=NOW)
    assert parsed_gcp.selection_evidence[0]["quantity"] == str(
        Decimal(gcp_quantity) * Decimal(built_gcp_mapping["quantity_conversion"]))
    aws_source = next(source for source in sources if source["source_format"] == "aws_offer_v1")
    aws_source["mappings"][0]["selector"]["tier_policy"] = "maximum-published-rate"
    with pytest.raises(SourceAdapterError, match="AWS selection"):
        build_week_price_source_policy(frozen_price=generated, source_policies=sources,
            price_derivations=derivations, included_components=inclusions)
