"""Bounded, opt-in observation producer for the WEEK freshness receipt.

The caller injects only public HTTP transport and an explicit clock. This module
normalizes raw responses using approved frozen mappings, reads the local ledger
under its existing read-only inspection API, and delegates final acceptance to
the WEEK receipt validator. It never reserves funds or invokes providers.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from typing import Any, Mapping, Protocol
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .week_financial_source_adapters import (
    FetchedSourcePage, SourceAdapterError, SourceFetchPolicy, SourceFetchResponse,
    fetch_source_pages, fixed_sum_total_usd, parse_fx_source, parse_price_source_pages,
    _composite_total_currency_pointer, _composite_total_pointer,
    _composite_total_unit_pointer,
)


class FinancialFreshnessBlocked(RuntimeError):
    """A specific fail-closed result; callers must preserve original cleanup."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def as_dict(self) -> dict[str, str]:
        return {"status": "blocked", "code": self.code, "detail": self.detail}


class PublicFinancialObserver(Protocol):
    def fetch(self, source_url: str, *, timeout_seconds: float) -> "PublicResponse": ...


@dataclass(frozen=True)
class PublicResponse:
    final_url: str
    body: bytes
    # Source-adapter responses carry compact parser output separately from the
    # exact raw catalog pages. Legacy JSON responses leave these fields empty.
    document: Mapping[str, Any] | None = None
    source_format: str | None = None
    pages: tuple[FetchedSourcePage, ...] = ()
    selection_evidence: tuple[Mapping[str, Any], ...] = ()
    fetch_policy_sha256: str | None = None
    parser_id: str | None = None
    parser_sha256: str | None = None


class UrllibPublicTransport:
    """Credential-free HTTPS GET boundary for explicitly approved public sources."""

    _MAX_BODY_BYTES = 4 * 1024 * 1024
    _READ_CHUNK_BYTES = 64 * 1024

    def __init__(self, *, monotonic: Any = None):
        # Injectable only to make the elapsed-body-budget behavior deterministic
        # in offline tests. This is not a wall-clock guarantee for DNS/connect.
        self._monotonic = monotonic or time.monotonic

    class _RejectRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    def fetch(self, source_url: str, *, timeout_seconds: float = 10.0) -> PublicResponse:
        parsed = urlsplit(source_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or not 0 < timeout_seconds <= 30):
            raise ValueError("public financial source URL or timeout is invalid")
        request = Request(source_url, headers={"Accept": "application/json", "User-Agent": "CNB-WEEK-financial-observer/1"})
        # Do not let urllib follow an unapproved redirect before the caller can
        # compare the final URL against the frozen source allowlist.
        opener = build_opener(self._RejectRedirect())
        with opener.open(request, timeout=timeout_seconds) as response:
            final_url = response.geturl()
            read_once = getattr(response, "read1", None)
            if not callable(read_once):
                raise ValueError("public financial response lacks the required single-read operation")
            body_parts: list[bytes] = []
            body_size = 0
            body_started = self._monotonic()
            while True:
                if self._monotonic() - body_started >= timeout_seconds:
                    raise TimeoutError("public financial response exceeded the total body-read time bound")
                chunk = read_once(min(self._READ_CHUNK_BYTES,
                    self._MAX_BODY_BYTES - body_size + 1))
                elapsed = self._monotonic() - body_started
                if elapsed >= timeout_seconds:
                    raise TimeoutError("public financial response exceeded the total body-read time bound")
                if not chunk:
                    break
                body_size += len(chunk)
                if body_size > self._MAX_BODY_BYTES:
                    raise ValueError("public financial response exceeds the 4 MiB bound")
                body_parts.append(chunk)
            body = b"".join(body_parts)
        return PublicResponse(final_url=final_url, body=body)


class BoundedOfficialGetter:
    """Small lazy HTTPS GET boundary used by the source-aware WEEK adapter."""

    _ALLOWED_HOSTS = {"pricing.us-east-1.amazonaws.com", "prices.azure.com",
        "cloudbilling.googleapis.com", "www.ecb.europa.eu"}

    def __init__(self, *, monotonic: Any = None):
        self._monotonic = monotonic or time.monotonic

    class _RejectRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    def __call__(self, url: str, headers: Mapping[str, str], timeout_seconds: float,
            max_bytes: int) -> SourceFetchResponse:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname not in self._ALLOWED_HOSTS
                or parsed.username or parsed.password or parsed.fragment
                or not 0 < timeout_seconds <= 10 or type(max_bytes) is not int
                or not 1 <= max_bytes <= 400_000_000):
            raise ValueError("official source request is outside its explicit bounded policy")
        request = Request(url, headers={"User-Agent": "CNB-WEEK-source-observer/1", **dict(headers)})
        opener = build_opener(self._RejectRedirect())
        with opener.open(request, timeout=timeout_seconds) as response:
            final_url = response.geturl()
            status = response.status
            declared_length = response.headers.get("Content-Length")
            if declared_length is not None and int(declared_length) > max_bytes:
                raise ValueError("official source response exceeds its per-page byte bound")
            read_once = getattr(response, "read1", None)
            if not callable(read_once):
                raise ValueError("official source response lacks a single-read operation")
            started = self._monotonic()
            parts: list[bytes] = []
            size = 0
            while True:
                if self._monotonic() - started >= timeout_seconds:
                    raise TimeoutError("official source body exceeded its elapsed-time bound")
                chunk = read_once(min(64 * 1024, max_bytes - size + 1))
                if self._monotonic() - started >= timeout_seconds:
                    raise TimeoutError("official source body exceeded its elapsed-time bound")
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError("official source response exceeds its per-page byte bound")
                parts.append(chunk)
            safe_headers = {key: value for key, value in response.headers.items()
                if key.lower() in {"date", "etag", "content-type", "last-modified"}}
        return SourceFetchResponse(final_url=final_url, status=status,
            body=b"".join(parts), headers=safe_headers)


class CatalogPublicObserver:
    """Fetch and parse only the exact frozen source policies supplied to it."""

    def __init__(self, *, price_sources: list[Mapping[str, Any]], fx_source: Mapping[str, Any],
            fetch: Any, clock: Any, gcp_token_provider: Any = None):
        self._price_sources = {row["source_url"]: row for row in price_sources}
        self._fx_source = dict(fx_source)
        self._fetch = fetch
        self._clock = clock
        self._gcp_token_provider = gcp_token_provider

    def fetch(self, source_url: str, *, timeout_seconds: float) -> PublicResponse:
        try:
            if source_url in self._price_sources:
                source = self._price_sources[source_url]
                source_format = source["source_format"]
                policy = SourceFetchPolicy.from_mapping(source_format, source_url, source["fetch_limits"])
                pages = fetch_source_pages(policy=policy, mappings=source["mappings"],
                    fetch=self._fetch, clock=self._clock, gcp_token_provider=self._gcp_token_provider)
                content_type = next((value for key, value in pages[0].headers.items()
                    if key.lower() == "content-type"), "").split(";", 1)[0].strip().lower()
                if content_type != "application/json":
                    raise SourceAdapterError("catalog response content type is not application/json")
                observed = max(page.observed_at for page in pages)
                parsed = parse_price_source_pages(source_format, pages, source["mappings"],
                    observed_at=observed, date_pointer=source["date_pointer"], source_url=source_url,
                    source_fetch_policy=policy)
            elif source_url == self._fx_source.get("source_url"):
                source = self._fx_source
                source_format = source["source_format"]
                policy = SourceFetchPolicy.from_mapping(source_format, source_url, source["fetch_limits"])
                pages = fetch_source_pages(policy=policy, mappings=[], fetch=self._fetch,
                    clock=self._clock, gcp_token_provider=self._gcp_token_provider)
                content_type = next((value for key, value in pages[0].headers.items()
                    if key.lower() == "content-type"), "").split(";", 1)[0].strip().lower()
                if content_type not in {"application/xml", "text/xml"}:
                    raise SourceAdapterError("ECB response content type is not XML")
                observed = max(page.observed_at for page in pages)
                parsed = parse_fx_source(source_format, pages[0].body,
                    date_pointer=source["date_pointer"], rate_pointer=source["rate_pointer"],
                    base_currency_pointer=source["base_currency_pointer"],
                    quote_currency_pointer=source["quote_currency_pointer"],
                    expected_base_currency="EUR", expected_quote_currency="USD",
                    source_fetch_policy=policy)
            else:
                raise SourceAdapterError("source URL is outside the frozen catalog policy")
        except Exception as exc:
            raise FinancialFreshnessBlocked("source_fetch_failed",
                f"bounded official source collection failed for {source_url}") from exc
        document_bytes = _json_bytes(parsed.document)
        policy_bytes = _json_bytes({"source_format": source_format, "source_url": source_url,
            "fetch_limits": source["fetch_limits"], "parser_id": source["parser_id"],
            "parser_sha256": source["parser_sha256"]})
        return PublicResponse(final_url=source_url, body=document_bytes,
            document=parsed.document, source_format=source_format, pages=pages,
            selection_evidence=parsed.selection_evidence,
            fetch_policy_sha256=hashlib.sha256(policy_bytes).hexdigest(),
            parser_id=source["parser_id"], parser_sha256=source["parser_sha256"])


