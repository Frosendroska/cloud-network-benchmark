from __future__ import annotations

import hashlib
import json
import sys
from types import ModuleType
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from cloud_network_benchmark.week_financial_freshness import (
    FinancialFreshnessBlocked, PublicResponse, _json_bytes, _normalize_price,
)
from cloud_network_benchmark.week_financial_source_adapters import (
    AWS_OFFER_URLS, FetchedSourcePage, SourceFetchPolicy, parse_price_source_pages,
    _composite_total_currency_pointer, _composite_total_pointer,
    _composite_total_unit_pointer,
)
from cloud_network_benchmark.week_plan_authority import _replay_source_observation


NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
END = NOW + timedelta(hours=1)
COST = "/provider_run_envelope_templates/s3/aws/components/expiry_cleanup_support/amount_usd"
URL = AWS_OFFER_URLS["aws-ssm-global"]


def _catalog(script_rate: str = "0.02") -> bytes:
    region = "eu-north-1"
    product_step = {"sku": "SKU-STEP", "productFamily": "Synthetic Support",
        "attributes": {"regionCode": region}}
    product_script = {"sku": "SKU-SCRIPT", "productFamily": "Synthetic Support",
        "attributes": {"regionCode": region}}
    return json.dumps({"products": {"SKU-STEP": product_step, "SKU-SCRIPT": product_script},
        "terms": {"OnDemand": {
            "SKU-STEP": {"TERM-1": {"priceDimensions": {"RATE-STEP": {
                "unit": "Requests", "description": "cleanup request", "beginRange": "0",
                "endRange": "Inf", "pricePerUnit": {"USD": "0.01"}}}}},
            "SKU-SCRIPT": {"TERM-1": {"priceDimensions": {"RATE-SCRIPT": {
                "unit": "Hrs", "description": "script duration", "beginRange": "0",
                "endRange": "Inf", "pricePerUnit": {"USD": script_rate}}}}}}}},
        sort_keys=True, separators=(",", ":")).encode()


def _source_spec():
    adapter_path = __import__("cloud_network_benchmark.week_financial_source_adapters",
        fromlist=["__file__"]).__file__
    parser_sha = hashlib.sha256(open(adapter_path, "rb").read()).hexdigest()
    mapping = {"cost_pointer": COST, "source_currency": "USD", "source_unit": "USD-total", "quantity": "3",
        "quantity_unit": "workflow", "quantity_conversion": "1", "rounding": "exact",
        "terms": [
            {"term_id": "step", "source_unit": "Requests", "quantity": "4",
                "quantity_unit": "requests", "quantity_conversion": "1",
                "selector": {"kind": "aws", "offer": "aws-ssm-global", "sku": "SKU-STEP",
                    "rate_code": "RATE-STEP", "region_code": "eu-north-1", "begin_range": "0",
                    "end_range": "Inf", "expected_product": {"sku": "SKU-STEP",
                        "productFamily": "Synthetic Support", "attributes": {"regionCode": "eu-north-1"}}}},
            {"term_id": "script_duration", "source_unit": "Hrs", "quantity": "10",
                "quantity_unit": "hours", "quantity_conversion": "1",
                "selector": {"kind": "aws", "offer": "aws-ssm-global", "sku": "SKU-SCRIPT",
                    "rate_code": "RATE-SCRIPT", "region_code": "eu-north-1", "begin_range": "0",
                    "end_range": "Inf", "expected_product": {"sku": "SKU-SCRIPT",
                        "productFamily": "Synthetic Support", "attributes": {"regionCode": "eu-north-1"}}}},
        ]}
    mapping["source_pointer"] = _composite_total_pointer(mapping)
    mapping["source_currency_pointer"] = _composite_total_currency_pointer(mapping)
    mapping["source_unit_pointer"] = _composite_total_unit_pointer(mapping)
    mappings = [mapping]
    return {"source_format": "aws_offer_v1", "source_url": URL, "date_pointer": None,
        "fetch_limits": {"max_response_bytes": 4096, "max_total_bytes": 4096,
            "max_pages": 1, "timeout_seconds": 10.0, "large_catalog_review": None},
        "parser_id": "cloud_network_benchmark.week_financial_source_adapters/v1",
        "parser_sha256": parser_sha, "mappings": mappings}


