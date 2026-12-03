from __future__ import annotations

import json
import copy
import hashlib
from pathlib import Path
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from cloud_network_benchmark.week_financial_source_adapters import (
    AZURE_RETAIL_URL,
    GCP_SKU_BASE,
    ECB_DAILY_URL,
    MAX_BOUNDED_CATALOG_BYTES,
    MAX_SOURCE_PAGE_BYTES,
    FetchedSourcePage,
    SourceFetchPolicy,
    SourceFetchResponse,
    SourceAdapterError,
    adapt_o22_get,
    fetch_source_pages,
    parse_fx_source,
    parse_price_source,
    parse_price_source_pages,
    build_week_price_source_policy,
    fixed_sum_total_usd,
    raw_sha256,
    _azure_filter_url,
)


NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def _json(value):
    return json.dumps(value, separators=(",", ":")).encode()


def _mapping(selector, *, currency="USD", unit="Hrs", cost="/provider_run_envelope_templates/s1/aws/components/compute/amount_usd"):
    return {"cost_pointer": cost, "source_pointer": "/quotes/compute/rate",
        "source_currency_pointer": "/quotes/compute/currency",
        "source_unit_pointer": "/quotes/compute/unit", "source_currency": currency,
        "source_unit": unit, "quantity": "1", "quantity_unit": unit,
        "quantity_conversion": "1", "rounding": "exact", "selector": selector}


def _aws_body(*, region="eu-north-1", rate="0.25", duplicate=False):
    product = {"sku": "SKU-COMPUTE", "productFamily": "Compute Instance",
        "attributes": {"regionCode": region, "instanceType": "m7i.large"}}
    dimensions = {"RATE-CODE": {"unit": "Hrs", "description": "Linux usage",
        "beginRange": "0", "endRange": "Inf", "pricePerUnit": {"USD": rate}}}
    terms = {"TERM-1": {"priceDimensions": dimensions}}
    if duplicate:
        terms["TERM-2"] = {"priceDimensions": dimensions}
    return _json({"products": {"SKU-COMPUTE": product},
        "terms": {"OnDemand": {"SKU-COMPUTE": terms}}}), product


def test_aws_offer_selects_exact_product_rate_and_region():
    body, product = _aws_body()
    mapping = _mapping({"kind": "aws", "offer": "aws-ec2", "sku": "SKU-COMPUTE", "rate_code": "RATE-CODE",
        "region_code": "eu-north-1", "begin_range": "0", "end_range": "Inf", "expected_product": product})
    parsed = parse_price_source("aws_offer_v1", body, [mapping], observed_at=NOW)
    assert parsed.document == {"quotes": {"compute": {"rate": "0.25", "currency": "USD", "unit": "Hrs"}}}
    assert parsed.selection_evidence[0]["sku"] == "SKU-COMPUTE"
    assert parsed.selection_evidence[0]["region_code"] == "eu-north-1"
    assert parsed.selection_evidence[0]["rate_code"] == "RATE-CODE"
    assert raw_sha256(body) == raw_sha256(bytes(body))


@pytest.mark.parametrize("mutation", ["sku", "region", "unit", "rate_code", "ambiguous"])
def test_aws_offer_rejects_changed_or_ambiguous_selection(mutation):
    body, product = _aws_body(duplicate=mutation == "ambiguous")
    selector = {"kind": "aws", "offer": "aws-ec2", "sku": "SKU-COMPUTE", "rate_code": "RATE-CODE",
        "region_code": "eu-north-1", "begin_range": "0", "end_range": "Inf", "expected_product": product}
    mapping = _mapping(selector)
    if mutation == "sku":
        mapping["selector"]["sku"] = "OTHER-SKU"
    elif mutation == "region":
        mapping["selector"]["region_code"] = "us-east-1"
    elif mutation == "unit":
        mapping["source_unit"] = "GB-Mo"
    elif mutation == "rate_code":
        mapping["selector"]["rate_code"] = "OTHER-RATE"
    with pytest.raises(SourceAdapterError):
        parse_price_source("aws_offer_v1", body, [mapping], observed_at=NOW)


AWS_PUBLIC_PRODUCT_FIXTURES = json.loads('''[{"sku":"CRUEMDX9AV9Q8348","productFamily":"Compute Instance","attributes":{"servicecode":"AmazonEC2","location":"EU (Stockholm)","locationType":"AWS Region","instanceType":"m7i.xlarge","currentGeneration":"Yes","instanceFamily":"General purpose","vcpu":"4","physicalProcessor":"Intel Xeon Scalable (Sapphire Rapids)","clockSpeed":"3.2 GHz","memory":"16 GiB","storage":"EBS only","networkPerformance":"Up to 12500 Megabit","processorArchitecture":"64-bit","tenancy":"Shared","operatingSystem":"Linux","licenseModel":"No License required","usagetype":"EUN1-BoxUsage:m7i.xlarge","operation":"RunInstances","availabilityzone":"NA","capacitystatus":"Used","classicnetworkingsupport":"false","dedicatedEbsThroughput":"Up to 10000 Mbps","dedicatedEbsThroughputDescription":"1250 Mbps","ecu":"NA","enhancedNetworkingSupported":"Yes","gpuMemory":"NA","instanceFamilyCategory":"General Purpose","intelAvxAvailable":"Yes","intelAvx2Available":"Yes","intelTurboAvailable":"Yes","marketoption":"OnDemand","normalizationSizeFactor":"8","preInstalledSw":"NA","processorFeatures":"Intel AVX; Intel AVX2; Intel AVX512; Intel Turbo; Intel AMX","regionCode":"eu-north-1","servicename":"Amazon Elastic Compute Cloud","vpcnetworkingsupport":"true"}},{"sku":"H33YTQG3Y9XKNSF3","productFamily":"Storage","attributes":{"servicecode":"AmazonEC2","location":"EU (Stockholm)","locationType":"AWS Region","storageMedia":"SSD-backed","volumeType":"General Purpose","maxVolumeSize":"64 TiB","maxIopsvolume":"80000","maxThroughputvolume":"2000 MiB/s","group":"EBS Storage","usagetype":"EUN1-EBS:VolumeUsage.gp3","operation":"","ebsAzConfiguration":"single-az","regionCode":"eu-north-1","servicename":"Amazon Elastic Compute Cloud","volumeApiName":"gp3"}},{"sku":"2M69N79CPJC2EXZ3","attributes":{"servicecode":"AmazonVPC","location":"EU (Stockholm)","locationType":"AWS Region","group":"VPCPublicIPv4Address","groupDescription":"Hourly charge for Idle Public IPv4 Addresses","usagetype":"EUN1-PublicIPv4:IdleAddress","operation":"","regionCode":"eu-north-1","servicename":"Amazon Virtual Private Cloud"}},{"sku":"H24SU884XW7MB5WC","attributes":{"servicecode":"AmazonVPC","location":"EU (Stockholm)","locationType":"AWS Region","group":"VPCPublicIPv4Address","groupDescription":"Hourly charge for In-use Public IPv4 Addresses","usagetype":"EUN1-PublicIPv4:InUseAddress","operation":"","regionCode":"eu-north-1","servicename":"Amazon Virtual Private Cloud"}},{"sku":"6MFRWJQYD457ZTFU","productFamily":"AWS Systems Manager","attributes":{"servicecode":"AWSSystemsManager","location":"Any","locationType":"AWS Region","usagetype":"AWS-Automation-StepCount","operation":"","regionCode":"","servicename":"AWS Systems Manager","steps":"Step Count"}},{"sku":"5MRP7HR4BVG4HBVW","productFamily":"AWS Systems Manager","attributes":{"servicecode":"AWSSystemsManager","location":"Any","locationType":"AWS Region","usagetype":"AWS-Automation-ScriptDuration","operation":"","regionCode":"","servicename":"AWS Systems Manager","steps":"Script Duration"}},{"sku":"DRTM7T5YA7E492Z3","productFamily":"Data Transfer","attributes":{"servicecode":"AWSDataTransfer","transferType":"AWS Outbound","fromLocation":"EU (Stockholm)","fromLocationType":"AWS Region","toLocation":"External","toLocationType":"Other","usagetype":"EUN1-DataTransfer-Out-Bytes","operation":"","fromRegionCode":"eu-north-1","servicename":"AWS Data Transfer","toRegionCode":""}}]''')