def build_default_catalog_observer(*, settings: Mapping[str, Any], policy: Mapping[str, Any],
        clock: Any, fetch: Any = None, gcp_token_provider: Any = None) -> CatalogPublicObserver:
    """Lazily bind the frozen collector limits and existing private GCP ADC source."""
    from .week_financial_source_adapters import PRICE_FORMATS

    observation = settings.get("week_financial_observation")
    if not isinstance(observation, Mapping):
        raise FinancialFreshnessBlocked("source_mapping_missing", "hashed settings lack the WEEK source policy")
    price_sources = policy.get("price_sources")
    fx_source = policy.get("fx_source")
    if not isinstance(price_sources, list) or not isinstance(fx_source, Mapping):
        raise FinancialFreshnessBlocked("source_mapping_missing", "activated WEEK policy lacks catalog sources")
    if observation.get("price_sources") != price_sources or observation.get("fx_source") != fx_source:
        raise FinancialFreshnessBlocked("source_mapping_mismatch", "hashed WEEK settings differ from the approved catalog policy")
    from . import week_financial_source_adapters as adapter_module
    parser_digest = hashlib.sha256(Path(adapter_module.__file__).read_bytes()).hexdigest()
    for source in [*price_sources, fx_source]:
        if (not isinstance(source, Mapping)
                or source.get("parser_id") != "cloud_network_benchmark.week_financial_source_adapters/v1"
                or source.get("parser_sha256") != parser_digest):
            raise FinancialFreshnessBlocked("source_parser_identity_mismatch", "frozen source policy does not pin the exact local parser module")
    formats = {row.get("source_format") for row in price_sources if isinstance(row, Mapping)}
    formats.add(fx_source.get("source_format"))
    if any(source_format not in PRICE_FORMATS | {"ecb_daily_xml_v1"} for source_format in formats):
        raise FinancialFreshnessBlocked("source_format_unsupported", "WEEK policy contains an unsupported official source format")
    if fetch is None:
        fetch = BoundedOfficialGetter()
    if "gcp_billing_sku_v1" in formats and gcp_token_provider is None:
        profile = observation.get("gcp_auth_profile")
        archive = settings.get("archive_sink")
        required = {"source_credentials_file", "source_credentials_sha256", "expected_source_principal"}
        if (not isinstance(profile, Mapping) or set(profile) != required
                or not isinstance(archive, Mapping)
                or profile.get("source_credentials_file") != archive.get("source_credentials_file")
                or profile.get("expected_source_principal") != archive.get("expected_source_principal")):
            raise FinancialFreshnessBlocked("gcp_auth_profile_missing", "GCP Billing requires the exact source-bound noninteractive ADC profile")
        credential_path = Path(str(profile["source_credentials_file"])).absolute()
        credential_digest = profile.get("source_credentials_sha256")
        if (not credential_path.is_absolute() or credential_path.is_symlink()
                or any(parent.is_symlink() for parent in credential_path.parents)
                or not credential_path.is_file() or _sha(_regular_bytes(credential_path)) != credential_digest):
            raise FinancialFreshnessBlocked("gcp_auth_profile_changed", "source-bound GCP ADC bytes are missing or changed")

        def acquire_gcp_token() -> str:
            if _sha(_regular_bytes(credential_path)) != credential_digest:
                raise ValueError("source-bound GCP ADC changed before token refresh")
            from .gcs_archive import _safe_source_adc
            _safe_source_adc(credential_path, str(profile["expected_source_principal"]))
            from google.auth import load_credentials_from_file
            from google.auth import exceptions as auth_exceptions
            from google.auth.transport.requests import Request as AuthRequest
            from requests.adapters import HTTPAdapter
            from .gcs_archive import _GoogleRequestBudget, _disable_http_retries
            credentials, _ = load_credentials_from_file(str(credential_path),
                scopes=["https://www.googleapis.com/auth/cloud-platform"])
            try:
                budget = _GoogleRequestBudget(auth_exceptions.TransportError)
                auth_session = AuthRequest().session
                _disable_http_retries(auth_session, HTTPAdapter, budget)
                auth_request = AuthRequest(session=auth_session)
                bounded_auth_request = lambda *args, **kwargs: budget.auth_request(
                    auth_request, *args, **kwargs)
                with budget.operation(timeout_seconds=10):
                    credentials.refresh(bounded_auth_request)
                token = credentials.token
            finally:
                credentials = None
            if (not isinstance(token, str) or not token.strip() or "\n" in token or "\r" in token
                    or _sha(_regular_bytes(credential_path)) != credential_digest):
                raise ValueError("source-bound GCP token refresh failed or changed its ADC source")
            return token

        gcp_token_provider = acquire_gcp_token
    return CatalogPublicObserver(price_sources=price_sources, fx_source=fx_source,
        fetch=fetch, clock=clock, gcp_token_provider=gcp_token_provider)


def _utc(value: datetime, label: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise FinancialFreshnessBlocked("observation_time_invalid", f"{label} must be timezone aware")
    return value.astimezone(timezone.utc)


def _regular_bytes(path: Path) -> bytes:
    path = Path(path).absolute()
    if (path.is_symlink() or not path.is_file()
            or any(parent.is_symlink() for parent in path.parents)):
        raise FinancialFreshnessBlocked("source_not_regular", f"bound source is not a regular file: {path}")
    return path.read_bytes()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(value: Mapping[str, Any]) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False) + "\n").encode("utf-8")


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in source JSON")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number is forbidden: {value}")


