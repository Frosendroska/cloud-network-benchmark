"""Pure parsers for activation-bound WEEK public price and FX source pages.

This module performs no I/O. Callers fetch each approved response through an
injected transport, retain/hash the exact body, and pass the body and frozen
selection policy here. The consumer can reparse the same bytes and compare the
canonical document and selection evidence before using a quote.

The supported source formats intentionally match the retained O22 reader:
AWS Price List offer JSON, Azure Retail API JSON, Google Cloud Billing SKU JSON,
and ECB daily XML. This module selects only explicit rows; it does not invent
SKU, region, currency, unit, quantity, or tax assumptions.
"""
from __future__ import annotations

import json
import hashlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence
from urllib.parse import parse_qs, urlencode, urlsplit
from decimal import ROUND_CEILING


MAX_SOURCE_PAGE_BYTES = 4 * 1024 * 1024
MAX_BOUNDED_CATALOG_BYTES = 400_000_000
MAX_SOURCE_PAGES = 12
MAX_SOURCE_TIMEOUT_SECONDS = 10.0
PRICE_FORMATS = frozenset({"aws_offer_v1", "azure_retail_v1", "gcp_billing_sku_v1"})
FX_FORMATS = frozenset({"ecb_daily_xml_v1"})
AWS_OFFER_URLS = {
    "aws-ec2": "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/eu-north-1/index.json",
    "aws-vpc": "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonVPC/current/eu-north-1/index.json",
    "aws-ssm-global": "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSSystemsManager/current/index.json",
    "aws-transfer": "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSDataTransfer/current/index.json",
}
AZURE_RETAIL_URL = "https://prices.azure.com/api/retail/prices"
GCP_SKU_BASE = "https://cloudbilling.googleapis.com/v1/services"
ECB_DAILY_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"


class SourceAdapterError(ValueError):
    """A source page does not match the exact frozen selection policy."""


@dataclass(frozen=True)
class ParsedFinancialSource:
    document: dict[str, Any]
    selection_evidence: tuple[dict[str, Any], ...]

    def as_dict(self) -> dict[str, Any]:
        return {"document": self.document,
            "selection_evidence": [dict(row) for row in self.selection_evidence]}


@dataclass(frozen=True)
class SourceFetchPolicy:
    """Explicit source-bound limits for a single official catalog endpoint.

    The defaults preserve the normal 4 MiB body/collection bound. A larger
    catalog requires a bound review record in the hashed source policy and a
    separate private-evidence capacity at least as large as the total bytes.
    The 400 MB ceiling matches the retained O22 collector's finite body bound;
    it is not a recommended or automatically selected value.
    """

    source_format: str
    source_url: str
    max_response_bytes: int = MAX_SOURCE_PAGE_BYTES
    max_total_bytes: int = MAX_SOURCE_PAGE_BYTES
    max_pages: int = 1
    timeout_seconds: float = MAX_SOURCE_TIMEOUT_SECONDS
    large_catalog_review: Mapping[str, Any] | None = None

    @classmethod
    def from_mapping(cls, source_format: str, source_url: str,
            value: Mapping[str, Any]) -> "SourceFetchPolicy":
        if not isinstance(value, Mapping) or set(value) != {
                "max_response_bytes", "max_total_bytes", "max_pages", "timeout_seconds",
                "large_catalog_review"}:
            raise SourceAdapterError("source fetch limits have unsupported or missing fields")
        result = cls(source_format=source_format, source_url=source_url,
            max_response_bytes=value["max_response_bytes"],
            max_total_bytes=value["max_total_bytes"], max_pages=value["max_pages"],
            timeout_seconds=value["timeout_seconds"],
            large_catalog_review=value["large_catalog_review"])
        result.validate()
        return result

    def validate(self) -> None:
        if self.source_format not in PRICE_FORMATS | FX_FORMATS:
            raise SourceAdapterError("unsupported source format in fetch policy")
        if (type(self.max_response_bytes) is not int or type(self.max_total_bytes) is not int
                or not 1 <= self.max_response_bytes <= MAX_BOUNDED_CATALOG_BYTES
                or not self.max_response_bytes <= self.max_total_bytes <= MAX_BOUNDED_CATALOG_BYTES):
            raise SourceAdapterError("source byte limits are outside the finite 400 MB collection bound")
        if type(self.max_pages) is not int or not 1 <= self.max_pages <= MAX_SOURCE_PAGES:
            raise SourceAdapterError("source page count exceeds the retained 12-page bound")
        if type(self.timeout_seconds) not in {int, float} or not 0 < self.timeout_seconds <= MAX_SOURCE_TIMEOUT_SECONDS:
            raise SourceAdapterError("source timeout exceeds the existing 10-second observer bound")
        if self.max_response_bytes > MAX_SOURCE_PAGE_BYTES or self.max_total_bytes > MAX_SOURCE_PAGE_BYTES:
            review = self.large_catalog_review
            if (not isinstance(review, Mapping)
                    or set(review) != {"evidence_id", "sha256", "scratch_limit_bytes"}
                    or not isinstance(review.get("evidence_id"), str) or not review["evidence_id"].strip()
                    or not isinstance(review.get("sha256"), str)
                    or len(review["sha256"]) != 64
                    or any(char not in "0123456789abcdef" for char in review["sha256"])
                    or type(review.get("scratch_limit_bytes")) is not int
                    or review["scratch_limit_bytes"] < self.max_total_bytes):
                raise SourceAdapterError("large catalog requires a source-bound review and private scratch capacity")
        elif self.large_catalog_review is not None:
            raise SourceAdapterError("large catalog review cannot silently alter the default 4 MiB bound")
        if self.source_format == "aws_offer_v1":
            if self.source_url not in AWS_OFFER_URLS.values():
                raise SourceAdapterError("AWS URL is outside the retained official offer endpoint set")
            if self.max_pages != 1:
                raise SourceAdapterError("AWS offer source is one document, not a paginated catalog")
        elif self.source_format == "azure_retail_v1":
            if self.source_url != AZURE_RETAIL_URL:
                raise SourceAdapterError("Azure URL differs from the retained Retail API endpoint")
            if self.max_pages > 3:
                raise SourceAdapterError("Azure page count exceeds the retained three-page bound")
        elif self.source_format == "gcp_billing_sku_v1":
            parsed = urlsplit(self.source_url)
            if (parsed.scheme != "https" or parsed.netloc != "cloudbilling.googleapis.com"
                    or parsed.query or parsed.fragment or parsed.username or parsed.password
                    or not parsed.path.startswith("/v1/services/") or not parsed.path.endswith("/skus")):
                raise SourceAdapterError("GCP URL is outside the retained Cloud Billing SKU endpoint")
        elif self.source_url != ECB_DAILY_URL:
            raise SourceAdapterError("ECB URL differs from the retained daily XML endpoint")
        if self.source_format == "ecb_daily_xml_v1" and self.max_pages != 1:
            raise SourceAdapterError("ECB daily FX source is one document, not a page sequence")


def adapt_o22_get(reader: Any, *, readback_deadline: datetime) -> Any:
    """Bind the retained O22 `get` to one smaller-or-equal response budget.

    This adapter reuses the collector's pinned-origin, redirect, timeout, body
    read, and bounded Azure retry behavior. It temporarily lowers (never raises)
    its existing MAX_BODY and restores both globals after every request. Calls
    must remain sequential because the retained reader uses module globals.
    """
    if not callable(getattr(reader, "get", None)) or type(getattr(reader, "MAX_BODY", None)) is not int:
        raise SourceAdapterError("retained O22 reader lacks its bounded get function")
    deadline = _utc(readback_deadline)
    prior_limit = reader.MAX_BODY
    if prior_limit > MAX_BOUNDED_CATALOG_BYTES:
        raise SourceAdapterError("retained O22 reader body limit exceeds its known finite bound")
    active = False

    def fetch(url: str, headers: Mapping[str, str], timeout_seconds: float, max_bytes: int):
        nonlocal active
        if active:
            raise SourceAdapterError("retained O22 global reader cannot be called concurrently")
        if type(max_bytes) is not int or not 1 <= max_bytes <= prior_limit:
            raise SourceAdapterError("request body bound must not raise the retained collector limit")
        old_limit = reader.MAX_BODY
        old_deadline = getattr(reader, "PRICE_VALID_THROUGH", None)
        active = True
        reader.MAX_BODY = min(old_limit, max_bytes)
        reader.PRICE_VALID_THROUGH = deadline.isoformat()
        try:
            return reader.get(url, headers, timeout_seconds)
        finally:
            reader.MAX_BODY = old_limit
            reader.PRICE_VALID_THROUGH = old_deadline
            active = False

    return fetch


@dataclass(frozen=True)
class SourceFetchResponse:
    final_url: str
    status: int
    body: bytes
    headers: Mapping[str, str]


@dataclass(frozen=True)
class FetchedSourcePage:
    requested_url: str
    final_url: str
    status: int
    body: bytes
    sha256: str
    observed_at: datetime
    headers: Mapping[str, str]

    def evidence(self) -> dict[str, Any]:
        return {"requested_url": self.requested_url, "final_url": self.final_url,
            "status": self.status, "raw_bytes": len(self.body), "raw_sha256": self.sha256,
            "observed_at": self.observed_at.isoformat(), "headers": dict(self.headers)}


