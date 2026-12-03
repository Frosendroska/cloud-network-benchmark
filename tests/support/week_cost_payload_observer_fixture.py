"""No-call source-shaped fixture for the generated WEEK price document.

Every response is synthetic and is delivered only by an injected getter. The
fixture exercises the same provider parsers and receipt representation as the
public observer without contacting a source or acquiring credentials.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from cloud_network_benchmark.week_financial_freshness import (
    CatalogPublicObserver, _json_bytes,
)
from cloud_network_benchmark.week_financial_source_adapters import (
    AWS_OFFER_URLS, AZURE_RETAIL_URL, ECB_DAILY_URL, GCP_SKU_BASE,
    SourceFetchResponse, build_week_price_source_policy,
)


PARSER_ID = "cloud_network_benchmark.week_financial_source_adapters/v1"


def _pointer(document: Mapping[str, Any], pointer: str) -> Any:
    value: Any = document
    for token in pointer[1:].split("/"):
        value = value[token.replace("~1", "/").replace("~0", "~")]
    return value


class FixtureTransport:
    """Catalog observer whose HTTP and token boundaries are both fake."""

    def __init__(self, policy: Mapping[str, Any], bodies: Mapping[str, bytes], *, now: datetime):
        self.policy = dict(policy)
        self.bodies = dict(bodies)
        self._clock = lambda: now
        self.calls: list[str] = []
        self.token_calls = 0

    def set_clock(self, clock):
        self._clock = clock

    def _get(self, url: str, headers: Mapping[str, str], timeout: float, max_bytes: int):
        self.calls.append(url)
        body_key = url if url in self.bodies else (
            AZURE_RETAIL_URL if url.startswith(AZURE_RETAIL_URL + "?") else
            next((candidate for candidate in self.bodies
                if candidate != ECB_DAILY_URL and candidate in url), ""))
        if not body_key or timeout <= 0 or len(self.bodies[body_key]) > max_bytes:
            raise ValueError("synthetic response exceeds request bounds")
        body = self.bodies[body_key]
        content_type = "application/xml" if url == ECB_DAILY_URL else "application/json"
        return SourceFetchResponse(final_url=url, status=200, body=body,
            headers={"Content-Type": content_type})

    def _token(self):
        self.token_calls += 1
        return "synthetic-offline-bearer"

    def fetch(self, source_url: str, *, timeout_seconds: float):
        self._last_source = source_url
        observer = CatalogPublicObserver(price_sources=self.policy["price_sources"],
            fx_source=self.policy["fx_source"], fetch=self._get,
            clock=self._clock, gcp_token_provider=self._token)
        return observer.fetch(source_url, timeout_seconds=timeout_seconds)


def derive_fixture(frozen_cost_payload: Mapping[str, Any], frozen_fx: Mapping[str, Any], *,
        fx_asof: str = "2026-11-30", now: datetime | None = None) -> dict[str, Any]:
    """Return strict v3 policies and exact AWS/Azure/GCP/ECB synthetic bytes."""
    from cloud_network_benchmark.week_financial_source_adapters import (
        _composite_total_currency_pointer, _composite_total_pointer,
        _composite_total_unit_pointer,
    )

    templates = frozen_cost_payload.get("provider_run_envelope_templates")
    if not isinstance(templates, dict) or len(templates) != 2:
        raise ValueError("fixture requires the generated S1/S3 templates")
    adapter_path = Path(__import__("cloud_network_benchmark.week_financial_source_adapters",
        fromlist=["__file__"]).__file__)
    parser_sha = hashlib.sha256(adapter_path.read_bytes()).hexdigest()
    base_now = now or datetime.fromisoformat("2026-12-01T12:00:00+00:00")
    source_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    bodies: dict[str, bytes] = {}
    derivations: list[dict[str, Any]] = []
    inclusions: list[dict[str, Any]] = []
    priced_by_template_provider: dict[tuple[str, str], list[str]] = {}
    for config_id, providers in sorted(templates.items()):
        if set(providers) != {"aws", "azure", "gcp"}:
            raise ValueError("fixture requires all three generated provider templates")
        for provider, envelope in sorted(providers.items()):
            components = envelope["components"]
            priced_by_template_provider[(config_id, provider)] = []
            for name, leaf in sorted(components.items()):
                target = f"/provider_run_envelope_templates/{config_id}/{provider}/components/{name}/amount_usd"
                if name in {"tax", "uncertainty"}:
                    continue
                if provider == "gcp" and name == "expiry_cleanup_support":
                    inclusions.append({"cost_pointer": target, "provider": "gcp",
                        "reason": "synthetic native cleanup support has no separate charge",
                        "included_in_cost_pointers": []})
                    continue
                amount = Decimal(str(leaf["amount_usd"]))
                quantity = Decimal(str(leaf["quantity"]))
                unit = str(leaf["unit"])
                if not amount.is_finite() or amount <= 0 or not quantity.is_finite() or quantity <= 0:
                    raise ValueError(f"synthetic catalog fixture needs positive amount and quantity at {target}")
                index = len(source_by_key.setdefault((provider, ""), {"mappings": []})["mappings"])
                sku = f"SYN-{config_id}-{provider}-{name}".replace(".", "-")
                rate_code = f"RATE-{index}"
                region = envelope["regions"][0]
                if provider == "aws":
                    source_format, url, src_unit = "aws_offer_v1", AWS_OFFER_URLS["aws-ec2"], unit
                    selector = {"kind": "aws", "offer": "aws-ec2", "sku": sku,
                        "rate_code": rate_code, "region_code": region, "begin_range": "0",
                        "end_range": "Inf", "expected_product": {"sku": sku,
                            "productFamily": "Synthetic WEEK", "attributes": {"regionCode": region}}}
                elif provider == "azure":
                    source_format, url, src_unit = "azure_retail_v1", AZURE_RETAIL_URL, unit
                    selector = {"kind": "azure", "meter_id": f"meter-{sku}", "sku_id": sku,
                        "region": region, "currency": "USD", "price_type": "Consumption",
                        "tier_minimum_units": None}
                else:
                    service = "SYNTHETIC-WEEK-SERVICE"
                    source_format, url, src_unit = "gcp_billing_sku_v1", f"{GCP_SKU_BASE}/{service}/skus", unit
                    selector = {"kind": "gcp", "service_id": service, "sku_id": sku,
                        "description": f"Synthetic WEEK {config_id} {name}", "region": region,
                        "usage_unit": unit, "tier_start": "0"}
                key = (source_format, url)
                row = source_by_key.get(key)
                if row is None:
                    row = {"source_format": source_format, "source_url": url,
                        "date_pointer": "/source/effective_time" if provider == "gcp" else None,
                        "mappings": [], "fetch_limits": {"max_response_bytes": 4 * 1024 * 1024,
                            "max_total_bytes": 4 * 1024 * 1024, "max_pages": 1 if provider == "aws" else 3,
                            "timeout_seconds": 10.0, "large_catalog_review": None}}
                    source_by_key[key] = row
                row_by_provider = source_by_key[key]
                mapping_index = len(row_by_provider["mappings"])
                pointers = {"rate": f"/quotes/q{mapping_index}/rate",
                    "currency": f"/quotes/q{mapping_index}/currency",
                    "unit": f"/quotes/q{mapping_index}/unit"}
                row_by_provider["mappings"].append({"cost_pointer": target,
                    "source_pointer": pointers["rate"], "source_currency_pointer": pointers["currency"],
                    "source_unit_pointer": pointers["unit"], "source_currency": "USD", "source_unit": src_unit,
                    "quantity": str(quantity), "quantity_unit": unit, "quantity_conversion": "1",
                    "rounding": "exact", "selector": selector})
                priced_by_template_provider[(config_id, provider)].append(target)
                rate = amount / quantity
                if provider == "aws":
                    raw = bodies.setdefault(url, b"")
                    doc = json.loads(raw) if raw else {"products": {}, "terms": {"OnDemand": {}}}
                    doc["products"][sku] = selector["expected_product"]
                    doc["terms"]["OnDemand"][sku] = {"TERM-1": {"priceDimensions": {
                        rate_code: {"unit": src_unit, "description": f"Synthetic {name}",
                            "beginRange": "0", "endRange": "Inf", "pricePerUnit": {"USD": str(rate)}}}}}
                    bodies[url] = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
                elif provider == "azure":
                    doc = json.loads(bodies[url]) if url in bodies else {"Items": [], "NextPageLink": None}
                    doc["Items"].append({"meterId": selector["meter_id"], "skuId": sku,
                        "armRegionName": region, "currencyCode": "USD", "unitOfMeasure": src_unit,
                        "type": "Consumption", "tierMinimumUnits": 0, "retailPrice": str(rate),
                        "effectiveStartDate": "2026-11-30T00:00:00Z"})
                    bodies[url] = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
                else:
                    doc = json.loads(bodies[url]) if url in bodies else {"skus": [], "nextPageToken": ""}
                    doc["skus"].append({"skuId": sku, "description": selector["description"],
                        "serviceRegions": [region], "pricingInfo": [{"effectiveTime": "2026-11-30T00:00:00Z",
                            "pricingExpression": {"usageUnit": unit, "tieredRates": [{
                                "startUsageAmount": "0", "unitPrice": {"currencyCode": "USD",
                                    "units": str(int(rate)), "nanos": int((rate - int(rate)) * Decimal(1_000_000_000))}}]}}]})
                    bodies[url] = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    # Derivations are exact local declarations over all selected positive costs.
    for (config_id, provider), priced in priced_by_template_provider.items():
        root = f"/provider_run_envelope_templates/{config_id}/{provider}/components"
        tax = f"{root}/tax/amount_usd"
        uncertainty = f"{root}/uncertainty/amount_usd"
        derivations.append({"cost_pointer": tax, "basis_cost_pointers": list(priced),
            "multiplier": "0", "rounding": "exact"})
        included = f"{root}/expiry_cleanup_support/amount_usd"
        basis = [*priced, tax]
        if provider == "gcp":
            basis.append(included)
            inclusion = next(row for row in inclusions if row["cost_pointer"] == included)
            inclusion["included_in_cost_pointers"] = list(priced)
        amount = sum((Decimal(str(_pointer(frozen_cost_payload, pointer))) for pointer in basis), Decimal(0))
        uncertainty_amount = Decimal(str(_pointer(frozen_cost_payload, uncertainty)))
        if uncertainty_amount != amount * Decimal("0.30"):
            raise ValueError(f"generated uncertainty differs from exact 30 percent basis at {uncertainty}")
        derivations.append({"cost_pointer": uncertainty, "basis_cost_pointers": basis,
            "multiplier": "0.30", "rounding": "exact"})
    # Exercise an explicitly approved large AWS catalog path with realistic
    # unrelated product rows. The frozen per-source limits and review evidence
    # below are synthetic test inputs, not an operational source approval.
    aws_url = AWS_OFFER_URLS["aws-ec2"]
    aws_document = json.loads(bodies[aws_url])
    for index in range(9000):
        sku = f"SYN-UNRELATED-{index:05d}"
        aws_document["products"][sku] = {"sku": sku,
            "productFamily": "Synthetic unrelated catalog row",
            "attributes": {"regionCode": "eu-north-1", "unusedDescription": "x" * 900}}
    bodies[aws_url] = json.dumps(aws_document, sort_keys=True, separators=(",", ":")).encode()
    for key, row in source_by_key.items():
        if key[0] == "aws_offer_v1":
            row["fetch_limits"] = {"max_response_bytes": 12 * 1024 * 1024,
                "max_total_bytes": 12 * 1024 * 1024, "max_pages": 1,
                "timeout_seconds": 10.0, "large_catalog_review": {
                    "evidence_id": "SYNTHETIC-OFFLINE-LARGE-CATALOG",
                    "sha256": hashlib.sha256(b"synthetic-only bounded catalog review").hexdigest(),
                    "scratch_limit_bytes": 16 * 1024 * 1024}}
    parser_pin = {"parser_id": PARSER_ID, "parser_sha256": parser_sha}
    for row in source_by_key.values():
        if "source_format" not in row:
            continue
        row.update(parser_pin)
    sources = [row for row in source_by_key.values() if "source_format" in row]
    built = build_week_price_source_policy(frozen_price=frozen_cost_payload,
        source_policies=[{key: row[key] for key in ("source_format", "source_url", "date_pointer", "mappings", "fetch_limits")}
            for row in sources], price_derivations=derivations, included_components=inclusions)
    price_sources = built["price_sources"]
    for row in price_sources:
        row.update(parser_pin)
    fx_source = {"source_format": "ecb_daily_xml_v1", "source_url": ECB_DAILY_URL,
        "fetch_limits": {"max_response_bytes": 65536, "max_total_bytes": 65536,
            "max_pages": 1, "timeout_seconds": 10.0, "large_catalog_review": None},
        **parser_pin, "date_pointer": "/date", "rate_pointer": "/rate",
        "base_currency_pointer": "/base_currency", "quote_currency_pointer": "/quote_currency",
        "quote_direction": "USD_PER_EUR", "max_asof_age_seconds": 7 * 86400}
    fx_bound = Decimal(str(frozen_fx["conservative_eur_per_unit"]))
    ecb_rate = Decimal(1) / fx_bound
    bodies[ECB_DAILY_URL] = (f'<?xml version="1.0"?><Envelope><Cube><Cube time="{fx_asof}">'
        f'<Cube currency="USD" rate="{ecb_rate}"/></Cube></Cube></Envelope>').encode()
    policy = {"price_sources": price_sources, "price_derivations": built["price_derivations"],
        "included_components": built["included_components"], "fx_source": fx_source}
    transport = FixtureTransport(policy, bodies, now=base_now)
    return {**policy, "price_official_urls": [row["source_url"] for row in price_sources],
        "fx_official_urls": [ECB_DAILY_URL], "transport": transport, "responses": bodies}