def _json_pointer(value: Any, pointer: str) -> Any:
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ValueError("JSON pointer must be absolute")
    current = value
    for token in pointer[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        current = current[int(token)] if isinstance(current, list) else current[token]
    return current


def _pointer_parts(pointer: Any) -> list[str]:
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ValueError("JSON pointer must be absolute")
    return [part.replace("~1", "/").replace("~0", "~")
        for part in pointer[1:].split("/")]


def _set_json_pointer(value: Any, pointer: str, replacement: Any) -> None:
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise FinancialFreshnessBlocked("price_mapping_invalid", "cost pointer must be absolute")
    tokens = [part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")]
    current = value
    for token in tokens[:-1]:
        current = current[int(token)] if isinstance(current, list) else current[token]
    key = tokens[-1]
    if isinstance(current, list):
        current[int(key)] = replacement
    else:
        current[key] = replacement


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


def _source_datetime(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("source date basis must be a string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        if len(value) != 10:
            raise ValueError("source date must be a complete ISO date or timestamp")
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def _set_price_date_metadata(value: Any, checked_on: str) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "priced_on":
                value[key] = checked_on
            else:
                _set_price_date_metadata(child, checked_on)
    elif isinstance(value, list):
        for child in value:
            _set_price_date_metadata(child, checked_on)


def _source_response(transport: PublicFinancialObserver, source_url: str,
        *, timeout_seconds: float, clock: Any, end: datetime) -> tuple[
            bytes, datetime, datetime, dict[str, Any], dict[str, Any] | None]:
    parsed = urlsplit(source_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise FinancialFreshnessBlocked("source_not_allowlisted", "approved source URL must be credential-free HTTPS")
    try:
        result = transport.fetch(source_url, timeout_seconds=timeout_seconds)
    except Exception as exc:
        raise FinancialFreshnessBlocked("source_fetch_failed", f"public source fetch failed for {source_url}") from exc
    if not isinstance(result, PublicResponse) or result.final_url != source_url:
        raise FinancialFreshnessBlocked("source_redirected", "final response URL differs from the frozen allowlisted URL")
    body = result.body
    adapted: dict[str, Any] | None = None
    if result.document is not None:
        if not isinstance(result.document, Mapping) or not result.pages:
            raise FinancialFreshnessBlocked("response_invalid", "adapted response lacks a parsed document or raw pages")
        if len(body) > 4 * 1024 * 1024 or not body:
            raise FinancialFreshnessBlocked("response_invalid", "canonical parsed source document exceeds 4 MiB")
        try:
            payload = json.loads(body, parse_float=Decimal, parse_int=Decimal,
                parse_constant=_reject_json_constant, object_pairs_hook=_unique_json_pairs)
        except (UnicodeDecodeError, ValueError) as exc:
            raise FinancialFreshnessBlocked("response_invalid", "canonical parsed source document is invalid") from exc
        if payload != result.document:
            raise FinancialFreshnessBlocked("response_invalid", "canonical parsed document differs from its retained response")
        observed_values = [_utc(page.observed_at, "page_observed_at") for page in result.pages]
        if any(page.status != 200 or page.final_url != page.requested_url
                or hashlib.sha256(page.body).hexdigest() != page.sha256 for page in result.pages):
            raise FinancialFreshnessBlocked("response_invalid", "raw catalog page URL, status, or digest is invalid")
        observed_at = max(observed_values)
        valid_until = min(value + timedelta(seconds=86_400) for value in observed_values)
        adapted = {"source_format": result.source_format, "pages": result.pages,
            "document": dict(result.document),
            "selection_evidence": tuple(dict(row) for row in result.selection_evidence),
            "fetch_policy_sha256": result.fetch_policy_sha256,
            "parser_id": result.parser_id, "parser_sha256": result.parser_sha256}
    else:
        if not isinstance(body, bytes) or not body or len(body) > 4 * 1024 * 1024:
            raise FinancialFreshnessBlocked("response_invalid", "public source response is empty or exceeds 4 MiB")
        try:
            payload = json.loads(body, parse_float=Decimal, parse_int=Decimal,
                parse_constant=_reject_json_constant, object_pairs_hook=_unique_json_pairs)
        except (UnicodeDecodeError, ValueError) as exc:
            raise FinancialFreshnessBlocked("response_invalid", "public source response is not valid JSON") from exc
        # Legacy response time is taken only after fetch; new v3 policies reject
        # this response shape before it can become a receipt.
        observed_at = _utc(clock(), "observation_clock")
        valid_until = observed_at + timedelta(seconds=86_400)
    if valid_until < end:
        raise FinancialFreshnessBlocked("observation_horizon_short", "public source observation does not cover original cleanup end")
    return body, observed_at, valid_until, payload, adapted


def _normalize_price(*, frozen_price: Mapping[str, Any], policy_sources: Any,
        local_derivations: Any, included_components: Any, official_urls: list[str], transport: PublicFinancialObserver,
        clock: Any, end: datetime, timeout_seconds: float) -> tuple[dict[str, Any], list[dict[str, Any]], datetime, datetime]:
    if not isinstance(policy_sources, list) or not policy_sources:
        raise FinancialFreshnessBlocked("price_mapping_missing", "approved WEEK policy has no public price source mappings")
    urls = [row.get("source_url") for row in policy_sources if isinstance(row, Mapping)]
    if (len(urls) != len(policy_sources) or len(urls) != len(set(urls))
            or set(urls) != set(official_urls)):
        raise FinancialFreshnessBlocked("price_mapping_scope", "price mappings must cover each frozen official URL exactly once")
    expected_leaves = _amount_leaves(frozen_price)
    configured_leaves: set[str] = set()
    normalized = json.loads(json.dumps(frozen_price))
    records: list[dict[str, Any]] = []
    observed_times: list[datetime] = []
    expiry: list[datetime] = []
    source_mapped_leaves: set[str] = set()
    term_values: dict[str, list[Decimal]] = {}
    leaf_rounding: dict[str, str] = {}
    for source in policy_sources:
        legacy_source = set(source) == {"source_url", "date_pointer", "mappings"}
        if not legacy_source and set(source) != {"source_format", "source_url", "date_pointer", "mappings", "fetch_limits",
                "parser_id", "parser_sha256"}:
            raise FinancialFreshnessBlocked("price_mapping_invalid", "price source policy has unsupported fields")
        source_url = source["source_url"]
        body, at, until, document, adapted = _source_response(transport, source_url,
            timeout_seconds=timeout_seconds, clock=clock, end=end)
        if (not legacy_source and (adapted is None or adapted["source_format"] != source["source_format"]
                or adapted["parser_id"] != source["parser_id"]
                or adapted["parser_sha256"] != source["parser_sha256"]
                or adapted["fetch_policy_sha256"] != hashlib.sha256(_json_bytes({
                    "source_format": source["source_format"], "source_url": source_url,
                    "fetch_limits": source["fetch_limits"], "parser_id": source["parser_id"],
                    "parser_sha256": source["parser_sha256"]})).hexdigest())):
            raise FinancialFreshnessBlocked("source_adapter_mismatch", "source response was not produced by its exact frozen adapter policy")
        if source["date_pointer"] is None:
            # Some official catalogs publish no effective/publication date.
            # The frozen null policy preserves that absence; freshness is the
            # independently observed successful HTTP retrieval time.
            raw_date = None
            date_basis = {"field": None, "value": None}
        else:
            try:
                raw_date = _json_pointer(document, source["date_pointer"])
                source_at = _source_datetime(raw_date)
                if source_at > at:
                    raise ValueError("price source date is future-dated")
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise FinancialFreshnessBlocked("price_date_missing", "approved price date pointer is absent or invalid") from exc
            date_basis = {"field": source["date_pointer"], "value": raw_date}
        if not isinstance(source["mappings"], list) or not source["mappings"]:
            raise FinancialFreshnessBlocked("price_mapping_missing", "approved price source has no monetary mappings")
        for mapping in source["mappings"]:
            required_mapping = {"cost_pointer", "source_pointer", "source_currency",
                "source_currency_pointer", "source_unit", "source_unit_pointer", "quantity",
                "quantity_unit", "quantity_conversion", "rounding"}
            if isinstance(mapping, Mapping):
                if "terms" in mapping:
                    required_mapping |= {"terms"}
                elif "selector" in mapping:
                    required_mapping |= {"selector"}
            if (not isinstance(mapping, Mapping) or set(mapping) != required_mapping
                    or not isinstance(mapping["cost_pointer"], str)
                    or not isinstance(mapping["source_pointer"], str)
                    or mapping["source_currency"] != "USD"
                    or not isinstance(mapping["source_currency_pointer"], str)
                    or not isinstance(mapping["source_unit"], str) or not mapping["source_unit"]
                    or not isinstance(mapping["source_unit_pointer"], str)
                    or not isinstance(mapping["quantity_unit"], str) or not mapping["quantity_unit"]
                    or mapping["rounding"] not in {"exact", "ceil-0.0001"}
                    or ("selector" in mapping and not isinstance(mapping["selector"], Mapping))
                    or ("terms" in mapping and (not isinstance(mapping["terms"], list)
                        or len(mapping["terms"]) < 2))):
                    raise FinancialFreshnessBlocked("price_mapping_invalid", "price source mapping is malformed or has unsupported non-USD currency")
            target = mapping["cost_pointer"]
            component = target.split("/")[-2] if target.count("/") >= 2 else ""
            if component in {"tax", "uncertainty"}:
                raise FinancialFreshnessBlocked("price_mapping_scope", "tax and uncertainty amounts require explicit local derivations")
            prior_rounding = leaf_rounding.setdefault(target, mapping["rounding"])
            if prior_rounding != mapping["rounding"]:
                raise FinancialFreshnessBlocked("price_mapping_invalid", "composite price terms disagree on final leaf rounding")
            if "terms" in mapping:
                seen_terms = set()
                for term in mapping["terms"]:
                    if (not isinstance(term, Mapping) or set(term) != {"term_id", "source_unit",
                            "quantity", "quantity_unit", "quantity_conversion", "selector"}
                            or not isinstance(term.get("term_id"), str) or not term["term_id"]
                            or any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
                                for char in term["term_id"])
                            or term["term_id"] in seen_terms
                            or not isinstance(term.get("selector"), Mapping)):
                        raise FinancialFreshnessBlocked("price_mapping_invalid", "composite source terms are malformed or duplicated")
                    seen_terms.add(term["term_id"])
            source_mapped_leaves.add(target)
            try:
                approved = _json_pointer(frozen_price, target)
                if "terms" in mapping:
                    # Composite amounts are derived from raw selected terms;
                    # never rely on a parser's quotient or a rounded unit-rate
                    # projection at the monetary decision boundary.
                    calculated = fixed_sum_total_usd(document, mapping)
                    # Composite quotes expose a direct fixed USD sum. Do not
                    # divide by the generated quantity: heterogeneous source
                    # units have already been converted by each frozen term.
                    expected_total = _composite_total_pointer(mapping)
                    expected_currency = _composite_total_currency_pointer(mapping)
                    expected_unit = _composite_total_unit_pointer(mapping)
                    if (mapping["source_pointer"] != expected_total
                            or mapping["source_currency_pointer"] != expected_currency
                            or mapping["source_unit_pointer"] != expected_unit
                            or mapping["source_unit"] != "USD-total"):
                        raise FinancialFreshnessBlocked("price_mapping_invalid",
                            f"composite pointers or total unit are not canonical at {target}")
                    reported_total = Decimal(str(_json_pointer(document, expected_total)))
                    reported_currency = _json_pointer(document, expected_currency)
                    reported_unit = _json_pointer(document, expected_unit)
                    if (not reported_total.is_finite() or reported_total != calculated
                            or reported_currency != "USD" or reported_unit != "USD-total"):
                        raise FinancialFreshnessBlocked("price_source_evidence_mismatch",
                            f"recomputed composite terms differ from the parser's exact total at {target}")
                else:
                    raw_currency = _json_pointer(document, mapping["source_currency_pointer"])
                    raw_unit = _json_pointer(document, mapping["source_unit_pointer"])
                    if raw_currency != mapping["source_currency"] or raw_unit != mapping["source_unit"]:
                        raise FinancialFreshnessBlocked("price_currency_or_unit_mismatch",
                            f"raw source currency/unit differs from approved mapping at {target}")
                    raw_rate = Decimal(str(_json_pointer(document, mapping["source_pointer"])))
                    quantity = Decimal(str(mapping["quantity"]))
                    conversion = Decimal(str(mapping["quantity_conversion"]))
                    if (not raw_rate.is_finite() or raw_rate <= 0 or not quantity.is_finite()
                            or quantity <= 0 or not conversion.is_finite() or conversion <= 0):
                        raise ValueError("rate, quantity and unit conversion must be finite and positive")
                    calculated = raw_rate * quantity * conversion
                if not Decimal(str(approved)).is_finite():
                    raise ValueError("frozen amount must be finite")
                term_values.setdefault(target, []).append(calculated)
            except FinancialFreshnessBlocked:
                raise
            except Exception as exc:
                raise FinancialFreshnessBlocked("price_mapping_invalid", f"price source mapping does not resolve at {target}") from exc
        observed_times.append(at)
        expiry.append(until)
        records.append({"source_url": source_url, "response_body": body,
            "observed_at": at, "valid_until": until,
            "date_basis": date_basis, "adapter": adapted})
    for target, terms in term_values.items():
        try:
            calculated = sum(terms, Decimal(0))
            if leaf_rounding[target] == "ceil-0.0001":
                calculated = calculated.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
            approved = Decimal(str(_json_pointer(frozen_price, target)))
            if not calculated.is_finite() or not approved.is_finite() or calculated != approved:
                raise FinancialFreshnessBlocked("price_changed", f"observed official unit price times approved quantity or fixed sum differs from the frozen workflow component at {target}")
            configured_leaves.add(target)
        except FinancialFreshnessBlocked:
            raise
        except Exception as exc:
            raise FinancialFreshnessBlocked("price_mapping_invalid", "composite source terms do not resolve to a finite workflow amount") from exc
    if not isinstance(local_derivations, list):
        raise FinancialFreshnessBlocked("price_derivation_invalid", "approved local price derivations must be an explicit list")
    for derivation in local_derivations:
        if (not isinstance(derivation, Mapping) or set(derivation) != {
                "cost_pointer", "basis_cost_pointers", "multiplier", "rounding"}
                or derivation.get("rounding") not in {"exact", "ceil-0.0001"}):
            raise FinancialFreshnessBlocked("price_derivation_invalid", "local price derivation is malformed")
        target = derivation["cost_pointer"]
        component = target.split("/")[-2] if target.count("/") >= 2 else ""
        if component not in {"tax", "uncertainty"}:
            raise FinancialFreshnessBlocked("price_derivation_scope", "local derivations are limited to explicitly approved tax or uncertainty components")
        if target in configured_leaves:
            raise FinancialFreshnessBlocked("price_mapping_overlap", "price source mapping and local derivation overlap")
        basis_pointers = derivation.get("basis_cost_pointers")
        if (target not in expected_leaves or not isinstance(basis_pointers, list)
                or not basis_pointers or any(not isinstance(pointer, str) for pointer in basis_pointers)
                or len(set(basis_pointers)) != len(basis_pointers)
                or any(pointer not in expected_leaves or pointer == target for pointer in basis_pointers)):
            raise FinancialFreshnessBlocked("price_derivation_scope", "local derivations must bind complete-workflow amount_usd leaves")
        try:
            basis = sum((Decimal(str(_json_pointer(frozen_price, pointer)))
                for pointer in basis_pointers), Decimal(0))
            multiplier = Decimal(str(derivation["multiplier"]))
            target_value = Decimal(str(_json_pointer(frozen_price, target)))
            if (not basis.is_finite() or basis < 0 or not multiplier.is_finite()
                    or multiplier < 0):
                raise ValueError("basis and multiplier must be finite and nonnegative")
            calculated = basis * multiplier
            if derivation["rounding"] == "ceil-0.0001":
                calculated = calculated.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
            if calculated != target_value:
                raise FinancialFreshnessBlocked("price_changed", f"approved local derivation differs from frozen workflow cost at {target}")
        except FinancialFreshnessBlocked:
            raise
        except Exception as exc:
            raise FinancialFreshnessBlocked("price_derivation_invalid", "local derivation pointers or values are invalid") from exc
        configured_leaves.add(target)
    if not isinstance(included_components, list):
        raise FinancialFreshnessBlocked("included_component_invalid", "approved included components must be an explicit list")
    for included in included_components:
        if (not isinstance(included, Mapping) or set(included) != {
                "cost_pointer", "provider", "reason", "included_in_cost_pointers"}
                or included.get("provider") != "gcp"
                or not isinstance(included.get("reason"), str)
                or not included["reason"].strip() or len(included["reason"]) > 500):
            raise FinancialFreshnessBlocked("included_component_invalid", "only an explicit GCP cleanup-support inclusion declaration is supported")
        target = included["cost_pointer"]
        basis_pointers = included.get("included_in_cost_pointers")
        try:
            target_parts = _pointer_parts(target)
        except ValueError as exc:
            raise FinancialFreshnessBlocked("included_component_scope", "included component pointer is invalid") from exc
        templates = frozen_price.get("provider_run_envelope_templates")
        if (len(target_parts) != 6 or target_parts[0] != "provider_run_envelope_templates"
                or target_parts[2:] != ["gcp", "components", "expiry_cleanup_support", "amount_usd"]
                or not isinstance(templates, Mapping) or target_parts[1] not in templates
                or not isinstance(templates[target_parts[1]], Mapping)
                or not isinstance(templates[target_parts[1]].get("gcp"), Mapping)
                or target in configured_leaves or target not in expected_leaves
                or not isinstance(basis_pointers, list) or not basis_pointers
                or any(not isinstance(pointer, str) or pointer not in source_mapped_leaves
                    or pointer == target
                    for pointer in basis_pointers)
                or len(set(basis_pointers)) != len(basis_pointers)):
            raise FinancialFreshnessBlocked("included_component_scope", "only a frozen GCP cleanup-support inclusion may cite unique source-mapped costs")
        if any(_pointer_parts(pointer)[:4] != target_parts[:4]
                or len(_pointer_parts(pointer)) != 6
                or _pointer_parts(pointer)[4] == "expiry_cleanup_support"
                for pointer in basis_pointers):
            raise FinancialFreshnessBlocked("included_component_scope", "included GCP cleanup support basis must stay within the same template/provider and priced component leaves")
        try:
            included_amount = Decimal(str(_json_pointer(frozen_price, target)))
        except Exception as exc:
            raise FinancialFreshnessBlocked("included_component_invalid", "included GCP cleanup support amount is missing") from exc
        if not included_amount.is_finite() or included_amount != 0:
            raise FinancialFreshnessBlocked("included_component_nonzero", "included GCP cleanup support must remain exactly zero")
        configured_leaves.add(target)
    if configured_leaves != expected_leaves:
        raise FinancialFreshnessBlocked("price_mapping_incomplete", "approved source mappings and local derivations must cover every frozen amount_usd leaf exactly once")
    checked_on = max(observed_times).date().isoformat()
    normalized["prices_checked_on"] = checked_on
    _set_price_date_metadata(normalized, checked_on)
    # One CheckedSource timestamp covers the normalized document as a whole;
    # use the latest retrieval because prices_checked_on reflects that same
    # observation date. Expiry remains bounded by the earliest source expiry.
    return normalized, records, max(observed_times), min(expiry)


def _normalize_fx(*, frozen_fx: Mapping[str, Any], policy: Any,
        official_urls: list[str], transport: PublicFinancialObserver,
        clock: Any, end: datetime, timeout_seconds: float) -> tuple[dict[str, Any], dict[str, Any]]:
    expected_policy = {"source_format", "source_url", "fetch_limits", "parser_id", "parser_sha256", "date_pointer", "rate_pointer",
        "base_currency_pointer", "quote_currency_pointer", "quote_direction", "max_asof_age_seconds"}
    legacy_policy = {"source_url", "date_pointer", "rate_pointer", "base_currency_pointer",
        "quote_currency_pointer", "quote_direction", "max_asof_age_seconds"}
    legacy = isinstance(policy, Mapping) and set(policy) == legacy_policy
    if (not isinstance(policy, Mapping) or (not legacy and set(policy) != expected_policy)
            or (not legacy and policy.get("source_format") != "ecb_daily_xml_v1")
            or policy.get("source_url") not in official_urls
            or type(policy.get("max_asof_age_seconds")) is not int
            or not 1 <= policy["max_asof_age_seconds"] <= 7 * 86_400):
        raise FinancialFreshnessBlocked("fx_mapping_missing", "approved WEEK policy has no valid public FX source mapping")
    body, at, until, document, adapted = _source_response(transport, policy["source_url"],
        timeout_seconds=timeout_seconds, clock=clock, end=end)
    expected_fetch_digest = None if legacy else hashlib.sha256(_json_bytes({"source_format": policy.get("source_format"),
        "source_url": policy["source_url"], "fetch_limits": policy["fetch_limits"],
        "parser_id": policy.get("parser_id"), "parser_sha256": policy.get("parser_sha256")})).hexdigest()
    if (not legacy and (adapted is None or adapted["source_format"] != policy["source_format"]
            or adapted["parser_id"] != policy["parser_id"]
            or adapted["parser_sha256"] != policy["parser_sha256"]
            or adapted["fetch_policy_sha256"] != expected_fetch_digest)):
        raise FinancialFreshnessBlocked("source_adapter_mismatch", "FX response was not produced by its exact frozen adapter policy")
    try:
        raw_date = _json_pointer(document, policy["date_pointer"])
        source_at = _source_datetime(raw_date)
        raw_rate = _json_pointer(document, policy["rate_pointer"])
        raw_rate_value = str(raw_rate)
        observed_rate = Decimal(raw_rate_value)
        bound = Decimal(str(frozen_fx["conservative_eur_per_unit"]))
        raw_base = _json_pointer(document, policy["base_currency_pointer"])
        raw_quote = _json_pointer(document, policy["quote_currency_pointer"])
    except Exception as exc:
        raise FinancialFreshnessBlocked("fx_mapping_invalid", "approved FX response pointers do not resolve") from exc
    if source_at > at:
        raise FinancialFreshnessBlocked("fx_date_future", "FX source as-of date is future-dated")
    if at - source_at > timedelta(seconds=policy["max_asof_age_seconds"]):
        raise FinancialFreshnessBlocked("fx_asof_stale", "fresh FX response contains an as-of rate older than its approved bound")
    direction = policy.get("quote_direction")
    if direction == "EUR_PER_USD" and (raw_base, raw_quote) == ("USD", "EUR"):
        rate = observed_rate
    elif direction == "USD_PER_EUR" and (raw_base, raw_quote) == ("EUR", "USD"):
        if not observed_rate.is_finite() or observed_rate <= 0:
            raise FinancialFreshnessBlocked("fx_rate_invalid", "raw inverse FX rate must be finite and positive")
        rate = Decimal(1) / observed_rate
    else:
        raise FinancialFreshnessBlocked("fx_currency_pair_mismatch", "raw FX currency pair or declared direction is unsupported")
    if not observed_rate.is_finite() or observed_rate <= 0 or not bound.is_finite() or bound <= 0 or rate > bound:
        raise FinancialFreshnessBlocked("fx_rate_exceeds_frozen_bound", "observed FX rate exceeds the approved conservative bound")
    normalized = json.loads(json.dumps(frozen_fx))
    normalized["checked_at"] = at.isoformat()
    normalized["valid_until"] = until.isoformat()
    record = {"source_url": policy["source_url"], "response_body": body,
        "observed_at": at, "valid_until": until,
        "date_basis": {"field": policy["date_pointer"], "value": raw_date},
        "rate_basis": {"field": policy["rate_pointer"], "value": raw_rate_value},
        "base_currency": raw_base, "quote_currency": raw_quote,
        "quote_direction": direction, "normalized_eur_per_usd": str(rate),
        "adapter": adapted}
    return normalized, record


def _validate_current_history(state: Mapping[str, Any], *, card: Any,
        stage: Mapping[str, Any],
        authority_ref: Mapping[str, Any]) -> tuple[dict[str, Any], str, int, int]:
    from .financial_controls import Source, digest

    if (state.get("scope_id") != card.ledger_scope_id
            or state.get("scope_id") != stage.get("scope_id")):
        raise FinancialFreshnessBlocked("liability_history_scope_mismatch", "read-only ledger has a different financial scope")
    if state.get("cleanup_open") or state.get("cleanup_blocked") or state.get("budget_blocked"):
        raise FinancialFreshnessBlocked("liability_history_unresolved", "shared ledger has open cleanup or blocked budget liabilities")
    reservations = state.get("reservations")
    source_history = state.get("source_history")
    if not isinstance(reservations, Mapping) or not isinstance(source_history, list):
        raise FinancialFreshnessBlocked("liability_history_invalid", "shared ledger snapshot is incomplete")
    for row in reservations.values():
        if not isinstance(row, Mapping):
            raise FinancialFreshnessBlocked("liability_history_invalid", "shared ledger reservation is malformed")
        if any(row.get(field) for field in ("cleanup_open", "cleanup_blocked", "ownership_unknown",
                "billing_unknown", "reconciliation_unknown", "unresolved")):
            raise FinancialFreshnessBlocked("liability_history_unresolved", "shared ledger contains an unknown or unresolved reservation")
    frozen_ref = card.shared_history_snapshot
    if frozen_ref is None:
        raise FinancialFreshnessBlocked("liability_history_missing", "approved WEEK card has no frozen shared-history reference")
    try:
        frozen = Source.model_validate(frozen_ref.model_dump(mode="json")).json()
    except Exception as exc:
        raise FinancialFreshnessBlocked("liability_history_invalid", "approved shared-history source is invalid") from exc
    frozen_hashes = frozen.get("reservation_sha256")
    if not isinstance(frozen_hashes, Mapping) or not isinstance(frozen.get("source_history"), list):
        raise FinancialFreshnessBlocked("liability_history_invalid", "approved shared-history snapshot lacks its frozen prefix")
    for reservation_id, expected in frozen_hashes.items():
        record = reservations.get(reservation_id)
        if not isinstance(record, Mapping) or digest(record) != expected:
            raise FinancialFreshnessBlocked("liability_history_changed", "a frozen reservation changed or disappeared")
    prefix = frozen["source_history"]
    if source_history[:len(prefix)] != prefix:
        raise FinancialFreshnessBlocked("liability_history_changed", "frozen source history is not an exact prefix")
    authorized = {digest(binding) for binding in card.entries}
    authority_sha = authority_ref["financial_source_sha256"]
    transition_context = None
    transition_ref = stage.get("week_source_transition_plan_ref")
    if transition_ref is not None:
        try:
            from .week_source_transition import load_transition_history_context
            transition_context = load_transition_history_context(
                transition_ref=transition_ref,
                financial_card_ref={"path": authority_ref["financial_source_path"],
                    "sha256": authority_ref["financial_source_sha256"]},
                authority_ref={"path": authority_ref["path"], "sha256": authority_ref["sha256"]},
                expected_scope_id=card.ledger_scope_id, expected_stage_id=card.stage_id,
                expected_batch_id=card.batch_id,
                repository_root=Path(__file__).resolve().parents[2])
        except (KeyError, TypeError, ValueError, OSError):
            transition_context = None
        if (transition_context is None
                or stage.get("week_source_transition_plan_sha256")
                    != transition_context["plan"].get("plan_sha256")):
            raise FinancialFreshnessBlocked("liability_history_identity_mismatch",
                "transition plan does not bind the exact current WEEK authority and card")
    for reservation_id in set(reservations) - set(frozen_hashes):
        record = reservations[reservation_id]
        financial = record.get("financial")
        binding = financial.get("binding") if isinstance(financial, Mapping) else None
        binding_authorized = isinstance(binding, Mapping) and digest(binding) in authorized
        if (not binding_authorized and transition_context is not None
                and isinstance(binding, Mapping)):
            from .week_source_transition import transition_history_binding_matches
            binding_authorized = transition_history_binding_matches(binding, card.entries,
                context=transition_context)
        if (not isinstance(financial, Mapping)
                or financial.get("authority", {}).get("sha256") != authority_sha
                or financial.get("batch_id") != card.batch_id
                or financial.get("stage_id") != card.stage_id
                or financial.get("shared_history_snapshot") != card.shared_history_snapshot.model_dump(mode="json")
                or not binding_authorized
                or record.get("reservation_id") != reservation_id
                or record.get("child_identities") != binding.get("run_ids")
                or record.get("request", {}).get("campaign_id") != binding.get("campaign_id")
                or record.get("request", {}).get("config_id") != binding.get("config_id")):
            raise FinancialFreshnessBlocked("liability_history_identity_mismatch", "new shared-ledger reservation is outside the frozen WEEK card")
    if any(not isinstance(item, Mapping) or item.get("sha256") != authority_ref.get("cost_input_sha256")
            for item in source_history[len(prefix):]):
        raise FinancialFreshnessBlocked("liability_history_source_mismatch", "new shared-ledger source history differs from the frozen cost input")
    ownership_unknown_count = sum(bool(row.get("ownership_unknown")) for row in reservations.values())
    unresolved_finance_count = sum(bool(row.get(field)) for row in reservations.values()
        for field in ("billing_unknown", "reconciliation_unknown", "unresolved"))
    budget_blocked = state.get("budget_blocked", {})
    unresolved_count = len(state.get("cleanup_open", [])) + len(state.get("cleanup_blocked", []))
    if isinstance(budget_blocked, Mapping):
        unresolved_count += len(budget_blocked)
    elif isinstance(budget_blocked, list):
        unresolved_count += len(budget_blocked)
    else:
        unresolved_count += 1
    if ownership_unknown_count or unresolved_finance_count or unresolved_count:
        raise FinancialFreshnessBlocked("liability_history_unresolved", "shared ledger has unknown ownership or unresolved finance")
    runtime_path = Path(str(stage.get("ledger_path", ""))).resolve(strict=False)
    source_identity_payload = {"ledger_path": str(runtime_path), "scope_id": card.ledger_scope_id}
    source_identity = _sha(json.dumps(source_identity_payload, sort_keys=True,
        separators=(",", ":")).encode())
    return dict(state), source_identity, ownership_unknown_count, unresolved_finance_count


def _atomic_private_write(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """Create a private file atomically; an existing different artifact is immutable."""
    path = Path(path).absolute()
    parent = path.parent
    if parent.is_symlink() or any(item.is_symlink() for item in parent.parents):
        raise FinancialFreshnessBlocked("unsafe_output_path", f"output parent contains a symlink: {parent}")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(parent, 0o700)
    if path.is_symlink():
        raise FinancialFreshnessBlocked("unsafe_output_path", f"output is a symlink: {path}")
    if path.exists():
        if not path.is_file() or _regular_bytes(path) != data:
            raise FinancialFreshnessBlocked("artifact_conflict", f"refusing to replace existing different evidence: {path}")
        return
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
    temp_path = Path(temporary)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp_path, path)
        temp_path.unlink()
        directory_fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise


def _validate_financial_evidence_capacity(*, retained_bytes: int,
        archive: Mapping[str, Any], receipt_directory: Path,
        current_quota_free_bytes: int | None = None) -> None:
    """Apply the frozen capsule/archive and current quota/disk limits.

    ``current_quota_free_bytes`` must come from the campaign driver's freshly
    revalidated per-entry WEEK quota observation when refresh is enabled.
    The frozen quota receipt remains independently hash-validated here.
    """
    import shutil
    from .storage_admission import validate_controller_quota_evidence

    maximum_capsule = archive.get("maximum_capsule_bytes")
    maximum_archive = archive.get("maximum_archive_bytes")
    frozen_quota_free = archive.get("controller_quota_free_bytes")
    quota_path = Path(str(archive.get("controller_quota_evidence_path", "")))
    quota_sha = archive.get("controller_quota_evidence_sha256")
    minimum_free = archive.get("minimum_controller_free_bytes")
    if (type(retained_bytes) is not int or retained_bytes < 0
            or type(maximum_capsule) is not int or maximum_capsule <= 0
            or type(maximum_archive) is not int or maximum_archive <= 0
            or type(frozen_quota_free) is not int or frozen_quota_free < 0
            or type(minimum_free) is not int or minimum_free < 0
            or retained_bytes > maximum_capsule or retained_bytes > maximum_archive):
        raise ValueError("receipt, raw pages, and parser evidence exceed frozen archive bounds")
    validate_controller_quota_evidence(frozen_quota_free, quota_path, str(quota_sha))
    quota_free = frozen_quota_free if current_quota_free_bytes is None else current_quota_free_bytes
    if type(quota_free) is not int or quota_free < 0:
        raise ValueError("fresh controller user-quota observation is missing or malformed")
    if quota_free - retained_bytes < minimum_free:
        raise ValueError("receipt evidence would exceed the available controller user-quota reserve")
    free_bytes = shutil.disk_usage(receipt_directory).free
    if free_bytes - retained_bytes < minimum_free:
        raise ValueError("receipt evidence would exceed private local disk headroom")


def _settings_snapshot(activated_stage: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    source = activated_stage.get("settings_source")
    if not isinstance(source, Mapping) or not isinstance(source.get("path"), str):
        raise FinancialFreshnessBlocked("settings_source_missing", "activated WEEK stage has no bound settings snapshot")
    path = Path(source["path"]).absolute()
    raw = _regular_bytes(path)
    if _sha(raw) != source.get("sha256"):
        raise FinancialFreshnessBlocked("settings_source_changed", "activated WEEK settings snapshot changed")
    try:
        import yaml
        value = yaml.safe_load(raw)
    except Exception as exc:
        raise FinancialFreshnessBlocked("settings_invalid", "activated WEEK settings snapshot is invalid YAML") from exc
    if not isinstance(value, dict):
        raise FinancialFreshnessBlocked("settings_invalid", "activated WEEK settings snapshot is not an object")
    return value, source["sha256"]


def _activated_authority(activated_stage: Mapping[str, Any], authority_ref: Mapping[str, Any],
        entry_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    stage_ref = activated_stage.get("week_plan_authority_ref")
    if not isinstance(stage_ref, Mapping) or dict(stage_ref) != dict(authority_ref):
        raise FinancialFreshnessBlocked("authority_mismatch", "authority reference differs from activated WEEK stage")
    path = Path(str(authority_ref.get("path", ""))).absolute()
    raw = _regular_bytes(path)
    if _sha(raw) != authority_ref.get("sha256"):
        raise FinancialFreshnessBlocked("authority_changed", "frozen WEEK authority bytes changed")
    try:
        authority = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FinancialFreshnessBlocked("authority_invalid", "frozen WEEK authority is invalid JSON") from exc
    if (not isinstance(authority, dict) or authority.get("approval_status") != "approved"
            or authority.get("stage_id") != authority_ref.get("stage_id")
            or authority.get("draft_sha256") != authority_ref.get("draft_sha256")
            or authority.get("campaign_scope_sha256") != authority_ref.get("campaign_scope_sha256")
            or authority.get("financial_source_sha256") != authority_ref.get("financial_source_sha256")
            or authority.get("cost_input_sha256") != authority_ref.get("cost_input_sha256")
            or authority.get("financial_freshness_policy") != authority_ref.get("financial_freshness_policy")):
        raise FinancialFreshnessBlocked("authority_mismatch", "frozen WEEK authority does not match activated scope")
    entry = next((row for row in authority.get("campaign_entries", [])
        if isinstance(row, dict) and row.get("entry_id") == entry_id), None)
    if entry is None:
        raise FinancialFreshnessBlocked("entry_not_authorized", "entry is not in the original frozen WEEK campaign")
    if authority_ref.get("entry_id") not in (None, entry_id):
        raise FinancialFreshnessBlocked("entry_mismatch", "receipt request differs from the original entry reference")
    return authority, entry


def _entry_cleanup_horizon(authority: Mapping[str, Any], entry: Mapping[str, Any]) -> datetime:
    """Return the frozen absolute cleanup boundary for this original slot.

    A resource's billable cap starts at its actual F11 reservation time. The
    next distinct original launch or the approved window upper bound is the
    conservative absolute boundary; the final slot uses that approved upper.
    """
    launches: list[datetime] = []
    for row in authority.get("campaign_entries", []):
        if not isinstance(row, Mapping) or not isinstance(row.get("launch_at"), str):
            raise FinancialFreshnessBlocked("original_window_invalid", "WEEK authority has a malformed original launch list")
        try:
            launches.append(_source_datetime(row["launch_at"]))
        except ValueError as exc:
            raise FinancialFreshnessBlocked("original_window_invalid", "WEEK authority has an invalid original launch time") from exc
    try:
        current = _source_datetime(entry["launch_at"])
        cap = entry["workflow_lifetime_cap_seconds"]
        validity_end = _source_datetime(authority["validity_utc"]["not_after_utc"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FinancialFreshnessBlocked("original_window_invalid", "WEEK authority lacks a frozen slot horizon") from exc
    if type(cap) is not int or cap <= 0 or current not in launches:
        raise FinancialFreshnessBlocked("original_window_invalid", "WEEK entry launch or lifetime cap is not in the original authority")
    later = [item for item in set(launches) if item > current]
    nominal_end = current + timedelta(seconds=cap)
    horizon = min(min(later), validity_end) if later else validity_end
    if horizon <= current or horizon < nominal_end:
        raise FinancialFreshnessBlocked("original_window_invalid", "WEEK original slot horizon is shorter than its frozen workflow cap")
    return horizon


def produce_week_financial_freshness_receipt(*, activated_stage: Mapping[str, Any],
        authority_ref: Mapping[str, Any], entry_id: str, clock: Any, end: datetime,
        public_transport: PublicFinancialObserver | None = None, timeout_seconds: float = 10.0,
        source_fetch: Any = None, gcp_token_provider: Any = None,
        current_quota_free_bytes: int | None = None) -> dict[str, Any]:
    """Create and validate one original entry receipt using only frozen bindings.

    This function never reserves money or starts provider operations. A caller
    invokes it before paired admission; errors retain the original cleanup
    path and do not trigger retries or replacement entries.
    """
    from .admission import BudgetLedger, load_cost_inputs
    from .financial_controls import FinancialAuthorization
    from .week_plan_authority import validate_financial_freshness_receipt

    end_utc = _utc(end, "end")
    if not callable(clock) or not 0 < timeout_seconds <= 30:
        raise FinancialFreshnessBlocked("observer_configuration_invalid", "an explicit UTC clock and bounded timeout are required")
    authority, entry = _activated_authority(activated_stage, authority_ref, entry_id)
    lifetime_cap = entry.get("workflow_lifetime_cap_seconds")
    if type(lifetime_cap) is not int or lifetime_cap <= 0:
        raise FinancialFreshnessBlocked("original_window_missing", "frozen WEEK entry lacks its original lifetime cap")
    original_end = _entry_cleanup_horizon(authority, entry)
    if end_utc != original_end:
        raise FinancialFreshnessBlocked("original_window_mismatch", "receipt end must equal the frozen original slot cleanup horizon")
    settings, _ = _settings_snapshot(activated_stage)
    if (activated_stage.get("week_replay_quota_refresh_enabled") is True
            and (type(current_quota_free_bytes) is not int or current_quota_free_bytes < 0)):
        raise FinancialFreshnessBlocked("source_evidence_capacity",
            "current source-bound WEEK user-quota observation is required before receipt evidence can be retained")
    policy = authority_ref.get("financial_freshness_policy")
    if not isinstance(policy, Mapping):
        raise FinancialFreshnessBlocked("freshness_policy_missing", "approved WEEK freshness policy is missing")
    receipt_directory_value = policy.get("receipt_directory")
    state_root_value = activated_stage.get("state_root")
    if (not isinstance(receipt_directory_value, str) or not Path(receipt_directory_value).is_absolute()
            or not isinstance(state_root_value, str) or not Path(state_root_value).is_dir()
            or Path(state_root_value).is_symlink()):
        raise FinancialFreshnessBlocked("receipt_path_invalid", "approved receipt directory or activated private state root is invalid")
    receipt_directory = Path(receipt_directory_value).absolute()
    state_root = Path(state_root_value).resolve(strict=True)
    receipt_resolved = receipt_directory.resolve(strict=False)
    if (any(part.is_symlink() for part in (receipt_directory, *receipt_directory.parents))
            or any(part.is_symlink() for part in (state_root, *state_root.parents))):
        raise FinancialFreshnessBlocked("receipt_path_invalid", "receipt or private state path contains a symlink")
    try:
        receipt_resolved.relative_to(state_root)
    except ValueError as exc:
        raise FinancialFreshnessBlocked("receipt_path_invalid", "approved receipt directory is outside activated private state") from exc
    if not entry_id or Path(entry_id).name != entry_id or entry_id in {".", ".."}:
        raise FinancialFreshnessBlocked("entry_id_invalid", "receipt entry identifier is not a single safe path component")
    expected_receipt = receipt_directory / f"{entry_id}.json"
    approved_sources = {"price_sources": policy.get("price_sources"),
        "price_derivations": policy.get("price_derivations"),
        "included_components": policy.get("included_components"), "fx_source": policy.get("fx_source")}
    setting_sources = settings.get("week_financial_observation")
    if (not isinstance(setting_sources, Mapping)
            or setting_sources.get("price_sources") != approved_sources["price_sources"]
            or setting_sources.get("price_derivations") != approved_sources["price_derivations"]
            or setting_sources.get("included_components") != approved_sources["included_components"]
            or setting_sources.get("fx_source") != approved_sources["fx_source"]):
        raise FinancialFreshnessBlocked("source_mapping_mismatch", "source mappings are absent or differ from the activated hashed settings")
    if public_transport is None:
        public_transport = build_default_catalog_observer(settings=settings,
            policy=policy, clock=clock, fetch=source_fetch,
            gcp_token_provider=gcp_token_provider)
    if callable(getattr(public_transport, "set_clock", None)):
        public_transport.set_clock(clock)
    finance_path = Path(str(authority_ref.get("financial_source_path", ""))).absolute()
    finance_raw = _regular_bytes(finance_path)
    if _sha(finance_raw) != authority_ref.get("financial_source_sha256"):
        raise FinancialFreshnessBlocked("financial_source_changed", "frozen financial authorization changed")
    try:
        finance = FinancialAuthorization.model_validate_json(finance_raw)
        base_prices = json.loads(finance.price.read())
        base_fx = json.loads(finance.fx.read())
        base_external = json.loads(finance.external_liabilities.read())
        cost_inputs = load_cost_inputs(Path(finance.price.path))
    except Exception as exc:
        raise FinancialFreshnessBlocked("financial_source_invalid", "frozen WEEK financial sources are missing or invalid") from exc
    if (finance.shared_history_snapshot is None
            or finance.external_liabilities.valid_until.astimezone(timezone.utc) < end_utc):
        raise FinancialFreshnessBlocked("liability_declaration_invalid", "frozen liability declaration is absent or not valid through original cleanup")
    if (base_external.get("ledger_scope_id") != finance.ledger_scope_id
            or base_external.get("currency") != "EUR"
            or base_external.get("gross_eur") != finance.other_gross_eur
            or base_external.get("personal_cash_eur") != finance.other_personal_cash_eur
            or base_external.get("excludes_this_ledger") is not True):
        raise FinancialFreshnessBlocked("liability_declaration_mismatch", "frozen external-expense declaration differs from card scope or ceilings")
    now_utc = _utc(clock(), "initial_clock")
    if end_utc <= now_utc:
        raise FinancialFreshnessBlocked("workflow_end_invalid", "original workflow end must follow the observation time")

    runtime_ref = entry.get("artifacts", {}).get("runtime_config_path", {})
    runtime_path = Path(str(runtime_ref.get("path", ""))).absolute()
    runtime_raw = _regular_bytes(runtime_path)
    if _sha(runtime_raw) != runtime_ref.get("sha256"):
        raise FinancialFreshnessBlocked("runtime_source_changed", "frozen entry runtime configuration changed")
    runtime = json.loads(runtime_raw)
    runtime_ledger = runtime.get("ledger", {})
    raw_ledger_path = runtime_ledger.get("path")
    ledger_path = Path(str(raw_ledger_path)).absolute()
    if (not isinstance(raw_ledger_path, str) or not Path(raw_ledger_path).is_absolute()
            or any(part.is_symlink() for part in (ledger_path, *ledger_path.parents))
            or not runtime_ledger.get("scope_id")):
        raise FinancialFreshnessBlocked("liability_history_identity_missing", "frozen runtime lacks an exact ledger identity")
    if ledger_path.resolve(strict=False) != Path(str(activated_stage.get("ledger_path", ""))).resolve(strict=False):
        raise FinancialFreshnessBlocked("liability_history_identity_mismatch", "activated and runtime ledger paths differ")
    session_id = activated_stage.get("controller_session_id")
    scope_id = runtime_ledger.get("scope_id")
    if not session_id or not scope_id:
        raise FinancialFreshnessBlocked("liability_history_identity_missing", "activated stage lacks its frozen ledger session or scope")
    try:
        ledger = BudgetLedger(ledger_path, scope_id=scope_id,
            utc_now=lambda: _utc(clock(), "ledger_clock"), monotonic_now=time.monotonic,
            controller_session_id=str(session_id))
        ledger_state = ledger.inspect()
    except Exception as exc:
        raise FinancialFreshnessBlocked("liability_history_unavailable", "read-only shared financial ledger could not be inspected") from exc
    observed_at = _utc(clock(), "ledger_observed_at")
    state_bytes = _json_bytes(ledger_state)
    history_path = Path(policy["receipt_directory"]).absolute() / "sources" / entry_id / "shared-ledger.state"
    history_sha = _sha(state_bytes)
    history_state, source_identity, ownership_unknown_count, unresolved_finance_count = _validate_current_history(
        ledger_state, card=finance, stage=activated_stage, authority_ref=authority_ref)
    if source_identity != authority_ref.get("ledger_source_identity"):
        raise FinancialFreshnessBlocked("liability_history_identity_mismatch", "runtime ledger identity differs from activated WEEK authority")

    price_policy = policy.get("price_sources")
    normalized_price, price_records, price_at, price_until = _normalize_price(
        frozen_price=base_prices, policy_sources=price_policy,
        local_derivations=policy.get("price_derivations"),
        included_components=policy.get("included_components"),
        official_urls=finance.price.official_urls, transport=public_transport,
        clock=clock, end=end_utc, timeout_seconds=timeout_seconds)
    fx_normalized, fx_record = _normalize_fx(frozen_fx=base_fx,
        policy=policy.get("fx_source"), official_urls=finance.fx.official_urls,
        transport=public_transport, clock=clock, end=end_utc,
        timeout_seconds=timeout_seconds)
    final_now = _utc(clock(), "final_clock")
    if final_now + timedelta(seconds=lifetime_cap) > original_end:
        raise FinancialFreshnessBlocked("reservation_horizon_short", "current observation time leaves insufficient room for the original per-resource lifetime cap")
    source_records = [*price_records, fx_record]
    if any(final_now < row["observed_at"]
            or final_now - row["observed_at"] > timedelta(seconds=86_400)
            or row["valid_until"] < end_utc for row in source_records):
        raise FinancialFreshnessBlocked("source_observation_stale", "one or more official source responses are stale or expire before original cleanup")

    observation_directory = history_path.parent
    pending_source_sidecars: list[tuple[Path, bytes]] = []
    price_path = observation_directory / "price.normalized.json"
    price_bytes = _json_bytes(normalized_price)
    fx_path = observation_directory / "fx.normalized.json"
    fx_bytes = _json_bytes(fx_normalized)
    price_ref = {"path": str(price_path), "sha256": _sha(price_bytes),
        "official_urls": list(finance.price.official_urls),
        "checked_at": price_at.isoformat(), "valid_until": price_until.isoformat()}
    fx_ref = {"path": str(fx_path), "sha256": _sha(fx_bytes),
        "official_urls": list(finance.fx.official_urls),
        "checked_at": fx_record["observed_at"].isoformat(),
        "valid_until": fx_record["valid_until"].isoformat(),
        "currency": finance.fx.currency, "budget_currency": finance.fx.budget_currency,
        "conservative_eur_per_unit": finance.fx.conservative_eur_per_unit}
    history_ref = {"path": str(history_path), "sha256": history_sha,
        "scope_id": finance.ledger_scope_id, "source_identity": source_identity,
        "resolved": True, "unresolved_count": 0, "observed_at": observed_at.isoformat(),
        "base_snapshot_sha256": finance.shared_history_snapshot.sha256,
        "ownership_unknown_count": ownership_unknown_count,
        "unresolved_finance_count": unresolved_finance_count}
    def persist_source_evidence(prefix: str, row: Mapping[str, Any]) -> dict[str, Any]:
        adapter = row.get("adapter")
        if not isinstance(adapter, Mapping) or not isinstance(adapter.get("document"), Mapping):
            raise FinancialFreshnessBlocked("source_adapter_missing", "source observation lacks replayable parser evidence")
        pages = adapter.get("pages")
        if not isinstance(pages, tuple) or not pages:
            raise FinancialFreshnessBlocked("source_pages_missing", "source observation lacks retained raw pages")
        document_bytes = _json_bytes(adapter["document"])
        document_path = observation_directory / f"{prefix}.document.json"
        pending_source_sidecars.append((document_path, document_bytes))
        page_refs = []
        for page_index, page in enumerate(pages):
            page_path = observation_directory / f"{prefix}.page-{page_index}.raw"
            pending_source_sidecars.append((page_path, page.body))
            page_refs.append({"requested_url": page.requested_url, "final_url": page.final_url,
                "status": page.status, "response_path": str(page_path), "response_sha256": page.sha256,
                "response_bytes": len(page.body), "observed_at": page.observed_at.isoformat(),
                "headers": dict(page.headers)})
        return {"source_url": row["source_url"], "source_format": adapter["source_format"],
            "fetch_policy_sha256": adapter["fetch_policy_sha256"],
            "parser_id": adapter["parser_id"], "parser_sha256": adapter["parser_sha256"],
            "document_path": str(document_path), "document_sha256": _sha(document_bytes),
            "selection_evidence": [dict(item) for item in adapter["selection_evidence"]],
            "pages": page_refs, "observed_at": row["observed_at"].isoformat(),
            "date_basis": row["date_basis"]}

    source_evidence: dict[str, Any] = {}
    for index, row in enumerate(price_records):
        source_evidence.setdefault("price", []).append(persist_source_evidence(f"price-{index}", row))
    fx_observation = persist_source_evidence("fx", fx_record)
    fx_observation["rate_basis"] = fx_record["rate_basis"]
    source_evidence["fx"] = fx_observation
    source_evidence["external_liabilities"] = {"source_url": None,
        "response_path": str(history_path), "response_sha256": history_sha,
        "observed_at": observed_at.isoformat(),
        "date_basis": {"field": "/revision", "value": str(history_state["revision"])} }
    receipt = {"schema_version": 3, "receipt_type": "week-financial-freshness-v3",
        "authority_sha256": authority_ref["sha256"], "stage_id": authority_ref["stage_id"],
        "campaign_scope_sha256": authority_ref["campaign_scope_sha256"],
        "draft_sha256": authority_ref["draft_sha256"], "entry_id": entry_id,
        "financial_source_sha256": authority_ref["financial_source_sha256"],
        "cost_input_sha256": authority_ref["cost_input_sha256"],
        "campaign_entry_scope_sha256": hashlib.sha256(json.dumps(entry, sort_keys=True,
            separators=(",", ":"), ensure_ascii=False).encode()).hexdigest(),
        "provider_identities": {provider: row.get("identity")
            for provider, row in entry.get("providers", {}).items()},
        "price": price_ref, "fx": fx_ref,
        "external_liabilities": finance.external_liabilities.model_dump(mode="json"),
        "fx_card_fee_rate": finance.fx_card_fee_rate, "fixed_fees_eur": finance.fixed_fees_eur,
        "observations": {"price": {"sources": source_evidence["price"]},
            "fx": fx_observation, "external_liabilities": source_evidence["external_liabilities"]},
        "shared_history_snapshot": history_ref}
    receipt_raw = _json_bytes(receipt)
    retained_bytes = (len(state_bytes) + len(price_bytes) + len(fx_bytes) + len(receipt_raw)
        + sum(len(body) for _path, body in pending_source_sidecars))
    try:
        archive = settings.get("archive_sink")
        if not isinstance(archive, Mapping):
            raise ValueError("frozen archive capacity evidence is missing")
        _validate_financial_evidence_capacity(retained_bytes=retained_bytes,
            archive=archive, receipt_directory=receipt_directory,
            current_quota_free_bytes=current_quota_free_bytes)
    except Exception as exc:
        raise FinancialFreshnessBlocked("source_evidence_capacity", str(exc)) from exc
    for sidecar_path, body in pending_source_sidecars:
        _atomic_private_write(sidecar_path, body)
    _atomic_private_write(history_path, state_bytes)
    _atomic_private_write(price_path, price_bytes)
    _atomic_private_write(fx_path, fx_bytes)
    _atomic_private_write(expected_receipt, receipt_raw)
    try:
        receipt_authority_ref = dict(authority_ref)
        receipt_authority_ref["entry_id"] = entry_id
        validated = validate_financial_freshness_receipt(receipt_path=expected_receipt,
            receipt_sha256=_sha(receipt_raw), authority_ref=receipt_authority_ref,
            entry_id=entry_id, now=final_now, end=end_utc)
    except Exception as exc:
        raise FinancialFreshnessBlocked("receipt_validation_failed", str(exc)) from exc
    return {**validated, "retained_evidence_bytes": retained_bytes}