def _catalog_product(sku):
    return copy.deepcopy(next(product for product in AWS_PUBLIC_PRODUCT_FIXTURES if product["sku"] == sku))


def _aws_catalog_mapping(product, *, applicability, offer, region, unit, quantity="1", conversion="1"):
    sku = product["sku"]
    rate_code = f"{sku}.JRTCKXETXF.6YS6EN2CT7"
    selector = {"kind": "aws", "offer": offer, "sku": sku, "rate_code": rate_code,
        "region_code": region, "begin_range": "0", "end_range": "Inf",
        "expected_product": product}
    if applicability is not None:
        selector["applicability"] = applicability
    mapping = _mapping(selector, unit=unit)
    mapping["quantity"] = quantity
    mapping["quantity_unit"] = "seconds" if unit == "Units" else unit
    mapping["quantity_conversion"] = conversion
    return mapping, rate_code


@pytest.mark.parametrize("sku,applicability,offer,unit,quantity,conversion", [
    ("6MFRWJQYD457ZTFU", "global-automation", "aws-ssm-global", "Steps", "2", "1"),
    ("5MRP7HR4BVG4HBVW", "global-automation", "aws-ssm-global", "Units", "330", "1000"),
    ("DRTM7T5YA7E492Z3", "outbound-transfer", "aws-transfer", "GB", "1", "1"),
])
def test_aws_catalog_public_global_and_transfer_product_shapes(sku, applicability, offer, unit, quantity, conversion):
    product = _catalog_product(sku)
    mapping, rate_code = _aws_catalog_mapping(product, applicability=applicability,
        offer=offer, region="eu-north-1", unit=unit, quantity=quantity, conversion=conversion)
    body = _json({"products": {sku: product}, "terms": {"OnDemand": {sku: {
        "TERM": {"priceDimensions": {rate_code: {"unit": unit, "description": "fixture rate",
            "beginRange": "0", "endRange": "Inf", "pricePerUnit": {"USD": "0.00000003"}}}}}}}})
    parsed = parse_price_source("aws_offer_v1", body, [mapping], observed_at=NOW)
    assert parsed.selection_evidence[0]["product"] == product
    assert parsed.selection_evidence[0]["region_code"] == "eu-north-1"


def test_aws_policy_builder_freezes_explicit_global_applicability():
    product = _catalog_product("6MFRWJQYD457ZTFU")
    mapping, _ = _aws_catalog_mapping(product, applicability="global-automation",
        offer="aws-ssm-global", region="eu-north-1", unit="Steps", quantity="2")
    generated = {"provider_run_envelope_templates": {"S1": {"aws": {"regions": ["eu-north-1"],
        "components": {"ssm_step": {"amount_usd": "0.004", "quantity": "2", "unit": "Steps"}}}}}}
    mapping["cost_pointer"] = "/provider_run_envelope_templates/S1/aws/components/ssm_step/amount_usd"
    mapping["quantity"] = "2"
    source = {"source_format": "aws_offer_v1",
        "source_url": "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSSystemsManager/current/index.json",
        "date_pointer": None, "mappings": [mapping], "fetch_limits": {
            "max_response_bytes": 4096, "max_total_bytes": 4096, "max_pages": 1,
            "timeout_seconds": 10.0, "large_catalog_review": None}}
    policy = build_week_price_source_policy(frozen_price=generated, source_policies=[source],
        price_derivations=[], included_components=[])
    assert policy["price_sources"][0]["mappings"][0]["selector"]["applicability"] == "global-automation"


def test_aws_public_product_shapes_build_and_parse_all_seven_selected_products():
    rows = [
        ("compute", "CRUEMDX9AV9Q8348", "aws-ec2", "Hrs", "8", "1", "0.2142", "Inf"),
        ("gp3_capacity", "H33YTQG3Y9XKNSF3", "aws-ec2", "GB-Mo", "100", "1", "0.0836", "Inf"),
        ("ipv4_idle", "2M69N79CPJC2EXZ3", "aws-vpc", "Hrs", "8", "1", "0.005", "Inf"),
        ("ipv4_in_use", "H24SU884XW7MB5WC", "aws-vpc", "Hrs", "8", "1", "0.005", "Inf"),
        ("ssm_step", "6MFRWJQYD457ZTFU", "aws-ssm-global", "Steps", "2", "1", "0.002", "Inf"),
        ("ssm_script_duration", "5MRP7HR4BVG4HBVW", "aws-ssm-global", "Units", "330", "1000", "0.00000003", "Inf"),
        ("external_export", "DRTM7T5YA7E492Z3", "aws-transfer", "GB", "1", "1", "0.09", "10240"),
    ]
    urls = {
        "aws-ec2": "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/eu-north-1/index.json",
        "aws-vpc": "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonVPC/current/eu-north-1/index.json",
        "aws-ssm-global": "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSSystemsManager/current/index.json",
        "aws-transfer": "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSDataTransfer/current/index.json",
    }
    generated_components = {}
    sources = {}
    raw_products = {}
    for component, sku, offer, unit, quantity, conversion, rate, end_range in rows:
        product = _catalog_product(sku)
        rate_code = f"{sku}.JRTCKXETXF." + ("Q3Z75P77EN" if offer == "aws-transfer" else "6YS6EN2CT7")
        applicability = ("global-automation" if offer == "aws-ssm-global"
            else "outbound-transfer" if offer == "aws-transfer" else None)
        mapping, _ = _aws_catalog_mapping(product, applicability=applicability,
            offer=offer, region="eu-north-1", unit=unit, quantity=quantity, conversion=conversion)
        mapping["selector"]["rate_code"] = rate_code
        mapping["selector"]["end_range"] = end_range
        cost = f"/provider_run_envelope_templates/S1/aws/components/{component}/amount_usd"
        mapping.update({"cost_pointer": cost,
            "source_pointer": f"/quotes/{component}/rate",
            "source_currency_pointer": f"/quotes/{component}/currency",
            "source_unit_pointer": f"/quotes/{component}/unit"})
        generated_components[component] = {"amount_usd": "1", "quantity": quantity,
            "unit": "seconds" if component == "ssm_script_duration" else unit}
        source = sources.setdefault(offer, {"source_format": "aws_offer_v1", "source_url": urls[offer],
            "date_pointer": None, "mappings": [], "fetch_limits": {"max_response_bytes": 4096,
                "max_total_bytes": 4096, "max_pages": 1, "timeout_seconds": 10.0,
                "large_catalog_review": None}})
        source["mappings"].append(mapping)
        raw_products[offer, sku] = (product, rate_code, unit, rate, end_range)
    generated = {"provider_run_envelope_templates": {"S1": {"aws": {"regions": ["eu-north-1"],
        "components": generated_components}}}}
    policy = build_week_price_source_policy(frozen_price=generated,
        source_policies=list(sources.values()), price_derivations=[], included_components=[])
    assert sum(len(source["mappings"]) for source in policy["price_sources"]) == 7
    for offer, source in sources.items():
        products, on_demand = {}, {}
        for (row_offer, sku), (product, rate_code, unit, rate, end_range) in raw_products.items():
            if row_offer != offer:
                continue
            products[sku] = product
            on_demand[sku] = {"TERM": {"priceDimensions": {rate_code: {
                "unit": unit, "description": "fixture", "beginRange": "0", "endRange": end_range,
                "pricePerUnit": {"USD": rate}}}}}
        parsed = parse_price_source("aws_offer_v1", _json({"products": products,
            "terms": {"OnDemand": on_demand}}), source["mappings"], observed_at=NOW)
        assert len(parsed.selection_evidence) == len(source["mappings"])