def _observed(spec, body, directory, *, forge_evidence=False):
    policy = SourceFetchPolicy.from_mapping(spec["source_format"], spec["source_url"], spec["fetch_limits"])
    page = FetchedSourcePage(requested_url=URL, final_url=URL, status=200, body=body,
        sha256=hashlib.sha256(body).hexdigest(), observed_at=NOW,
        headers={"Content-Type": "application/json"})
    parsed = parse_price_source_pages(spec["source_format"], [page], spec["mappings"],
        observed_at=NOW, date_pointer=None, source_url=URL, source_fetch_policy=policy)
    directory.mkdir(parents=True, exist_ok=True)
    raw_path = directory / "price-0.page-0.raw"
    raw_path.write_bytes(body)
    document_path = directory / "price-0.document.json"
    document_path.write_bytes(_json_bytes(parsed.document))
    policy_hash = hashlib.sha256(_json_bytes({"source_format": spec["source_format"],
        "source_url": URL, "fetch_limits": spec["fetch_limits"], "parser_id": spec["parser_id"],
        "parser_sha256": spec["parser_sha256"]})).hexdigest()
    item = {"source_url": URL, "source_format": spec["source_format"],
        "fetch_policy_sha256": policy_hash, "parser_id": spec["parser_id"],
        "parser_sha256": spec["parser_sha256"], "document_path": str(document_path),
        "document_sha256": hashlib.sha256(document_path.read_bytes()).hexdigest(),
        "selection_evidence": [dict(row) for row in parsed.selection_evidence],
        "pages": [{"requested_url": URL, "final_url": URL, "status": 200,
            "response_path": str(raw_path), "response_sha256": page.sha256,
            "response_bytes": len(body), "observed_at": NOW.isoformat(),
            "headers": dict(page.headers)}], "observed_at": NOW.isoformat(),
        "date_basis": {"field": None, "value": None}}
    if forge_evidence:
        item["selection_evidence"][0]["sku"] = "SKU-OTHER"
    replay, document, observed_at = _replay_source_observation(item=item, source=spec,
        expected_prefix="price-0", sources_root=directory, now=NOW)
    assert document == parsed.document and observed_at == NOW
    return replay


def _normalize(spec, response):
    class Transport:
        def fetch(self, source_url: str, *, timeout_seconds: float):
            assert source_url == URL and timeout_seconds <= 30
            return response

    frozen = {"prices_checked_on": "2026-11-30",
        "provider_run_envelope_templates": {"s3": {"aws": {"regions": ["eu-north-1"],
            "components": {"expiry_cleanup_support": {"amount_usd": "0.24",
                "quantity": "3", "unit": "workflow", "priced_on": "2026-11-30"}}}}}}
    return _normalize_price(frozen_price=frozen, policy_sources=[spec],
        local_derivations=[], included_components=[], official_urls=[URL],
        transport=Transport(), clock=lambda: NOW, end=END, timeout_seconds=5)


def test_v3_consumer_replays_two_raw_terms_and_sums_without_derived_rate_rounding(tmp_path):
    spec = _source_spec()
    response = _observed(spec, _catalog(), tmp_path / "entry" / "sources")
    normalized, records, checked_at, _ = _normalize(spec, response)
    assert Decimal(normalized["provider_run_envelope_templates"]["s3"]["aws"]
        ["components"]["expiry_cleanup_support"]["amount_usd"]) == Decimal("0.24")
    evidence = next(row for row in records[0]["adapter"]["selection_evidence"]
        if row.get("format") == "fixed_sum_composite_v1")
    assert [row["term_id"] for row in evidence["terms"]] == ["step", "script_duration"]
    assert checked_at == NOW


def test_v3_consumer_rejects_changed_script_term_after_parser_replay(tmp_path):
    spec = _source_spec()
    response = _observed(spec, _catalog("0.023"), tmp_path / "entry" / "sources")
    with pytest.raises(FinancialFreshnessBlocked, match="fixed sum differs"):
        _normalize(spec, response)