def _selector_rows(source_format: str, mappings: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    if not mappings:
        raise SourceAdapterError("source-aware fetch requires frozen mapping selectors")
    rows = []
    for mapping in mappings:
        _mapping_fields(mapping)
        selectors = ([term["selector"] for term in _composite_terms(mapping)]
            if "terms" in mapping else [mapping["selector"]])
        expected_kind = {"aws_offer_v1": "aws", "azure_retail_v1": "azure",
            "gcp_billing_sku_v1": "gcp"}.get(source_format)
        for selector in selectors:
            if selector.get("kind") != expected_kind:
                raise SourceAdapterError("selector kind does not match the frozen source format")
            rows.append(selector)
    return rows


def _azure_filter_url(policy: SourceFetchPolicy, selectors: Sequence[Mapping[str, Any]]) -> str:
    regions = {str(row.get("region", "")) for row in selectors}
    currencies = {str(row.get("currency", "")) for row in selectors}
    price_types = {str(row.get("price_type", "")) for row in selectors}
    meters = sorted({str(row.get("meter_id", "")) for row in selectors})
    if (len(regions) != 1 or len(currencies) != 1 or len(price_types) != 1
            or not next(iter(regions)) or not next(iter(currencies))
            or next(iter(currencies)) != "USD" or next(iter(price_types)) != "Consumption"
            or not meters or any(not meter or "'" in meter for meter in meters)):
        raise SourceAdapterError("Azure selectors must share one approved USD Consumption region and safe meter IDs")
    region = next(iter(regions))
    if "'" in region:
        raise SourceAdapterError("Azure region contains unsupported filter characters")
    meter_filter = " or ".join(f"meterId eq '{meter}'" for meter in meters)
    query = f"priceType eq 'Consumption' and armRegionName eq '{region}' and ({meter_filter})"
    return policy.source_url + "?" + urlencode({"currencyCode": "USD", "$filter": query})


def _gcp_url(policy: SourceFetchPolicy, service_id: str, page_token: str | None = None) -> str:
    if not service_id or any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-" for char in service_id):
        raise SourceAdapterError("GCP service ID is invalid")
    params = {"currencyCode": "USD", "pageSize": "5000"}
    if page_token is not None:
        if not page_token or len(page_token) > 1024:
            raise SourceAdapterError("GCP page token is empty or overlong")
        params["pageToken"] = page_token
    return policy.source_url + "?" + urlencode(params)


def _azure_next_url(current_url: str, next_url: Any) -> str:
    if not isinstance(next_url, str) or not next_url:
        raise SourceAdapterError("Azure continuation URL is malformed")
    old, new = urlsplit(current_url), urlsplit(next_url)
    if (new.scheme != "https" or new.netloc != "prices.azure.com"
            or new.path != old.path or new.username or new.password):
        raise SourceAdapterError("Azure continuation changes the approved origin or endpoint")
    old_query, new_query = parse_qs(old.query, keep_blank_values=True), parse_qs(new.query, keep_blank_values=True)
    for key in ("currencyCode", "$filter"):
        if new_query.get(key) != old_query.get(key):
            raise SourceAdapterError("Azure continuation changed the frozen currency or meter filter")
    if set(new_query) - set(old_query) - {"$skip", "$skiptoken"}:
        raise SourceAdapterError("Azure continuation added an unapproved query parameter")
    return next_url


def fetch_source_pages(*, policy: SourceFetchPolicy, mappings: Sequence[Mapping[str, Any]],
        fetch: Any, clock: Any, gcp_token_provider: Any = None) -> tuple[FetchedSourcePage, ...]:
    """Fetch approved bounded pages through an injected existing collector GET.

    `fetch(url, headers, timeout_seconds, max_bytes)` must be the existing
    collector's bounded retrieval function or a test fake. This module has no
    HTTP, subprocess, credential-file, or CLI calls of its own.
    """
    policy.validate()
    if not callable(fetch) or not callable(clock):
        raise SourceAdapterError("an existing collector fetch callback and explicit clock are required")
    selectors = [] if policy.source_format in FX_FORMATS else _selector_rows(policy.source_format, mappings)
    if policy.source_format == "aws_offer_v1":
        offers = {row.get("offer") for row in selectors}
        if len(offers) != 1 or next(iter(offers)) not in AWS_OFFER_URLS:
            raise SourceAdapterError("AWS selectors must bind one retained offer identifier")
        request_urls = [AWS_OFFER_URLS[next(iter(offers))]]
        if policy.source_url != request_urls[0]:
            raise SourceAdapterError("AWS request URL differs from the selected official offer")
        service_groups: list[tuple[str, str]] = []
    elif policy.source_format == "azure_retail_v1":
        request_urls = [_azure_filter_url(policy, selectors)]
        if policy.max_pages > 3:
            raise SourceAdapterError("Azure page count exceeds the retained three-page bound")
        service_groups = []
    elif policy.source_format == "gcp_billing_sku_v1":
        services = {row.get("service_id") for row in selectors}
        if len(services) != 1 or not isinstance(next(iter(services)), str):
            raise SourceAdapterError("one exact GCP service ID is required per source policy")
        service_id = next(iter(services))
        base = f"{GCP_SKU_BASE}/{service_id}/skus"
        if policy.source_url != base:
            raise SourceAdapterError("GCP request URL differs from the frozen service SKU endpoint")
        if not callable(gcp_token_provider):
            raise SourceAdapterError("GCP Billing source requires an injected in-memory token provider")
        token = gcp_token_provider()
        if not isinstance(token, str) or not token.strip() or "\n" in token or "\r" in token:
            raise SourceAdapterError("GCP token provider returned no valid bearer token")
        request_urls = [_gcp_url(policy, service_id)]
        service_groups = [(service_id, token)]
    else:
        request_urls = [policy.source_url]
        service_groups = []

    pages: list[FetchedSourcePage] = []
    total_bytes = 0
    page_index = 0
    pending = list(request_urls)
    gcp_service_id = service_groups[0][0] if service_groups else None
    gcp_token = service_groups[0][1] if service_groups else None
    while pending:
        requested_url = pending.pop(0)
        page_index += 1
        if page_index > policy.max_pages:
            raise SourceAdapterError("source page count exceeds its frozen bound")
        headers = {"Accept": "application/json"}
        if policy.source_format == "ecb_daily_xml_v1":
            headers["Accept"] = "application/xml,text/xml"
        if gcp_token is not None:
            headers["Authorization"] = "Bearer " + gcp_token
        try:
            response = fetch(requested_url, headers, float(policy.timeout_seconds), policy.max_response_bytes)
        except Exception as exc:
            raise SourceAdapterError("approved source request failed") from exc
        if isinstance(response, SourceFetchResponse):
            result = response
        elif isinstance(response, tuple) and len(response) == 3:
            # Compatibility with the retained O22 get() result: (raw, headers, status).
            body, response_headers, status = response
            result = SourceFetchResponse(final_url=requested_url, status=status,
                body=body, headers=response_headers)
        else:
            raise SourceAdapterError("collector fetch callback returned an unsupported response")
        if result.final_url != requested_url or result.status != 200:
            raise SourceAdapterError("source response redirected or returned a non-200 status")
        if not isinstance(result.body, bytes) or not result.body:
            raise SourceAdapterError("source response body is empty or not raw bytes")
        if len(result.body) > policy.max_response_bytes:
            raise SourceAdapterError("source response exceeded its explicit per-page byte bound")
        total_bytes += len(result.body)
        if total_bytes > policy.max_total_bytes:
            raise SourceAdapterError("source collection exceeded its explicit total-byte bound")
        observed_at = _utc(clock())
        safe_headers = {key: value for key, value in result.headers.items()
            if key.lower() in {"date", "etag", "content-type", "last-modified"}}
        pages.append(FetchedSourcePage(requested_url=requested_url,
            final_url=result.final_url, status=result.status, body=result.body,
            sha256=hashlib.sha256(result.body).hexdigest(), observed_at=observed_at,
            headers=safe_headers))

        if policy.source_format == "azure_retail_v1":
            page = _json(result.body, max_bytes=policy.max_response_bytes,
                allow_large=policy.max_response_bytes > MAX_SOURCE_PAGE_BYTES)
            continuation = page.get("NextPageLink") if isinstance(page, Mapping) else None
            if continuation:
                if page_index >= policy.max_pages:
                    raise SourceAdapterError("Azure page count exceeds its frozen bound")
                pending.append(_azure_next_url(requested_url, continuation))
        elif policy.source_format == "gcp_billing_sku_v1":
            page = _json(result.body, max_bytes=policy.max_response_bytes,
                allow_large=policy.max_response_bytes > MAX_SOURCE_PAGE_BYTES)
            continuation = page.get("nextPageToken") if isinstance(page, Mapping) else None
            if continuation:
                if page_index >= policy.max_pages:
                    raise SourceAdapterError("GCP page count exceeds its frozen bound")
                pending.append(_gcp_url(policy, str(gcp_service_id), str(continuation)))
    return tuple(pages)


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise SourceAdapterError("duplicate key in source JSON")
        out[key] = value
    return out


def _json(raw_body: bytes, *, max_bytes: int = MAX_SOURCE_PAGE_BYTES,
        allow_large: bool = False) -> Any:
    _body(raw_body, max_bytes=max_bytes, allow_large=allow_large)
    try:
        return json.loads(raw_body, parse_float=Decimal, parse_int=Decimal,
            parse_constant=lambda value: (_ for _ in ()).throw(
                SourceAdapterError(f"non-finite JSON number: {value}")),
            object_pairs_hook=_unique_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, InvalidOperation) as exc:
        raise SourceAdapterError("source page is not valid UTF-8 JSON") from exc


def _body(raw_body: bytes, *, max_bytes: int = MAX_SOURCE_PAGE_BYTES,
        allow_large: bool = False) -> None:
    if not isinstance(raw_body, bytes) or not raw_body:
        raise SourceAdapterError("source page must be nonempty raw bytes")
    if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_BOUNDED_CATALOG_BYTES:
        raise SourceAdapterError("source parser byte bound is outside the finite 400 MB source limit")
    if max_bytes > MAX_SOURCE_PAGE_BYTES and not allow_large:
        raise SourceAdapterError("large source parser bound requires an explicit validated policy")
    if len(raw_body) > max_bytes:
        raise SourceAdapterError("source page exceeds its explicit response bound")


def _decimal(value: Any, label: str, *, positive: bool = True) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise SourceAdapterError(f"{label} is not a decimal") from exc
    if not result.is_finite() or (result <= 0 if positive else result < 0):
        raise SourceAdapterError(f"{label} is outside the supported finite range")
    return result


def _decstr(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise SourceAdapterError("observation time must be timezone aware")
    return value.astimezone(timezone.utc)


def _timestamp(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise SourceAdapterError(f"{label} is missing")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SourceAdapterError(f"{label} is not an ISO timestamp") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise SourceAdapterError(f"{label} has no timezone")
    return result.astimezone(timezone.utc)


def _pointer_parts(pointer: Any) -> list[str]:
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise SourceAdapterError("canonical source pointers must be absolute JSON pointers")
    return [part.replace("~1", "/").replace("~0", "~")
        for part in pointer[1:].split("/")]


def _set_pointer(root: dict[str, Any], pointer: str, value: Any) -> None:
    parts = _pointer_parts(pointer)
    current: dict[str, Any] = root
    for part in parts[:-1]:
        child = current.get(part)
        if child is None:
            child = {}
            current[part] = child
        if not isinstance(child, dict):
            raise SourceAdapterError("canonical source pointers overlap")
        current = child
    key = parts[-1]
    if key in current:
        raise SourceAdapterError("canonical source pointer is duplicated")
    current[key] = value


def _get_pointer(root: Any, pointer: str) -> Any:
    current = root
    for token in _pointer_parts(pointer):
        current = current[int(token)] if isinstance(current, list) else current[token]
    return current


def _amount_leaves(value: Any, pointer: str = "") -> set[str]:
    found: set[str] = set()
    if isinstance(value, Mapping):
        for key, child in value.items():
            escaped = str(key).replace("~", "~0").replace("/", "~1")
            path = f"{pointer}/{escaped}"
            if key == "amount_usd":
                found.add(path)
            else:
                found.update(_amount_leaves(child, path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.update(_amount_leaves(child, f"{pointer}/{index}"))
    return found


def _validate_aws_product_scope(selector: Mapping[str, Any], regions: Sequence[Any]) -> str:
    """Validate the frozen AWS offer-specific region applicability marker.

    Legacy selectors remain regional by default. The two exceptions are
    explicit in frozen policy and are still bound to the generated envelope's
    region, exact offer, and complete expected product.
    """
    applicability = selector.get("applicability", "regional")
    product = selector.get("expected_product")
    attributes = product.get("attributes") if isinstance(product, Mapping) else None
    if not isinstance(attributes, Mapping):
        raise SourceAdapterError("AWS selection lacks exact offer, product, or region identity")
    region = selector.get("region_code")
    if applicability == "regional":
        if region not in regions or attributes.get("regionCode") != region:
            raise SourceAdapterError("AWS selection lacks exact offer, product, or region identity")
    elif applicability == "global-automation":
        if (selector.get("offer") != "aws-ssm-global" or region not in regions
                or attributes.get("servicecode") != "AWSSystemsManager"
                or attributes.get("location") != "Any" or attributes.get("regionCode") != ""
                or attributes.get("usagetype") not in {
                    "AWS-Automation-StepCount", "AWS-Automation-ScriptDuration"}):
            raise SourceAdapterError("AWS global automation selection is outside its frozen applicability")
    elif applicability == "outbound-transfer":
        if (selector.get("offer") != "aws-transfer" or region not in regions
                or attributes.get("servicecode") != "AWSDataTransfer"
                or attributes.get("transferType") != "AWS Outbound"
                or attributes.get("fromRegionCode") != region
                or attributes.get("toLocation") != "External"
                or attributes.get("toRegionCode") != ""):
            raise SourceAdapterError("AWS outbound transfer selection is outside its frozen applicability")
    else:
        raise SourceAdapterError("AWS applicability marker is unsupported")
    return applicability


def build_week_price_source_policy(*, frozen_price: Mapping[str, Any],
        source_policies: Sequence[Mapping[str, Any]],
        price_derivations: Sequence[Mapping[str, Any]],
        included_components: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Validate exact source mappings for every generated provider amount leaf.

    This builder consumes frozen provider selectors and approved local
    derivations as inputs; it never chooses rates, SKUs, regions, quantities, or
    financial values. The output is suitable for the activation/settings-bound
    observer policy after the common consumer accepts `source_format` and
    `fetch_limits`.
    """
    if not isinstance(frozen_price, Mapping):
        raise SourceAdapterError("frozen generated price payload is required")
    templates = frozen_price.get("provider_run_envelope_templates")
    if not isinstance(templates, Mapping) or not templates:
        raise SourceAdapterError("generated provider envelope templates are missing")
    expected_leaves = {pointer for pointer in _amount_leaves(frozen_price)
        if pointer.startswith("/provider_run_envelope_templates/")}
    if not expected_leaves:
        raise SourceAdapterError("generated provider amount leaves are missing")
    source_leaves: set[str] = set()
    output_sources: list[dict[str, Any]] = []
    for source in source_policies:
        required_source = {"source_format", "source_url", "date_pointer", "mappings", "fetch_limits"}
        if not isinstance(source, Mapping) or set(source) != required_source:
            raise SourceAdapterError("source policy fields are incomplete or unsupported")
        source_format, source_url = source["source_format"], source["source_url"]
        limits = SourceFetchPolicy.from_mapping(source_format, source_url, source["fetch_limits"])
        mappings = source["mappings"]
        if not isinstance(mappings, list) or not mappings:
            raise SourceAdapterError("source policy must contain at least one frozen mapping")
        date_pointer = source["date_pointer"]
        if date_pointer is not None:
            _pointer_parts(date_pointer)
        for mapping in mappings:
            required_mapping = {"cost_pointer", "source_pointer", "source_currency_pointer",
                "source_unit_pointer", "source_currency", "source_unit", "quantity",
                "quantity_unit", "quantity_conversion", "rounding"}
            required_mapping |= {"terms"} if isinstance(mapping, Mapping) and "terms" in mapping else {"selector"}
            if not isinstance(mapping, Mapping) or set(mapping) != required_mapping:
                raise SourceAdapterError("frozen source mapping fields are incomplete")
            cost, _source_ptr, _currency_ptr, _unit_ptr, selector = _mapping_fields(mapping)
            if "terms" in mapping:
                if (_source_ptr, _currency_ptr, _unit_ptr) != (
                        _composite_total_pointer(mapping), _composite_total_currency_pointer(mapping),
                        _composite_total_unit_pointer(mapping)) or mapping["source_unit"] != "USD-total":
                    raise SourceAdapterError("composite mapping must bind the deterministic direct-total DTO")
            if cost not in expected_leaves or cost in source_leaves:
                raise SourceAdapterError("source map has a foreign or duplicate generated amount leaf")
            parts = _pointer_parts(cost)
            if (len(parts) != 6 or parts[0] != "provider_run_envelope_templates"
                    or parts[2] not in {"aws", "azure", "gcp"}
                    or parts[3] != "components" or parts[5] != "amount_usd"):
                raise SourceAdapterError("source mapping target is not a provider component amount leaf")
            provider, component = parts[2], parts[4]
            if component in {"tax", "uncertainty"}:
                raise SourceAdapterError("tax and uncertainty must use approved local derivations")
            if mapping["source_currency"] != "USD":
                raise SourceAdapterError("source currency must match the strict USD workflow cost contract")
            envelope = _get_pointer(frozen_price, "/" + "/".join(parts[:3]))
            regions = envelope.get("regions") if isinstance(envelope, Mapping) else None
            if not isinstance(regions, list) or not regions:
                raise SourceAdapterError("generated provider region scope is missing")
            mapped_quantity = _decimal(mapping["quantity"], "approved source quantity")
            generated_quantity = _decimal(_get_pointer(frozen_price,
                cost.rsplit("/", 1)[0] + "/quantity"), "generated workflow quantity")
            if mapped_quantity != generated_quantity:
                raise SourceAdapterError("mapped quantity differs from the generated workflow quantity")
            if mapping["quantity_unit"] != _get_pointer(frozen_price, cost.rsplit("/", 1)[0] + "/unit"):
                raise SourceAdapterError("mapped quantity unit differs from the generated workflow unit")
            _decimal(mapping["quantity_conversion"], "approved quantity conversion")
            if mapping["rounding"] not in {"exact", "ceil-0.0001"}:
                raise SourceAdapterError("unsupported source mapping rounding mode")
            selected_terms = ([{"selector": term["selector"], "source_unit": term["source_unit"],
                    "quantity": term["quantity"], "quantity_unit": term["quantity_unit"],
                    "quantity_conversion": term["quantity_conversion"]}
                for term in _composite_terms(mapping)] if "terms" in mapping
                else [{"selector": selector, "source_unit": mapping["source_unit"],
                    "quantity": mapping["quantity"], "quantity_unit": mapping["quantity_unit"],
                    "quantity_conversion": mapping["quantity_conversion"]}])
            for term in selected_terms:
                selector = term["selector"]
                _decimal(term["quantity"], "approved source term quantity")
                _decimal(term["quantity_conversion"], "approved source term conversion")
                if not isinstance(term["quantity_unit"], str) or not term["quantity_unit"]:
                    raise SourceAdapterError("approved source term physical unit is missing")
                if source_format == "aws_offer_v1":
                    selector_fields = {"kind", "offer", "sku", "rate_code", "region_code", "begin_range", "end_range", "expected_product"}
                    if isinstance(selector, Mapping) and "applicability" in selector:
                        selector_fields.add("applicability")
                    if (set(selector) != selector_fields
                            or selector.get("kind") != "aws" or selector["offer"] not in AWS_OFFER_URLS
                            or not all(isinstance(selector.get(key), str) and selector[key]
                                for key in ("sku", "rate_code", "begin_range", "end_range"))
                            or not isinstance(selector.get("region_code"), str)
                            or source_url != AWS_OFFER_URLS[selector["offer"]]
                            or not isinstance(selector["expected_product"], Mapping)):
                        raise SourceAdapterError("AWS selection lacks exact offer, product, or region identity")
                    _validate_aws_product_scope(selector, regions)
                    attrs = selector["expected_product"]["attributes"]
                    if selector.get("applicability") == "global-automation":
                        if attrs.get("usagetype") == "AWS-Automation-StepCount":
                            valid_quantity = (term["source_unit"] == "Steps"
                                and _decimal(term["quantity"], "AWS automation step quantity") == 2
                                and _decimal(term["quantity_conversion"], "AWS step conversion") == 1)
                        else:
                            valid_quantity = (attrs.get("usagetype") == "AWS-Automation-ScriptDuration"
                                and term["source_unit"] == "Units"
                                and term["quantity_unit"] in {"seconds", "second", "s"}
                                and _decimal(term["quantity"], "AWS automation duration") == 330
                                and _decimal(term["quantity_conversion"], "AWS duration conversion") == 1000)
                        if not valid_quantity:
                            raise SourceAdapterError("AWS automation source quantity or conversion differs from frozen applicability")
                elif source_format == "azure_retail_v1":
                    if (set(selector) not in ({"kind", "meter_id", "sku_id", "region", "currency", "price_type", "tier_minimum_units"},
                            {"kind", "meter_id", "sku_id", "region", "currency", "price_type", "tier_minimum_units", "tier_policy"})
                            or selector.get("kind") != "azure" or selector.get("currency") != "USD"
                            or not all(isinstance(selector.get(key), str) and selector[key]
                                for key in ("meter_id", "sku_id", "region"))
                            or selector.get("region", "").casefold() not in {str(region).casefold() for region in regions}
                            or selector.get("price_type") != "Consumption"):
                        raise SourceAdapterError("Azure selection lacks exact USD meter, SKU, price type, or region identity")
                    _validate_tier_policy(selector, "Azure")
                elif source_format == "gcp_billing_sku_v1":
                    if (set(selector) not in ({"kind", "service_id", "sku_id", "description", "region", "usage_unit", "tier_start"},
                            {"kind", "service_id", "sku_id", "description", "region", "usage_unit", "tier_start", "tier_policy"})
                            or selector.get("kind") != "gcp" or selector.get("region") not in regions
                            or not all(isinstance(selector.get(key), str) and selector[key]
                                for key in ("service_id", "sku_id", "description", "region", "usage_unit", "tier_start"))
                            or source_url != f"{GCP_SKU_BASE}/{selector.get('service_id')}/skus"
                            or term["source_unit"] != selector["usage_unit"]):
                        raise SourceAdapterError("GCP selection lacks exact service, SKU, unit, tier, or region identity")
                    _validate_tier_policy(selector, "GCP")
                else:
                    raise SourceAdapterError("price leaf is assigned to an unsupported source format")
            source_leaves.add(cost)
        normalized_source = {"source_format": source_format, "source_url": source_url,
            "date_pointer": date_pointer, "mappings": [dict(mapping) for mapping in mappings],
            "fetch_limits": {"max_response_bytes": limits.max_response_bytes,
                "max_total_bytes": limits.max_total_bytes, "max_pages": limits.max_pages,
                "timeout_seconds": limits.timeout_seconds,
                "large_catalog_review": dict(limits.large_catalog_review) if limits.large_catalog_review else None}}
        output_sources.append(normalized_source)

    derived_leaves: set[str] = set()
    normalized_derivations: list[dict[str, Any]] = []
    for derivation in price_derivations:
        if not isinstance(derivation, Mapping) or set(derivation) != {
                "cost_pointer", "basis_cost_pointers", "multiplier", "rounding"}:
            raise SourceAdapterError("local price derivation is malformed")
        target = derivation["cost_pointer"]
        if target not in expected_leaves or target in derived_leaves or target in source_leaves:
            raise SourceAdapterError("local derivation has a foreign or duplicate generated leaf")
        parts = _pointer_parts(target)
        if len(parts) != 6 or parts[4] not in {"tax", "uncertainty"}:
            raise SourceAdapterError("only explicit tax and uncertainty derivations are supported")
        basis = derivation["basis_cost_pointers"]
        if (not isinstance(basis, list) or not basis or len(set(basis)) != len(basis)
                or any(pointer not in expected_leaves or pointer == target for pointer in basis)):
            raise SourceAdapterError("local derivation basis must name unique generated cost leaves")
        multiplier = _decimal(derivation["multiplier"], "local price multiplier", positive=False)
        if derivation["rounding"] not in {"exact", "ceil-0.0001"}:
            raise SourceAdapterError("unsupported local derivation rounding")
        basis_value = sum((_decimal(_get_pointer(frozen_price, pointer), "derivation basis", positive=False)
            for pointer in basis), Decimal(0))
        expected = basis_value * multiplier
        if derivation["rounding"] == "ceil-0.0001":
            expected = expected.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
        approved = _decimal(_get_pointer(frozen_price, target), "generated derivation value", positive=False)
        if expected != approved:
            raise SourceAdapterError("approved local derivation does not reproduce the generated amount")
        derived_leaves.add(target)
        normalized_derivations.append(dict(derivation))

    included_leaves: set[str] = set()
    normalized_inclusions: list[dict[str, Any]] = []
    for inclusion in included_components:
        if not isinstance(inclusion, Mapping) or set(inclusion) != {
                "cost_pointer", "provider", "reason", "included_in_cost_pointers"}:
            raise SourceAdapterError("included component declaration is malformed")
        target = inclusion["cost_pointer"]
        parts = _pointer_parts(target)
        if (target not in expected_leaves or target in source_leaves or target in derived_leaves
                or target in included_leaves or inclusion["provider"] != "gcp"
                or len(parts) != 6 or parts[2:5] != ["gcp", "components", "expiry_cleanup_support"]
                or _decimal(_get_pointer(frozen_price, target), "included GCP support amount", positive=False) != 0
                or not isinstance(inclusion["reason"], str) or not inclusion["reason"].strip()):
            raise SourceAdapterError("only supported native GCP zero cleanup support may be included")
        basis = inclusion["included_in_cost_pointers"]
        if (not isinstance(basis, list) or not basis
                or any(pointer not in source_leaves for pointer in basis)
                or any(_pointer_parts(pointer)[:4] != parts[:4] for pointer in basis)):
            raise SourceAdapterError("included GCP support must cite same-template source-priced leaves")
        included_leaves.add(target)
        normalized_inclusions.append(dict(inclusion))

    covered = source_leaves | derived_leaves | included_leaves
    if covered != expected_leaves:
        missing = sorted(expected_leaves - covered)
        foreign = sorted(covered - expected_leaves)
        raise SourceAdapterError(f"generated amount leaves are not covered exactly once (missing={missing}, foreign={foreign})")
    if (len(covered) != len(source_leaves) + len(derived_leaves) + len(included_leaves)):
        raise SourceAdapterError("generated amount leaf has more than one price source")
    return {"price_sources": output_sources, "price_derivations": normalized_derivations,
        "included_components": normalized_inclusions}


_MAPPING_BASE_FIELDS = {"cost_pointer", "source_pointer", "source_currency_pointer",
    "source_unit_pointer", "source_currency", "source_unit", "quantity",
    "quantity_unit", "quantity_conversion", "rounding"}
_COMPOSITE_TERM_FIELDS = {"term_id", "source_unit", "quantity", "quantity_unit",
    "quantity_conversion", "selector"}


def _composite_terms(mapping: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    terms = mapping.get("terms")
    if not isinstance(terms, list) or len(terms) < 2:
        raise SourceAdapterError("composite price mapping requires at least two explicit source terms")
    seen: set[str] = set()
    for term in terms:
        if not isinstance(term, Mapping) or set(term) != _COMPOSITE_TERM_FIELDS:
            raise SourceAdapterError("composite source term has unsupported or missing fields")
        term_id = term.get("term_id")
        if (not isinstance(term_id, str) or not term_id
                or any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for char in term_id)
                or term_id in seen):
            raise SourceAdapterError("composite term IDs must be unique safe path components")
        if not isinstance(term.get("source_unit"), str) or not term["source_unit"]:
            raise SourceAdapterError("composite term source unit is missing")
        if not isinstance(term.get("selector"), Mapping):
            raise SourceAdapterError("composite term source selector is missing")
        _decimal(term.get("quantity"), f"composite term {term_id} quantity")
        _decimal(term.get("quantity_conversion"), f"composite term {term_id} quantity conversion")
        if not isinstance(term.get("quantity_unit"), str) or not term["quantity_unit"]:
            raise SourceAdapterError("composite term physical quantity unit is missing")
        seen.add(term_id)
    return terms


def _term_pointer(mapping: Mapping[str, Any], term_id: str, suffix: str) -> str:
    identity = hashlib.sha256(mapping["cost_pointer"].encode()).hexdigest()[:20]
    return f"{_term_namespace(identity)}/{term_id}/{suffix}"


def _term_namespace(identity: str) -> str:
    return f"/quotes/__terms__/{identity}"


def _composite_total_pointer(mapping: Mapping[str, Any]) -> str:
    identity = hashlib.sha256(mapping["cost_pointer"].encode()).hexdigest()[:20]
    return f"/quotes/__composite_totals__/{identity}/amount_usd"


def _composite_total_currency_pointer(mapping: Mapping[str, Any]) -> str:
    return _composite_total_pointer(mapping).rsplit("/", 1)[0] + "/currency"


def _composite_total_unit_pointer(mapping: Mapping[str, Any]) -> str:
    return _composite_total_pointer(mapping).rsplit("/", 1)[0] + "/unit"


def fixed_sum_total_usd(document: Mapping[str, Any], mapping: Mapping[str, Any]) -> Decimal:
    """Recompute an additive component from parsed raw term quotes.

    The strict consumer can call this on its independent parse result and then
    compare the result with both the adapter total pointer and frozen amount.
    No aggregate unit-rate division or rounding occurs here.
    """
    _mapping_fields(mapping)
    terms = _composite_terms(mapping)
    total = Decimal(0)
    for term in terms:
        term_id = term["term_id"]
        rate = _decimal(_get_pointer(document, _term_pointer(mapping, term_id, "rate")),
            f"selected rate for composite term {term_id}")
        currency = _get_pointer(document, _term_pointer(mapping, term_id, "currency"))
        unit = _get_pointer(document, _term_pointer(mapping, term_id, "unit"))
        if currency != mapping["source_currency"] or unit != term["source_unit"]:
            raise SourceAdapterError(f"currency or source unit changed for composite term {term_id}")
        quantity = _decimal(term["quantity"], f"approved quantity for composite term {term_id}")
        conversion = _decimal(term["quantity_conversion"],
            f"approved conversion for composite term {term_id}")
        total += rate * quantity * conversion
    if not total.is_finite() or total <= 0:
        raise SourceAdapterError("composite fixed sum is not finite and positive")
    return total


def _expanded_mappings(mappings: Sequence[Mapping[str, Any]]) -> tuple[list[Mapping[str, Any]], list[tuple[int, str | None]]]:
    expanded: list[Mapping[str, Any]] = []
    owners: list[tuple[int, str | None]] = []
    for index, mapping in enumerate(mappings):
        if "terms" not in mapping:
            expanded.append(mapping)
            owners.append((index, None))
            continue
        for term in _composite_terms(mapping):
            term_id = term["term_id"]
            expanded.append({
                "cost_pointer": mapping["cost_pointer"],
                "source_pointer": _term_pointer(mapping, term_id, "rate"),
                "source_currency_pointer": _term_pointer(mapping, term_id, "currency"),
                "source_unit_pointer": _term_pointer(mapping, term_id, "unit"),
                "source_currency": mapping["source_currency"],
                "source_unit": term["source_unit"],
                "quantity": term["quantity"], "quantity_unit": term["quantity_unit"],
                "quantity_conversion": term["quantity_conversion"],
                "rounding": "exact", "selector": term["selector"],
            })
            owners.append((index, term_id))
    return expanded, owners


def _mapping_fields(mapping: Any) -> tuple[str, str, str, str, Mapping[str, Any]]:
    if not isinstance(mapping, Mapping):
        raise SourceAdapterError("source mapping has unsupported or missing fields")
    required = _MAPPING_BASE_FIELDS | ({"selector"} if "terms" not in mapping else {"terms"})
    if set(mapping) != required:
        raise SourceAdapterError("source mapping has unsupported or missing fields")
    cost = mapping["cost_pointer"]
    pointers = (mapping["source_pointer"], mapping["source_currency_pointer"],
        mapping["source_unit_pointer"])
    _pointer_parts(cost)
    for pointer in pointers:
        _pointer_parts(pointer)
    if not isinstance(mapping["source_currency"], str) or not mapping["source_currency"]:
        raise SourceAdapterError("source currency selector is missing")
    if mapping["source_currency"] != "USD":
        raise SourceAdapterError("provider price source currency must be USD")
    if not isinstance(mapping["source_unit"], str) or not mapping["source_unit"]:
        raise SourceAdapterError("source unit selector is missing")
    if "terms" in mapping:
        terms = _composite_terms(mapping)
        selector = terms[0]["selector"]
    else:
        selector = mapping["selector"]
        if not isinstance(selector, Mapping):
            raise SourceAdapterError("format-specific selector is missing")
    return cost, *pointers, selector


def _quantity(mapping: Mapping[str, Any], label: str) -> Decimal:
    quantity = _decimal(mapping.get("quantity"), f"{label} quantity")
    conversion = _decimal(mapping.get("quantity_conversion"), f"{label} quantity conversion")
    if not isinstance(mapping.get("quantity_unit"), str) or not mapping["quantity_unit"]:
        raise SourceAdapterError(f"{label} quantity unit is missing")
    return quantity * conversion


def _validate_tier_policy(selector: Mapping[str, Any], provider: str) -> str:
    policy = selector.get("tier_policy", "quantity")
    if not isinstance(policy, str) or policy not in {"quantity", "maximum-published-rate"}:
        raise SourceAdapterError(f"{provider} tier policy is unsupported")
    if policy == "maximum-published-rate" and provider not in {"Azure", "GCP"}:
        raise SourceAdapterError("maximum-published-rate is supported only for Azure and GCP")
    return policy


def _gcp_unit_price(price: Any, cost: str) -> tuple[Decimal, str]:
    if not isinstance(price, Mapping) or not isinstance(price.get("currencyCode"), str):
        raise SourceAdapterError(f"GCP tier price is malformed for {cost}")
    units = _decimal(price.get("units", "0"), f"GCP rate units for {cost}", positive=False)
    nanos_raw = price.get("nanos", 0)
    if type(nanos_raw) not in {int, Decimal}:
        raise SourceAdapterError(f"GCP nanos value is malformed for {cost}")
    nanos = _decimal(nanos_raw, f"GCP rate nanos for {cost}", positive=False)
    if nanos >= Decimal(1_000_000_000):
        raise SourceAdapterError(f"GCP nanos value exceeds its native range for {cost}")
    return units + nanos / Decimal(1_000_000_000), price["currencyCode"]


def _put_quote(document: dict[str, Any], mapping: Mapping[str, Any], rate: Decimal,
        currency: str, unit: str) -> None:
    cost, rate_pointer, currency_pointer, unit_pointer, _selector = _mapping_fields(mapping)
    if currency != mapping["source_currency"] or unit != mapping["source_unit"]:
        raise SourceAdapterError(f"currency or unit mismatch for {cost}")
    _set_pointer(document, rate_pointer, _decstr(rate))
    _set_pointer(document, currency_pointer, currency)
    _set_pointer(document, unit_pointer, unit)


def _aws(data: Any, mappings: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(data, Mapping) or not isinstance(data.get("products"), Mapping):
        raise SourceAdapterError("AWS offer response lacks products")
    on_demand = data.get("terms", {}).get("OnDemand") if isinstance(data.get("terms"), Mapping) else None
    if not isinstance(on_demand, Mapping):
        raise SourceAdapterError("AWS offer response lacks OnDemand terms")
    doc: dict[str, Any] = {}
    evidence: list[dict[str, Any]] = []
    for mapping in mappings:
        cost, _rate_pointer, _currency_pointer, _unit_pointer, selector = _mapping_fields(mapping)
        selector_fields = {"kind", "offer", "sku", "rate_code", "region_code", "begin_range", "end_range", "expected_product"}
        if isinstance(selector, Mapping) and "applicability" in selector:
            selector_fields.add("applicability")
        if set(selector) != selector_fields or selector.get("kind") != "aws":
            raise SourceAdapterError("AWS selector schema is invalid")
        sku, rate_code, region = selector["sku"], selector["rate_code"], selector["region_code"]
        expected_product = selector["expected_product"]
        if not all(isinstance(v, str) and v for v in (sku, rate_code, region)) or not isinstance(expected_product, Mapping):
            raise SourceAdapterError("AWS SKU, rate code, region, and product identity are required")
        product = data["products"].get(sku)
        if product is None or product != expected_product:
            raise SourceAdapterError(f"AWS selected product is missing or changed for {cost}")
        attributes = product.get("attributes") if isinstance(product, Mapping) else None
        try:
            _validate_aws_product_scope(selector, [region])
        except SourceAdapterError as exc:
            raise SourceAdapterError(f"AWS selected product region or applicability differs for {cost}") from exc
        terms = on_demand.get(sku)
        if not isinstance(terms, Mapping):
            raise SourceAdapterError(f"AWS selected SKU has no OnDemand terms for {cost}")
        dimensions = [dim for term in terms.values() if isinstance(term, Mapping)
            for code, dim in term.get("priceDimensions", {}).items()
            if code == rate_code and isinstance(dim, Mapping)]
        if len(dimensions) != 1:
            raise SourceAdapterError(f"AWS selected rate code is missing or ambiguous for {cost}")
        dimension = dimensions[0]
        if (str(dimension.get("beginRange")) != str(selector["begin_range"])
                or str(dimension.get("endRange")) != str(selector["end_range"])):
            raise SourceAdapterError(f"AWS selected tier range changed for {cost}")
        usage = _quantity(mapping, f"AWS {cost}")
        minimum = _decimal(selector["begin_range"], f"AWS tier lower bound for {cost}", positive=False)
        upper_text = str(selector["end_range"])
        if upper_text.casefold() not in {"inf", "infinity"}:
            upper = _decimal(upper_text, f"AWS tier upper bound for {cost}", positive=False)
            if upper <= minimum or usage >= upper:
                raise SourceAdapterError(f"AWS quantity crosses the selected tier for {cost}")
        if usage < minimum:
            raise SourceAdapterError(f"AWS quantity is below the selected tier for {cost}")
        price_map = dimension.get("pricePerUnit")
        currency = mapping["source_currency"]
        if not isinstance(price_map, Mapping) or currency not in price_map:
            raise SourceAdapterError(f"AWS selected currency is absent for {cost}")
        rate = _decimal(price_map[currency], f"AWS rate for {cost}")
        unit = dimension.get("unit")
        _put_quote(doc, mapping, rate, currency, unit)
        evidence.append({"cost_pointer": cost, "format": "aws_offer_v1", "offer": selector["offer"], "sku": sku,
            "rate_code": rate_code, "region_code": region, "product": dict(product),
            "term_type": "OnDemand", "rate": _decstr(rate), "currency": currency,
            "unit": unit, "quantity": _decstr(usage), "description": dimension.get("description"),
            "begin_range": dimension.get("beginRange"), "end_range": dimension.get("endRange")})
    return doc, evidence


def _azure(data: Any, mappings: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(data, Mapping) or not isinstance(data.get("Items"), list):
        raise SourceAdapterError("Azure Retail response lacks Items")
    if data.get("NextPageLink"):
        raise SourceAdapterError("Azure response requires another bounded approved page")
    doc: dict[str, Any] = {}
    evidence: list[dict[str, Any]] = []
    for mapping in mappings:
        cost, _rate_pointer, _currency_pointer, _unit_pointer, selector = _mapping_fields(mapping)
        required = {"kind", "meter_id", "sku_id", "region", "currency", "price_type", "tier_minimum_units"}
        if (set(selector) not in (required, required | {"tier_policy"}) or selector.get("kind") != "azure"):
            raise SourceAdapterError("Azure selector schema is invalid")
        tier_policy = _validate_tier_policy(selector, "Azure")
        if selector.get("currency") != mapping["source_currency"]:
            raise SourceAdapterError("Azure selector currency differs from the frozen source mapping")
        scoped_rows = [item for item in data["Items"] if isinstance(item, Mapping)
            and str(item.get("meterId", "")).casefold() == str(selector["meter_id"]).casefold()
            and str(item.get("skuId")) == str(selector["sku_id"])
            and str(item.get("armRegionName", "")).casefold() == str(selector["region"]).casefold()
            and item.get("type") == selector["price_type"]]
        if (tier_policy == "maximum-published-rate" and any(
                item.get("currencyCode") != mapping["source_currency"]
                or item.get("unitOfMeasure") != mapping["source_unit"] for item in scoped_rows)):
            raise SourceAdapterError(f"Azure selected meter has a currency or unit mismatch for {cost}")
        identity_matches = [item for item in scoped_rows
            if item.get("currencyCode") == mapping["source_currency"]
            and item.get("unitOfMeasure") == mapping["source_unit"]]
        if not identity_matches:
            raise SourceAdapterError(f"Azure selected meter/tier is missing or ambiguous for {cost}")
        usage = _quantity(mapping, f"Azure {cost}")
        tiers: list[tuple[Decimal, Mapping[str, Any]]] = []
        for item in identity_matches:
            tier_value = item.get("tierMinimumUnits", 0)
            threshold = _decimal(tier_value, f"Azure tier for {cost}", positive=False)
            tiers.append((threshold, item))
        if tier_policy == "maximum-published-rate" and tiers != sorted(tiers, key=lambda pair: pair[0]):
            raise SourceAdapterError(f"Azure published tiers are not in canonical order for {cost}")
        if len({threshold for threshold, _item in tiers}) != len(tiers):
            raise SourceAdapterError(f"Azure has duplicate tier minimums for {cost}")
        tiers.sort(key=lambda pair: pair[0])
        eligible = [(index, row) for index, row in enumerate(tiers)
            if row[0] <= usage and (index + 1 == len(tiers) or usage < tiers[index + 1][0])]
        if tier_policy == "maximum-published-rate":
            priced = [( _decimal(row.get("retailPrice"), f"Azure rate for {cost}"), threshold, row)
                for threshold, row in tiers]
            maximum = max(rate for rate, _threshold, _row in priced)
            maxima = [(threshold, row) for rate, threshold, row in priced if rate == maximum]
            if len(maxima) != 1:
                raise SourceAdapterError(f"Azure maximum published tier is ambiguous for {cost}")
            eligible = [(0, maxima[0])]
        if len(eligible) != 1:
            raise SourceAdapterError(f"Azure quantity does not fit exactly one returned tier for {cost}")
        expected_minimum = selector["tier_minimum_units"]
        selected_minimum = eligible[0][1][0]
        if expected_minimum is not None and selected_minimum != _decimal(expected_minimum,
                f"frozen Azure tier for {cost}", positive=False):
            raise SourceAdapterError(f"Azure selected tier differs from frozen selector for {cost}")
        if expected_minimum is None and selected_minimum != 0:
            raise SourceAdapterError(f"Azure selector omitted a nonzero tier minimum for {cost}")
        matches = [eligible[0][1][1]]
        if len(matches) != 1:
            raise SourceAdapterError(f"Azure selected meter/tier is missing or ambiguous for {cost}")
        item = matches[0]
        rate = _decimal(item.get("retailPrice"), f"Azure rate for {cost}")
        _put_quote(doc, mapping, rate, item["currencyCode"], item["unitOfMeasure"])
        evidence_row = {"cost_pointer": cost, "format": "azure_retail_v1",
            "meter_id": item["meterId"], "sku_id": item["skuId"],
            "region": item["armRegionName"], "price_type": item["type"],
            "tier_minimum_units": str(item.get("tierMinimumUnits")),
            "rate": _decstr(rate), "currency": item["currencyCode"],
            "unit": item["unitOfMeasure"], "quantity": _decstr(usage),
            "effective_start_date": item.get("effectiveStartDate")}
        if "tier_policy" in selector:
            evidence_row["tier_policy"] = tier_policy
        evidence.append(evidence_row)
    return doc, evidence


def _gcp(data: Any, mappings: Sequence[Mapping[str, Any]], observed_at: datetime) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(data, Mapping) or not isinstance(data.get("skus"), list):
        raise SourceAdapterError("GCP Billing response lacks skus")
    if data.get("nextPageToken"):
        raise SourceAdapterError("GCP response requires another bounded approved page")
    doc: dict[str, Any] = {}
    evidence: list[dict[str, Any]] = []
    for mapping in mappings:
        cost, _rate_pointer, _currency_pointer, _unit_pointer, selector = _mapping_fields(mapping)
        required = {"kind", "service_id", "sku_id", "description", "region", "usage_unit", "tier_start"}
        if (set(selector) not in (required, required | {"tier_policy"}) or selector.get("kind") != "gcp"):
            raise SourceAdapterError("GCP selector schema is invalid")
        tier_policy = _validate_tier_policy(selector, "GCP")
        candidates = [sku for sku in data["skus"] if isinstance(sku, Mapping)
            and sku.get("skuId") == selector["sku_id"]]
        if len(candidates) != 1:
            raise SourceAdapterError(f"GCP selected SKU is missing or ambiguous for {cost}")
        sku = candidates[0]
        if sku.get("description") != selector["description"]:
            raise SourceAdapterError(f"GCP selected product description changed for {cost}")
        service_regions = sku.get("serviceRegions")
        if not isinstance(service_regions, list) or selector["region"] not in service_regions:
            raise SourceAdapterError(f"GCP selected SKU is not available in the approved region for {cost}")
        pricing = sku.get("pricingInfo")
        if not isinstance(pricing, list) or not pricing:
            raise SourceAdapterError(f"GCP selected SKU has no pricing for {cost}")
        eligible = []
        for info in pricing:
            if not isinstance(info, Mapping):
                continue
            effective = _timestamp(info.get("effectiveTime"), f"GCP effectiveTime for {cost}")
            if effective <= observed_at:
                eligible.append((effective, info))
        if not eligible:
            raise SourceAdapterError(f"GCP selected SKU has no rate effective at observation for {cost}")
        latest_time = max(row[0] for row in eligible)
        latest = [info for when, info in eligible if when == latest_time]
        if len(latest) != 1:
            raise SourceAdapterError(f"GCP selected effective price is ambiguous for {cost}")
        info = latest[0]
        expression = info.get("pricingExpression", {})
        if not isinstance(expression, Mapping) or expression.get("usageUnit") != selector["usage_unit"]:
            raise SourceAdapterError(f"GCP selected usage unit changed for {cost}")
        tiers = expression.get("tieredRates")
        if not isinstance(tiers, list):
            raise SourceAdapterError(f"GCP selected SKU has no tiered rates for {cost}")
        tier_rows = []
        for tier in tiers:
            if not isinstance(tier, Mapping):
                raise SourceAdapterError(f"GCP selected SKU has a malformed tier for {cost}")
            tier_start = _decimal(tier.get("startUsageAmount", "0"),
                f"GCP tier start for {cost}", positive=False)
            tier_rows.append((tier_start, tier))
        if tier_policy == "maximum-published-rate" and tier_rows != sorted(tier_rows, key=lambda row: row[0]):
            raise SourceAdapterError(f"GCP published tiers are not in canonical order for {cost}")
        tier_rows.sort(key=lambda row: row[0])
        if len({row[0] for row in tier_rows}) != len(tier_rows):
            raise SourceAdapterError(f"GCP selected SKU has duplicate tier starts for {cost}")
        usage = _quantity(mapping, f"GCP {cost}")
        if tier_policy == "maximum-published-rate":
            rates = []
            for tier_start_value, tier in tier_rows:
                tier_price, tier_currency = _gcp_unit_price(tier.get("unitPrice"), cost)
                if tier_currency != mapping["source_currency"] or tier_price <= 0:
                    raise SourceAdapterError(f"GCP tier currency or rate is invalid for {cost}")
                rates.append((tier_price, tier_start_value, tier))
            maximum = max(rate for rate, _start, _tier in rates)
            maxima = [(start, tier) for rate, start, tier in rates if rate == maximum]
            if len(maxima) != 1:
                raise SourceAdapterError(f"GCP maximum published tier is ambiguous for {cost}")
            selector_start = _decimal(selector["tier_start"], f"frozen GCP tier start for {cost}", positive=False)
            if maxima[0][0] != selector_start:
                raise SourceAdapterError(f"GCP frozen tier is not the maximum published rate for {cost}")
        selected_tiers = [tier for tier in tiers if isinstance(tier, Mapping)
            and _decimal(tier.get("startUsageAmount", "0"), f"GCP tier start for {cost}", positive=False)
                == _decimal(selector["tier_start"], f"frozen GCP tier start for {cost}", positive=False)]
        if len(selected_tiers) != 1:
            raise SourceAdapterError(f"GCP selected usage tier is missing or ambiguous for {cost}")
        tier_start = _decimal(selector["tier_start"], f"frozen GCP tier for {cost}", positive=False)
        eligible = [row for index, row in enumerate(tier_rows)
            if row[0] == tier_start and (tier_policy == "maximum-published-rate" or row[0] <= usage)
            and (tier_policy == "maximum-published-rate" or index + 1 == len(tier_rows) or usage < tier_rows[index + 1][0])]
        if len(eligible) != 1:
            raise SourceAdapterError(f"GCP quantity crosses or misses the selected tier for {cost}")
        price = selected_tiers[0].get("unitPrice")
        if not isinstance(price, Mapping) or price.get("currencyCode") != mapping["source_currency"]:
            raise SourceAdapterError(f"GCP selected currency changed for {cost}")
        rate, currency = _gcp_unit_price(price, cost)
        if currency != mapping["source_currency"] or rate <= 0:
            raise SourceAdapterError(f"GCP selected rate must be positive for {cost}")
        _put_quote(doc, mapping, rate, currency, selector["usage_unit"])
        evidence_row = {"cost_pointer": cost, "format": "gcp_billing_sku_v1",
            "service_id": selector["service_id"], "sku_id": sku["skuId"],
            "description": sku["description"], "region": selector["region"],
            "effective_time": latest_time.isoformat(), "tier_start": selector["tier_start"],
            "quantity": _decstr(usage),
            "rate": _decstr(rate), "currency": currency, "unit": selector["usage_unit"]}
        if "tier_policy" in selector:
            evidence_row["tier_policy"] = tier_policy
        evidence.append(evidence_row)
    return doc, evidence


def parse_price_source(source_format: str, raw_body: bytes,
        mappings: Sequence[Mapping[str, Any]], *, observed_at: datetime,
        date_pointer: str | None = None,
        source_fetch_policy: SourceFetchPolicy | None = None) -> ParsedFinancialSource:
    """Select approved price rows from one bounded vendor JSON response page.

    `mappings` bind cost leaves to both canonical source JSON pointers and exact
    vendor selectors. The date metadata pointer is optional because the AWS
    offer and Azure Retail responses have no common publication-date field.
    Retrieval time is supplied separately and never written over a source date.
    """
    observed = _utc(observed_at)
    if source_format not in PRICE_FORMATS:
        raise SourceAdapterError("unsupported price source format")
    parser_bound = MAX_SOURCE_PAGE_BYTES
    if source_fetch_policy is not None:
        source_fetch_policy.validate()
        if source_fetch_policy.source_format != source_format:
            raise SourceAdapterError("parser format differs from the frozen source fetch policy")
        parser_bound = source_fetch_policy.max_response_bytes
    if not isinstance(mappings, Sequence) or isinstance(mappings, (str, bytes)) or not mappings:
        raise SourceAdapterError("at least one frozen price mapping is required")
    cost_pointers = [_mapping_fields(mapping)[0] for mapping in mappings]
    if len(set(cost_pointers)) != len(cost_pointers):
        raise SourceAdapterError("duplicate frozen cost pointer")
    quote_pointers = [pointer for mapping in mappings
        for pointer in _mapping_fields(mapping)[1:4]]
    if len(set(quote_pointers)) != len(quote_pointers):
        raise SourceAdapterError("source quote pointers must be unique across frozen mappings")
    for mapping in mappings:
        if "terms" in mapping:
            identity = hashlib.sha256(mapping["cost_pointer"].encode()).hexdigest()[:20]
            internal_prefix = _term_namespace(identity)
            pointers = _mapping_fields(mapping)[1:4]
            if any(pointer == internal_prefix or pointer.startswith(internal_prefix + "/")
                    for pointer in pointers):
                raise SourceAdapterError("composite aggregate quote pointers overlap private term/total evidence")
            if pointers != (_composite_total_pointer(mapping), _composite_total_currency_pointer(mapping),
                    _composite_total_unit_pointer(mapping)) or mapping["source_unit"] != "USD-total":
                raise SourceAdapterError("composite aggregate pointers and USD-total unit must use the fixed-sum schema")
    if date_pointer is not None:
        _pointer_parts(date_pointer)
    expanded, owners = _expanded_mappings(mappings)
    data = _json(raw_body, max_bytes=parser_bound,
        allow_large=source_fetch_policy is not None and parser_bound > MAX_SOURCE_PAGE_BYTES)
    if source_format == "aws_offer_v1":
        document, evidence = _aws(data, expanded)
    elif source_format == "azure_retail_v1":
        document, evidence = _azure(data, expanded)
    else:
        document, evidence = _gcp(data, expanded, observed)
    if len(owners) != len(evidence):
        raise SourceAdapterError("selected source term evidence differs from the frozen source map")
    grouped_terms: dict[int, list[dict[str, Any]]] = {}
    for (mapping_index, term_id), row in zip(owners, evidence):
        if term_id is not None:
            row["term_id"] = term_id
            grouped_terms.setdefault(mapping_index, []).append(row)
    composite_evidence: list[dict[str, Any]] = []
    for mapping_index, term_rows in grouped_terms.items():
        mapping = mappings[mapping_index]
        terms = _composite_terms(mapping)
        term_by_id = {term["term_id"]: term for term in terms}
        if {row["term_id"] for row in term_rows} != set(term_by_id):
            raise SourceAdapterError("selected composite term set differs from the frozen source map")
        detail = []
        for row in term_rows:
            term = term_by_id[row["term_id"]]
            rate = _decimal(row["rate"], f"selected rate for composite term {row['term_id']}")
            quantity = _decimal(term["quantity"], f"approved quantity for composite term {row['term_id']}")
            conversion = _decimal(term["quantity_conversion"],
                f"approved conversion for composite term {row['term_id']}")
            subtotal = rate * quantity * conversion
            detail.append({"term_id": row["term_id"], "rate": _decstr(rate),
                "currency": row["currency"], "source_unit": row["unit"],
                "quantity": _decstr(quantity), "quantity_unit": term["quantity_unit"],
                "quantity_conversion": _decstr(conversion), "subtotal_usd": _decstr(subtotal),
                "selection": {key: value for key, value in row.items()
                    if key not in {"rate", "currency", "unit", "quantity", "cost_pointer"}}})
        total = fixed_sum_total_usd(document, mapping)
        denominator = _quantity(mapping, f"composite target {mapping['cost_pointer']}")
        total_pointer = _composite_total_pointer(mapping)
        _set_pointer(document, total_pointer, _decstr(total))
        _set_pointer(document, _composite_total_currency_pointer(mapping), "USD")
        _set_pointer(document, _composite_total_unit_pointer(mapping), "USD-total")
        composite_evidence.append({"cost_pointer": mapping["cost_pointer"],
            "format": "fixed_sum_composite_v1", "formula": "sum(rate * quantity * conversion)",
            "total_usd": _decstr(total), "total_pointer": total_pointer,
            "generated_quantity": _decstr(denominator),
            "generated_quantity_unit": mapping["quantity_unit"],
            "terms": detail})
    evidence.extend(composite_evidence)
    if date_pointer is not None:
        source_date: str | None = None
        if source_format == "gcp_billing_sku_v1":
            selected_dates = [row.get("effective_time") for row in evidence]
            source_date = max(selected_dates) if selected_dates else None
        if source_date is None:
            raise SourceAdapterError("the selected source format has no date at the frozen date pointer")
        _set_pointer(document, date_pointer, source_date)
    return ParsedFinancialSource(document=document,
        selection_evidence=tuple(sorted(evidence, key=lambda row: (row["cost_pointer"], row.get("term_id", ""), row.get("format", "")))))


def parse_price_source_pages(source_format: str, pages: Sequence[FetchedSourcePage],
        mappings: Sequence[Mapping[str, Any]], *, observed_at: datetime,
        date_pointer: str | None = None, source_url: str | None = None,
        source_fetch_policy: SourceFetchPolicy | None = None) -> ParsedFinancialSource:
    """Reparse a bounded retained page chain, then select against one document.

    This is the consumer-side entry point for paginated Azure and GCP sources.
    It verifies each stored body digest and the exact continuation chain before
    combining only the vendor's `Items` or `skus` arrays. Raw pages remain
    separate evidence artifacts and are never replaced with the compact result.
    """
    if not isinstance(pages, Sequence) or isinstance(pages, (str, bytes)) or not pages:
        raise SourceAdapterError("at least one retained raw source page is required")
    if len(pages) > MAX_SOURCE_PAGES:
        raise SourceAdapterError("retained source page count exceeds the 12-page bound")
    if source_fetch_policy is None:
        policy_bound = MAX_SOURCE_PAGE_BYTES
        total_bound = MAX_SOURCE_PAGE_BYTES
    else:
        source_fetch_policy.validate()
        if (source_fetch_policy.source_format != source_format
                or source_fetch_policy.source_url != source_url):
            raise SourceAdapterError("retained pages differ from the frozen source fetch policy")
        if len(pages) > source_fetch_policy.max_pages:
            raise SourceAdapterError("retained pages exceed the frozen source fetch policy")
        policy_bound = source_fetch_policy.max_response_bytes
        total_bound = source_fetch_policy.max_total_bytes
    page_total = 0
    for page in pages:
        if (not isinstance(page, FetchedSourcePage) or page.status != 200
                or page.final_url != page.requested_url
                or hashlib.sha256(page.body).hexdigest() != page.sha256):
            raise SourceAdapterError("retained raw page URL, status, or body digest differs")
        _body(page.body, max_bytes=policy_bound,
            allow_large=source_fetch_policy is not None and policy_bound > MAX_SOURCE_PAGE_BYTES)
        page_total += len(page.body)
    if page_total > total_bound:
        raise SourceAdapterError("retained source pages exceed the frozen total-byte budget")
    if source_format == "aws_offer_v1":
        if len(pages) != 1:
            raise SourceAdapterError("AWS offer source must be exactly one bounded document")
        return parse_price_source(source_format, pages[0].body, mappings,
            observed_at=observed_at, date_pointer=date_pointer,
            source_fetch_policy=source_fetch_policy)
    if source_format not in {"azure_retail_v1", "gcp_billing_sku_v1"}:
        raise SourceAdapterError("pagination is supported only for Azure Retail and GCP Billing")
    if not isinstance(source_url, str) or not source_url:
        raise SourceAdapterError("frozen page-chain source URL is required")
    docs = [_json(page.body, max_bytes=policy_bound,
        allow_large=source_fetch_policy is not None and policy_bound > MAX_SOURCE_PAGE_BYTES)
        for page in pages]
    if not all(isinstance(doc, Mapping) for doc in docs):
        raise SourceAdapterError("paginated source response is not a JSON object")
    selectors = _selector_rows(source_format, mappings)
    if source_format == "azure_retail_v1":
        policy = SourceFetchPolicy(source_format=source_format, source_url=source_url)
        if source_url != AZURE_RETAIL_URL:
            raise SourceAdapterError("Azure page chain is outside the frozen Retail API endpoint")
        first_url = _azure_filter_url(policy, selectors)
    else:
        services = {row.get("service_id") for row in selectors}
        if len(services) != 1:
            raise SourceAdapterError("GCP retained pages must bind one exact service")
        service_id = str(next(iter(services)))
        expected_base = f"{GCP_SKU_BASE}/{service_id}/skus"
        if source_url != expected_base:
            raise SourceAdapterError("GCP page chain differs from the frozen service SKU endpoint")
        policy = SourceFetchPolicy(source_format=source_format, source_url=source_url)
        first_url = _gcp_url(policy, service_id)
    for index, (page, doc) in enumerate(zip(pages, docs)):
        if index == 0 and page.requested_url != first_url:
            raise SourceAdapterError("first page URL differs from the frozen source request")
        is_last = index == len(pages) - 1
        if source_format == "azure_retail_v1":
            continuation = doc.get("NextPageLink")
            expected_next = _azure_next_url(page.requested_url, continuation) if continuation else None
            if is_last:
                if expected_next is not None:
                    raise SourceAdapterError("Azure retained page chain ends before its continuation")
            else:
                if expected_next is None or pages[index + 1].requested_url != expected_next:
                    raise SourceAdapterError("Azure retained page chain differs from source continuation")
        else:
            continuation = doc.get("nextPageToken")
            expected_next = _gcp_url(policy, str(next(iter(services))), str(continuation)) if continuation else None
            if is_last and expected_next is not None:
                raise SourceAdapterError("GCP retained page chain ends before its continuation")
            if not is_last and (expected_next is None or pages[index + 1].requested_url != expected_next):
                raise SourceAdapterError("GCP retained page chain differs from source continuation")
    if source_format == "azure_retail_v1":
        combined = {"Items": [], "NextPageLink": None}
        for doc in docs:
            if not isinstance(doc.get("Items"), list):
                raise SourceAdapterError("Azure retained page lacks Items")
            combined["Items"].extend(doc["Items"])
    else:
        combined = {"skus": [], "nextPageToken": ""}
        for doc in docs:
            if not isinstance(doc.get("skus"), list):
                raise SourceAdapterError("GCP retained page lacks skus")
            combined["skus"].extend(doc["skus"])
    merged_body = json.dumps(combined, separators=(",", ":"),
        default=lambda value: (int(value) if value == value.to_integral_value() else _decstr(value))
            if isinstance(value, Decimal) else None).encode()
    _body(merged_body, max_bytes=total_bound,
        allow_large=source_fetch_policy is not None and total_bound > MAX_SOURCE_PAGE_BYTES)
    return parse_price_source(source_format, merged_body,
        mappings, observed_at=observed_at, date_pointer=date_pointer,
        source_fetch_policy=(SourceFetchPolicy(source_format=source_format, source_url=source_url,
            max_response_bytes=total_bound, max_total_bytes=total_bound, max_pages=max(len(pages), 1))
            if source_fetch_policy is None else SourceFetchPolicy(source_format=source_format,
                source_url=source_url, max_response_bytes=total_bound, max_total_bytes=total_bound,
                max_pages=source_fetch_policy.max_pages, timeout_seconds=source_fetch_policy.timeout_seconds,
                large_catalog_review=source_fetch_policy.large_catalog_review)))


def parse_fx_source(source_format: str, raw_body: bytes, *, date_pointer: str,
        rate_pointer: str, base_currency_pointer: str, quote_currency_pointer: str,
        expected_base_currency: str, expected_quote_currency: str,
        source_fetch_policy: SourceFetchPolicy | None = None) -> ParsedFinancialSource:
    """Parse one approved FX source page while preserving its raw as-of date."""
    if source_format not in FX_FORMATS:
        raise SourceAdapterError("unsupported FX source format")
    if source_fetch_policy is None:
        _body(raw_body)
    else:
        source_fetch_policy.validate()
        if source_fetch_policy.source_format != source_format or source_fetch_policy.source_url != ECB_DAILY_URL:
            raise SourceAdapterError("ECB response differs from the frozen source fetch policy")
        _body(raw_body, max_bytes=source_fetch_policy.max_response_bytes,
            allow_large=source_fetch_policy.max_response_bytes > MAX_SOURCE_PAGE_BYTES)
    pointers = (date_pointer, rate_pointer, base_currency_pointer, quote_currency_pointer)
    for pointer in pointers:
        _pointer_parts(pointer)
    if (expected_base_currency, expected_quote_currency) != ("EUR", "USD"):
        raise SourceAdapterError("ECB source only supports its native EUR base and USD quote pair")
    if b"<!DOCTYPE" in raw_body.upper() or b"<!ENTITY" in raw_body.upper():
        raise SourceAdapterError("ECB XML declarations are unsupported")
    try:
        root = ET.fromstring(raw_body)
    except ET.ParseError as exc:
        raise SourceAdapterError("ECB response is not valid XML") from exc
    dates = [node.attrib["time"] for node in root.iter() if "time" in node.attrib]
    rates = [node.attrib["rate"] for node in root.iter()
        if node.attrib.get("currency") == expected_quote_currency and "rate" in node.attrib]
    if len(dates) != 1 or len(rates) != 1:
        raise SourceAdapterError("ECB as-of date or selected currency rate is missing or ambiguous")
    rate = _decimal(rates[0], "ECB FX rate")
    try:
        source_date = datetime.strptime(dates[0], "%Y-%m-%d").date().isoformat()
    except ValueError as exc:
        raise SourceAdapterError("ECB date is not a complete ISO date") from exc
    document: dict[str, Any] = {}
    _set_pointer(document, date_pointer, source_date)
    _set_pointer(document, rate_pointer, _decstr(rate))
    _set_pointer(document, base_currency_pointer, expected_base_currency)
    _set_pointer(document, quote_currency_pointer, expected_quote_currency)
    evidence = ({"format": "ecb_daily_xml_v1", "as_of_date": source_date,
        "rate": _decstr(rate), "base_currency": expected_base_currency,
        "quote_currency": expected_quote_currency, "quote_direction": "USD_PER_EUR"},)
    return ParsedFinancialSource(document=document, selection_evidence=evidence)


def raw_sha256(raw_body: bytes) -> str:
    """Hash exact response bytes; transport/producer owns retrieval timestamp."""
    _body(raw_body)
    return hashlib.sha256(raw_body).hexdigest()