@pytest.mark.parametrize("change", ["missing-marker", "wrong-offer", "wrong-region", "wrong-service",
    "wrong-transfer-target", "changed-product", "changed-sku", "wrong-unit", "wrong-currency"])
def test_aws_catalog_exceptions_fail_closed_on_identity_or_scope_changes(change):
    product = _catalog_product("DRTM7T5YA7E492Z3")
    mapping, rate_code = _aws_catalog_mapping(product, applicability="outbound-transfer",
        offer="aws-transfer", region="eu-north-1", unit="GB")
    sku = product["sku"]
    raw_product = copy.deepcopy(product)
    products = {sku: raw_product}
    if change == "missing-marker":
        del mapping["selector"]["applicability"]
    elif change == "wrong-offer":
        mapping["selector"]["offer"] = "aws-ssm-global"
    elif change == "wrong-region":
        mapping["selector"]["region_code"] = "us-east-1"
    elif change == "wrong-service":
        raw_product["attributes"]["servicecode"] = "AWSSystemsManager"
    elif change == "wrong-transfer-target":
        raw_product["attributes"]["toLocation"] = "EU (Stockholm)"
    elif change == "changed-product":
        raw_product["attributes"]["usagetype"] = "changed"
    elif change == "changed-sku":
        mapping["selector"]["sku"] = "OTHER-SKU"
    elif change == "wrong-unit":
        mapping["source_unit"] = "Units"
    elif change == "wrong-currency":
        mapping["source_currency"] = "EUR"
    body = _json({"products": products, "terms": {"OnDemand": {sku: {
        "TERM": {"priceDimensions": {rate_code: {"unit": "GB", "description": "fixture rate",
            "beginRange": "0", "endRange": "Inf", "pricePerUnit": {"USD": "0.09"}}}}}}}})
    with pytest.raises(SourceAdapterError):
        parse_price_source("aws_offer_v1", body, [mapping], observed_at=NOW)


def test_azure_retail_requires_exact_meter_sku_region_currency_and_unit():
    item = {"meterId": "meter-1", "skuId": "sku-1", "armRegionName": "swedencentral",
        "type": "Consumption", "currencyCode": "USD", "unitOfMeasure": "1 Hour",
        "tierMinimumUnits": 0, "retailPrice": 0.125, "effectiveStartDate": "2026-11-30T00:00:00Z"}
    body = _json({"Items": [item], "NextPageLink": None})
    mapping = _mapping({"kind": "azure", "meter_id": "meter-1", "sku_id": "sku-1",
        "region": "swedencentral", "currency": "USD", "price_type": "Consumption", "tier_minimum_units": "0"}, unit="1 Hour")
    parsed = parse_price_source("azure_retail_v1", body, [mapping], observed_at=NOW)
    assert parsed.document["quotes"]["compute"]["rate"] == "0.125"
    assert parsed.selection_evidence[0]["effective_start_date"] == "2026-11-30T00:00:00Z"


@pytest.mark.parametrize("mutation", ["meter", "sku", "region", "unit", "currency", "ambiguous", "next_page"])
def test_azure_retail_rejects_incomplete_or_ambiguous_selection(mutation):
    item = {"meterId": "meter-1", "skuId": "sku-1", "armRegionName": "swedencentral",
        "type": "Consumption", "currencyCode": "USD", "unitOfMeasure": "1 Hour",
        "tierMinimumUnits": 0, "retailPrice": "0.125"}
    body_doc = {"Items": [item], "NextPageLink": None}
    selector = {"kind": "azure", "meter_id": "meter-1", "sku_id": "sku-1",
        "region": "swedencentral", "currency": "USD", "price_type": "Consumption", "tier_minimum_units": "0"}
    mapping = _mapping(selector, unit="1 Hour")
    if mutation == "meter":
        item["meterId"] = "other"
    elif mutation == "sku":
        item["skuId"] = "other"
    elif mutation == "region":
        item["armRegionName"] = "northeurope"
    elif mutation == "unit":
        item["unitOfMeasure"] = "1 GB"
    elif mutation == "currency":
        item["currencyCode"] = "EUR"
    elif mutation == "ambiguous":
        body_doc["Items"].append(dict(item))
    elif mutation == "next_page":
        body_doc["NextPageLink"] = "https://prices.azure.com/api/retail/prices?$skip=next"
    with pytest.raises(SourceAdapterError):
        parse_price_source("azure_retail_v1", _json(body_doc), [mapping], observed_at=NOW)


def _gcp_body(*, effective="2026-12-01T10:00:00Z", region="europe-north1", currency="USD"):
    return _json({"skus": [{"skuId": "gcp-sku-1", "description": "Compute core",
        "serviceRegions": [region], "pricingInfo": [{"effectiveTime": effective,
            "pricingExpression": {"usageUnit": "h", "tieredRates": [
                {"startUsageAmount": "0", "unitPrice": {"currencyCode": currency, "units": "0", "nanos": 250000000}}]}}]}],
        "nextPageToken": ""})


def _gcp_mapping():
    return _mapping({"kind": "gcp", "service_id": "service-1", "sku_id": "gcp-sku-1",
        "description": "Compute core", "region": "europe-north1", "usage_unit": "h", "tier_start": "0"}, unit="h")


def _composite_mapping(cost, terms, *, quantity="1", quantity_unit="workflow"):
    identity = hashlib.sha256(cost.encode()).hexdigest()[:20]
    total_root = f"/quotes/__composite_totals__/{identity}"
    return {"cost_pointer": cost,
        "source_pointer": total_root + "/amount_usd",
        "source_currency_pointer": total_root + "/currency",
        "source_unit_pointer": total_root + "/unit",
        "source_currency": "USD", "source_unit": "USD-total",
        "quantity": quantity, "quantity_unit": quantity_unit,
        "quantity_conversion": "1", "rounding": "exact", "terms": terms}