def test_v3_consumer_rejects_changed_receipt_selection_evidence(tmp_path):
    spec = _source_spec()
    # The receipt-side parser replay, not an outer label or normalized scalar,
    # catches altered product/SKU evidence.
    with pytest.raises(ValueError, match="selection evidence"):
        _observed(spec, _catalog(), tmp_path / "entry" / "sources", forge_evidence=True)


def test_direct_reserve_replays_raw_catalog_before_owned_ledger_lock(tmp_path, monkeypatch):
    """Cold parser work in reserve preflight is complete before its lock is owned."""
    from tests.financial_helpers import synthetic_finances
    from cloud_network_benchmark import admission

    book, plans, _card, _card_path = synthetic_finances(tmp_path, paid=False)
    request, plan = plans[0]
    spec = _source_spec()
    body = _catalog()
    lock_owned = False
    lock_calls = 0
    parser_calls = 0
    original_lock = book._lock
    original_validate = admission.validate_paid_financial_plan

    def lock_spy(*, initialize=False):
        nonlocal lock_owned, lock_calls
        fd = original_lock(initialize=initialize)
        lock_owned = True
        lock_calls += 1
        return fd

    def validate_spy(*args, **kwargs):
        nonlocal parser_calls
        assert not lock_owned, "raw catalog replay started after the owned ledger lock"
        observed = _observed(spec, body, tmp_path / "cold" / "sources")
        normalized, records, _checked_at, _until = _normalize(spec, observed)
        assert normalized and records
        parser_calls += 1
        return original_validate(*args, **kwargs)

    monkeypatch.setattr(book, "_lock", lock_spy)
    monkeypatch.setattr(admission, "validate_paid_financial_plan", validate_spy)
    decision = book.reserve(request, plan=plan)
    assert decision.status == "reserved"
    assert lock_calls == 1 and parser_calls == 1


def test_v3_evidence_capacity_uses_fresh_quota_not_frozen_highwater(tmp_path, monkeypatch):
    import shutil
    from types import SimpleNamespace
    from cloud_network_benchmark.week_financial_freshness import _validate_financial_evidence_capacity

    quota_path = tmp_path / "frozen-quota.json"
    quota_payload = {"measured_free_bytes": 10_000_000}
    quota_path.write_text(json.dumps(quota_payload))
    quota_sha = hashlib.sha256(quota_path.read_bytes()).hexdigest()
    archive = {"maximum_capsule_bytes": 1_000_000,
        "maximum_archive_bytes": 2_000_000,
        "controller_quota_free_bytes": 10_000_000,
        "controller_quota_evidence_path": str(quota_path),
        "controller_quota_evidence_sha256": quota_sha,
        "minimum_controller_free_bytes": 1024}
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(free=10_000_000))
    # Raw pages/parser documents are private receipt sidecars under the
    # authority receipt directory. The producer conservatively charges them
    # against frozen archive ceilings, fresh quota, and current local disk.
    with pytest.raises(ValueError, match="available controller user-quota reserve"):
        _validate_financial_evidence_capacity(retained_bytes=512_000,
            archive=archive, receipt_directory=tmp_path,
            current_quota_free_bytes=512_500)
    _validate_financial_evidence_capacity(retained_bytes=512_000,
        archive=archive, receipt_directory=tmp_path,
        current_quota_free_bytes=1_000_000)
    # Each sibling fits against 600 KiB by itself, but the pair does not.
    _validate_financial_evidence_capacity(retained_bytes=512_000,
        archive=archive, receipt_directory=tmp_path,
        current_quota_free_bytes=600_000)
    with pytest.raises(ValueError, match="available controller user-quota reserve"):
        _validate_financial_evidence_capacity(retained_bytes=512_000,
            archive=archive, receipt_directory=tmp_path,
            current_quota_free_bytes=600_000 - 512_000)


