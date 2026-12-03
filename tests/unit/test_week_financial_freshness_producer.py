from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest

from cloud_network_benchmark.week_financial_freshness import (
    FinancialFreshnessBlocked,
    PublicResponse,
    UrllibPublicTransport,
    _entry_cleanup_horizon,
    _normalize_fx,
    _normalize_price,
)


class NoCallFixtureTransport:
    """Records exact allowlisted calls and returns fixed source-body bytes."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def fetch(self, source_url, *, timeout_seconds):
        self.calls.append((source_url, timeout_seconds))
        return PublicResponse(final_url=source_url, body=self.responses[source_url])


NOW = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
END = NOW + timedelta(hours=2)


def test_frozen_cleanup_horizon_uses_next_distinct_launch_or_approved_upper():
    first = {"entry_id": "slot-a-s1", "launch_at": "2026-12-01T10:00:00Z",
        "workflow_lifetime_cap_seconds": 3600}
    sibling = {"entry_id": "slot-a-s3", "launch_at": "2026-12-01T10:00:00Z",
        "workflow_lifetime_cap_seconds": 3600}
    last = {"entry_id": "slot-b-s1", "launch_at": "2026-12-01T11:15:00Z",
        "workflow_lifetime_cap_seconds": 3600}
    authority = {"campaign_entries": [first, sibling, last],
        "validity_utc": {"not_after_utc": "2026-12-01T12:45:00Z"}}

    assert _entry_cleanup_horizon(authority, first) == datetime(2026, 12, 1, 11, 15, tzinfo=timezone.utc)
    assert _entry_cleanup_horizon(authority, last) == datetime(2026, 12, 1, 12, 45, tzinfo=timezone.utc)


def test_real_transport_redirect_handler_never_follows_unapproved_target():
    handler = UrllibPublicTransport._RejectRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://unapproved.invalid/") is None


def test_real_transport_bounds_total_body_time_for_trickling_response(monkeypatch):
    import cloud_network_benchmark.week_financial_freshness as freshness

    class ControlledMonotonic:
        value = 0.0

        def __call__(self):
            return self.value

    monotonic = ControlledMonotonic()

    class TricklingResponse:
        reads = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def geturl(self):
            return "https://fixture.invalid/data"

        def read1(self, size):
            assert 0 < size <= UrllibPublicTransport._READ_CHUNK_BYTES
            self.reads += 1
            monotonic.value += 0.4
            return b"{"  # Continues making progress without completing the response.

        def read(self, _size):
            raise AssertionError("the transport must use a single underlying read operation")

    response = TricklingResponse()

    class Opener:
        def open(self, _request, *, timeout):
            assert timeout == 1
            return response

    monkeypatch.setattr(freshness, "build_opener", lambda _handler: Opener())
    transport = UrllibPublicTransport(monotonic=monotonic)
    with pytest.raises(TimeoutError, match="total body-read time bound"):
        transport.fetch("https://fixture.invalid/data", timeout_seconds=1)
    assert response.reads == 3


def test_real_transport_fails_closed_without_single_read_operation(monkeypatch):
    import cloud_network_benchmark.week_financial_freshness as freshness

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def geturl(self):
            return "https://fixture.invalid/data"

        def read(self, _size):
            raise AssertionError("must not fall back to potentially unbounded read")

    class Opener:
        def open(self, _request, *, timeout):
            return Response()

    monkeypatch.setattr(freshness, "build_opener", lambda _handler: Opener())
    with pytest.raises(ValueError, match="required single-read operation"):
        UrllibPublicTransport(monotonic=lambda: 0).fetch(
            "https://fixture.invalid/data", timeout_seconds=1)


def test_source_json_duplicate_keys_and_nonfinite_tokens_are_rejected():
    from cloud_network_benchmark.week_financial_freshness import _source_response

    url = "https://fixture.invalid/data"
    for body in (b'{"date":"2026-11-30","date":"2026-11-29"}',
            b'{"date":"2026-11-30","rate":NaN}'):
        transport = NoCallFixtureTransport({url: body})
        with pytest.raises(FinancialFreshnessBlocked, match="valid JSON"):
            _source_response(transport, url, timeout_seconds=4,
                clock=lambda: NOW, end=END)
        assert transport.calls == [(url, 4)]


def _price_fixture(*, compute_rate="0.02"):
    root = "/providers/aws/components"
    frozen = {
        "prices_checked_on": "2026-10-01",
        "providers": {"aws": {"components": {
            "compute": {"amount_usd": "2.0000", "quantity": "100", "unit": "VM-hours",
                "priced_on": "2026-10-01"},
            "disks": {"amount_usd": "0.2000", "quantity": "2000", "unit": "GiB-months"},
            "addresses": {"amount_usd": "0.1000", "quantity": "1", "unit": "address"},
            "traffic_export": {"amount_usd": "1.0000", "quantity": "1", "unit": "workflow"},
            "expiry_cleanup_support": {"amount_usd": "0.2000", "quantity": "1", "unit": "workflow"},
            "tax": {"amount_usd": "0.0000", "quantity": "1", "unit": "local declaration"},
            "uncertainty": {"amount_usd": "1.0500", "quantity": "1", "unit": "workflow margin"},
        }}},
    }
    urls = ["https://fixture.invalid/aws-price", "https://fixture.invalid/other-price"]
    sources = [
        {"source_url": urls[0], "date_pointer": "/effectiveDate", "mappings": [{
            "cost_pointer": f"{root}/compute/amount_usd",
            "source_pointer": "/computeHourlyUsd", "source_currency": "USD",
            "source_currency_pointer": "/currency", "source_unit": "USD/VM-hour",
            "source_unit_pointer": "/computeUnit",
            "quantity": "100", "quantity_unit": "VM-hour", "quantity_conversion": "1",
            "rounding": "exact"}]},
        {"source_url": urls[1], "date_pointer": "/publicationDate", "mappings": [
            {"cost_pointer": f"{root}/disks/amount_usd", "source_pointer": "/diskMonthlyUsd",
                "source_currency": "USD", "source_currency_pointer": "/currency",
                "source_unit": "USD/GiB-month", "source_unit_pointer": "/diskUnit",
                "quantity": "2000", "quantity_unit": "GiB-month", "quantity_conversion": "1",
                "rounding": "exact"},
            {"cost_pointer": f"{root}/addresses/amount_usd", "source_pointer": "/addressWorkflowUsd",
                "source_currency": "USD", "source_currency_pointer": "/currency",
                "source_unit": "USD/address", "source_unit_pointer": "/addressUnit",
                "quantity": "1", "quantity_unit": "address", "quantity_conversion": "1",
                "rounding": "exact"},
            {"cost_pointer": f"{root}/traffic_export/amount_usd", "source_pointer": "/transferWorkflowUsd",
                "source_currency": "USD", "source_currency_pointer": "/currency",
                "source_unit": "USD/workflow", "source_unit_pointer": "/workflowUnit",
                "quantity": "1", "quantity_unit": "workflow", "quantity_conversion": "1",
                "rounding": "exact"},
            {"cost_pointer": f"{root}/expiry_cleanup_support/amount_usd", "source_pointer": "/supportWorkflowUsd",
                "source_currency": "USD", "source_currency_pointer": "/currency",
                "source_unit": "USD/workflow", "source_unit_pointer": "/workflowUnit",
                "quantity": "1", "quantity_unit": "workflow", "quantity_conversion": "1",
                "rounding": "exact"}]},
    ]
    # Tax and uncertainty are frozen local derivations, never invented vendor fields.
    basis = [f"{root}/{name}/amount_usd" for name in (
        "compute", "disks", "addresses", "traffic_export", "expiry_cleanup_support")]
    derivations = [
        {"cost_pointer": f"{root}/tax/amount_usd", "basis_cost_pointers": basis,
            "multiplier": "0", "rounding": "exact"},
        {"cost_pointer": f"{root}/uncertainty/amount_usd", "basis_cost_pointers": [*basis,
            f"{root}/tax/amount_usd"], "multiplier": "0.30", "rounding": "exact"},
    ]
    transport = NoCallFixtureTransport({
        urls[0]: (f'{{"effectiveDate":"2020-04-03T00:00:00Z","currency":"USD",'
            f'"computeUnit":"USD/VM-hour","computeHourlyUsd":"{compute_rate}"}}').encode(),
        urls[1]: b'{"publicationDate":"2021-08-11","currency":"USD","diskUnit":"USD/GiB-month",'
            b'"addressUnit":"USD/address","workflowUnit":"USD/workflow","diskMonthlyUsd":"0.0001",'
            b'"addressWorkflowUsd":"0.1000","transferWorkflowUsd":"1.0000","supportWorkflowUsd":"0.2000"}',
    })
    return frozen, urls, sources, derivations, transport


def _three_provider_fixture():
    components = {
        "compute": ("0.02", "100", "USD/VM-hour", "VM-hour"),
        "disks": ("0.0001", "2000", "USD/GiB-month", "GiB-month"),
        "addresses": ("0.1", "1", "USD/address", "address"),
        "traffic_export": ("0.5", "2", "USD/workflow", "workflow"),
        "expiry_cleanup_support": ("0.2", "1", "USD/workflow", "workflow"),
    }
    config_ids = ("exp-001-short", "exp-002-short")
    frozen = {"prices_checked_on": "2026-10-01", "currency": "USD",
        "provider_run_envelope_templates": {config_id: {} for config_id in config_ids}}
    urls, source_specs, response_map, derivations = [], [], {}, []
    included = []
    for provider in ("aws", "azure", "gcp"):
        price_url = f"https://fixture.invalid/{provider}-catalog"
        urls.append(price_url)
        source_mapping = []
        rates = {}
        names = [name for name in components if not (provider == "gcp" and name == "expiry_cleanup_support")]
        for component in names:
            rate, _, unit, _ = components[component]
            rates[component] = {"currency": "USD", "unit": unit, "rate": rate}
        for config_id in config_ids:
            costs = {}
            paid_pointers = []
            for component in names:
                rate, quantity, unit, quantity_unit = components[component]
                amount = Decimal(rate) * Decimal(quantity)
                pointer = f"/provider_run_envelope_templates/{config_id}/{provider}/components/{component}/amount_usd"
                costs[component] = {"amount_usd": str(amount), "quantity": quantity,
                    "unit": quantity_unit, "inclusion_rule": f"fixture reviewed {component}",
                    "funding_bucket": component if component in {"tax", "uncertainty"} else "primary"}
                source_mapping.append({"cost_pointer": pointer,
                    "source_pointer": f"/rates/{component}/rate", "source_currency": "USD",
                    "source_currency_pointer": f"/rates/{component}/currency",
                    "source_unit": unit, "source_unit_pointer": f"/rates/{component}/unit",
                    "quantity": quantity, "quantity_unit": quantity_unit,
                    "quantity_conversion": "1", "rounding": "exact"})
                paid_pointers.append(pointer)
            if provider == "gcp":
                costs["expiry_cleanup_support"] = {"amount_usd": "0", "quantity": "1",
                    "unit": "included provider API", "inclusion_rule": "included in priced GCP resources",
                    "funding_bucket": "primary"}
            tax_pointer = f"/provider_run_envelope_templates/{config_id}/{provider}/components/tax/amount_usd"
            uncertainty_pointer = f"/provider_run_envelope_templates/{config_id}/{provider}/components/uncertainty/amount_usd"
            costs["tax"] = {"amount_usd": "0", "quantity": "1", "unit": "local tax declaration",
                "inclusion_rule": "explicit frozen tax derivation", "funding_bucket": "tax"}
            uncertainty_basis = [*paid_pointers]
            if provider == "gcp":
                uncertainty_basis.append(f"/provider_run_envelope_templates/{config_id}/gcp/components/expiry_cleanup_support/amount_usd")
            costs["uncertainty"] = {"amount_usd": str(sum(
                (Decimal(component["amount_usd"]) for name, component in costs.items()
                    if name not in {"tax", "uncertainty"}), Decimal(0)) * Decimal("0.30")),
                "quantity": "1", "unit": "workflow uncertainty",
                "inclusion_rule": "explicit frozen 30 percent derivation", "funding_bucket": "uncertainty"}
            templates = frozen["provider_run_envelope_templates"][config_id]
            templates[provider] = {"envelope_id": f"{config_id}-{provider}", "provider": provider,
                "priced_on": "2026-10-01", "source_kind": "provider-price-input",
                "regions": ["region-fixture"], "unit_basis": "one-two-vm-provider-run",
                "components": costs, "result_transfer": {"enabled": False}}
            derivations.extend([
                {"cost_pointer": tax_pointer, "basis_cost_pointers": paid_pointers,
                    "multiplier": "0", "rounding": "exact"},
                {"cost_pointer": uncertainty_pointer,
                    "basis_cost_pointers": [*uncertainty_basis, tax_pointer],
                    "multiplier": "0.30", "rounding": "exact"},
            ])
            if provider == "gcp":
                included.append({"cost_pointer": f"/provider_run_envelope_templates/{config_id}/gcp/components/expiry_cleanup_support/amount_usd",
                    "provider": "gcp",
                    "reason": "native expiry and cleanup use provider APIs; resource charges are priced above",
                    "included_in_cost_pointers": paid_pointers})
        source_specs.append({"source_url": price_url, "date_pointer": "/publicationDate",
            "mappings": source_mapping})
        response_map[price_url] = (
            '{"publicationDate":"2025-11-29","rates":' +
            json.dumps(rates, sort_keys=True, separators=(",", ":")) + "}").encode()
    return frozen, urls, source_specs, derivations, included, NoCallFixtureTransport(response_map)


def test_three_provider_fixture_supports_only_evidence_bound_gcp_included_support():
    frozen, urls, sources, derivations, included, transport = _three_provider_fixture()
    normalized, evidence, _, _ = _normalize_price(frozen_price=frozen,
        policy_sources=sources, local_derivations=derivations,
        included_components=included, official_urls=urls, transport=transport,
        clock=lambda: NOW, end=END, timeout_seconds=4)

    assert len(transport.calls) == 3
    assert {item["source_url"] for item in evidence} == set(urls)
    for config_id in ("exp-001-short", "exp-002-short"):
        templates = normalized["provider_run_envelope_templates"][config_id]
        for provider in ("aws", "azure"):
            entries = templates[provider]["components"]
            assert entries["expiry_cleanup_support"]["amount_usd"] == "0.2"
            assert entries["tax"]["amount_usd"] == "0"
        gcp = templates["gcp"]["components"]
        assert gcp["expiry_cleanup_support"]["amount_usd"] == "0"
        assert gcp["tax"]["amount_usd"] == "0"
        assert Decimal(gcp["uncertainty"]["amount_usd"]) == Decimal("0.99")

    bad = json.loads(json.dumps(frozen))
    bad["provider_run_envelope_templates"]["exp-001-short"]["gcp"]["components"]["expiry_cleanup_support"]["amount_usd"] = "0.01"
    bad["provider_run_envelope_templates"]["exp-001-short"]["gcp"]["components"]["uncertainty"]["amount_usd"] = "0.993"
    with pytest.raises(FinancialFreshnessBlocked, match="exactly zero"):
        _normalize_price(frozen_price=bad, policy_sources=sources,
            local_derivations=derivations, included_components=included,
            official_urls=urls, transport=transport, clock=lambda: NOW,
            end=END, timeout_seconds=4)

    bad_inclusion = [{**included[0],
        "cost_pointer": "/provider_run_envelope_templates/exp-001-short/gcp/components/compute/amount_usd"}]
    with pytest.raises(FinancialFreshnessBlocked, match="frozen GCP cleanup-support"):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=bad_inclusion,
            official_urls=urls, transport=transport, clock=lambda: NOW,
            end=END, timeout_seconds=4)

    bad_config = [{**included[0], "cost_pointer":
        "/provider_run_envelope_templates/unknown-config/gcp/components/expiry_cleanup_support/amount_usd"}]
    with pytest.raises(FinancialFreshnessBlocked):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=bad_config,
            official_urls=urls, transport=transport, clock=lambda: NOW,
            end=END, timeout_seconds=4)

    bad_provider = [{**included[0], "provider": "aws"}]
    with pytest.raises(FinancialFreshnessBlocked):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=bad_provider,
            official_urls=urls, transport=transport, clock=lambda: NOW,
            end=END, timeout_seconds=4)

    wrong_template_basis = [{**included[0], "included_in_cost_pointers": [
        "/provider_run_envelope_templates/exp-002-short/gcp/components/compute/amount_usd"]}]
    with pytest.raises(FinancialFreshnessBlocked, match="same template/provider"):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=wrong_template_basis,
            official_urls=urls, transport=transport, clock=lambda: NOW,
            end=END, timeout_seconds=4)


def test_fresh_retrieval_normalizes_old_distinct_publication_dates_and_workflow_cost():
    frozen, urls, sources, derivations, transport = _price_fixture()
    normalized, evidence, observed_at, valid_until = _normalize_price(
        frozen_price=frozen, policy_sources=sources, local_derivations=derivations, included_components=[],
        official_urls=urls, transport=transport, clock=lambda: NOW, end=END,
        timeout_seconds=4)

    assert len(transport.calls) == 2
    assert normalized["prices_checked_on"] == "2026-12-01"
    assert normalized["providers"]["aws"]["components"]["compute"]["priced_on"] == "2026-12-01"
    assert normalized["providers"]["aws"]["components"]["compute"]["amount_usd"] == "2.0000"
    assert normalized["providers"]["aws"]["components"]["tax"]["amount_usd"] == "0.0000"
    assert normalized["providers"]["aws"]["components"]["uncertainty"]["amount_usd"] == "1.0500"
    assert [row["date_basis"]["value"] for row in evidence] == [
        "2020-04-03T00:00:00Z", "2021-08-11"]
    assert all(row["observed_at"] == NOW for row in evidence)
    assert observed_at == NOW and valid_until == NOW + timedelta(seconds=86_400)


def test_price_catalog_without_publication_date_uses_only_observed_http_time():
    frozen, urls, sources, derivations, transport = _price_fixture()
    sources[0]["date_pointer"] = None
    transport.responses[urls[0]] = (b'{"currency":"USD","computeUnit":"USD/VM-hour",'
        b'"computeHourlyUsd":"0.02"}')
    normalized, evidence, checked_at, _ = _normalize_price(
        frozen_price=frozen, policy_sources=sources, local_derivations=derivations,
        included_components=[], official_urls=urls, transport=transport,
        clock=lambda: NOW, end=END, timeout_seconds=4)

    assert evidence[0]["date_basis"] == {"field": None, "value": None}
    assert evidence[0]["observed_at"] == NOW
    assert checked_at == NOW and normalized["prices_checked_on"] == "2026-12-01"

    del sources[0]["date_pointer"]
    with pytest.raises(FinancialFreshnessBlocked, match="unsupported fields"):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=[],
            official_urls=urls, transport=transport, clock=lambda: NOW,
            end=END, timeout_seconds=4)


def test_cross_midnight_sources_bind_checked_at_to_latest_observation():
    frozen, urls, sources, derivations, transport = _price_fixture()
    times = iter((datetime(2026, 12, 1, 23, 59, tzinfo=timezone.utc),
        datetime(2026, 12, 2, 0, 1, tzinfo=timezone.utc)))
    latest = datetime(2026, 12, 2, 0, 1, tzinfo=timezone.utc)
    normalized, evidence, checked_at, valid_until = _normalize_price(
        frozen_price=frozen, policy_sources=sources, local_derivations=derivations, included_components=[],
        official_urls=urls, transport=transport, clock=lambda: next(times),
        end=latest + timedelta(hours=1), timeout_seconds=4)

    assert normalized["prices_checked_on"] == "2026-12-02"
    assert checked_at == latest == max(item["observed_at"] for item in evidence)
    assert valid_until == min(item["valid_until"] for item in evidence)


def test_changed_unit_rate_blocks_against_frozen_workflow_total():
    frozen, urls, sources, derivations, transport = _price_fixture(compute_rate="0.021")
    with pytest.raises(FinancialFreshnessBlocked, match="unit price times approved quantity"):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=[], official_urls=urls, transport=transport,
            clock=lambda: NOW, end=END, timeout_seconds=4)


def test_exact_rounding_preserves_valid_sub_four_decimal_catalog_total():
    url = "https://fixture.invalid/high-precision"
    frozen = {"prices_checked_on": "2026-10-01", "amount_usd": "0.000013"}
    sources = [{"source_url": url, "date_pointer": "/date", "mappings": [{
        "cost_pointer": "/amount_usd", "source_pointer": "/rate",
        "source_currency": "USD", "source_currency_pointer": "/currency",
        "source_unit": "USD/workflow", "source_unit_pointer": "/unit",
        "quantity": "1", "quantity_unit": "workflow", "quantity_conversion": "1",
        "rounding": "exact"}]}]
    transport = NoCallFixtureTransport({url:
        b'{"date":"2026-11-30","currency":"USD","unit":"USD/workflow","rate":"0.000013"}'})
    normalized, _, _, _ = _normalize_price(frozen_price=frozen,
        policy_sources=sources, local_derivations=[], included_components=[], official_urls=[url],
        transport=transport, clock=lambda: NOW, end=END, timeout_seconds=4)
    assert normalized["amount_usd"] == "0.000013"


def test_stale_source_fetch_and_redirect_fail_closed_without_retry():
    frozen, urls, sources, derivations, transport = _price_fixture()
    stale = NOW - timedelta(seconds=90_000)
    with pytest.raises(FinancialFreshnessBlocked, match="original cleanup end"):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=[], official_urls=urls, transport=transport,
            clock=lambda: stale, end=END, timeout_seconds=4)
    assert len(transport.calls) == 1

    class RedirectedTransport:
        def __init__(self):
            self.calls = []

        def fetch(self, source_url, *, timeout_seconds):
            self.calls.append(source_url)
            return PublicResponse(final_url="https://unapproved.invalid/redirect", body=b"{}")

    redirected = RedirectedTransport()
    with pytest.raises(FinancialFreshnessBlocked, match="allowlisted"):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=[], official_urls=urls, transport=redirected,
            clock=lambda: NOW, end=END, timeout_seconds=4)
    assert len(redirected.calls) == 1


def test_nonfinite_quantity_and_future_publication_date_fail_closed():
    frozen, urls, sources, derivations, transport = _price_fixture()
    sources[0]["mappings"][0]["quantity"] = "NaN"
    with pytest.raises(FinancialFreshnessBlocked):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=[], official_urls=urls, transport=transport,
            clock=lambda: NOW, end=END, timeout_seconds=4)


def test_future_by_less_than_five_minutes_and_vendor_tax_mapping_are_rejected():
    frozen, urls, sources, derivations, transport = _price_fixture()
    transport.responses[urls[0]] = (b'{"effectiveDate":"2026-12-01T10:04:00Z","currency":"USD",'
        b'"computeUnit":"USD/VM-hour","computeHourlyUsd":"0.02"}')
    with pytest.raises(FinancialFreshnessBlocked):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=[], official_urls=urls, transport=transport,
            clock=lambda: NOW, end=END, timeout_seconds=4)

    frozen, urls, sources, derivations, transport = _price_fixture()
    transport.responses[urls[0]] = (b'{"effectiveDate":"2026-11-30garbage","currency":"USD",'
        b'"computeUnit":"USD/VM-hour","computeHourlyUsd":"0.02"}')
    with pytest.raises(FinancialFreshnessBlocked):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=[], official_urls=urls, transport=transport,
            clock=lambda: NOW, end=END, timeout_seconds=4)

    frozen, urls, sources, derivations, transport = _price_fixture()
    frozen["providers"]["aws"]["components"]["tax"] = {
        "amount_usd": "0.1000", "quantity": "1", "unit": "workflow"}
    sources[0]["mappings"].append({"cost_pointer": "/providers/aws/components/tax/amount_usd",
        "source_pointer": "/computeHourlyUsd", "source_currency": "USD",
        "source_currency_pointer": "/currency", "source_unit": "USD/VM-hour",
        "source_unit_pointer": "/computeUnit", "quantity": "5", "quantity_unit": "VM-hour",
        "quantity_conversion": "1", "rounding": "exact"})
    with pytest.raises(FinancialFreshnessBlocked, match="tax and uncertainty"):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=[], official_urls=urls, transport=transport,
            clock=lambda: NOW, end=END, timeout_seconds=4)

    frozen, urls, sources, derivations, transport = _price_fixture()
    transport.responses[urls[0]] = b'{"effectiveDate":"2020-04-03T00:00:00Z","currency":"EUR",' \
        b'"computeUnit":"USD/VM-hour","computeHourlyUsd":"0.02"}'
    with pytest.raises(FinancialFreshnessBlocked, match="raw source currency/unit"):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=[], official_urls=urls, transport=transport,
            clock=lambda: NOW, end=END, timeout_seconds=4)

    frozen, urls, sources, derivations, transport = _price_fixture()
    transport.responses[urls[1]] = b'{"publicationDate":"2027-01-01","catalogRevision":"fixture"}'
    with pytest.raises(FinancialFreshnessBlocked):
        _normalize_price(frozen_price=frozen, policy_sources=sources,
            local_derivations=derivations, included_components=[], official_urls=urls, transport=transport,
            clock=lambda: NOW, end=END, timeout_seconds=4)


def test_inverse_fx_pair_uses_decimal_reciprocal_without_changing_bound():
    url = "https://fixture.invalid/fx"
    transport = NoCallFixtureTransport({url:
        b'{"date":"2026-11-29","base":"EUR","quote":"USD","rate":"1.1"}'})
    frozen = {"checked_at": "2026-10-01T00:00:00Z", "valid_until": "2026-10-02T00:00:00Z",
        "conservative_eur_per_unit": "0.92"}
    policy = {"source_url": url, "date_pointer": "/date", "rate_pointer": "/rate",
        "base_currency_pointer": "/base", "quote_currency_pointer": "/quote",
        "quote_direction": "USD_PER_EUR", "max_asof_age_seconds": 5 * 86_400}

    normalized, evidence = _normalize_fx(frozen_fx=frozen, policy=policy,
        official_urls=[url], transport=transport, clock=lambda: NOW,
        end=END, timeout_seconds=4)

    assert normalized["checked_at"] == NOW.isoformat()
    assert normalized["conservative_eur_per_unit"] == "0.92"
    assert evidence["date_basis"]["value"] == "2026-11-29"
    assert evidence["rate_basis"] == {"field": "/rate", "value": "1.1"}
    assert evidence["normalized_eur_per_usd"] == str(Decimal(1) / Decimal("1.1"))


def test_fresh_fx_http_rejects_asof_rate_older_than_approved_holiday_bound():
    url = "https://fixture.invalid/fx"
    transport = NoCallFixtureTransport({url:
        b'{"date":"2026-10-01","base":"EUR","quote":"USD","rate":"1.1"}'})
    frozen = {"checked_at": "2026-10-01T00:00:00Z", "valid_until": "2026-10-02T00:00:00Z",
        "conservative_eur_per_unit": "0.92"}
    policy = {"source_url": url, "date_pointer": "/date", "rate_pointer": "/rate",
        "base_currency_pointer": "/base", "quote_currency_pointer": "/quote",
        "quote_direction": "USD_PER_EUR", "max_asof_age_seconds": 5 * 86_400}

    with pytest.raises(FinancialFreshnessBlocked, match="older than its approved bound"):
        _normalize_fx(frozen_fx=frozen, policy=policy, official_urls=[url],
            transport=transport, clock=lambda: NOW, end=END, timeout_seconds=4)


@pytest.mark.parametrize("body", [
    b'{"date":"2026-11-29","base":"EUR","quote":"USD","rate":"NaN"}',
    b'{"date":"2026-11-29","base":"GBP","quote":"USD","rate":"1.1"}',
])
def test_nonfinite_or_unknown_fx_pair_is_rejected(body):
    url = "https://fixture.invalid/fx"
    transport = NoCallFixtureTransport({url: body})
    frozen = {"checked_at": "2026-10-01T00:00:00Z", "valid_until": "2026-10-02T00:00:00Z",
        "conservative_eur_per_unit": "0.92"}
    policy = {"source_url": url, "date_pointer": "/date", "rate_pointer": "/rate",
        "base_currency_pointer": "/base", "quote_currency_pointer": "/quote",
        "quote_direction": "USD_PER_EUR", "max_asof_age_seconds": 5 * 86_400}
    with pytest.raises(FinancialFreshnessBlocked):
        _normalize_fx(frozen_fx=frozen, policy=policy, official_urls=[url],
            transport=transport, clock=lambda: NOW, end=END, timeout_seconds=4)