def _gcp_term(term_id, sku_id, description, region, unit, quantity, quantity_unit):
    return {"term_id": term_id, "source_unit": unit, "quantity": quantity,
        "quantity_unit": quantity_unit, "quantity_conversion": "1",
        "selector": {"kind": "gcp", "service_id": "service-1", "sku_id": sku_id,
            "description": description, "region": region, "usage_unit": unit, "tier_start": "0"}}


def test_gcp_composite_compute_sums_independent_cpu_and_ram_terms_and_records_each_selector():
    cost = "/provider_run_envelope_templates/s1/gcp/components/compute/amount_usd"
    terms = [
        _gcp_term("cpu", "gcp-cpu", "Compute CPU", "europe-north1", "h", "4", "core-hour"),
        _gcp_term("ram", "gcp-ram", "Compute RAM", "europe-north1", "GiBy.h", "8", "gib-hour"),
    ]
    mapping = _composite_mapping(cost, terms)
    body = _json({"skus": [
        {"skuId": "gcp-cpu", "description": "Compute CPU", "serviceRegions": ["europe-north1"],
            "pricingInfo": [{"effectiveTime": "2026-12-01T10:00:00Z", "pricingExpression": {
                "usageUnit": "h", "tieredRates": [{"startUsageAmount": "0",
                    "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 100000000}}]}}]},
        {"skuId": "gcp-ram", "description": "Compute RAM", "serviceRegions": ["europe-north1"],
            "pricingInfo": [{"effectiveTime": "2026-12-01T10:00:00Z", "pricingExpression": {
                "usageUnit": "GiBy.h", "tieredRates": [{"startUsageAmount": "0",
                    "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 20000000}}]}}]},
    ], "nextPageToken": ""})
    base = f"{GCP_SKU_BASE}/service-1/skus"
    policy = SourceFetchPolicy("gcp_billing_sku_v1", base, max_response_bytes=4096,
        max_total_bytes=4096, max_pages=1)
    pages = fetch_source_pages(policy=policy, mappings=[mapping],
        fetch=lambda requested, *_: SourceFetchResponse(requested, 200, body, {}),
        clock=lambda: NOW, gcp_token_provider=lambda: "synthetic-token")
    parsed = parse_price_source_pages("gcp_billing_sku_v1", pages, [mapping],
        observed_at=NOW, source_url=base, source_fetch_policy=policy)
    assert parsed.document["quotes"]["__composite_totals__"][
        hashlib.sha256(cost.encode()).hexdigest()[:20]] == {
            "amount_usd": "0.56", "currency": "USD", "unit": "USD-total"}
    detail = next(row for row in parsed.selection_evidence if row["format"] == "fixed_sum_composite_v1")
    assert detail["total_usd"] == "0.56"
    assert {row["term_id"]: row["selection"]["sku_id"] for row in detail["terms"]} == {
        "cpu": "gcp-cpu", "ram": "gcp-ram"}

    changed = json.loads(body)
    changed["skus"][1]["pricingInfo"][0]["pricingExpression"]["tieredRates"][0]["unitPrice"]["nanos"] = 30000000
    changed_parsed = parse_price_source("gcp_billing_sku_v1", _json(changed), [mapping], observed_at=NOW)
    new_total = Decimal(changed_parsed.document["quotes"]["__composite_totals__"][
        hashlib.sha256(cost.encode()).hexdigest()[:20]]["amount_usd"])
    assert new_total == Decimal("0.64")
    assert new_total != Decimal("0.56")  # The consumer's frozen-cost equality must block this changed RAM term.
    assert fixed_sum_total_usd(changed_parsed.document, mapping) == Decimal("0.64")


def test_aws_composite_expiry_support_sums_step_and_script_duration_and_rejects_missing_term():
    cost = "/provider_run_envelope_templates/s3/aws/components/expiry_cleanup_support/amount_usd"
    region = "eu-north-1"
    rows = [
        ("step", "SKU-STEP", "RATE-STEP", "0.01", "Requests", "4"),
        ("script_duration", "SKU-SCRIPT", "RATE-SCRIPT", "0.02", "Hrs", "10"),
    ]
    products = {}
    terms_by_sku = {}
    composite_terms = []
    for term_id, sku, rate_code, rate, unit, quantity in rows:
        product = {"sku": sku, "productFamily": "Synthetic Support",
            "attributes": {"regionCode": region}}
        products[sku] = product
        terms_by_sku[sku] = {"TERM-1": {"priceDimensions": {rate_code: {
            "unit": unit, "description": term_id, "beginRange": "0", "endRange": "Inf",
            "pricePerUnit": {"USD": rate}}}}}
        composite_terms.append({"term_id": term_id, "source_unit": unit,
            "quantity": quantity, "quantity_unit": unit.lower(), "quantity_conversion": "1",
            "selector": {"kind": "aws", "offer": "aws-ssm-global", "sku": sku,
                "rate_code": rate_code, "region_code": region, "begin_range": "0",
                "end_range": "Inf", "expected_product": product}})
    mapping = _composite_mapping(cost, composite_terms)
    body = _json({"products": products, "terms": {"OnDemand": terms_by_sku}})
    parsed = parse_price_source("aws_offer_v1", body, [mapping], observed_at=NOW)
    identity = hashlib.sha256(cost.encode()).hexdigest()[:20]
    assert parsed.document["quotes"]["__composite_totals__"][identity]["amount_usd"] == "0.24"
    summary = next(row for row in parsed.selection_evidence if row["format"] == "fixed_sum_composite_v1")
    assert [(row["term_id"], row["subtotal_usd"]) for row in summary["terms"]] == [
        ("step", "0.04"), ("script_duration", "0.2")]
    changed_script = json.loads(body)
    changed_script["terms"]["OnDemand"]["SKU-SCRIPT"]["TERM-1"]["priceDimensions"]["RATE-SCRIPT"]["pricePerUnit"]["USD"] = "0.03"
    changed_parsed = parse_price_source("aws_offer_v1", _json(changed_script), [mapping], observed_at=NOW)
    changed_total = Decimal(changed_parsed.document["quotes"]["__composite_totals__"][identity]["amount_usd"])
    assert changed_total == Decimal("0.34")  # The consumer's frozen-cost equality must block this changed script term.
    assert fixed_sum_total_usd(changed_parsed.document, mapping) == Decimal("0.34")
    missing = json.loads(body)
    del missing["terms"]["OnDemand"]["SKU-SCRIPT"]
    with pytest.raises(SourceAdapterError, match="no OnDemand terms"):
        parse_price_source("aws_offer_v1", _json(missing), [mapping], observed_at=NOW)


def test_composite_terms_reject_duplicate_ids_but_preserve_nonexact_total_without_rounding():
    cost = "/provider_run_envelope_templates/s1/gcp/components/compute/amount_usd"
    terms = [
        _gcp_term("cpu", "gcp-cpu", "Compute CPU", "europe-north1", "h", "4", "core-hour"),
        _gcp_term("ram", "gcp-ram", "Compute RAM", "europe-north1", "GiBy.h", "8", "gib-hour"),
    ]
    body = _json({"skus": [
        {"skuId": "gcp-cpu", "description": "Compute CPU", "serviceRegions": ["europe-north1"],
            "pricingInfo": [{"effectiveTime": "2026-12-01T10:00:00Z", "pricingExpression": {
                "usageUnit": "h", "tieredRates": [{"startUsageAmount": "0",
                    "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 100000000}}]}}]},
        {"skuId": "gcp-ram", "description": "Compute RAM", "serviceRegions": ["europe-north1"],
            "pricingInfo": [{"effectiveTime": "2026-12-01T10:00:00Z", "pricingExpression": {
                "usageUnit": "GiBy.h", "tieredRates": [{"startUsageAmount": "0",
                    "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 20000000}}]}}]},
    ], "nextPageToken": ""})
    duplicate = [copy.deepcopy(terms[0]), copy.deepcopy(terms[1])]
    duplicate[1]["term_id"] = "cpu"
    with pytest.raises(SourceAdapterError, match="unique safe path"):
        parse_price_source("gcp_billing_sku_v1", body,
            [_composite_mapping(cost, duplicate)], observed_at=NOW)
    fractional = _composite_mapping(cost, terms, quantity="3")
    parsed = parse_price_source("gcp_billing_sku_v1", body, [fractional], observed_at=NOW)
    summary = next(row for row in parsed.selection_evidence if row["format"] == "fixed_sum_composite_v1")
    assert summary["total_usd"] == "0.56"
    assert parsed.document["quotes"]["__composite_totals__"][
        hashlib.sha256(cost.encode()).hexdigest()[:20]]["amount_usd"] == "0.56"
    assert fixed_sum_total_usd(parsed.document, fractional) == Decimal("0.56")
    colliding = _composite_mapping(cost, terms)
    identity = hashlib.sha256(cost.encode()).hexdigest()[:20]
    colliding["source_pointer"] = f"/quotes/__terms__/{identity}/cpu/rate"
    with pytest.raises(SourceAdapterError, match="overlap private term"):
        parse_price_source("gcp_billing_sku_v1", body, [colliding], observed_at=NOW)


def test_gcp_selects_latest_effective_rate_at_observation():
    body = _gcp_body(effective="2026-12-01T10:00:00Z")
    parsed = parse_price_source("gcp_billing_sku_v1", body, [_gcp_mapping()], observed_at=NOW,
        date_pointer="/source/effective_time")
    assert parsed.document["quotes"]["compute"]["rate"] == "0.25"
    assert parsed.document["source"]["effective_time"] == "2026-12-01T10:00:00+00:00"
    assert parsed.selection_evidence[0]["sku_id"] == "gcp-sku-1"


@pytest.mark.parametrize("body", [
    _gcp_body(effective="2026-12-01T13:00:00Z"),
    _gcp_body(region="us-central1"),
    _gcp_body(currency="EUR"),
    _json({"skus": [], "nextPageToken": ""}),
    _json({"skus": [], "nextPageToken": "page-2"}),
])
def test_gcp_rejects_future_rate_wrong_region_currency_or_missing_page(body):
    with pytest.raises(SourceAdapterError):
        parse_price_source("gcp_billing_sku_v1", body, [_gcp_mapping()], observed_at=NOW)


def test_ecb_fx_parser_preserves_published_date_and_direction_inputs():
    body = b'<gesmes:Envelope xmlns:gesmes="urn:gesmes" xmlns="urn:ecb"><Cube><Cube time="2026-12-01"><Cube currency="USD" rate="1.15"/></Cube></Cube></gesmes:Envelope>'
    parsed = parse_fx_source("ecb_daily_xml_v1", body, date_pointer="/as_of",
        rate_pointer="/rate", base_currency_pointer="/base",
        quote_currency_pointer="/quote", expected_base_currency="EUR",
        expected_quote_currency="USD")
    assert parsed.document == {"as_of": "2026-12-01", "rate": "1.15", "base": "EUR", "quote": "USD"}
    assert parsed.selection_evidence[0]["base_currency"] == "EUR"
    assert parsed.selection_evidence[0]["quote_currency"] == "USD"


@pytest.mark.parametrize("body", [
    b"<not-xml", b'<Envelope><Cube time="2026-12-01"><Cube currency="USD" rate="1"/><Cube currency="USD" rate="1.1"/></Cube></Envelope>',
    b'<Envelope><Cube time="2026-12-01"/><Cube time="2026-12-02"/></Envelope>',
])
def test_ecb_rejects_malformed_or_ambiguous_date_and_rate(body):
    with pytest.raises(SourceAdapterError):
        parse_fx_source("ecb_daily_xml_v1", body, date_pointer="/as_of", rate_pointer="/rate",
            base_currency_pointer="/base", quote_currency_pointer="/quote",
            expected_base_currency="EUR", expected_quote_currency="USD")


def test_json_duplicate_keys_and_pages_over_four_mib_fail_closed():
    mapping = _mapping({"kind": "aws", "offer": "aws-ec2", "sku": "x", "rate_code": "y", "region_code": "z",
        "begin_range": "0", "end_range": "Inf", "expected_product": {}})
    with pytest.raises(SourceAdapterError, match="duplicate key"):
        parse_price_source("aws_offer_v1", b'{"products":{},"products":{}}', [mapping], observed_at=NOW)
    with pytest.raises(SourceAdapterError, match="response bound"):
        raw_sha256(b"x" * (4 * 1024 * 1024 + 1))


def _azure_fetch_policy(*, max_pages=3):
    return SourceFetchPolicy(source_format="azure_retail_v1", source_url=AZURE_RETAIL_URL,
        max_response_bytes=4096, max_total_bytes=8192, max_pages=max_pages)


def test_source_fetch_adapter_builds_azure_filtered_url_and_keeps_raw_evidence():
    mapping = _mapping({"kind": "azure", "meter_id": "meter-1", "sku_id": "sku-1",
        "region": "swedencentral", "currency": "USD", "price_type": "Consumption",
        "tier_minimum_units": None}, unit="1 Hour")
    body = _json({"Items": [], "NextPageLink": None})
    requests = []

    def fake_get(url, headers, timeout_seconds, max_bytes):
        requests.append((url, dict(headers), timeout_seconds, max_bytes))
        return SourceFetchResponse(url, 200, body, {"Date": "Tue, 01 Dec 2026 12:00:00 GMT", "Set-Cookie": "not-retained"})

    pages = fetch_source_pages(policy=_azure_fetch_policy(), mappings=[mapping],
        fetch=fake_get, clock=lambda: NOW)
    assert len(requests) == 1
    assert "$filter" in __import__("urllib.parse", fromlist=["parse_qs"]).parse_qs(requests[0][0].split("?", 1)[1])
    assert "meterId+eq+%27meter-1%27" in requests[0][0]
    assert requests[0][1] == {"Accept": "application/json"}
    assert requests[0][2:] == (10.0, 4096)
    assert pages[0].body == body
    assert pages[0].sha256 == raw_sha256(body)
    assert "Set-Cookie" not in pages[0].headers


def test_source_fetch_adapter_follows_only_same_filter_azure_page_chain():
    mapping = _mapping({"kind": "azure", "meter_id": "meter-1", "sku_id": "sku-1",
        "region": "swedencentral", "currency": "USD", "price_type": "Consumption",
        "tier_minimum_units": None}, unit="1 Hour")
    seen = []

    def fake_get(url, headers, timeout_seconds, max_bytes):
        seen.append(url)
        item = {"meterId": "meter-1", "skuId": "sku-1", "armRegionName": "swedencentral",
            "type": "Consumption", "currencyCode": "USD", "unitOfMeasure": "1 Hour",
            "tierMinimumUnits": 0, "retailPrice": "0.125"}
        body = (_json({"Items": [], "NextPageLink": url + "&%24skiptoken=next-page"})
            if len(seen) == 1 else _json({"Items": [item], "NextPageLink": None}))
        return SourceFetchResponse(url, 200, body, {})

    pages = fetch_source_pages(policy=_azure_fetch_policy(), mappings=[mapping],
        fetch=fake_get, clock=lambda: NOW)
    assert [page.requested_url for page in pages] == seen
    assert len(pages) == 2
    parsed = parse_price_source_pages("azure_retail_v1", pages, [mapping],
        observed_at=NOW, source_url=AZURE_RETAIL_URL)
    assert parsed.document["quotes"]["compute"]["rate"] == "0.125"


def test_source_fetch_adapter_rejects_alternate_origin_status_oversize_and_no_result():
    mapping = _mapping({"kind": "azure", "meter_id": "meter-1", "sku_id": "sku-1",
        "region": "swedencentral", "currency": "USD", "price_type": "Consumption",
        "tier_minimum_units": None}, unit="1 Hour")
    with pytest.raises(SourceAdapterError, match="redirected"):
        fetch_source_pages(policy=_azure_fetch_policy(), mappings=[mapping],
            fetch=lambda url, *_: SourceFetchResponse("https://evil.invalid", 200, b"{}", {}), clock=lambda: NOW)
    with pytest.raises(SourceAdapterError, match="non-200"):
        fetch_source_pages(policy=_azure_fetch_policy(), mappings=[mapping],
            fetch=lambda url, *_: SourceFetchResponse(url, 304, b"{}", {}), clock=lambda: NOW)
    with pytest.raises(SourceAdapterError, match="per-page"):
        fetch_source_pages(policy=SourceFetchPolicy("azure_retail_v1", AZURE_RETAIL_URL,
            max_response_bytes=4, max_total_bytes=4, max_pages=1), mappings=[mapping],
            fetch=lambda url, *_: SourceFetchResponse(url, 200, b"12345", {}), clock=lambda: NOW)
    with pytest.raises(SourceAdapterError, match="request failed"):
        fetch_source_pages(policy=_azure_fetch_policy(), mappings=[mapping],
            fetch=lambda *_: (_ for _ in ()).throw(ConnectionError()), clock=lambda: NOW)


def test_gcp_fetch_uses_injected_bearer_and_bounded_page_token_without_retaining_token():
    mapping = _gcp_mapping()
    base = f"{GCP_SKU_BASE}/service-1/skus"
    policy = SourceFetchPolicy("gcp_billing_sku_v1", base, max_response_bytes=4096,
        max_total_bytes=8192, max_pages=2)
    pages = [_json({"skus": [], "nextPageToken": "next"}), _gcp_body()]
    requests = []

    def fake_get(url, headers, timeout_seconds, max_bytes):
        requests.append((url, dict(headers), timeout_seconds, max_bytes))
        return SourceFetchResponse(url, 200, pages[len(requests) - 1], {})

    tokens = []
    fetched = fetch_source_pages(policy=policy, mappings=[mapping], fetch=fake_get,
        clock=lambda: NOW, gcp_token_provider=lambda: tokens.append("called") or "fake-token")
    assert len(tokens) == 1
    assert len(fetched) == 2
    assert all(row[1]["Authorization"] == "Bearer fake-token" for row in requests)
    assert all("fake-token" not in str(page.evidence()) for page in fetched)
    parsed = parse_price_source_pages("gcp_billing_sku_v1", fetched, [mapping],
        observed_at=NOW, source_url=base)
    assert parsed.document["quotes"]["compute"]["rate"] == "0.25"


def test_gcp_fetch_rejects_missing_auth_and_page_bound_exhaustion():
    mapping = _gcp_mapping()
    base = f"{GCP_SKU_BASE}/service-1/skus"
    policy = SourceFetchPolicy("gcp_billing_sku_v1", base, max_response_bytes=4096,
        max_total_bytes=8192, max_pages=1)
    with pytest.raises(SourceAdapterError, match="injected in-memory token"):
        fetch_source_pages(policy=policy, mappings=[mapping], fetch=lambda *_: None,
            clock=lambda: NOW)
    body = _json({"skus": [], "nextPageToken": "next"})
    with pytest.raises(SourceAdapterError, match="page count"):
        fetch_source_pages(policy=policy, mappings=[mapping],
            fetch=lambda url, *_: SourceFetchResponse(url, 200, body, {}),
            clock=lambda: NOW, gcp_token_provider=lambda: "fake")


def test_large_catalog_requires_explicit_review_and_separate_scratch_bound():
    review = {"evidence_id": "TEST-REVIEW", "sha256": "a" * 64,
        "scratch_limit_bytes": 64 * 1024 * 1024}
    policy = SourceFetchPolicy("aws_offer_v1", "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/eu-north-1/index.json",
        max_response_bytes=32 * 1024 * 1024, max_total_bytes=64 * 1024 * 1024,
        max_pages=1, large_catalog_review=review)
    policy.validate()
    with pytest.raises(SourceAdapterError, match="review and private scratch"):
        SourceFetchPolicy(policy.source_format, policy.source_url,
            max_response_bytes=policy.max_response_bytes,
            max_total_bytes=policy.max_total_bytes, max_pages=1).validate()
    with pytest.raises(SourceAdapterError, match="400 MB"):
        SourceFetchPolicy(policy.source_format, policy.source_url,
            max_response_bytes=MAX_SOURCE_PAGE_BYTES + 1,
            max_total_bytes=MAX_BOUNDED_CATALOG_BYTES + 1, max_pages=1,
            large_catalog_review={**review, "scratch_limit_bytes": MAX_BOUNDED_CATALOG_BYTES + 1}).validate()


def test_adapter_binds_retained_o22_get_by_lowering_not_raising_body_limit():
    class Reader:
        MAX_BODY = 400_000_000
        PRICE_VALID_THROUGH = None

        def get(self, url, headers, timeout):
            assert self.MAX_BODY == 4096
            assert self.PRICE_VALID_THROUGH == NOW.isoformat()
            return b"{}", {"ETag": "etag"}, 200

    reader = Reader()
    fetch = adapt_o22_get(reader, readback_deadline=NOW)
    raw, headers, status = fetch("https://prices.azure.com/api/retail/prices", {}, 10.0, 4096)
    assert (raw, headers, status) == (b"{}", {"ETag": "etag"}, 200)
    assert reader.MAX_BODY == 400_000_000
    assert reader.PRICE_VALID_THROUGH is None


def _reviewed_large_policy(source_format, source_url):
    size = 5 * 1024 * 1024
    return SourceFetchPolicy(source_format, source_url,
        max_response_bytes=size, max_total_bytes=size,
        max_pages=1 if source_format == "aws_offer_v1" else 3,
        large_catalog_review={"evidence_id": "TEST-BOUNDED-REVIEW",
            "sha256": "a" * 64, "scratch_limit_bytes": size})


def test_approved_large_aws_response_uses_policy_through_fetch_and_parser():
    url = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/eu-north-1/index.json"
    policy = _reviewed_large_policy("aws_offer_v1", url)
    body, product = _aws_body()
    document = json.loads(body)
    document["padding"] = "x" * (4 * 1024 * 1024 + 128)
    large_body = _json(document)
    assert len(large_body) > MAX_SOURCE_PAGE_BYTES
    mapping = _mapping({"kind": "aws", "offer": "aws-ec2", "sku": "SKU-COMPUTE",
        "rate_code": "RATE-CODE", "region_code": "eu-north-1",
        "begin_range": "0", "end_range": "Inf", "expected_product": product})
    page = fetch_source_pages(policy=policy, mappings=[mapping],
        fetch=lambda requested, *_: SourceFetchResponse(requested, 200, large_body, {}),
        clock=lambda: NOW)[0]
    parsed = parse_price_source_pages("aws_offer_v1", [page], [mapping],
        observed_at=NOW, source_url=url, source_fetch_policy=policy)
    assert parsed.document["quotes"]["compute"]["rate"] == "0.25"


def test_approved_large_azure_response_uses_policy_during_continuation_parse():
    policy = _reviewed_large_policy("azure_retail_v1", AZURE_RETAIL_URL)
    item = {"meterId": "meter-1", "skuId": "sku-1", "armRegionName": "swedencentral",
        "type": "Consumption", "currencyCode": "USD", "unitOfMeasure": "1 Hour",
        "tierMinimumUnits": 0, "retailPrice": "0.125"}
    body = _json({"Items": [item], "NextPageLink": None,
        "padding": "x" * (4 * 1024 * 1024 + 128)})
    assert len(body) > MAX_SOURCE_PAGE_BYTES
    mapping = _mapping({"kind": "azure", "meter_id": "meter-1", "sku_id": "sku-1",
        "region": "swedencentral", "currency": "USD", "price_type": "Consumption",
        "tier_minimum_units": "0"}, unit="1 Hour")
    pages = fetch_source_pages(policy=policy, mappings=[mapping],
        fetch=lambda requested, *_: SourceFetchResponse(requested, 200, body, {}),
        clock=lambda: NOW)
    parsed = parse_price_source_pages("azure_retail_v1", pages, [mapping],
        observed_at=NOW, source_url=AZURE_RETAIL_URL, source_fetch_policy=policy)
    assert parsed.document["quotes"]["compute"]["rate"] == "0.125"


@pytest.mark.parametrize("source_format,url,mapping", [
    ("aws_offer_v1",
        "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/eu-north-1/index.json",
        _mapping({"kind": "aws", "offer": "aws-ec2", "sku": "SKU-COMPUTE",
            "rate_code": "RATE-CODE", "region_code": "eu-north-1", "begin_range": "0",
            "end_range": "Inf", "expected_product": {"sku": "SKU-COMPUTE",
                "productFamily": "Compute Instance", "attributes": {"regionCode": "eu-north-1",
                    "instanceType": "m7i.large"}}})),
    ("azure_retail_v1", AZURE_RETAIL_URL,
        _mapping({"kind": "azure", "meter_id": "meter-1", "sku_id": "sku-1",
            "region": "swedencentral", "currency": "USD", "price_type": "Consumption",
            "tier_minimum_units": None}, unit="1 Hour")),
])
def test_unapproved_over_four_mib_source_is_rejected_at_fetch(source_format, url, mapping):
    body = b"{" + b" " * (4 * 1024 * 1024) + b"}"
    policy = SourceFetchPolicy(source_format, url,
        max_response_bytes=MAX_SOURCE_PAGE_BYTES,
        max_total_bytes=MAX_SOURCE_PAGE_BYTES,
        max_pages=1 if source_format == "aws_offer_v1" else 3)
    with pytest.raises(SourceAdapterError, match="per-page"):
        fetch_source_pages(policy=policy, mappings=[mapping],
            fetch=lambda requested, *_: SourceFetchResponse(requested, 200, body, {}),
            clock=lambda: NOW)


def test_page_parser_rejects_mutated_raw_body_and_foreign_continuation():
    mapping = _mapping({"kind": "azure", "meter_id": "meter-1", "sku_id": "sku-1",
        "region": "swedencentral", "currency": "USD", "price_type": "Consumption",
        "tier_minimum_units": None}, unit="1 Hour")
    body = _json({"Items": [], "NextPageLink": None})
    initial_url = _azure_filter_url(_azure_fetch_policy(), [mapping["selector"]])
    page = FetchedSourcePage(initial_url, initial_url, 200, body,
        raw_sha256(body), NOW, {})
    tampered = FetchedSourcePage(page.requested_url, page.final_url, page.status,
        body + b" ", page.sha256, NOW, {})
    with pytest.raises(SourceAdapterError, match="digest"):
        parse_price_source_pages("azure_retail_v1", [tampered], [mapping],
            observed_at=NOW, source_url=AZURE_RETAIL_URL)
    unsafe = _json({"Items": [], "NextPageLink": "https://evil.invalid/api/retail/prices?currencyCode=USD"})
    unsafe_page = FetchedSourcePage(initial_url, initial_url, 200, unsafe,
        raw_sha256(unsafe), NOW, {})
    with pytest.raises(SourceAdapterError, match="origin"):
        parse_price_source_pages("azure_retail_v1", [unsafe_page], [mapping],
            observed_at=NOW, source_url=AZURE_RETAIL_URL)


def _generated_s1_s3_source_policy(tmp_path):
    from tests.financial_helpers import synthetic_finances

    _, plans, _, _ = synthetic_finances(tmp_path, count=1, paid=True)
    generated = copy.deepcopy(plans[0][1].costs.payload)
    base_templates = generated["provider_run_envelope_templates"]
    original_template = copy.deepcopy(next(iter(base_templates.values())))
    generated["provider_run_envelope_templates"] = {
        "S1": copy.deepcopy(original_template), "S3": copy.deepcopy(original_template)}
    aws_url = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/eu-north-1/index.json"
    source_by_key = {}
    derivations = []
    inclusions = []
    source_ptrs_by_template = {}
    for template_name, provider_rows in generated["provider_run_envelope_templates"].items():
        for provider, envelope in provider_rows.items():
            source_ptrs_by_template[(template_name, provider)] = []
            for component, leaf in envelope["components"].items():
                cost_pointer = f"/provider_run_envelope_templates/{template_name}/{provider}/components/{component}/amount_usd"
                if component in {"tax", "uncertainty"}:
                    leaf["amount_usd"] = "0"
                    derivations.append({"cost_pointer": cost_pointer,
                        "basis_cost_pointers": [next(pointer for pointer in source_ptrs_by_template[(template_name, provider)]
                            if pointer.endswith("/amount_usd"))], "multiplier": "0", "rounding": "exact"})
                    continue
                if provider == "gcp" and component == "expiry_cleanup_support":
                    leaf["amount_usd"] = "0"
                    inclusions.append({"cost_pointer": cost_pointer, "provider": "gcp",
                        "reason": "synthetic native support is explicitly absent in this fixture",
                        "included_in_cost_pointers": []})
                    continue
                source_format, url, selector = {
                    "aws": ("aws_offer_v1", aws_url, {"kind": "aws", "offer": "aws-ec2",
                        "sku": f"SKU-{component}", "rate_code": f"RATE-{component}",
                        "begin_range": "0", "end_range": "Inf",
                        "region_code": envelope["regions"][0], "expected_product": {"sku": f"SKU-{component}",
                            "productFamily": "Synthetic", "attributes": {"regionCode": envelope["regions"][0]}}}),
                    "azure": ("azure_retail_v1", AZURE_RETAIL_URL, {"kind": "azure",
                        "meter_id": f"meter-{component}", "sku_id": f"sku-{component}",
                        "region": envelope["regions"][0], "currency": "USD",
                        "price_type": "Consumption", "tier_minimum_units": None}),
                    "gcp": ("gcp_billing_sku_v1", f"{GCP_SKU_BASE}/service-1/skus", {"kind": "gcp",
                        "service_id": "service-1", "sku_id": f"gcp-{component}",
                        "description": f"Synthetic {component}", "region": envelope["regions"][0],
                        "usage_unit": "unit", "tier_start": "0"}),
                }[provider]
                group_key = (source_format, url)
                source = source_by_key.setdefault(group_key, {"source_format": source_format,
                    "source_url": url, "date_pointer": "/source/effective_time" if provider == "gcp" else None,
                    "mappings": [], "fetch_limits": {"max_response_bytes": 4096,
                        "max_total_bytes": 16384, "max_pages": 1 if provider == "aws" else (3 if provider == "azure" else 12),
                        "timeout_seconds": 10.0, "large_catalog_review": None}})
                index = len(source["mappings"])
                mapping = {"cost_pointer": cost_pointer,
                    "source_pointer": f"/quotes/q{index}/rate",
                    "source_currency_pointer": f"/quotes/q{index}/currency",
                    "source_unit_pointer": f"/quotes/q{index}/unit",
                    "source_currency": "USD", "source_unit": "unit",
                    "quantity": leaf["quantity"], "quantity_unit": leaf["unit"],
                    "quantity_conversion": "1", "rounding": "exact", "selector": selector}
                source["mappings"].append(mapping)
                source_ptrs_by_template[(template_name, provider)].append(cost_pointer)
    for row in inclusions:
        prefix = "/".join(row["cost_pointer"].split("/")[:4])
        row["included_in_cost_pointers"] = [pointer for pointer in source_ptrs_by_template[
            (row["cost_pointer"].split("/")[2], "gcp")]]
    return generated, list(source_by_key.values()), derivations, inclusions


def test_source_map_builder_covers_generated_s1_s3_cost_leaves_without_inventing_quotes(tmp_path):
    generated, sources, derivations, inclusions = _generated_s1_s3_source_policy(tmp_path)
    policy = build_week_price_source_policy(frozen_price=generated,
        source_policies=sources, price_derivations=derivations,
        included_components=inclusions)
    assert {row["source_format"] for row in policy["price_sources"]} == {
        "aws_offer_v1", "azure_retail_v1", "gcp_billing_sku_v1"}
    assert len(policy["price_derivations"]) == 12
    assert len(policy["included_components"]) == 2
    assert all("expected_rate" not in str(row)
        for source in policy["price_sources"] for row in source["mappings"])


def test_source_map_builder_rejects_missing_leaf_wrong_selector_or_changed_derivation(tmp_path):
    generated, sources, derivations, inclusions = _generated_s1_s3_source_policy(tmp_path)
    missing = copy.deepcopy(sources)
    missing[0]["mappings"].pop()
    with pytest.raises(SourceAdapterError, match="not covered"):
        build_week_price_source_policy(frozen_price=generated, source_policies=missing,
            price_derivations=derivations, included_components=inclusions)
    wrong_region = copy.deepcopy(sources)
    wrong_region[0]["mappings"][0]["selector"]["region_code"] = "us-east-1"
    with pytest.raises(SourceAdapterError, match="AWS selection"):
        build_week_price_source_policy(frozen_price=generated, source_policies=wrong_region,
            price_derivations=derivations, included_components=inclusions)
    wrong_derivation = copy.deepcopy(derivations)
    wrong_derivation[0]["multiplier"] = "0.01"
    with pytest.raises(SourceAdapterError, match="does not reproduce"):
        build_week_price_source_policy(frozen_price=generated, source_policies=sources,
            price_derivations=wrong_derivation, included_components=inclusions)


def test_source_map_builder_requires_gcp_native_zero_support_declaration(tmp_path):
    generated, sources, derivations, inclusions = _generated_s1_s3_source_policy(tmp_path)
    with pytest.raises(SourceAdapterError, match="not covered"):
        build_week_price_source_policy(frozen_price=generated, source_policies=sources,
            price_derivations=derivations, included_components=inclusions[:-1])
    changed = copy.deepcopy(generated)
    changed["provider_run_envelope_templates"]["S1"]["gcp"]["components"]["expiry_cleanup_support"]["amount_usd"] = "0.01"
    with pytest.raises(SourceAdapterError, match="native GCP zero"):
        build_week_price_source_policy(frozen_price=changed, source_policies=sources,
            price_derivations=derivations, included_components=inclusions)


def test_source_map_builder_binds_every_composite_selector_to_generated_leaf(tmp_path):
    generated, sources, derivations, inclusions = _generated_s1_s3_source_policy(tmp_path)
    aws_source = next(row for row in sources if row["source_format"] == "aws_offer_v1")
    mapping = aws_source["mappings"][0]
    selector = copy.deepcopy(mapping.pop("selector"))
    term_unit, term_quantity_unit = mapping["source_unit"], mapping["quantity_unit"]
    identity = hashlib.sha256(mapping["cost_pointer"].encode()).hexdigest()[:20]
    total_root = f"/quotes/__composite_totals__/{identity}"
    mapping["source_pointer"] = total_root + "/amount_usd"
    mapping["source_currency_pointer"] = total_root + "/currency"
    mapping["source_unit_pointer"] = total_root + "/unit"
    mapping["source_unit"] = "USD-total"
    second_selector = copy.deepcopy(selector)
    second_selector["sku"] = "SKU-SECOND-TERM"
    second_selector["rate_code"] = "RATE-SECOND-TERM"
    second_selector["expected_product"]["sku"] = "SKU-SECOND-TERM"
    mapping["terms"] = [
        {"term_id": "first", "source_unit": term_unit, "quantity": "2",
            "quantity_unit": term_quantity_unit, "quantity_conversion": "1", "selector": selector},
        {"term_id": "second", "source_unit": term_unit, "quantity": "3",
            "quantity_unit": term_quantity_unit, "quantity_conversion": "1", "selector": second_selector},
    ]
    built = build_week_price_source_policy(frozen_price=generated, source_policies=sources,
        price_derivations=derivations, included_components=inclusions)
    built_aws = next(row for row in built["price_sources"] if row["source_format"] == "aws_offer_v1")
    assert built_aws["mappings"][0]["terms"][1]["selector"]["sku"] == "SKU-SECOND-TERM"
    wrong_term = copy.deepcopy(sources)
    wrong_aws = next(row for row in wrong_term if row["source_format"] == "aws_offer_v1")
    wrong_aws["mappings"][0]["terms"][1]["selector"]["region_code"] = "us-east-1"
    with pytest.raises(SourceAdapterError, match="AWS selection"):
        build_week_price_source_policy(frozen_price=generated, source_policies=wrong_term,
            price_derivations=derivations, included_components=inclusions)