def test_default_catalog_observer_refreshes_source_bound_adc_with_bounded_fake_request(tmp_path, monkeypatch):
    from cloud_network_benchmark.week_financial_freshness import build_default_catalog_observer
    from cloud_network_benchmark.week_financial_source_adapters import GCP_SKU_BASE

    adc = tmp_path / "synthetic-adc.json"
    adc.write_text('{"fixture":"source-bound synthetic credentials"}\n')
    adc_sha = hashlib.sha256(adc.read_bytes()).hexdigest()
    module_path = __import__("cloud_network_benchmark.week_financial_source_adapters",
        fromlist=["__file__"]).__file__
    parser_sha = hashlib.sha256(open(module_path, "rb").read()).hexdigest()
    parser_id = "cloud_network_benchmark.week_financial_source_adapters/v1"
    source = {"source_format": "gcp_billing_sku_v1", "source_url": f"{GCP_SKU_BASE}/service-test/skus",
        "date_pointer": "/source/effective_time", "mappings": [],
        "fetch_limits": {"max_response_bytes": 4096, "max_total_bytes": 4096,
            "max_pages": 1, "timeout_seconds": 10.0, "large_catalog_review": None},
        "parser_id": parser_id, "parser_sha256": parser_sha}
    fx = {"source_format": "ecb_daily_xml_v1", "source_url": "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml",
        "parser_id": parser_id, "parser_sha256": parser_sha}
    profile = {"source_credentials_file": str(adc), "source_credentials_sha256": adc_sha,
        "expected_source_principal": "synthetic-user@example.invalid"}
    settings = {"week_financial_observation": {"price_sources": [source], "fx_source": fx,
        "gcp_auth_profile": profile}, "archive_sink": {
            "source_credentials_file": str(adc),
            "expected_source_principal": profile["expected_source_principal"]}}
    policy = {"price_sources": [source], "fx_source": fx}
    calls = {"status": [], "adc": [], "refresh": []}

    class Response:
        status = 200
        def close(self):
            calls["status"].append("closed")

    class Session:
        def mount(self, _url, adapter):
            assert adapter.max_retries == 0
        def request(self, method, url, **kwargs):
            calls["status"].append((method, url, kwargs.get("timeout")))
            return Response()

    class Request:
        def __init__(self, session=None):
            self.session = session or Session()
        def __call__(self, url, method="GET", body=None, headers=None, **kwargs):
            return self.session.request(method, url, data=body, headers=headers, **kwargs)

    class HTTPAdapter:
        def __init__(self, *, max_retries):
            self.max_retries = max_retries
        def send(self, request, **kwargs):
            return Response()

    class Credentials:
        token = "synthetic-token-never-persisted"
        def refresh(self, request):
            calls["refresh"].append(True)
            response = request("https://oauth2.googleapis.com/token", method="POST",
                body=b"synthetic", headers={})
            assert response.status == 200

    google = ModuleType("google")
    auth = ModuleType("google.auth")
    auth.load_credentials_from_file = lambda path, scopes: (calls["adc"].append((path, scopes)) or Credentials(), None)
    auth.exceptions = ModuleType("google.auth.exceptions")
    auth.exceptions.TransportError = type("TransportError", (Exception,), {})
    google.auth = auth
    transport = ModuleType("google.auth.transport")
    request_module = ModuleType("google.auth.transport.requests")
    request_module.Request = Request
    transport.requests = request_module
    auth.transport = transport
    requests = ModuleType("requests")
    adapters = ModuleType("requests.adapters")
    adapters.HTTPAdapter = HTTPAdapter
    requests.adapters = adapters
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.auth", auth)
    monkeypatch.setitem(sys.modules, "google.auth.exceptions", auth.exceptions)
    monkeypatch.setitem(sys.modules, "google.auth.transport", transport)
    monkeypatch.setitem(sys.modules, "google.auth.transport.requests", request_module)
    monkeypatch.setitem(sys.modules, "requests", requests)
    monkeypatch.setitem(sys.modules, "requests.adapters", adapters)
    monkeypatch.setattr("cloud_network_benchmark.gcs_archive._safe_source_adc",
        lambda path, principal: calls["adc"].append((str(path), principal)))
    observer = build_default_catalog_observer(settings=settings, policy=policy,
        clock=lambda: NOW, fetch=lambda *_args: None)
    token = observer._gcp_token_provider()
    assert token == "synthetic-token-never-persisted"
    assert calls["refresh"] == [True]
    assert len(calls["status"]) == 1
    method, url, timeout = calls["status"][0]
    assert (method, url) == ("POST", "https://oauth2.googleapis.com/token")
    assert 0 < timeout <= 10
    assert calls["adc"] and calls["adc"][-1][0] == str(adc)
    assert token not in json.dumps(settings) and token not in adc.read_text()
