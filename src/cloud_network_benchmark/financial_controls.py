"""Local financial admission only; no provider/network calls or approval generation.

The human-owned, hashed card is the trust boundary. This is deliberately full-cash
accounting: no credit or reimbursement offsets and no automatic headroom release.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections import OrderedDict, namedtuple
from contextvars import ContextVar, Token
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from threading import Lock
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator


class FinancialError(ValueError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


_SOURCE_VALIDATION_CACHE_MAX_BYTES = 64 * 1024 * 1024
_SOURCE_VALIDATION_CACHE_MAX_SOURCES = 512
_STORED_COMMITMENT_VALIDATION_CACHE_MAX_ROWS = 4096
_SOURCE_VALIDATION_CACHE: ContextVar[dict[str, Any] | None] = ContextVar(
    "cnb_source_validation_cache", default=None)
_FINANCIAL_AUTHORIZATION_MODEL_CACHE_MAX = 8


def _begin_ledger_source_validation_scope() -> Token:
    """Start one ledger-lock-local source verification cache."""
    return _SOURCE_VALIDATION_CACHE.set({"bytes": {}, "json": {}, "bytes_total": 0,
        "stored_commitments": {}, "financial_authorizations": {}, "transition_plans": {},
        "implementation_source_sha256": {}, "uncached_source_read_count": 0})


def _end_ledger_source_validation_scope(token: Token) -> None:
    _SOURCE_VALIDATION_CACHE.reset(token)


def _clear_source_validation_scope_after_fork() -> None:
    _SOURCE_VALIDATION_CACHE.set(None)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_clear_source_validation_scope_after_fork)


def amount(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise FinancialError('financial_amount_invalid')
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise FinancialError('financial_amount_invalid') from None
    if not result.is_finite() or result < 0:
        raise FinancialError('financial_amount_invalid')
    return result


def liability(value: Any) -> Decimal:
    try:
        return amount(value).quantize(Decimal('.01'), rounding=ROUND_CEILING)
    except InvalidOperation:
        raise FinancialError('financial_amount_invalid') from None


def ceiling(value: Any) -> Decimal:
    try:
        return amount(value).quantize(Decimal('.01'), rounding=ROUND_FLOOR)
    except InvalidOperation:
        raise FinancialError('financial_amount_invalid') from None


def provider_liability(components: Mapping[str, Any], rate: Decimal, fixed_fees: Decimal) -> Decimal:
    """Convert the USD amount actually reserved by F11, including its upward rounding."""
    dollars = sum((amount(c['amount_usd']) for c in components.values()), Decimal(0))
    dollars = dollars.quantize(Decimal('.0001'), rounding=ROUND_CEILING)
    return liability(dollars * rate + fixed_fees)


def stamp(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise FinancialError('financial_timestamp_invalid')
    return value.astimezone(timezone.utc)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise FinancialError('financial_duplicate_key')
        result[key] = value
    return result


_CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_MAXSIZE = 16
_CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE: OrderedDict[bytes, tuple[int, bool, bool]] = OrderedDict()
_CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_LOCK = Lock()
_CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_HITS = 0
_CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_MISSES = 0
_ClosedLedgerAnchorSummaryCacheInfo = namedtuple(
    "ClosedLedgerAnchorSummaryCacheInfo", "hits misses maxsize currsize")


def _closed_ledger_anchor_summary_by_verified_digest(
        raw: bytes, digest: bytes) -> tuple[int, bool, bool]:
    global _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_HITS
    global _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_MISSES
    with _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_LOCK:
        cached = _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE.get(digest)
        if cached is not None:
            _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE.move_to_end(digest)
            _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_HITS += 1
            return cached
        _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_MISSES += 1
    state = json.loads(raw, object_pairs_hook=_unique,
        parse_constant=lambda _: (_ for _ in ()).throw(FinancialError('financial_amount_invalid')))
    if not isinstance(state, dict):
        raise FinancialError('financial_source_invalid')
    revision = state.get('revision')
    if isinstance(revision, bool) or not isinstance(revision, int):
        raise FinancialError('financial_source_invalid')
    summary = (revision, state.get('cleanup_open') == [],
            state.get('cleanup_blocked') == [])
    with _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_LOCK:
        _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE[digest] = summary
        _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE.move_to_end(digest)
        while len(_CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE) > _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_MAXSIZE:
            _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE.popitem(last=False)
    return summary


def _closed_ledger_anchor_summary(raw: bytes) -> tuple[int, bool, bool]:
    """Summarize bytes directly, hashing them before the bounded cache lookup."""
    return _closed_ledger_anchor_summary_by_verified_digest(
        raw, hashlib.sha256(raw).digest())


def _closed_ledger_anchor_summary_for_source(ref: Source) -> tuple[int, bool, bool]:
    """Read and verify a Source on every call, then key the summary by its verified digest."""
    raw = ref.read()
    return _closed_ledger_anchor_summary_by_verified_digest(raw, bytes.fromhex(ref.sha256))


def _closed_ledger_anchor_summary_cache_clear() -> None:
    global _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_HITS
    global _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_MISSES
    with _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_LOCK:
        _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE.clear()
        _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_HITS = 0
        _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_MISSES = 0


def _closed_ledger_anchor_summary_cache_info():
    with _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_LOCK:
        return _ClosedLedgerAnchorSummaryCacheInfo(
            _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_HITS,
            _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_MISSES,
            _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_MAXSIZE,
            len(_CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE))


_closed_ledger_anchor_summary.cache_clear = _closed_ledger_anchor_summary_cache_clear
_closed_ledger_anchor_summary.cache_info = _closed_ledger_anchor_summary_cache_info


def _clear_closed_ledger_anchor_summary_cache_after_fork() -> None:
    global _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_LOCK
    _CLOSED_LEDGER_ANCHOR_SUMMARY_CACHE_LOCK = Lock()
    _closed_ledger_anchor_summary_cache_clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_clear_closed_ledger_anchor_summary_cache_after_fork)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class Source(StrictModel):
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r'^[0-9a-f]{64}$')

    def read(self) -> bytes:
        cache = _SOURCE_VALIDATION_CACHE.get()
        key = (self.path, self.sha256)
        if cache is not None and key in cache["bytes"]:
            return cache["bytes"][key]
        path = Path(self.path)
        if (not path.is_absolute() or not path.is_file()
                or any(p.is_symlink() for p in (path, *path.parents))):
            raise FinancialError('financial_source_missing')
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != self.sha256:
            raise FinancialError('financial_source_changed')
        if (cache is not None and len(cache["bytes"]) < _SOURCE_VALIDATION_CACHE_MAX_SOURCES
                and cache["bytes_total"] + len(raw) <= _SOURCE_VALIDATION_CACHE_MAX_BYTES):
            cache["bytes"][key] = raw
            cache["bytes_total"] += len(raw)
        elif cache is not None:
            cache["uncached_source_read_count"] += 1
        return raw

    def json(self) -> dict:
        cache = _SOURCE_VALIDATION_CACHE.get()
        key = (self.path, self.sha256)
        if cache is not None and key in cache["json"]:
            return deepcopy(cache["json"][key])
        value = json.loads(self.read(), object_pairs_hook=_unique,
                          parse_constant=lambda _: (_ for _ in ()).throw(FinancialError('financial_amount_invalid')))
        if not isinstance(value, dict):
            raise FinancialError('financial_source_invalid')
        if cache is None or key not in cache["bytes"]:
            return value
        cache["json"][key] = value
        return deepcopy(value)

    def _json_for_validation(self) -> dict:
        """Return the operation-local parsed payload to audited read-only validators.

        Public ``json()`` deliberately returns a defensive copy. Validators that
        only inspect source fields may use this private view to avoid repeatedly
        deep-copying large, hash-verified historical payloads while one ledger
        lock scope is active. The underlying bytes still flow through ``read()``
        and its existing path, symlink, hash, size, and operation-cache checks.
        Callers must not mutate the returned object.
        """
        cache = _SOURCE_VALIDATION_CACHE.get()
        key = (self.path, self.sha256)
        if cache is not None and key in cache["json"]:
            return cache["json"][key]
        value = json.loads(self.read(), object_pairs_hook=_unique,
                           parse_constant=lambda _: (_ for _ in ()).throw(FinancialError('financial_amount_invalid')))
        if not isinstance(value, dict):
            raise FinancialError('financial_source_invalid')
        if cache is not None and key in cache["bytes"]:
            cache["json"][key] = value
        return value


class CheckedSource(Source):
    official_urls: list[str] = Field(min_length=1)
    checked_at: datetime
    valid_until: datetime

    @field_validator('official_urls')
    @classmethod
    def urls(cls, value):
        if any(not u.startswith('https://') for u in value):
            raise ValueError('official source URLs require HTTPS')
        return value

    def check(self, now: datetime, end: datetime, *, freshness_at: datetime | None = None) -> None:
        self.read()
        age = stamp(freshness_at if freshness_at is not None else now) - stamp(self.checked_at)
        if age < timedelta(0) or age > timedelta(hours=24) or stamp(self.valid_until) < stamp(end):
            raise FinancialError('financial_quote_stale')


class FxQuote(CheckedSource):
    currency: Literal['USD']
    budget_currency: Literal['EUR']
    conservative_eur_per_unit: str

    @field_validator('conservative_eur_per_unit')
    @classmethod
    def rate(cls, value):
        if amount(value) <= 0:
            raise ValueError('positive sourced conservative FX required')
        return value


class Caps(StrictModel):
    project_eur: str
    working_eur: str
    protected_eur: str
    personal_cash_eur: str
    run_eur: str
    batch_eur: str
    stage_eur: str
    providers_eur: dict[str, str]

    @field_validator('project_eur', 'working_eur', 'protected_eur', 'personal_cash_eur',
                     'run_eur', 'batch_eur', 'stage_eur')
    @classmethod
    def money(cls, value):
        ceiling(value)
        return value


class CALReplacementFinancialDecision(StrictModel):
    """One replacement CAL decision bound to an instruction Source and ledger baseline."""
    schema_version: Literal[1]
    kind: Literal['cal-replacement-financial-decision-v1']
    source: Source
    predecessor_reservation_id: str = Field(min_length=1)
    closed_ledger_revision: int = Field(strict=True, ge=0)
    closed_ledger_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    batch_id: str = Field(min_length=1)
    stage_id: str = Field(min_length=1)
    run_ids: dict[str, str]
    normalized_cost_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')


class FinancialAuthorization(StrictModel):
    schema_version: Literal[1]
    kind: Literal['explicit-human-paid-approval']
    evidence_id: str = Field(min_length=1)
    approved_by: str = Field(min_length=1)
    approved_at: datetime
    valid_from: datetime
    valid_until: datetime
    currency: Literal['EUR']
    ledger_scope_id: str = Field(min_length=1)
    batch_id: str = Field(min_length=1)
    stage_id: str = Field(min_length=1)
    approved_run_count: int = Field(strict=True, gt=0)
    entries: list[dict[str, Any]] = Field(min_length=1)
    caps: Caps
    price: CheckedSource
    fx: FxQuote
    external_liabilities: CheckedSource
    # DAY and WEEK cards bind the shared ledger history that was reviewed when
    # the stage authority was prepared. New rows from this same exact card may
    # accumulate during WEEK; all rows in the frozen prefix must remain intact.
    shared_history_snapshot: Source | None = None
    # Optional so historical EUR 300 cards and stored snapshots keep their
    # original shape and meaning. Elevated ceilings require this exact source.
    financial_policy_amendment: Source | None = None
    # A separate human source permits a later fixed-family continuation card;
    # it never changes the semantics of the consumed O2 card.
    continuation_authorization: Source | None = None
    # Optional exact human amendment removes only the later EUR48 allocation epoch.
    continuation_exposure_amendment: Source | None = None
    # Exact O9 source-bound ceiling and timing proposal for a fresh successor.
    # These never modify a prior card or widen O2/O3 legacy semantics.
    continuation_resume_source: Source | None = None
    continuation_budget_amendment: Source | None = None
    continuation_timing_proposal: Source | None = None
    # Exact later human source raising only the total and personal-cash ceiling.
    continuation_ceiling_amendment: Source | None = None
    # Exact O32 source raises only total/cumulative cash and bounds this
    # authorization's next identical pair funding. It does not change O16.
    continuation_total_ceiling_amendment: Source | None = None
    # Separate standing allocation authority; absent or unpinned means fail closed.
    continuation_working_allocation_amendment: Source | None = None
    # Standalone CAL approval uses the same signed financial card while
    # remaining separate from the O-series acceptance continuation.
    cal_approval: Source | None = None
    cal_ceiling_amendment: Source | None = None
    cal_prior_budget_amendment: Source | None = None
    # The user's one replacement CAL instruction is distinct from first-use
    # CAL approval. It is paired with the exact closed-ledger identity and
    # predecessor reservation in the same typed card.
    cal_replacement_decision: CALReplacementFinancialDecision | None = None
    # One separately delegated DAY instruction; the O32 source below is only a ceiling.
    day_directive_source: Source | None = None
    day_scope_source: Source | None = None
    # Exact later human numeric agreement is required only for the 27h checkpointed DAY.
    day_numeric_agreement_source: Source | None = None
    day_o9_budget_source: Source | None = None
    day_o16_ceiling_source: Source | None = None
    day_o32_ceiling_source: Source | None = None
    # One WEEK-only source decomposes retained external liabilities from new
    # campaign archive exposure and freezes the complete paired-stage case.
    week_scope_source: Source | None = None
    # DAY binds the reviewed shared-ledger prefix before allowing its own append.
    shared_history_snapshot: Source | None = None
    # No defaults, credit/receipt offsets, or recommendation-derived permission.
    other_gross_eur: str
    other_personal_cash_eur: str
    fx_card_fee_rate: str
    fixed_fees_eur: str
    funding_treatment: Literal['full-personal-cash-no-offsets']


_O2_AMENDMENT_SHA256 = '6c2253bfc2e92714289a6932d1e9061f785931b5328e922027122965f58cf0e1'
_O3_CONTINUATION_SHA256 = '3d30cf5eeb0b59714ffca6fd91cb315e87e9ae68caa232a11282e71d3d9ed49e'
_O4_RETRY_CAP_REMOVAL_SHA256 = 'd42f4e3c76454e5946f73483d57d37c22a88d90e03595701b03c806c4cadf576'
# The public source contains synthetic values in place of private evidence pins.
# Historical evidence still has to satisfy the original digest and identity checks.
_O9_RESUME_SOURCE_SHA256 = '9626217244cc76a0057cffa240519e12088f7c591fc91b7fa0d1ac41819c6a66'
_O9_BUDGET_AMENDMENT_SHA256 = 'ef76e9f7d1ee5473e69dd37b2d04ab163e519da8a6d4473dcc7d549a96866305'
_O9_TIMING_PROPOSAL_SHA256 = '8106e4df9f07e62e0fa25d09e0c7062660c36bd327b49cd6f54b713e99b9ad77'
# O21 timing uses the same typed Source field, but remains fail-closed until
# Root supplies the exact quote-bound timing source hash.
_O21_TIMING_PROPOSAL_SHA256 = 'd66115854577deed596db11f699f5aec66db6e933eab9266a77cf734c73189f5'
_O21_TIMING_PROPOSAL_PATH = ('/etc/cloud-network-benchmark/unbound-evidence/unbound-case/'
    'operator-case/reviewed-evidence/unbound-case/'
    'derived-successor-timing-proposal-O21-01.json')
_O21_FRESH_PRICE_PATH = ('/etc/cloud-network-benchmark/unbound-evidence/unbound-case/'
    'operator-case/reviewed-evidence/unbound-case/'
    'fresh-price-O21-renewal-01.json')
_O21_FRESH_PRICE_SHA256 = 'c72368ed5d8ed451c9df15dac1ad010ffd84deeb3fc7d8d2307157e35831791c'
_CAL_REPLACEMENT_SOURCE_SHA256 = '3db04a5bfb45868fa459bf9c69e5e1c083b1f78e82a4ea390b73b30f92a9d1cc'
_O21_PREPARATION_CONTRACT_SHA256 = '5ba4838de4201faba1547dac88693d85c9f8434fd2e9db212150e947ded0a854'
_O21_TIMING_UNBOUND = 'UNBOUND' in _O21_TIMING_PROPOSAL_SHA256
# Root binds one current-ledger-derived timing Source after its quote and
# window review. Historical O9/O21 and generic O22+ Sources keep their routes.
_CURRENT_LEDGER_NEXT_TIMING_PROPOSAL_SHA256: str | None = 'daa6629ffeb0675f95632599bcd6dddeec93cda56850b24fe309550cd0f73ef3'
_CURRENT_LEDGER_NEXT_TIMING_PROPOSAL_PATH: str | None = '/etc/cloud-network-benchmark/unbound-evidence/unbound-case/operator-case/reviewed-evidence/unbound-case/derived-successor-timing-proposal-O37-01.json'
_O16_CEILING_AMENDMENT_SHA256 = 'b2708f3ebd23291006404f52bf93b79058c06c5bdcf20d391c1e8b43324c41e8'
_O16_REPLY_SHA256 = 'f4f282d67baae05f1672ecaa580a7dd514e751cf8e16e99d184b3989ff65c048'
_O16_CEILING_AMENDMENT_PATH = ('/etc/cloud-network-benchmark/unbound-evidence/unbound-case/'
    'operator-case/reviewed-evidence/unbound-case/'
    'genuine-human-budget-amendment-O16-EUR700-01.json')
_O32_TOTAL_CEILING_AMENDMENT_SHA256 = '096d67c88343457cd31a8918d8f3ecdbe53c8d4ec40fcce9d2101c370928015c'
_DAY_DIRECTIVE_SOURCE_SHA256 = '3db04a5bfb45868fa459bf9c69e5e1c083b1f78e82a4ea390b73b30f92a9d1cc'
_DAY_DIRECTIVE_TEXT_SHA256 = 'd3918d30589947310af7b648a0f49b66bce29fb2a47ef25d10a1b7aad7907e2a'
_DAY_STANDING_POLICY_TEXT_SHA256 = '7a2835548db9131610595af1e77322a799c19e83e34eee98790fb52aed7ad284'
_DAY_CASE_LIMIT_EUR = Decimal('85')
_DAY_PROJECT_CEILING_EUR = Decimal('1000')
_DAY_PROFILE_ID = 'diagnostic_day_26h_v1'
_DAY_CHECKPOINTED_PROFILE_ID = 'diagnostic_day_27h_v1'
_DAY_CHECKPOINTED_CASE_LIMIT_EUR = Decimal('90')
_DAY_NUMERIC_AGREEMENT_REFERENCE_SHA256 = 'aa934f5699429978c9b371b40cf0448e460e00609a19fa1766885bafd7d8c04f'
_DAY_NUMERIC_AGREEMENT_REFERENCE_PATH = ('/etc/cloud-network-benchmark/unbound-evidence/fixture/'
    'human-DAY-numeric-agreement-reference-20261130.json')
_DAY_NUMERIC_AGREEMENT_REFERENCE_FIELDS = {
    "schema_version": 1,
    "kind": "human-day-numeric-agreement-reference",
    "source_thread_id": "6a7bc235-ff92-4849-8d09-39b40dacd085",
    "source_message_id": "18729752-5d82-4a7f-8688-36f03fbaa76c",
    "raw_message_id": "msg_7a6f9445-b09c-4cb8-bdaf-0a908c9f1546",
    "approved_at_utc": "2026-11-30T13:18:39.331Z",
    "source_capture_sha256": "8ebd82f95697fd733e42934b5d13560f1a8d8dab8ae0ef1cf285e0a838e218e3",
    "source_user_text_sha256": "0888250e30bae084d100f9dfec8205752f6091ba45128ae58cf1d3b4cbb09fac",
    "capture_path_on_local_controller": "/etc/cloud-network-benchmark/unbound-evidence/fixture/human-DAY-numeric-agreement-20261130.json",
    "derived_terms_not_literal_quotation": {
        "paid_cases": 1, "providers": ["aws", "azure", "gcp"], "common_n": 4,
        "measured_seconds": 86400, "workflow_cap_seconds": 97200,
        "checkpoint_cadence_seconds": 900, "case_gross_limit_eur": "90",
        "personal_cash_case_limit_eur": "90", "expected_eur": "34.96",
        "launch_conditions": {"current_readiness": "required",
            "final_archive_checks": "required",
            "joined_checkpoint_recovery_rehearsal": "required"}}
}
_DAY_CONFIG_ID = 'exp-001-day'
_DAY_DIRECTIVE_SOURCE_PATH = ('/etc/cloud-network-benchmark/unbound-evidence/unbound-case/'
    'operator-case/reviewed-evidence/unbound-case/'
    'genuine-human-CAL-replacement-20261130-02.json')
_O32_TOTAL_CEILING_AMENDMENT_PATH = ('/etc/cloud-network-benchmark/unbound-evidence/unbound-case/'
    'operator-case/reviewed-evidence/unbound-case/'
    'genuine-human-total1000-next-funding-O32-01.json')
_O32_NEXT_PAIR_FUNDING_USD = {
    'primary': Decimal('11.6266'), 'uncertainty': Decimal('3.4790'),
    'tax': Decimal('0'), 'replacements': Decimal('0'), 'total': Decimal('15.1056'),
}
_CONTINUATION_WORKING_ALLOCATION_SHA256: str | None = "d56e3b1c0c80835c3329689deeaedf2c2ea1346123cb77ccb6b73b60e92b8d59"
# A distinct, one-intent Source is required for each later pair. Keep this
# unset until the sole operator binds the actual closed successor baseline.
_CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256: str | None = 'cf74eccd33dbf50c7c74742a496a5a60b2e617b5cd01d6690f77fab5f23c6baa'
_CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_LEDGER: Mapping[str, Any] | None = {'revision': 1029, 'sha256': '464d21f7a78bd7e1f24950ee3c84e72bb05f32e3cf8c4cb2a7b34aca322f8b78'}
# A third, separately pinned candidate may follow the consumed successor. All
# pins remain disabled until Root binds the genuine source and closed history.
_CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_SHA256: str | None = '06ae9ee9ccf3dcccce112e3c098af223e01407cd4418fd681cd7effce85ba990'
_CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_LEDGER: Mapping[str, Any] | None = {'revision': 1044, 'sha256': '59dbf19ce2710039a31f7385194711280001b06f42555dd2ad8df460ff651f2d'}
# A fourth-generation candidate may follow the consumed NEXT successor. Keep
# both bindings unset until Root supplies its genuine source and closed ledger.
_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256: str | None = '134a5e0e9503862c217bc73c3e066e17f4e086c53c235b324c6dae9b34524c45'
_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER: Mapping[str, Any] | None = {'revision': 1071, 'sha256': '4eb8dad29fd83503a58898740d5b00fbc9e57eaceef8186513e7b8cda1d00f53'}
# The fifth-generation source follows the consumed fourth-generation source.
# Keep both bindings unset until Root supplies its genuine source and baseline.
_CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_SHA256: str | None = '34a13bbbba0758430845e5ba4c55870c85a3f02374d1bf3333e1ffb5868e5731'
_CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER: Mapping[str, Any] | None = {'revision': 1086, 'sha256': '50c82747919299ee1fdae6aefe02f0788fe79efc153327a3aa15952d9205cd66'}
# The sixth candidate may use only a source-bound O37 recovered-cleanup closeout.
# Root binds its exact Source and closed baseline after reviewing both records.
_CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_SHA256 = '5091657589af429df1bb7fce88f2221b1e91868baadddd8d7ccda9abe2043615'
_CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER = {'revision': 1113, 'sha256': '511e46fcc0a0609b759e10ec5c96e7aaccf74e8347ecbf27991f353ef11b1cf2'}
_CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256 = '49fea80c2e71071c64d9448b4a320b6f0e6b94e37d374245111cb596c4ca41d6'
_CURRENT_LEDGER_NEXT_RAW_LINE_SHA256 = 'ac58b7e832440262644b219dfef23ed9cfd5a06ee3cdbea59882c4aad4acae05'
_CURRENT_LEDGER_NEXT_INSTRUCTION_PATH = ('/etc/cloud-network-benchmark/unbound-evidence/unbound-case/'
    'operator-case/reviewed-evidence/unbound-case/'
    'genuine-human-current-ledger-next-01.json')
_CONTINUATION_WORKING_ALLOCATION_LEDGER = {
    'revision': 1016,
    'sha256': 'd2bed458fcb3ac25e512dd01f04ed6d9514e5cdb78e54ae32874291dd1f59b3c',
}
_CONTINUATION_WORKING_ALLOCATION_USD = {
    'primary': Decimal('11.6284'), 'uncertainty': Decimal('3.4885'),
    'tax': Decimal('0'), 'replacements': Decimal('0'), 'optional': Decimal('0'),
    'total': Decimal('15.1169'),
}


def validate_o32_incremental_funding(increments: Mapping[str, Decimal | str]) -> None:
    """Reject top-ups beyond the exact once-only pair amounts in the O32 source."""
    values = {bucket: amount(increments.get(bucket, 0))
        for bucket in ('primary', 'uncertainty', 'tax', 'replacements', 'optional')}
    if (any(bucket not in _O32_NEXT_PAIR_FUNDING_USD and value > 0
            for bucket, value in values.items())
            or any(values[bucket] > _O32_NEXT_PAIR_FUNDING_USD.get(bucket, Decimal('0'))
                   for bucket in values)
            or sum(values.values(), Decimal('0')) > _O32_NEXT_PAIR_FUNDING_USD['total']):
        raise FinancialError('financial_funding_limit_exceeded')


def validate_continuation_working_allocation_source(
        ref: Source, *, total_ceiling_amendment: Source,
        prior_budget_amendment: Source, prior_ceiling_amendment: Source) -> Source:
    """Validate a separate standing Source without replaying O32's consumed top-up."""
    if (isinstance(ref, Source)
            and _CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_SHA256 is not None
            and ref.sha256 == _CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_SHA256):
        return _validate_continuation_successor_working_allocation_source(ref,
            total_ceiling_amendment=total_ceiling_amendment,
            prior_budget_amendment=prior_budget_amendment,
            prior_ceiling_amendment=prior_ceiling_amendment,
            expected_baseline=_CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER,
            expected_prior_source=_CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_SHA256,
            expected_instruction_sha256=_CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256,
            expected_instruction_path=_CURRENT_LEDGER_NEXT_INSTRUCTION_PATH,
            expected_raw_line_sha256=_CURRENT_LEDGER_NEXT_RAW_LINE_SHA256,
            expected_kind='genuine-human-standing-S1-S3-successor-working-allocation',
            recovered_cleanup_required=True)
    if (isinstance(ref, Source)
            and _CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_SHA256 is not None
            and ref.sha256 == _CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_SHA256):
        return _validate_continuation_successor_working_allocation_source(ref,
            total_ceiling_amendment=total_ceiling_amendment,
            prior_budget_amendment=prior_budget_amendment,
            prior_ceiling_amendment=prior_ceiling_amendment,
            expected_baseline=_CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER,
            expected_prior_source=_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256,
            expected_instruction_sha256=_CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256,
            expected_instruction_path=_CURRENT_LEDGER_NEXT_INSTRUCTION_PATH,
            expected_raw_line_sha256=_CURRENT_LEDGER_NEXT_RAW_LINE_SHA256,
            expected_kind='genuine-human-standing-S1-S3-successor-working-allocation')
    if (isinstance(ref, Source)
            and _CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256 is not None
            and ref.sha256 == _CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256):
        return _validate_continuation_successor_working_allocation_source(ref,
            total_ceiling_amendment=total_ceiling_amendment,
            prior_budget_amendment=prior_budget_amendment,
            prior_ceiling_amendment=prior_ceiling_amendment,
            expected_baseline=_CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER,
            expected_prior_source=_CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_SHA256,
            expected_instruction_sha256=_CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256,
            expected_instruction_path=_CURRENT_LEDGER_NEXT_INSTRUCTION_PATH,
            expected_raw_line_sha256=_CURRENT_LEDGER_NEXT_RAW_LINE_SHA256,
            expected_kind='genuine-human-standing-S1-S3-successor-working-allocation')
    if (isinstance(ref, Source)
            and _CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_SHA256 is not None
            and ref.sha256 == _CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_SHA256):
        return _validate_continuation_successor_working_allocation_source(ref,
            total_ceiling_amendment=total_ceiling_amendment,
            prior_budget_amendment=prior_budget_amendment,
            prior_ceiling_amendment=prior_ceiling_amendment,
            expected_baseline=_CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_LEDGER,
            expected_prior_source=_CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256,
            expected_instruction_sha256=_CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256,
            expected_instruction_path=_CURRENT_LEDGER_NEXT_INSTRUCTION_PATH,
            expected_raw_line_sha256=_CURRENT_LEDGER_NEXT_RAW_LINE_SHA256,
            expected_kind='genuine-human-standing-S1-S3-successor-working-allocation')
    if (isinstance(ref, Source)
            and _CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256 is not None
            and ref.sha256 == _CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256):
        return _validate_continuation_successor_working_allocation_source(ref,
            total_ceiling_amendment=total_ceiling_amendment,
            prior_budget_amendment=prior_budget_amendment,
            prior_ceiling_amendment=prior_ceiling_amendment,
            expected_baseline=_CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_LEDGER,
            expected_prior_source=_CONTINUATION_WORKING_ALLOCATION_SHA256,
            expected_instruction_sha256=_CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256,
            expected_instruction_path=_CURRENT_LEDGER_NEXT_INSTRUCTION_PATH,
            expected_raw_line_sha256=_CURRENT_LEDGER_NEXT_RAW_LINE_SHA256,
            expected_kind='genuine-human-standing-S1-S3-successor-working-allocation')
    if (_CONTINUATION_WORKING_ALLOCATION_SHA256 is None
            or not isinstance(ref, Source)
            or ref.sha256 != _CONTINUATION_WORKING_ALLOCATION_SHA256):
        raise FinancialError('financial_amendment_invalid')
    validate_o32_total_ceiling_amendment_source(
        total_ceiling_amendment, prior_budget_amendment=prior_budget_amendment,
        prior_ceiling_amendment=prior_ceiling_amendment)
    payload = ref._json_for_validation()
    expected_funding = {
        'primary': '11.6284', 'uncertainty': '3.4885', 'tax': '0',
        'replacements': '0', 'optional': '0', 'total': '15.1169'}
    source_message = payload.get('source_message', {})
    correction_ref = payload.get('correction_receipt')
    dynamic_baseline = correction_ref is not None
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'genuine-human-standing-S1-S3-working-allocation'
            or payload.get('whole_thesis_and_cumulative_cash_ceiling_eur') != '1000'
            or payload.get('pair_working_funding_max_usd') != expected_funding
            or payload.get('parent_cap_eur') != '8'
            or payload.get('stage_cap_eur') != '16'
            or payload.get('new_reserve_release_eur') != '0'
            or payload.get('predecessor_terminal_and_cleanup_closed_required') is not True
            or payload.get('stop_after_first_verified_pair') is not True
            or payload.get('normal_all_cloud_S1_S3_only') is not True
            or payload.get('DAY_or_WEEK_or_pilot_authority') is not False
            or payload.get('dispatch_by_this_record') is not False
            or payload.get('ledger_or_funding_mutation_by_this_record') is not False
            or (not dynamic_baseline
                and payload.get('current_closed_ledger') != _CONTINUATION_WORKING_ALLOCATION_LEDGER)
            or not isinstance(source_message, Mapping)
            or source_message.get('role') != 'user'
            or not isinstance(source_message.get('raw_line_sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', source_message['raw_line_sha256'])):
        raise FinancialError('financial_amendment_invalid')
    if dynamic_baseline:
        try:
            instruction_ref = Source.model_validate(payload.get('current_instruction_source'))
            receipt_source = Source.model_validate(correction_ref)
            receipt = receipt_source._json_for_validation()
            baseline = payload.get('current_closed_ledger')
            instruction = instruction_ref._json_for_validation()
        except Exception:
            raise FinancialError('financial_amendment_invalid') from None
        receipt_events = receipt.get('events')
        predecessor = receipt.get('pre_correction_closed_ledger')
        corrected = receipt.get('post_correction_closed_ledger')
        if (instruction_ref.sha256 != _CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256
                or instruction_ref.path != _CURRENT_LEDGER_NEXT_INSTRUCTION_PATH
                or instruction.get('kind') != 'genuine-human-current-ledger-correction-and-next-S1-S3'
                or not isinstance(instruction.get('source_message'), Mapping)
                or instruction.get('source_message', {}).get('role') != 'user'
                or instruction.get('source_message', {}).get('raw_line_sha256')
                   != source_message.get('raw_line_sha256')
                or source_message.get('raw_line_sha256') != _CURRENT_LEDGER_NEXT_RAW_LINE_SHA256
                or receipt.get('schema_version') != 1
                or receipt.get('kind') != 'partial-liability-revaluation-correction-receipt'
                or receipt.get('current_instruction_sha256') != instruction_ref.sha256
                or receipt.get('scope_id') != 'thesis-primary'
                or predecessor != _CONTINUATION_WORKING_ALLOCATION_LEDGER
                or not isinstance(corrected, Mapping)
                or corrected != baseline
                or isinstance(baseline, Mapping) and (
                    isinstance(baseline.get('revision'), bool)
                    or not isinstance(baseline.get('revision'), int)
                    or not isinstance(baseline.get('sha256'), str)
                    or not re.fullmatch(r'[0-9a-f]{64}', baseline['sha256']))
                or not isinstance(receipt_events, list) or not receipt_events):
            raise FinancialError('financial_amendment_invalid')
    return ref


def _validate_recovered_successor_cleanup(*, closeout: Mapping[str, Any],
        original_closeout: Mapping[str, Any], original_failed_journal: Mapping[str, Any],
        original_failed_journal_ref: Source, current_journal: Mapping[str, Any],
        current_journal_ref: Source, cleanup_reconciliation: Mapping[str, Any],
        cleanup_reconciliation_ref: Source, original_entries: Mapping[str, Any],
        current_entries: Mapping[str, Any], absence_count: Any,
        absence_report: Mapping[str, Any], ledger_snapshot: Mapping[str, Any]) -> bool:
    """Verify O37's retained closeout and its source-bound cleanup reconciliation."""
    providers = {'aws', 'azure', 'gcp'}
    entry_ids = set(original_entries)
    if not isinstance(ledger_snapshot, Mapping):
        return False
    evidence = original_closeout.get('provider_evidence')
    if not isinstance(evidence, Mapping) or set(evidence) != entry_ids:
        return False
    expected_children = absence_report.get('expected_children')
    expected_groups = absence_report.get('expected_groups')
    run_ids = []
    if (not isinstance(expected_children, Mapping) or set(expected_children) != entry_ids
            or any(not isinstance(row, Mapping) or set(row) != providers
                or any(not isinstance(value, str) or not value for value in row.values())
                for row in expected_children.values())
            or not isinstance(expected_groups, list) or len(expected_groups) != 2
            or any(not isinstance(value, str) or not value for value in expected_groups)
            or len(set(expected_groups)) != 2):
        return False
    for row in expected_children.values():
        run_ids.extend(row.values())
    if len(run_ids) != 6 or len(set(run_ids)) != 6:
        return False
    provider_closure_valid = True
    for entry_id, item in evidence.items():
        if (not isinstance(item, Mapping)
                or not isinstance(item.get('current_provider_cleanup_closed'), Mapping)
                or set(item['current_provider_cleanup_closed']) != providers
                or not all(item['current_provider_cleanup_closed'].get(p) is True for p in providers)
                or not isinstance(item.get('original_provider_outcomes'), Mapping)):
            return False
        try:
            saved_ref = Source.model_validate(item.get('saved_recovery'))
            saved = saved_ref._json_for_validation()
        except Exception:
            return False
        if not isinstance(saved, Mapping):
            return False
        rows = saved.get('providers')
        if (saved.get('schema_version') != 1
                or not isinstance(saved.get('attempt_id'), str) or not saved['attempt_id']
                or not isinstance(saved.get('controller_session_id'), str)
                or not saved['controller_session_id'] or not isinstance(rows, list) or not rows):
            return False
        row_providers = set()
        for row in rows:
            if (not isinstance(row, Mapping) or row.get('provider') not in providers
                    or row.get('provider') in row_providers
                    or row.get('cleanup_open') is not False):
                return False
            row_providers.add(row['provider'])
        if row_providers != providers:
            return False
        original_result = original_entries[entry_id].get('result')
        if (not isinstance(original_result, Mapping)
                or not isinstance(original_result.get('provider_results'), Mapping)
                or set(original_result['provider_results']) != providers
                or item['original_provider_outcomes'] != original_result['provider_results']):
            return False
    failed_entries_valid = (all(isinstance(entry, Mapping) and entry.get('state') == 'failed'
            and isinstance(entry.get('result'), Mapping)
            for entry in original_entries.values())
        and isinstance(original_failed_journal.get('entries'), Mapping)
        and set(original_failed_journal['entries']) == entry_ids
        and all(isinstance(row, Mapping) and row.get('state') == 'failed'
            for row in original_failed_journal['entries'].values()))
    failed_entries = original_failed_journal.get('entries')
    cleanup_mutations = {'cleanup_open', 'reconciliation', 'cleanup_acceptance_failed',
        'execution', 'cleanup_report'}
    current_entries_valid = (set(current_entries) == entry_ids
        and isinstance(failed_entries, Mapping)
        and all(isinstance(row, Mapping) and row.get('state') == 'failed'
                and isinstance(row.get('result'), Mapping)
                and isinstance(failed_entries.get(entry_id), Mapping)
                and isinstance(failed_entries[entry_id].get('result'), Mapping)
                and {k: v for k, v in row['result'].items() if k not in cleanup_mutations}
                    == {k: v for k, v in failed_entries[entry_id]['result'].items()
                        if k not in cleanup_mutations}
                and row['result'].get('cleanup_open') is False
                and row['result'].get('execution') == 'not_resumed'
                and row['result'].get('reconciliation') == 'cleanup_complete'
                and 'cleanup_acceptance_failed' in row['result']
                and 'cleanup_report' in row['result']
            for entry_id, row in current_entries.items())
        and all(isinstance(failed_entries.get(entry_id), Mapping) for entry_id in entry_ids))
    reconciliation_entries = cleanup_reconciliation.get('entries')
    reconciliation_valid = (isinstance(reconciliation_entries, Mapping)
        and set(reconciliation_entries) == entry_ids
        and all(isinstance(row, Mapping) and row.get('state') == 'failed'
            and row.get('cleanup_open') is False
            and row.get('execution') == 'not_resumed'
            and row.get('reconciliation') == 'cleanup_complete'
            for row in reconciliation_entries.values()))
    measurement_source = original_closeout.get('measurement_source')
    measurement_tree = original_closeout.get('measurement_tree')
    ledger = original_closeout.get('ledger')
    return bool(
        original_closeout.get('kind') == 'O37-terminal-failed-data-partial-with-recovered-cleanup'
        and failed_entries_valid and current_entries_valid
        and reconciliation_valid
        and provider_closure_valid
        and original_closeout.get('current_cleanup_closed') is True
        and original_closeout.get('original_failure_and_late_timing_preserved') is True
        and original_closeout.get('paid_success_claimed') is False
        and original_closeout.get('liabilities_released') is False
        and original_closeout.get('native_validation_complete_and_valid') is False
        and isinstance(measurement_source, str)
        and re.fullmatch(r'[0-9a-f]{40,64}', measurement_source)
        and isinstance(measurement_tree, str)
        and re.fullmatch(r'[0-9a-f]{40,64}', measurement_tree)
        and isinstance(ledger, Mapping)
        and isinstance(ledger.get('reservation_count'), int)
        and not isinstance(ledger.get('reservation_count'), bool)
        and isinstance(ledger_snapshot.get('reservations'), Mapping)
        and ledger.get('reservation_count') == len(ledger_snapshot['reservations'])
        and isinstance(ledger.get('event_count'), int)
        and not isinstance(ledger.get('event_count'), bool)
        and ledger.get('event_count') > 0
        and isinstance(ledger.get('source_history_count'), int)
        and not isinstance(ledger.get('source_history_count'), bool)
        and ledger.get('source_history_count') > 0
        and absence_count == 11 and absence_report.get('status') == 'PASS'
        and original_closeout.get('original_failed_journal') == original_failed_journal_ref.model_dump(mode='json')
        and original_closeout.get('journal') == current_journal_ref.model_dump(mode='json')
        and original_closeout.get('cleanup_reconciliation')
            == cleanup_reconciliation_ref.model_dump(mode='json')
        and closeout.get('original_failed_journal') == original_failed_journal_ref.model_dump(mode='json')
        and closeout.get('journal') == current_journal_ref.model_dump(mode='json')
        and closeout.get('cleanup_reconciliation') == cleanup_reconciliation_ref.model_dump(mode='json')
        and isinstance(cleanup_reconciliation, Mapping)
        and cleanup_reconciliation.get('stage_id') == original_closeout.get('stage_id')
        and cleanup_reconciliation.get('measurement_not_resumed') is True
        and cleanup_reconciliation.get('journal_sha256') == current_journal_ref.sha256
        and cleanup_reconciliation.get('original_failed_journal')
            == original_failed_journal_ref.model_dump(mode='json')
        and isinstance(cleanup_reconciliation.get('result'), Mapping)
        and cleanup_reconciliation.get('kind') == 'O37-supported-cleanup-only-campaign-reconciliation'
        and cleanup_reconciliation_ref.sha256 == closeout.get('cleanup_reconciliation', {}).get('sha256'))


def _validate_continuation_successor_working_allocation_source(
        ref: Source, *, total_ceiling_amendment: Source,
        prior_budget_amendment: Source, prior_ceiling_amendment: Source,
        expected_baseline: Mapping[str, Any] | None,
        expected_prior_source: str | None,
        expected_instruction_sha256: str | None,
        expected_instruction_path: str | None,
        expected_raw_line_sha256: str | None,
        expected_kind: str, recovered_cleanup_required: bool = False) -> Source:
    """Validate one fresh pair Source against the standing, bounded S1/S3 decision."""
    validate_o32_total_ceiling_amendment_source(
        total_ceiling_amendment, prior_budget_amendment=prior_budget_amendment,
        prior_ceiling_amendment=prior_ceiling_amendment)
    try:
        payload = ref._json_for_validation()
        instruction_ref = Source.model_validate(payload.get('current_instruction_source'))
        prior_ref = Source.model_validate(payload.get('prior_working_allocation_source'))
        closeout_ref = Source.model_validate(payload.get('predecessor_closeout'))
        instruction = instruction_ref._json_for_validation()
        closeout = closeout_ref._json_for_validation()
    except Exception:
        raise FinancialError('financial_amendment_invalid') from None
    baseline = payload.get('current_closed_ledger')
    intent = payload.get('predecessor_intent')
    message = payload.get('source_message')
    if not isinstance(instruction, Mapping) or not isinstance(closeout, Mapping):
        raise FinancialError('financial_amendment_invalid')
    try:
        original_closeout_ref = Source.model_validate(closeout.get('original_closeout'))
        original_closeout = original_closeout_ref._json_for_validation()
        journal_ref = Source.model_validate(closeout.get(
            'journal' if recovered_cleanup_required else 'original_journal'))
        original_journal = journal_ref._json_for_validation()
        original_failed_journal_ref = (Source.model_validate(closeout.get('original_failed_journal'))
            if recovered_cleanup_required else None)
        original_failed_journal = (original_failed_journal_ref._json_for_validation()
            if recovered_cleanup_required else None)
        cleanup_reconciliation_ref = (Source.model_validate(closeout.get('cleanup_reconciliation'))
            if recovered_cleanup_required else None)
        cleanup_reconciliation = (cleanup_reconciliation_ref._json_for_validation()
            if recovered_cleanup_required else None)
        absence_ref = Source.model_validate(closeout.get('independent_absence'))
        absence_report = absence_ref._json_for_validation()
        snapshot_ref = Source.model_validate(closeout.get('ledger_snapshot'))
    except Exception:
        raise FinancialError('financial_amendment_invalid') from None
    instruction_message = instruction.get('source_message')
    if (not isinstance(original_closeout, Mapping) or not isinstance(original_journal, Mapping)
            or not isinstance(absence_report, Mapping)):
        raise FinancialError('financial_amendment_invalid')
    if (recovered_cleanup_required
            and (not isinstance(original_failed_journal, Mapping)
                or not isinstance(cleanup_reconciliation, Mapping))):
        raise FinancialError('financial_amendment_invalid')
    absence_meta = original_closeout.get('independent_absence')
    absence_rows = absence_report.get('rows')
    absence_count = (len(absence_rows) if recovered_cleanup_required and isinstance(absence_rows, list)
        else absence_meta.get('checks') if isinstance(absence_meta, Mapping) else None)
    absence_rows_pass = (isinstance(absence_rows, list)
        and isinstance(absence_count, int) and not isinstance(absence_count, bool)
        and len(absence_rows) == absence_count and absence_count > 0
        and all(isinstance(row, Mapping)
            and {'index', 'argv', 'exit_code', 'seconds', 'result', 'passed',
                'parse_error', 'stderr'} <= set(row)
            and isinstance(row.get('index'), int) and not isinstance(row.get('index'), bool)
            and isinstance(row.get('argv'), list) and bool(row['argv'])
            and all(isinstance(arg, str) for arg in row['argv'])
            and isinstance(row.get('exit_code'), int) and not isinstance(row.get('exit_code'), bool)
            and row['exit_code'] == 0
            and isinstance(row.get('seconds'), (int, float)) and not isinstance(row.get('seconds'), bool)
            and row['seconds'] >= 0
            and (row.get('result') == [] or row.get('result') is False)
            and row.get('passed') is True
            and row.get('parse_error') in ('', None)
            and row.get('stderr') in ('', None)
            for row in absence_rows))
    absence_mutations_clear = all(
        isinstance(absence_report.get(key), int)
        and not isinstance(absence_report.get(key), bool)
        and absence_report.get(key) == 0
        for key in ('GCS_calls', 'ledger_writes', 'provider_resource_mutations'))
    original_entries = original_closeout.get('entries')
    journal_entries = original_journal.get('entries')
    if recovered_cleanup_required:
        original_entries = original_failed_journal.get('entries')
    if not isinstance(original_entries, Mapping) or not isinstance(journal_entries, Mapping):
        raise FinancialError('financial_amendment_invalid')
    try:
        validate_continuation_working_allocation_source(prior_ref,
            total_ceiling_amendment=total_ceiling_amendment,
            prior_budget_amendment=prior_budget_amendment,
            prior_ceiling_amendment=prior_ceiling_amendment)
    except FinancialError:
        raise FinancialError('financial_amendment_invalid') from None
    if recovered_cleanup_required:
        if not _validate_recovered_successor_cleanup(closeout=closeout,
                original_closeout=original_closeout, original_failed_journal=original_failed_journal,
                original_failed_journal_ref=original_failed_journal_ref,
                current_journal=original_journal, current_journal_ref=journal_ref,
                cleanup_reconciliation=cleanup_reconciliation,
                cleanup_reconciliation_ref=cleanup_reconciliation_ref,
                original_entries=original_entries, current_entries=journal_entries,
                absence_count=absence_count, absence_report=absence_report,
                ledger_snapshot=snapshot_ref._json_for_validation()):
            raise FinancialError('financial_amendment_invalid')
    if (expected_baseline is None
            or expected_prior_source is None
            or expected_instruction_sha256 is None
            or expected_instruction_path is None
            or expected_raw_line_sha256 is None
            or payload.get('schema_version') != 1
            or payload.get('kind') != expected_kind
            or baseline != expected_baseline
            or not isinstance(baseline, Mapping)
            or isinstance(baseline.get('revision'), bool)
            or not isinstance(baseline.get('revision'), int)
            or not isinstance(baseline.get('sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', baseline['sha256'])
            or payload.get('whole_thesis_and_cumulative_cash_ceiling_eur') != '1000'
            or payload.get('pair_working_funding_max_usd') != {
                'primary': '11.6284', 'uncertainty': '3.4885', 'tax': '0',
                'replacements': '0', 'optional': '0', 'total': '15.1169'}
            or payload.get('parent_cap_eur') != '8' or payload.get('stage_cap_eur') != '16'
            or payload.get('new_reserve_release_eur') != '0'
            or payload.get('predecessor_terminal_and_cleanup_closed_required') is not True
            or payload.get('stop_after_first_verified_pair') is not True
            or payload.get('normal_all_cloud_S1_S3_only') is not True
            or payload.get('DAY_or_WEEK_or_pilot_authority') is not False
            or payload.get('dispatch_by_this_record') is not False
            or payload.get('ledger_or_funding_mutation_by_this_record') is not False
            or not isinstance(intent, Mapping)
            or intent.get('source_sha256') != expected_prior_source
            or not isinstance(intent.get('stage_id'), str) or not intent['stage_id']
            or not isinstance(intent.get('authority_sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', intent['authority_sha256'])
            or not isinstance(intent.get('cost_source_sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', intent['cost_source_sha256'])
            or not isinstance(intent.get('reservation_ids'), list)
            or len(intent['reservation_ids']) != 2
            or not all(isinstance(value, str) and value for value in intent['reservation_ids'])
            or len(set(intent['reservation_ids'])) != 2
            or instruction_ref.sha256 != expected_instruction_sha256
            or instruction_ref.path != expected_instruction_path
            or instruction.get('kind') != 'genuine-human-current-ledger-correction-and-next-S1-S3'
            or not isinstance(message, Mapping) or message.get('role') != 'user'
            or message.get('raw_line_sha256') != expected_raw_line_sha256
            or not isinstance(instruction_message, Mapping)
            or instruction_message.get('raw_line_sha256')
                != expected_raw_line_sha256
            or prior_ref.sha256 != expected_prior_source
            or closeout.get('kind') != 'standing-S1-S3-predecessor-closeout'
            or original_closeout.get('kind') is None
            or (not recovered_cleanup_required
                and not str(original_closeout.get('kind')).endswith('-terminal-failed-cleanup-closed'))
            or (recovered_cleanup_required
                and original_closeout.get('kind') != 'O37-terminal-failed-data-partial-with-recovered-cleanup')
            or (not recovered_cleanup_required and not isinstance(original_closeout.get('source_revision'), str))
            or (not recovered_cleanup_required
                and not re.fullmatch(r'[0-9a-f]{40,64}', original_closeout['source_revision']))
            or (not recovered_cleanup_required and not isinstance(original_closeout.get('source_tree'), str))
            or (not recovered_cleanup_required
                and not re.fullmatch(r'[0-9a-f]{40,64}', original_closeout['source_tree']))
            or original_closeout.get('stage_id') != intent.get('stage_id')
            or (not recovered_cleanup_required and not isinstance(original_closeout.get('journal_sha256'), str))
            or (not recovered_cleanup_required
                and not re.fullmatch(r'[0-9a-f]{64}', original_closeout['journal_sha256']))
            or (not recovered_cleanup_required and journal_ref.sha256 != original_closeout['journal_sha256'])
            or (recovered_cleanup_required and original_closeout.get('original_failed_journal')
                != original_failed_journal_ref.model_dump(mode='json'))
            or set(journal_entries) != set(original_entries)
            or (not recovered_cleanup_required and original_closeout.get('native_acceptance_valid') is not False)
            or len(original_entries) != 2
            or not isinstance(original_closeout.get('independent_absence'), Mapping)
            or not isinstance(original_closeout.get('ledger'), Mapping)
            or original_closeout['ledger'].get('revision') != baseline.get('revision')
            or original_closeout['ledger'].get('sha256') != baseline.get('sha256')
            or original_closeout['ledger'].get('cleanup_open') != []
            or original_closeout['ledger'].get('cleanup_blocked') != []
            or original_closeout['ledger'].get('snapshot') != snapshot_ref.path
            or original_closeout['ledger'].get('sha256') != snapshot_ref.sha256
            or closeout.get('independent_absence') != absence_ref.model_dump(mode='json')
            or (closeout.get('original_journal') != journal_ref.model_dump(mode='json')
                if not recovered_cleanup_required else
                closeout.get('journal') != journal_ref.model_dump(mode='json'))
            or closeout.get('ledger_snapshot') != snapshot_ref.model_dump(mode='json')
            or not isinstance(absence_meta, Mapping)
            or not isinstance(absence_meta.get('path'), str)
            or not isinstance(absence_meta.get('sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', absence_meta['sha256'])
            or absence_ref.path != absence_meta['path']
            or absence_ref.sha256 != absence_meta['sha256']
            or (not recovered_cleanup_required and absence_meta.get('status') != 'PASS')
            or absence_report.get('status') != 'PASS'
            or not absence_mutations_clear or not absence_rows_pass
            or (recovered_cleanup_required and absence_count != 11)):
        raise FinancialError('financial_amendment_invalid')
    if not recovered_cleanup_required:
        for entry in original_entries.values():
            if (not isinstance(entry, Mapping) or entry.get('state') != 'failed'
                    or entry.get('cleanup_open') is not False
                    or not isinstance(entry.get('provider_results'), Mapping)
                    or set(entry['provider_results']) != {'aws', 'azure', 'gcp'}):
                raise FinancialError('financial_amendment_invalid')
            for provider_report in entry['provider_results'].values():
                if (not isinstance(provider_report, Mapping)
                        or provider_report.get('cleanup_state') != 'succeeded'):
                    raise FinancialError('financial_amendment_invalid')
        for entry in journal_entries.values():
            if (not isinstance(entry, Mapping) or entry.get('state') != 'failed'
                    or not isinstance(entry.get('result'), Mapping)
                    or entry['result'].get('cleanup_open') is not False):
                raise FinancialError('financial_amendment_invalid')
    return ref


def validate_continuation_working_allocation_baseline(ref: Source, *, state: Mapping[str, Any],
        raw_sha256: str, scope_id: str) -> None:
    """Bind a post-correction allocation to its exact closed ledger and verified events."""
    payload = ref._json_for_validation()
    candidate_kind = payload.get('kind')
    if candidate_kind in (
            'genuine-human-standing-S1-S3-successor-working-allocation',
            'genuine-human-standing-S1-S3-next-successor-working-allocation'):
        if ref.sha256 == _CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_SHA256:
            pinned_sha = _CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_SHA256
            pinned_baseline = _CONTINUATION_SIXTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER
        elif ref.sha256 == _CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_SHA256:
            pinned_sha = _CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_SHA256
            pinned_baseline = _CONTINUATION_FIFTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER
        elif ref.sha256 == _CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256:
            pinned_sha = _CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_SHA256
            pinned_baseline = _CONTINUATION_FOURTH_SUCCESSOR_WORKING_ALLOCATION_LEDGER
        elif ref.sha256 == _CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_SHA256:
            pinned_sha = _CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_SHA256
            pinned_baseline = _CONTINUATION_NEXT_SUCCESSOR_WORKING_ALLOCATION_LEDGER
        else:
            pinned_sha = _CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_SHA256
            pinned_baseline = _CONTINUATION_SUCCESSOR_WORKING_ALLOCATION_LEDGER
        baseline = payload.get('current_closed_ledger')
        intent = payload.get('predecessor_intent')
        if (pinned_sha is None
                or ref.sha256 != pinned_sha
                or baseline != pinned_baseline
                or not isinstance(intent, Mapping)
                or scope_id != 'thesis-primary' or state.get('scope_id') != scope_id
                or state.get('revision') != baseline.get('revision')
                or raw_sha256 != baseline.get('sha256')
                or state.get('cleanup_open') != [] or state.get('cleanup_blocked') != []
                or state.get('budget_blocked') not in ([], None)):
            raise FinancialError('financial_amendment_invalid')
        prior = []
        for row in state.get('source_history', []):
            allocation = row.get('continuation_working_allocation') if isinstance(row, Mapping) else None
            prior_intent = allocation.get('intent') if isinstance(allocation, Mapping) else None
            if (isinstance(allocation, Mapping) and isinstance(prior_intent, Mapping)
                    and allocation.get('source_sha256') == intent.get('source_sha256')
                    and allocation.get('cost_source_sha256') == intent.get('cost_source_sha256')
                    and prior_intent.get('stage_id') == intent.get('stage_id')
                    and prior_intent.get('authority_sha256') == intent.get('authority_sha256')):
                prior.append(allocation)
        rows = [(rid, record) for rid, record in state.get('reservations', {}).items()
            if isinstance(record, Mapping)
            and isinstance(record.get('financial'), Mapping)
            and record.get('financial', {}).get('stage_id') == intent.get('stage_id')
            and record.get('financial', {}).get('authority', {}).get('sha256') == intent.get('authority_sha256')]
        if (len(prior) != 1 or len(rows) != 2
                or {rid for rid, _ in rows} != set(intent.get('reservation_ids', []))
                or any(record.get('cleanup_open') is not False
                    or record.get('lifecycle_terminal') is not True
                    or record.get('provider_cleanup') != {p: True for p in ('aws', 'azure', 'gcp')}
                    or record.get('financial_terminal_state') is not None
                    for _, record in rows)):
            raise FinancialError('financial_amendment_invalid')
        return
    receipt_ref = payload.get('correction_receipt')
    if receipt_ref is None:
        baseline = payload.get('current_closed_ledger')
        if (baseline != _CONTINUATION_WORKING_ALLOCATION_LEDGER
                or state.get('revision') != baseline.get('revision')
                or raw_sha256 != baseline.get('sha256') or scope_id != 'thesis-primary'):
            raise FinancialError('financial_amendment_invalid')
        return
    receipt = Source.model_validate(receipt_ref)._json_for_validation()
    baseline = payload.get('current_closed_ledger')
    if (scope_id != 'thesis-primary' or state.get('scope_id') != scope_id
            or state.get('revision') != baseline.get('revision')
            or raw_sha256 != baseline.get('sha256')
            or state.get('cleanup_open') != [] or state.get('cleanup_blocked') != []
            or state.get('budget_blocked') not in ([], None)):
        raise FinancialError('financial_amendment_invalid')
    declared = receipt.get('events')
    pre_free = receipt.get('pre_correction_funding_remaining')
    expected_free = receipt.get('post_correction_funding_remaining')
    if (not isinstance(pre_free, Mapping) or not isinstance(expected_free, Mapping)
            or set(pre_free) != set(expected_free)
            or set(expected_free) != set(state.get('funding_remaining', {}))
            or any(not isinstance(value, (str, int, Decimal)) for value in pre_free.values())
            or any(not isinstance(value, (str, int, Decimal)) for value in expected_free.values())):
        raise FinancialError('financial_amendment_invalid')
    event_ids = set()
    returned_by_bucket = {key: Decimal(0) for key in expected_free}
    for row in declared:
        if not isinstance(row, Mapping):
            raise FinancialError('financial_amendment_invalid')
        event_id, expected_digest, reservation_id = (
            row.get('event_id'), row.get('digest'), row.get('reservation_id'))
        event = state.get('events', {}).get(event_id)
        if (not isinstance(event_id, str) or event_id in event_ids
                or not isinstance(reservation_id, str)
                or not isinstance(expected_digest, str)
                or not isinstance(event, Mapping) or event.get('digest') != expected_digest):
            raise FinancialError('financial_amendment_invalid')
        event_ids.add(event_id)
        record = state.get('reservations', {}).get(reservation_id)
        if not isinstance(record, Mapping):
            raise FinancialError('financial_amendment_invalid')
        try:
            verified = _verified_partial_liability_revaluation(record, state, scope_id=scope_id)
        except Exception:
            raise FinancialError('financial_amendment_invalid') from None
        event_payload = event.get('payload')
        if (verified is None or not isinstance(event_payload, Mapping)
                or record.get('partial_liability_revaluation', {}).get('event_id') != event_id
                or event_payload.get('expected_ledger_sha256')
                    != receipt.get('pre_correction_closed_ledger', {}).get('sha256')
                or verified.get('funding_disposition') != 'return_to_remaining'
                or set(verified.get('removed_by_bucket', {})) != {'primary'}
                or sum(verified['removed_by_bucket'].values(), Decimal(0)) <= 0):
            raise FinancialError('financial_amendment_invalid')
        try:
            direct_source = Source.model_validate(verified.get('direct_human_authority_source'))
        except Exception:
            raise FinancialError('financial_amendment_invalid') from None
        if (direct_source.sha256 != _CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256
                or direct_source.path != _CURRENT_LEDGER_NEXT_INSTRUCTION_PATH):
            raise FinancialError('financial_amendment_invalid')
        for bucket, value in verified['removed_by_bucket'].items():
            returned_by_bucket[bucket] += value
    actual_ids = {event_id for event_id, event in state.get('events', {}).items()
        if isinstance(event, Mapping) and isinstance(event.get('payload'), Mapping)
        and event['payload'].get('event_type') == 'partial_liability_revalued'
        and event['payload'].get('expected_ledger_sha256')
            == receipt.get('pre_correction_closed_ledger', {}).get('sha256')}
    if actual_ids != event_ids:
        raise FinancialError('financial_amendment_invalid')
    expected_after = {key: amount(pre_free[key]) + returned_by_bucket[key]
        for key in returned_by_bucket}
    if (expected_after != {key: amount(value) for key, value in expected_free.items()}
            or expected_after != {key: amount(value)
                for key, value in state.get('funding_remaining', {}).items()}):
        raise FinancialError('financial_amendment_invalid')


def validate_continuation_working_allocation_funding(
        increments: Mapping[str, Decimal | str]) -> None:
    """Enforce the separate source's exact per-pair positive funding maxima."""
    values = {bucket: amount(increments.get(bucket, 0))
        for bucket in ('primary', 'uncertainty', 'tax', 'replacements', 'optional')}
    if (any(values[bucket] > _CONTINUATION_WORKING_ALLOCATION_USD[bucket]
            for bucket in values)
            or sum(values.values(), Decimal('0'))
                > _CONTINUATION_WORKING_ALLOCATION_USD['total']):
        raise FinancialError('financial_funding_limit_exceeded')


def validate_o32_financial_snapshot_binding(financial: Mapping[str, Any],
                                            card: FinancialAuthorization) -> None:
    """Keep each durable parent row exactly bound to its immutable O32 card."""
    source = card.continuation_total_ceiling_amendment
    stored = financial.get('continuation_total_ceiling_amendment')
    if source is None:
        if (stored is not None
                or card.continuation_working_allocation_amendment is not None
                or financial.get('continuation_working_allocation_amendment') is not None):
            raise FinancialError('financial_continuation_history_invalid')
        return
    if (stored != source.model_dump(mode='json')
            or card.continuation_budget_amendment is None
            or card.continuation_ceiling_amendment is None):
        raise FinancialError('financial_continuation_history_invalid')
    validate_o32_total_ceiling_amendment_source(source,
        prior_budget_amendment=card.continuation_budget_amendment,
        prior_ceiling_amendment=card.continuation_ceiling_amendment)
    allocation = card.continuation_working_allocation_amendment
    stored_allocation = financial.get('continuation_working_allocation_amendment')
    if allocation is None:
        if stored_allocation is not None:
            raise FinancialError('financial_continuation_history_invalid')
    elif (stored_allocation != allocation.model_dump(mode='json')
            or card.continuation_budget_amendment is None
            or card.continuation_ceiling_amendment is None):
        raise FinancialError('financial_continuation_history_invalid')
    else:
        validate_continuation_working_allocation_source(allocation,
            total_ceiling_amendment=source,
            prior_budget_amendment=card.continuation_budget_amendment,
            prior_ceiling_amendment=card.continuation_ceiling_amendment)
_O3_LEGACY_USD_GUARD_CORRECTION_SHA256 = '1d273f0a82aafa5f9aa92a5dd8a021d4a5582fb3963a2b76acadff4e8d9e9228'
_O3_LEGACY_USD_GUARD_CARD_SHA256 = '7eee878de229e750c1ef239882be72cb6696794bd9dd868580e7590c49b113f2'
_O3_LEGACY_USD_GUARD_LIMITS = {
    'child_run_eur': '8', 'new_reserve_release_eur': '0',
    'next_fresh_stage_eur': '16', 'no_cal_day_week_pilots_or_deliberate_failure_tests': True,
    'one_active_batch_at_a_time': True, 'total_new_exposure_eur': '48',
    'whole_thesis_and_cash_eur': '400',
}
_O3_EPOCH_ANCHORS = {
    ('7a67fa5ece65803d1034c69c67dd4f0b6b2813a1801fbec71511e3e85bf697f4',
     'acceptance-20261126T034200Z-c9f172c0'),
    ('f013ad7f437b7dde16bd3b9067f3e1307d0e4653ae602f2496600d49ddaa418f',
     'acceptance-20261126T121039Z-62e1771c'),
}
_O2_SUPERSEDED_AMENDMENT_SHA256 = '5749cf6af58af9182e2a0df56b6cfe222b8b34d3cd9b099afab95c34e350d807'
_O2_EVIDENCE_ID = 'user-cross-chat-message-01a21754-0e00-72c3-b96e-878d1119e8a8'
_O2_FIRST_OBSERVED = '2026-11-26T10:08:34Z'
_O2_PENDING_CARD_SHA256 = 'a61b9bc0fdedb526459218aab3ada6c0d5974611aec46a84847c1cb6120fc6a4'
_O2_POLICY_END = datetime(2026, 11, 27, 7, 0, tzinfo=timezone.utc)
_O2_LATEST_DISPATCH = datetime(2026, 11, 27, 5, 45, tzinfo=timezone.utc)
_O2_FIXED_FAMILY_BATCH_ID = 'fixed-pre-day-v1'
_O2_LIMITS = {
    'whole_thesis_ceiling_eur': '400', 'cumulative_personal_cash_ceiling_eur': '400',
    'new_batch_ceiling_eur': '16', 'fixed_family_combined_ceiling_eur': '233',
    'overall_new_exposure_ceiling_eur': '48',
    'remaining_additional_reserve_release_ceiling_eur': '13',
    'maximum_cumulative_reserve_release_eur': '50',
    'protected_after_maximum_release_eur': '0', 'additional_attempt_count': 1,
    'policy_valid_until_utc': '2026-11-27T07:00:00Z',
    'latest_dispatch_utc': '2026-11-27T05:45:00Z',
    'chair_allowance_eur': '300', 'additional_personal_exposure_eur': '100',
    'reimbursement_assumed': False,
}
_O2_SCOPE = {
    'cases': ['S1', 'S3'], 'clouds': ['aws', 'azure', 'gcp'],
    'later_exact_source_bound_card_required': True,
    'new_guard_and_complete_operator_qualification_required': True,
    'no_day_week': True, 'no_deliberate_failure_tests': True,
    'no_paid_cal': True, 'no_pilots': True,
    'original_caps_receipts_cleanup_native_and_gcs_preserved': True,
    'simultaneous': True,
}

_O3_CONTINUATION_LIMITS = {
    'cumulative_personal_cash_eur': '400', 'current_o2_family_eur': '233',
    'current_o2_fresh_eur': '16', 'current_o2_latest_dispatch_utc': '2026-11-27T05:45:00Z',
    'current_o2_policy_valid_until_utc': '2026-11-27T07:00:00Z',
    'current_o2_working_eur': '302', 'current_per_provider_child_run_eur': '8',
    'new_reserve_authorized_by_this_message_eur': '0', 'overall_new_exposure_eur': '48',
    'remaining_previously_authorized_reserve_eur': '13', 'resource_lifetime_seconds': 4200,
    'whole_thesis_eur': '400',
}
_O3_CONTINUATION_SCOPE = {
    'cases': ['S1', 'S3'], 'clouds': ['aws', 'azure', 'gcp'],
    'continue_until_verified': True, 'no_day_week': True,
    'no_deliberate_failure_tests': True, 'no_paid_cal': True, 'no_pilots': True,
    'one_attempt_per_exact_card': True,
    'prior_attempt_terminal_cleanup_and_liability_reconciled_before_successor': True,
    'root_may_accept_new_exact_cards': True, 'same_fixed_scope_only': True,
    'simultaneous': True,
}
_O3_CONFIG_PRIORITIES = {'exp-903-acceptance': 'P0', 'exp-003-acceptance': 'P1'}


def _validate_o3_continuation(card: FinancialAuthorization, *, now: datetime,
                              end: datetime, existing_authorization: bool = False) -> Source:
    ref = card.continuation_authorization
    if ref is None:
        raise FinancialError('financial_amendment_invalid')
    ref = validate_o3_continuation_source(ref, now=now, end=end,
        existing_authorization=existing_authorization,
        resume_source=card.continuation_resume_source,
        budget_amendment=card.continuation_budget_amendment,
        timing_proposal=card.continuation_timing_proposal,
        ceiling_amendment=card.continuation_ceiling_amendment,
        retry_scope=card.continuation_exposure_amendment,
        price_source=card.price)
    if card.continuation_budget_amendment is not None:
        if card.continuation_exposure_amendment is None:
            raise FinancialError('financial_amendment_invalid')
    if card.continuation_ceiling_amendment is not None:
        if card.continuation_budget_amendment is None:
            raise FinancialError('financial_amendment_invalid')
        validate_o16_ceiling_amendment_source(card.continuation_ceiling_amendment,
            prior_budget_amendment=card.continuation_budget_amendment)
    if card.continuation_exposure_amendment is not None:
        validate_o4_retry_cap_removal_source(card.continuation_exposure_amendment)
    valid_until = stamp(card.valid_until)
    if card.continuation_timing_proposal is None and valid_until > _O2_POLICY_END:
        raise FinancialError('financial_authorization_expired')
    return ref


def validate_o3_continuation_source(ref: Source, *, now: datetime, end: datetime,
                                    existing_authorization: bool = False,
                                    resume_source: Source | None = None,
                                    budget_amendment: Source | None = None,
                                    timing_proposal: Source | None = None,
                                    ceiling_amendment: Source | None = None,
                                    retry_scope: Source | None = None,
                                    price_source: Source | None = None) -> Source:
    """Validate the exact S1/S3 continuation source during bounded cost planning."""
    if not isinstance(ref, Source) or ref.sha256 != _O3_CONTINUATION_SHA256:
        raise FinancialError('financial_amendment_invalid')
    payload = ref.json()
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'genuine-human-fixed-s1-s3-continuation'
            or payload.get('evidence_id') != 'direct-current-execution-chat-user-s1-s3-until-verified'
            or payload.get('ceiling_amendment_sha256') != _O2_AMENDMENT_SHA256
            or payload.get('dispatch_performed') is not False
            or payload.get('funding_applied') is not False
            or payload.get('ledger_mutated') is not False
            or payload.get('reserve_applied') is not False
            or payload.get('not_a_claim_of_any_cloud_success') is not True
            or payload.get('preserved_limits') != _O3_CONTINUATION_LIMITS
            or payload.get('scope') != _O3_CONTINUATION_SCOPE):
        raise FinancialError('financial_amendment_invalid')
    now, end = stamp(now), stamp(end)
    o9_refs = (resume_source, budget_amendment, timing_proposal)
    if all(value is None for value in o9_refs):
        if (now > _O2_POLICY_END or end > _O2_POLICY_END
                or (not existing_authorization and now > _O2_LATEST_DISPATCH)):
            raise FinancialError('financial_authorization_expired')
    else:
        if any(value is None for value in o9_refs):
            raise FinancialError('financial_amendment_invalid')
        validate_o9_resume_source(resume_source)
        validate_o9_budget_amendment_source(budget_amendment)
        dispatch_start, dispatch_end, execution_end = validate_continuation_timing_proposal_source(
            timing_proposal, budget_amendment=budget_amendment,
            resume_source=resume_source, ceiling_amendment=ceiling_amendment,
            retry_scope=retry_scope, price_source=price_source, now=now, end=end,
            existing_authorization=existing_authorization)
        if (end > execution_end or now > execution_end
                or (not existing_authorization
                    and not dispatch_start <= now <= dispatch_end)):
            raise FinancialError('financial_authorization_expired')
    return ref


def validate_o4_retry_cap_removal_source(ref: Source) -> Source:
    """Validate the exact source removing the separate EUR48 successor allocation cap."""
    if not isinstance(ref, Source) or ref.sha256 != _O4_RETRY_CAP_REMOVAL_SHA256:
        raise FinancialError('financial_amendment_invalid')
    payload = ref._json_for_validation()
    expected_limits = {
        'chair_reimbursement_allowance_eur': '300',
        'cumulative_personal_cash_eur': '400',
        'latest_dispatch_utc': '2026-11-27T05:45:00Z',
        'maximum_personal_exposure_above_chair_eur': '100',
        'new_reserve_authorized_by_this_message_eur': '0',
        'per_batch_eur': '16', 'per_provider_child_run_eur': '8',
        'plan_review_timeout_seconds': 120,
        'policy_valid_until_utc': '2026-11-27T07:00:00Z',
        'resource_lifetime_seconds': 4200, 'whole_thesis_eur': '400',
    }
    expected_change = {
        'new_reserve_release_eur': '0', 'per_batch_eur': '16',
        'removed_separate_total_new_exposure_eur': '48',
        'replacement_separate_total_new_exposure_cap': None,
        'root_card_acceptance_remains_delegated': True,
        'whole_thesis_and_cumulative_cash_ceiling_eur': '400',
    }
    expected_scope = {**_O3_CONTINUATION_SCOPE,
        'all_retained_commitments_and_unknown_bills_preserved': True,
        'one_active_batch_at_a_time': True}
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'genuine-human-fixed-s1-s3-retry-cap-removal'
            or payload.get('evidence_id') != 'direct-current-execution-chat-user-remove-eur48-retry-cap-20261126'
            or payload.get('raw_user_message_sha256') != 'c7f2618075b186d1da38fe1917eaba979637db85abb7449a1128ad9a7d55a4ff'
            or payload.get('prior_continuation_sha256') != _O3_CONTINUATION_SHA256
            or payload.get('ceiling_amendment_sha256') != _O2_AMENDMENT_SHA256
            or payload.get('legacy_guard_correction_sha256') != _O3_LEGACY_USD_GUARD_CORRECTION_SHA256
            or payload.get('authority_change') != expected_change
            or payload.get('preserved_limits') != expected_limits
            or payload.get('scope') != expected_scope
            or payload.get('dispatch_performed') is not False
            or payload.get('funding_applied') is not False
            or payload.get('ledger_mutated') is not False
            or payload.get('reserve_applied') is not False
            or payload.get('not_a_claim_of_any_cloud_success') is not True
            or payload.get('source') != 'Direct human user message in this execution chat; exact literal text retained. No stable message UUID is asserted.'):
        raise FinancialError('financial_amendment_invalid')
    return ref


def validate_o9_budget_amendment_source(ref: Source) -> Source:
    """Validate the exact O9 €500 ceiling amendment; it authorizes no dispatch."""
    if not isinstance(ref, Source) or ref.sha256 != _O9_BUDGET_AMENDMENT_SHA256:
        raise FinancialError('financial_amendment_invalid')
    payload = ref._json_for_validation()
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'genuine-human-total-ceiling-amendment'
            or payload.get('evidence_id') != 'direct-current-execution-chat-user-increase-total-EUR500-20261127'
            or payload.get('raw_message_sha256') != 'c0cbac53a757c329fee0cee1136a13852e56f677f5b6645cedfe593dcde554bc'
            or payload.get('prior_budget_source_sha256') != _O2_AMENDMENT_SHA256
            or payload.get('prior_continuation_source_sha256') != _O3_CONTINUATION_SHA256
            or payload.get('prior_legacy_guard_source_sha256') != _O3_LEGACY_USD_GUARD_CORRECTION_SHA256
            or payload.get('prior_retry_cap_removal_sha256') != _O4_RETRY_CAP_REMOVAL_SHA256
            or payload.get('renewed_objective_source_sha256') != _O9_RESUME_SOURCE_SHA256
            or payload.get('whole_thesis_ceiling_eur') != '500'
            or payload.get('cumulative_personal_cash_ceiling_eur') != '500'
            or payload.get('chair_reimbursement_allowance_eur') != '300'
            or payload.get('maximum_above_chair_personal_exposure_eur') != '200'
            or payload.get('reimbursement_above_chair_assumed') is not False
            or payload.get('new_reserve_release_eur') != '0'
            or payload.get('batch_cap_eur') != '16'
            or payload.get('parent_cap_eur') != '8'
            or payload.get('normal_resource_cap_seconds') != 4200
            or payload.get('original_review_cap_seconds') != 120
            or payload.get('same_case_scope') != 'Simultaneous all-cloud S1+S3, two parents/six private provider children, repeated source-bound attempts until genuinely verified, one active batch at a time'
            or payload.get('scope_increase') is not False
            or payload.get('all_retained_commitments_and_unknown_bills_preserved') is not True
            or payload.get('paid_dispatch_from_this_record_alone') is not False
            or payload.get('reported_billing_observation') != {
                'amount_upper_bound_exclusive': '2', 'currency': 'EUR',
                'invoice_finality': 'Unknown', 'is_ledger_reconciliation': False,
                'period': 'Unknown', 'source': 'same genuine user message'}):
        raise FinancialError('financial_amendment_invalid')
    return ref


def validate_o16_ceiling_amendment_source(ref: Source, *, prior_budget_amendment: Source) -> Source:
    """Validate the exact O16 source that supersedes only O9's EUR500 ceiling."""
    if not isinstance(ref, Source) or ref.sha256 != _O16_CEILING_AMENDMENT_SHA256:
        raise FinancialError('financial_amendment_invalid')
    validate_o9_budget_amendment_source(prior_budget_amendment)
    payload = ref._json_for_validation()
    expected_limits = {
        'chair_allowance_eur': '300.00', 'cumulative_personal_cash_eur': '700.00',
        'maximum_personal_exposure_above_chair_eur': '400.00',
        'new_reserve_release_eur': '0.00', 'run_eur': '8.00',
        'stage_eur': '16.00', 'whole_thesis_eur': '700.00',
    }
    expected_scope = {
        'automatic_expiry_registration_before_vms': True,
        'cal_day_week_authorized': False,
        'extra_services_pilots_or_deliberate_failure_experiments_authorized': False,
        'normal_cleanup_native_validation_and_gcs_integrity_required': True,
        'objective': 'continue the same fixed simultaneous all-cloud S1+S3 until genuinely verified end-to-end',
        'one_active_batch': True, 'original_full_plan_review_seconds': 120,
        'original_resource_lifetime_seconds': 4200,
        'prior_attempt_cleanup_and_liability_reconciliation_required': True,
        'same_case_retries_and_delegated_exact_cards': 'existing standing delegation preserved',
        'source_bound_qualification_and_fresh_readiness_required': True,
    }
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'genuine-human-whole-thesis-and-cumulative-cash-ceiling-amendment'
            or payload.get('evidence_id') != 'unbound-private-execution-approval'
            or payload.get('authority') != 'direct-human-user-question-reply'
            or payload.get('captured_reply') != {
                'answer_verbatim': 'Unbound private ceiling approval',
                'path': '/etc/cloud-network-benchmark/unbound-evidence/unbound-case/operator-case/reviewed-evidence/unbound-case/genuine-human-budget-amendment-O16-EUR700-reply-01.json',
                'question_item_id': '["request_user_input_async","call_a7e5dd4c82907e08a24b8a35c8b7607a",0]',
                'sha256': _O16_REPLY_SHA256,
            }
            or payload.get('supersedes') != {
                'cumulative_personal_cash_eur': '500.00',
                'path': '/etc/cloud-network-benchmark/unbound-evidence/unbound-case/operator-case/reviewed-evidence/unbound-case/genuine-human-budget-amendment-O9-EUR500-01.json',
                'sha256': _O9_BUDGET_AMENDMENT_SHA256,
                'whole_thesis_eur': '500.00',
            }
            or payload.get('effective_limits') != expected_limits
            or payload.get('scope') != expected_scope
            or payload.get('preserved_constraints') != {
                'existing_retained_commitments_and_unknown_bills': True,
                'existing_source_identity_time_price_and_receipt_gates': True,
                'no_ledger_reset_or_hold_release': True,
                'no_reimbursement_assumed_above_chair': True,
                'prior_reserve_authority_not_increased': True,
            }
            or payload.get('raw_ledger_sha256_unchanged') != 'ae5875a6830a0007707eb50323622513e37052d0d44c72c0aeac65a8e746074e'
            or payload.get('change_is_ceiling_only') is not True
            or payload.get('dispatch_authorized_by_this_record_alone') is not False
            or payload.get('funding_applied') is not False
            or payload.get('reserve_released') is not False
            or payload.get('provider_calls') != 0):
        raise FinancialError('financial_amendment_invalid')
    return ref


def validate_o32_total_ceiling_amendment_source(
        ref: Source, *, prior_budget_amendment: Source,
        prior_ceiling_amendment: Source) -> Source:
    """Validate the exact O32 reply, preserving the O16 scope and working limits."""
    if (not isinstance(ref, Source)
            or ref.sha256 != _O32_TOTAL_CEILING_AMENDMENT_SHA256):
        raise FinancialError('financial_amendment_invalid')
    validate_o9_budget_amendment_source(prior_budget_amendment)
    validate_o16_ceiling_amendment_source(prior_ceiling_amendment,
        prior_budget_amendment=prior_budget_amendment)
    payload = ref.json()
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'genuine-human-O32-total1000-next-working-funding-amendment'
            or payload.get('evidence_id') != 'user-question-reply-call_86413c458e713d5e3958b41c14f6e05e-0'
            or payload.get('exact_answer') != 'Unbound private total ceiling approval'
            or payload.get('prior_whole_thesis_ceiling_eur') != '700'
            or payload.get('whole_thesis_ceiling_eur') != '1000'
            or payload.get('prior_cumulative_cash_ceiling_eur') != '700'
            or payload.get('cumulative_cash_ceiling_eur') != '1000'
            or payload.get('chair_allowance_eur') != '300'
            or payload.get('maximum_personal_exposure_above_chair_allowance_eur') != '700'
            or payload.get('reimbursement_beyond_chair_allowance_assumed') is not False
            or payload.get('parent_cap_eur') != '8'
            or payload.get('stage_cap_eur') != '16'
            or payload.get('new_reserve_release_eur') != '0'
            or payload.get('new_reserve_release_applied') is not False
            or payload.get('normal_S1_S3_continuation_scope_unchanged') is not True
            or payload.get('pilots_or_deliberate_cloud_failure_tests_authorized') is not False
            or payload.get('DAY_or_WEEK_authority') is not False
            or payload.get('dispatch_by_this_record') is not False
            or payload.get('ledger_or_funding_mutation_by_this_record') is not False
            or payload.get('old_v2_funding_restoration_not_reusable_again') is not True
            or payload.get('fixed_family') != _O2_FIXED_FAMILY_BATCH_ID
            or payload.get('prior_ceiling_amendment') != {
                'path': _O16_CEILING_AMENDMENT_PATH,
                'sha256': _O16_CEILING_AMENDMENT_SHA256}
            or payload.get('prior_continuation_source_sha256') != _O3_CONTINUATION_SHA256
            or payload.get('prior_retry_cap_removal_source_sha256') != _O4_RETRY_CAP_REMOVAL_SHA256
            or payload.get('current_closed_ledger') != {
                'revision': 1007,
                'sha256': '4eaf460e2311c2b0fbda4e41ff284a9684783b5c888616c5dc405ca8254b7336'}
            or payload.get('next_identical_pair_working_funding_max_usd') != {
                'primary': '11.6266', 'uncertainty': '3.4790', 'tax': '0',
                'replacements': '0', 'total': '15.1056'}
            or payload.get('conditional_single_CAL') != {
                'case_max_eur': '9.44',
                'existing_prerequisites_scope_funding_limits_and_no_paid_retry_unchanged': True,
                'latest_start_berlin': '2026-11-29T06:30:00+01:00',
                'prior_question_call_id': 'call_387b4e028e45ba23717faff03df3c68e',
                'whole_and_cumulative_cash_ceiling_eur': '1000'}
            or payload.get('source_message', {}).get('role') != 'user'
            or payload.get('source_message', {}).get('line') != 103968
            or payload.get('source_message', {}).get('raw_line_sha256')
                != '2c426d04c8714948b6b4547dbc82b421ddae97fdbeb205a7849c836e0960f36b'):
        raise FinancialError('financial_amendment_invalid')
    return ref


def validate_o9_resume_source(ref: Source) -> Source:
    """Validate the exact renewed objective; it does not itself grant dispatch or money."""
    if not isinstance(ref, Source) or ref.sha256 != _O9_RESUME_SOURCE_SHA256:
        raise FinancialError('financial_amendment_invalid')
    payload = ref._json_for_validation()
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'genuine-current-user-continuation-instruction'
            or payload.get('evidence_id') != 'direct-current-execution-chat-user-resume-S1-S3-20261127'
            or payload.get('raw_message_sha256') != '41142b8bf04a98cb7543fd8a708f36623d95f5ccfbe767f0c1720b7765f28482'
            or payload.get('source_role') != 'user'
            or payload.get('effective_scope') != 'Resume same S1+S3 end-to-end objective and necessary preparation; standing individual-card delegation preserved'
            or payload.get('exclusions') != ['CAL', 'DAY', 'WEEK', 'pilots', 'deliberate failure experiments', 'ledger hold reset', 'fabricated billing or passing receipts']
            or payload.get('expired_price_or_launch_bindings_reused') is not False
            or payload.get('financial_ceiling_change_inferred') is not False
            or payload.get('last_explicit_total_ceiling_eur') != '400'
            or payload.get('batch_cap_eur') != '16'
            or payload.get('parent_cap_eur') != '8'
            or payload.get('normal_resource_cap_seconds') != 4200
            or payload.get('original_review_cap_seconds') != 120
            or payload.get('new_reserve_release_eur') != '0'
            or payload.get('paid_dispatch_from_this_record_alone') is not False
            or payload.get('pending_gate') != 'Explicit numerical ceiling clarification or genuine supported billing reconciliation; then new source/quote/timing bindings'):
        raise FinancialError('financial_amendment_invalid')
    return ref


def validate_o9_timing_proposal_source(ref: Source, *, budget_amendment: Source,
                                       resume_source: Source) -> tuple[datetime, datetime, datetime]:
    """Validate Root's exact bounded timing proposal, not a paid authorization."""
    if not isinstance(ref, Source) or ref.sha256 != _O9_TIMING_PROPOSAL_SHA256:
        raise FinancialError('financial_amendment_invalid')
    validate_o9_budget_amendment_source(budget_amendment)
    validate_o9_resume_source(resume_source)
    payload = ref._json_for_validation()
    expected_budget = {
        'path': '/etc/cloud-network-benchmark/unbound-evidence/unbound-case/operator-case/reviewed-evidence/unbound-case/genuine-human-budget-amendment-O9-EUR500-01.json',
        'sha256': _O9_BUDGET_AMENDMENT_SHA256,
    }
    expected_resume = {
        'path': '/etc/cloud-network-benchmark/unbound-evidence/unbound-case/operator-case/reviewed-evidence/unbound-case/genuine-human-resume-instruction-01.json',
        'sha256': _O9_RESUME_SOURCE_SHA256,
    }
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'root-derived-bounded-timing-proposal'
            or payload.get('status') != 'PROPOSAL_FOR_SOURCE_BOUND_QUALIFICATION_NOT_DISPATCH'
            or payload.get('human_budget_source') != expected_budget
            or payload.get('human_resume_source') != expected_resume
            or resume_source.sha256 != expected_resume['sha256']
            or payload.get('actual_price_validity_required') is not True
            or payload.get('source_qualification_required') is not True
            or payload.get('fresh_identity_and_readiness_immediately_before_dispatch') is not True
            or payload.get('paid_authority_from_this_proposal_alone') is not False
            or payload.get('failed_or_prior_request_deadlines_extended') is not False
            or payload.get('old_cards_or_pins_modified') is not False
            or payload.get('one_active_batch') is not True
            or payload.get('scope_expansion') is not False
            or payload.get('whole_thesis_and_cash_ceiling_eur') != '500'
            or payload.get('batch_cap_eur') != '16'
            or payload.get('parent_cap_eur') != '8'
            or payload.get('new_reserve_release_eur') != '0'
            or payload.get('normal_resource_cap_seconds') != 4200
            or payload.get('original_review_cap_seconds') != 120):
        raise FinancialError('financial_amendment_invalid')
    try:
        derived = stamp(datetime.fromisoformat(payload['derived_at_utc']))
        dispatch_start = stamp(datetime.fromisoformat(payload['dispatch_window_utc']['not_before_utc']))
        dispatch_end = stamp(datetime.fromisoformat(payload['dispatch_window_utc']['not_after_utc']))
        execution_start = stamp(datetime.fromisoformat(payload['execution_window_utc']['not_before_utc']))
        execution_end = stamp(datetime.fromisoformat(payload['execution_window_utc']['not_after_utc']))
    except (KeyError, TypeError, ValueError):
        raise FinancialError('financial_amendment_invalid') from None
    if (dispatch_start != execution_start or not dispatch_start <= derived < dispatch_start + timedelta(seconds=1)
            or dispatch_end != stamp(datetime(2026, 11, 28, 5, 45, tzinfo=timezone.utc))
            or execution_end != stamp(datetime(2026, 11, 28, 7, 0, tzinfo=timezone.utc))
            or dispatch_end >= execution_end
            or payload.get('target_price_evidence_horizon_utc') != '2026-11-28T07:00:00Z'):
        raise FinancialError('financial_amendment_invalid')
    return dispatch_start, dispatch_end, execution_end


def _validate_bounded_successor_timing_v2(
        ref: Source, *, budget_amendment: Source, resume_source: Source,
        ceiling_amendment: Source | None, retry_scope: Source | None,
        price_source: Source, now: datetime, end: datetime,
        existing_authorization: bool,
        current_total_ceiling_eur: str | None = None) -> tuple[datetime, datetime, datetime]:
    """Validate a derived period under the standing O9/O16/O4 authority."""
    if current_total_ceiling_eur not in (None, '1000'):
        raise FinancialError('financial_amendment_invalid')
    if (ceiling_amendment is None or retry_scope is None
            or not isinstance(price_source, Source)):
        raise FinancialError('financial_amendment_invalid')
    validate_o9_resume_source(resume_source)
    validate_o9_budget_amendment_source(budget_amendment)
    validate_o16_ceiling_amendment_source(ceiling_amendment,
        prior_budget_amendment=budget_amendment)
    validate_o4_retry_cap_removal_source(retry_scope)
    payload = ref._json_for_validation()
    expected_above_chair = _validate_timing_above_chair_cap(
        current_total_ceiling_eur, payload.get('caps'))
    root = ('/etc/cloud-network-benchmark/unbound-evidence/unbound-case/'
            'operator-case/reviewed-evidence')
    period_pattern = r'(O[0-9]+)-(\d{8})'
    match = re.fullmatch(period_pattern, Path(ref.path).parent.name.removeprefix('overnight-acceptance-'))
    if (match is None or not ref.path.startswith(root + '/')
            or int(match.group(1)[1:]) <= 21):
        raise FinancialError('financial_amendment_invalid')
    period, folder_date = match.groups()
    expected_standing = {
        'standing_resume_source': {'path': root + '/unbound-case/genuine-human-resume-instruction-01.json', 'sha256': _O9_RESUME_SOURCE_SHA256},
        'prior_budget_source': {'path': root + '/unbound-case/genuine-human-budget-amendment-O9-EUR500-01.json', 'sha256': _O9_BUDGET_AMENDMENT_SHA256},
        'ceiling_amendment_source': {'path': root + '/unbound-case/genuine-human-budget-amendment-O16-EUR700-01.json', 'sha256': _O16_CEILING_AMENDMENT_SHA256},
        'retry_scope_source': {'path': root + '/unbound-case/genuine-human-retry-cap-removal-01.json', 'sha256': _O4_RETRY_CAP_REMOVAL_SHA256},
    }
    old_timing_refs = [
        {'classification': 'historical_only_not_revived_or_current_launch_authority',
         'path': root + '/unbound-case/derived-bounded-timing-proposal-O9-01.json',
         'sha256': _O9_TIMING_PROPOSAL_SHA256},
        {'classification': 'historical_only_not_revived_or_current_launch_authority',
         'path': _O21_TIMING_PROPOSAL_PATH, 'sha256': _O21_TIMING_PROPOSAL_SHA256},
    ]
    caps = {
        'above_chair_personal_exposure_eur': expected_above_chair,
        'absence_confirmation_seconds': 60,
        'chair_allowance_eur': '300',
        'cumulative_personal_cash_eur': current_total_ceiling_eur or '700',
        'new_reserve_release_eur': '0', 'reimbursement_above_chair_assumed': False,
        'resource_seconds': 4200, 'review_seconds': 120, 'routine_cleanup_seconds': 600,
        'run_eur': '8', 'stage_eur': '16',
        'whole_thesis_eur': current_total_ceiling_eur or '700'}
    scope = {
        'CAL': False, 'DAY': False, 'WEEK': False,
        'allowed_config_ids': ['exp-903-acceptance', 'exp-003-acceptance'],
        'deliberate_failure_experiments': False, 'one_active_batch_at_a_time': True,
        'parents': 2, 'pilots': False,
        'predecessor_terminal_physically_absent_and_liability_reconciled_required': True,
        'provider_children': 6, 'providers': ['aws', 'azure', 'gcp'],
        'same_case_successors_within_this_period_only': True, 'same_fixed_S1_S3_only': True,
        'same_fixed_hardware_quantities_placement_protocol_and_measurement_path': True}
    contract_limits = {
        'above_chair_personal_exposure_eur': expected_above_chair,
        'absence_confirmation_seconds': 60,
        'batch_eur': '16', 'chair_allowance_eur': '300', 'new_reserve_release_eur': '0',
        'parent_eur': '8', 'resource_seconds': 4200, 'review_seconds': 120,
        'routine_cleanup_seconds': 600,
        'total_and_cumulative_cash_eur': current_total_ceiling_eur or '700'}
    contract_scope = {
        'CAL': False, 'DAY': False, 'WEEK': False, 'deliberate_failure_experiments': False,
        'one_active_batch_at_a_time': True, 'parents': 2, 'pilots': False,
        'predecessor_terminal_physically_absent_and_liability_reconciled_required': True,
        'provider_children': 6, 'same_fixed_S1_S3_only': True}
    try:
        dispatch = payload['dispatch_window_utc']
        execution = payload['execution_window_utc']
        derived = stamp(datetime.fromisoformat(payload['derived_at_utc'].replace('Z', '+00:00')))
        dispatch_start = stamp(datetime.fromisoformat(dispatch['not_before_utc'].replace('Z', '+00:00')))
        dispatch_end = stamp(datetime.fromisoformat(dispatch['not_after_utc'].replace('Z', '+00:00')))
        execution_start = stamp(datetime.fromisoformat(execution['not_before_utc'].replace('Z', '+00:00')))
        execution_end = stamp(datetime.fromisoformat(execution['not_after_utc'].replace('Z', '+00:00')))
        preparation_ref = Source.model_validate(payload['preparation_contract'])
        preparation = preparation_ref._json_for_validation()
        quote_ref = Source.model_validate(payload['fresh_price_readback'])
        quote = quote_ref._json_for_validation()
        closeout_ref = Source.model_validate(payload['predecessor_closeout'])
        closeout_ref.read()
        anchor = payload['closed_ledger_anchor']
        if not isinstance(anchor, dict) or set(anchor) != {'path', 'revision', 'sha256'}:
            raise ValueError('invalid closed ledger anchor')
        anchor_ref = Source(path=anchor['path'], sha256=anchor['sha256'])
        closed_ledger_revision, cleanup_open_empty, cleanup_blocked_empty = (
            _closed_ledger_anchor_summary_for_source(anchor_ref))
        unlaunched_ref = Source.model_validate(payload['unlaunched_preparation_closeout'])
        unlaunched_payload = unlaunched_ref._json_for_validation()
        superseded_data = preparation['supersedes_unused_preparation_proposal']
        superseded_ref = Source.model_validate({
            'path': superseded_data['path'], 'sha256': superseded_data['sha256']})
        superseded_payload = superseded_ref._json_for_validation()
        quote_completed = stamp(datetime.fromisoformat(quote['completed_at_utc'].replace('Z', '+00:00')))
        quote_horizon = stamp(datetime.fromisoformat(quote['review_valid_through_utc'].replace('Z', '+00:00')))
        price_horizon = stamp(datetime.fromisoformat(payload['price_review_horizon_utc'].replace('Z', '+00:00')))
        contract_dispatch = preparation['proposed_new_dispatch_window_utc']
        contract_execution = preparation['proposed_new_execution_window_utc']
        contract_dispatch_start = stamp(datetime.fromisoformat(contract_dispatch['not_before_utc'].replace('Z', '+00:00')))
        contract_dispatch_end = stamp(datetime.fromisoformat(contract_dispatch['not_after_utc'].replace('Z', '+00:00')))
        contract_execution_end = stamp(datetime.fromisoformat(contract_execution['not_after_utc'].replace('Z', '+00:00')))
    except (KeyError, TypeError, ValueError, AttributeError, FinancialError):
        raise FinancialError('financial_amendment_invalid') from None
    preparation_name = f'timing-renewal-readonly-preparation-contract-{period}-'
    quote_name = 'fresh-price-'
    if (not isinstance(preparation.get('current_closed_ledger_anchor'), dict)
            or not isinstance(preparation.get('standing_human_sources'), dict)
            or Path(preparation_ref.path).parent != Path(ref.path).parent
            or not Path(preparation_ref.path).name.startswith(preparation_name)
            or not Path(preparation_ref.path).name.endswith('.json')
            or Path(quote_ref.path).parent != Path(ref.path).parent
            or not Path(quote_ref.path).name.startswith(quote_name)
            or preparation.get('schema_version') != 1
            or preparation.get('kind') != f'{period}-readonly-successor-period-preparation-contract'
            or preparation.get('final_source_pending') is not True
            or preparation.get('fresh_official_price_readback_pending') is not True
            or preparation.get('fresh_price_readback_pending') is not True
            or preparation.get('dispatch_authority') is not False
            or preparation.get('not_a_new_human_message') is not True
            or preparation.get('all_prior_cards_requests_resources_and_deadlines_immutable') is not True
            or preparation.get('ledger_mutations') != 0 or preparation.get('provider_mutations') != 0
            or preparation.get('limits') != contract_limits
            or preparation.get('scope') != contract_scope
            or preparation.get('closed_ledger') != anchor
            or preparation.get('predecessor_closeout') != payload.get('predecessor_closeout')
            or preparation.get('unlaunched_predecessor_preparation') != payload.get('unlaunched_preparation_closeout')
            or preparation.get('current_closed_ledger_anchor', {}).get('revision') != anchor.get('revision')
            or preparation.get('current_closed_ledger_anchor', {}).get('sha256') != anchor.get('sha256')
            or preparation.get('current_closed_ledger_anchor', {}).get('path') != '/etc/cloud-network-benchmark/unbound-evidence/campaign-state/budget-ledger.json'
            or contract_dispatch != dispatch or contract_execution != execution
            or preparation.get('new_price_review_horizon_utc') != payload.get('price_review_horizon_utc')
            or preparation.get('standing_human_sources', {}).get('resume') != expected_standing['standing_resume_source']
            or preparation.get('standing_human_sources', {}).get('ceiling700') != expected_standing['ceiling_amendment_source']
            or preparation.get('standing_human_sources', {}).get('retry_scope') != expected_standing['retry_scope_source']
            or preparation['standing_human_sources'].get('prior_timing_history_only')
                != {'path': old_timing_refs[0]['path'], 'sha256': old_timing_refs[0]['sha256']}):
        raise FinancialError('financial_amendment_invalid')
    history_refs = payload.get('prior_timing_sources_history_only')
    if (not isinstance(history_refs, list) or len(history_refs) < len(old_timing_refs)
            or history_refs[:len(old_timing_refs)] != old_timing_refs):
        raise FinancialError('financial_amendment_invalid')
    seen_history = set()
    for history_index, history_ref_data in enumerate(history_refs):
        try:
            if (not isinstance(history_ref_data, dict)
                    or history_ref_data.get('classification') != 'historical_only_not_revived_or_current_launch_authority'):
                raise ValueError('invalid historical timing reference')
            history_ref = Source.model_validate({'path': history_ref_data['path'],
                'sha256': history_ref_data['sha256']})
            if (history_ref.path, history_ref.sha256) in seen_history:
                raise ValueError('duplicate historical timing reference')
            seen_history.add((history_ref.path, history_ref.sha256))
            history_payload = history_ref._json_for_validation()
            if history_index == 0:
                if history_ref.sha256 != _O9_TIMING_PROPOSAL_SHA256:
                    raise ValueError('historical O9 timing source mismatch')
                validate_o9_timing_proposal_source(history_ref,
                    budget_amendment=budget_amendment, resume_source=resume_source)
            elif history_index == 1:
                if (history_ref.sha256 != _O21_TIMING_PROPOSAL_SHA256
                        or history_ref.path != _O21_TIMING_PROPOSAL_PATH):
                    raise ValueError('historical O21 timing source mismatch')
            else:
                if (history_payload.get('kind') != 'derived-bounded-successor-timing-proposal-v2'
                        or history_payload.get('dispatch_authority') is not False
                        or history_payload.get('not_a_new_human_message') is not True
                        or not history_ref.path.startswith(root + '/overnight-acceptance-')):
                    raise ValueError('invalid historical successor timing source')
            if ((history_index > 0 and history_payload.get('dispatch_authority') is not False)
                    or (history_index > 0 and history_payload.get('not_a_new_human_message') is not True)
                    or not isinstance(history_payload.get('dispatch_window_utc'), dict)
                    or not isinstance(history_payload.get('execution_window_utc'), dict)):
                raise ValueError('historical timing source is not nonauthorizing')
        except (KeyError, TypeError, ValueError, AttributeError, FinancialError):
            raise FinancialError('financial_amendment_invalid') from None
    if (superseded_payload.get('kind') != f'{period}-readonly-successor-period-preparation-contract'
            or superseded_payload.get('dispatch_authority') is not False
            or superseded_payload.get('final_source_pending') is not True
            or not isinstance(unlaunched_payload, dict)
            or unlaunched_payload.get('dispatch_authority') is True
            or unlaunched_payload.get('resources_created') is True
            or unlaunched_payload.get('funding_applied') is True):
        raise FinancialError('financial_amendment_invalid')
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'derived-bounded-successor-timing-proposal-v2'
            or payload.get('proposal_id') != f'{period}-{folder_date}-{execution_end:%Y%m%d}'
            or re.fullmatch(rf'derived-successor-timing-proposal-{period}-[0-9]+\.json',
                            Path(ref.path).name) is None
            or payload.get('not_a_new_human_message') is not True
            or payload.get('dispatch_authority') is not False
            or payload.get('authority_basis') != (
                'Existing explicit same-S1-S3 loop and individual-card delegation; '
                'requires exact paid card/source/quote/financial/identity/readiness gates before any dispatch')
            or payload.get('all_prior_cards_requests_resources_and_deadlines_immutable') is not True
            or payload.get('expired_prior_price_auth_readiness_and_launch_bindings_not_reused_as_current') is not True
            or payload.get('fresh_authentication_and_readiness_required_immediately_before_each_dispatch') is not True
            or payload.get('ledger_mutated') is not False
            or payload.get('funding_applied') is not False or payload.get('resources_created') is not False
            or payload.get('provider_mutations') is not None
            or payload.get('ledger_mutations') is not None
            or any(payload.get(k) != value for k, value in expected_standing.items())
            or payload.get('caps') != caps or payload.get('scope') != scope
            or payload.get('preparation_contract') != preparation_ref.model_dump()
            or payload.get('fresh_price_readback') != quote_ref.model_dump()
            or payload.get('predecessor_closeout') != preparation.get('predecessor_closeout')
            or payload.get('unlaunched_preparation_closeout') != preparation.get('unlaunched_predecessor_preparation')
            or payload.get('closed_ledger_anchor') != preparation.get('closed_ledger')
            or payload.get('price_checked_on') != quote_completed.date().isoformat()
            or not re.fullmatch(
                r'[0-9a-f]{7,40} comparison/readback source only; final candidate separately proves '
                r'cost-normalizer/SKU equivalence and source qualification',
                payload.get('price_source_revision_classification', ''))
            or payload.get('price_review_horizon_utc') != quote.get('review_valid_through_utc')
            or (dispatch_start, dispatch_end, execution_start, execution_end)
                != (contract_dispatch_start, contract_dispatch_end,
                    stamp(datetime.fromisoformat(contract_execution['not_before_utc'].replace('Z', '+00:00'))),
                    contract_execution_end)
            or dispatch_start != execution_start or dispatch_start.strftime('%Y%m%d') != folder_date
            or dispatch_start > dispatch_end
            or dispatch_end >= execution_end or derived < quote_completed
            or derived > now or derived > dispatch_end or quote_completed > quote_horizon
            or quote_horizon > quote_completed + timedelta(hours=24)
            or execution_end > quote_horizon or execution_end > quote_completed + timedelta(hours=24)
            or quote.get('kind') != 'fresh-official-overnight-s1-s3-price-readback-v1'
            or quote.get('status') != 'UNCHANGED' or quote.get('errors') != []
            or quote.get('provider_resource_mutations') != 0
            or quote.get('ledger_writes') != 0 or quote.get('storage_operations') != 0
            or quote.get('spending_or_dispatch_authority') is not False
            or quote.get('quantities_and_financial_ceilings_changed') is not False
            or payload.get('new_reserve_release_authorized') is not False
            or payload.get('proposed_period_only_not_a_passing_run_or_standalone_launch_approval') is not True
            or payload.get('shared_ledger_and_all_retained_commitments_rechecked_for_each_case') is not True
            or payload.get('typed_card_and_both_parent_timing_quote_source_binding_required') is not True
            or closed_ledger_revision != anchor.get('revision')
            or not cleanup_open_empty or not cleanup_blocked_empty):
        raise FinancialError('financial_amendment_invalid')
    if (price_source.path, price_source.sha256) != (quote_ref.path, quote_ref.sha256):
        normalized = price_source._json_for_validation()
        if (normalized.get('source_sha256') != quote_ref.sha256
                or normalized.get('prices_checked_on') != quote_completed.date().isoformat()):
            raise FinancialError('financial_price_mismatch')
    if isinstance(price_source, CheckedSource):
        if (stamp(price_source.valid_until) < execution_end
                or stamp(price_source.checked_at).date() != quote_completed.date()):
            raise FinancialError('financial_quote_stale')
        if not existing_authorization:
            price_source.check(now, execution_end, freshness_at=now)
    now, end = stamp(now), stamp(end)
    if ((not existing_authorization and not dispatch_start <= now <= dispatch_end)
            or (not existing_authorization and now > execution_end) or end > execution_end):
        raise FinancialError('financial_authorization_expired')
    return dispatch_start, dispatch_end, execution_end


def _validate_timing_above_chair_cap(
        current_total_ceiling_eur: str | None, caps: Any) -> str:
    """Keep personal exposure equal to the total ceiling less the EUR 300 chair cap."""
    if current_total_ceiling_eur not in (None, '1000') or not isinstance(caps, Mapping):
        raise FinancialError('financial_amendment_invalid')
    expected = '700' if current_total_ceiling_eur == '1000' else '400'
    if caps.get('above_chair_personal_exposure_eur') != expected:
        raise FinancialError('financial_amendment_invalid')
    return expected


def validate_continuation_timing_proposal_source(
        ref: Source, *, budget_amendment: Source, resume_source: Source,
        ceiling_amendment: Source | None, retry_scope: Source | None,
        price_source: Source, now: datetime, end: datetime,
        existing_authorization: bool = False) -> tuple[datetime, datetime, datetime]:
    """Dispatch to the immutable O9 timing rule or the exact quote-bound O21 rule.

    O9 history remains byte-for-byte governed by its original validator. O21 is
    deliberately unavailable until its exact source hash and path are pinned.
    """
    if not isinstance(ref, Source):
        raise FinancialError('financial_amendment_invalid')
    if ref.sha256 == _O9_TIMING_PROPOSAL_SHA256:
        return validate_o9_timing_proposal_source(ref,
            budget_amendment=budget_amendment, resume_source=resume_source)
    if (ref.path == _O21_TIMING_PROPOSAL_PATH
            and ref.sha256 != _O21_TIMING_PROPOSAL_SHA256):
        raise FinancialError('financial_amendment_invalid')
    if ref.sha256 != _O21_TIMING_PROPOSAL_SHA256:
        try:
            payload = ref._json_for_validation()
        except FinancialError:
            return _validate_bounded_successor_timing_v2(ref,
                budget_amendment=budget_amendment, resume_source=resume_source,
                ceiling_amendment=ceiling_amendment, retry_scope=retry_scope,
                price_source=price_source, now=now, end=end,
                existing_authorization=existing_authorization)
        if (ref.sha256 == _CURRENT_LEDGER_NEXT_TIMING_PROPOSAL_SHA256
                or 'current_ledger_instruction_source' in payload
                or 'current_total_ceiling_amendment_source' in payload):
            return _validate_current_ledger_next_timing_proposal(
                ref, payload=payload, budget_amendment=budget_amendment,
                resume_source=resume_source, ceiling_amendment=ceiling_amendment,
                retry_scope=retry_scope, price_source=price_source, now=now,
                end=end, existing_authorization=existing_authorization)
        return _validate_bounded_successor_timing_v2(ref,
            budget_amendment=budget_amendment, resume_source=resume_source,
            ceiling_amendment=ceiling_amendment, retry_scope=retry_scope,
            price_source=price_source, now=now, end=end,
            existing_authorization=existing_authorization)
    if _O21_TIMING_UNBOUND or ref.path != _O21_TIMING_PROPOSAL_PATH:
        raise FinancialError('financial_amendment_invalid')
    if (ceiling_amendment is None or retry_scope is None
            or not isinstance(price_source, Source)):
        raise FinancialError('financial_amendment_invalid')
    validate_o9_resume_source(resume_source)
    validate_o9_budget_amendment_source(budget_amendment)
    validate_o16_ceiling_amendment_source(ceiling_amendment,
        prior_budget_amendment=budget_amendment)
    validate_o4_retry_cap_removal_source(retry_scope)
    payload = ref._json_for_validation()
    source_root = ('/etc/cloud-network-benchmark/unbound-evidence/unbound-case/'
                   'operator-case/reviewed-evidence')
    expected_standing_sources = {
        'standing_resume_source': {'path': source_root + '/unbound-case/genuine-human-resume-instruction-01.json',
                   'sha256': _O9_RESUME_SOURCE_SHA256},
        'prior_budget_source': {'path': source_root + '/unbound-case/genuine-human-budget-amendment-O9-EUR500-01.json',
                         'sha256': _O9_BUDGET_AMENDMENT_SHA256},
        'ceiling_amendment_source': {'path': source_root + '/unbound-case/genuine-human-budget-amendment-O16-EUR700-01.json',
                       'sha256': _O16_CEILING_AMENDMENT_SHA256},
        'retry_scope_source': {'path': source_root + '/unbound-case/genuine-human-retry-cap-removal-01.json',
                        'sha256': _O4_RETRY_CAP_REMOVAL_SHA256},
    }
    expected_old_timing = {
        'classification': 'historical_only_not_revived_or_current_launch_authority',
        'path': source_root + '/unbound-case/derived-bounded-timing-proposal-O9-01.json',
        'sha256': _O9_TIMING_PROPOSAL_SHA256}
    preparation_path = ('/etc/cloud-network-benchmark/unbound-evidence/unbound-case/'
        'operator-case/reviewed-evidence/unbound-case/'
        'timing-renewal-readonly-preparation-contract-O21-01.json')
    expected_caps = {
        'above_chair_personal_exposure_eur': '400',
        'absence_confirmation_seconds': 60, 'chair_allowance_eur': '300',
        'cumulative_personal_cash_eur': '700',
        'new_reserve_release_eur': '0', 'reimbursement_above_chair_assumed': False,
        'resource_seconds': 4200, 'review_seconds': 120,
        'routine_cleanup_seconds': 600, 'run_eur': '8', 'stage_eur': '16',
        'whole_thesis_eur': '700'}
    expected_scope = {
        'CAL': False, 'DAY': False, 'WEEK': False,
        'allowed_config_ids': ['exp-903-acceptance', 'exp-003-acceptance'],
        'deliberate_failure_experiments': False, 'one_active_batch_at_a_time': True,
        'parents': 2, 'pilots': False,
        'predecessor_terminal_physically_absent_and_liability_reconciled_required': True,
        'provider_children': 6, 'providers': ['aws', 'azure', 'gcp'],
        'same_case_successors_within_this_period_only': True,
        'same_fixed_S1_S3_only': True,
        'same_fixed_hardware_quantities_placement_protocol_and_measurement_path': True}
    try:
        dispatch = payload['dispatch_window_utc']
        execution = payload['execution_window_utc']
        derived = stamp(datetime.fromisoformat(payload['derived_at_utc'].replace('Z', '+00:00')))
        dispatch_start = stamp(datetime.fromisoformat(dispatch['not_before_utc'].replace('Z', '+00:00')))
        dispatch_end = stamp(datetime.fromisoformat(dispatch['not_after_utc'].replace('Z', '+00:00')))
        execution_start = stamp(datetime.fromisoformat(execution['not_before_utc'].replace('Z', '+00:00')))
        execution_end = stamp(datetime.fromisoformat(execution['not_after_utc'].replace('Z', '+00:00')))
        preparation = payload['preparation_contract']
        fresh_price = payload['fresh_price_readback']
        fresh_price_source = Source.model_validate(fresh_price)
        quote = fresh_price_source._json_for_validation()
        quote_completed = stamp(datetime.fromisoformat(quote['completed_at_utc'].replace('Z', '+00:00')))
        quote_horizon = stamp(datetime.fromisoformat(quote['review_valid_through_utc'].replace('Z', '+00:00')))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise FinancialError('financial_amendment_invalid') from None
    try:
        preparation_source = Source.model_validate(preparation)
        preparation_source.read()
    except (FinancialError, TypeError, ValueError):
        raise FinancialError('financial_amendment_invalid') from None
    price_binding = {'path': fresh_price_source.path, 'sha256': fresh_price_source.sha256}
    expected_dispatch = (stamp(datetime(2026, 11, 28, 5, 45, tzinfo=timezone.utc)),
                         stamp(datetime(2026, 11, 28, 7, 45, tzinfo=timezone.utc)))
    expected_execution = (expected_dispatch[0], stamp(datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc)))
    now, end = stamp(now), stamp(end)
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'derived-bounded-successor-timing-proposal-v1'
            or payload.get('proposal_id') != 'O21-20261128-0900'
            or payload.get('not_a_new_human_message') is not True
            or payload.get('dispatch_authority') is not False
            or payload.get('all_prior_cards_requests_resources_and_deadlines_immutable') is not True
            or payload.get('expired_prior_price_auth_readiness_and_launch_bindings_not_reused_as_current') is not True
            or payload.get('fresh_authentication_and_readiness_required_immediately_before_each_dispatch') is not True
            or payload.get('ledger_mutated') is not False
            or payload.get('funding_applied') is not False
            or payload.get('resources_created') is not False
            or payload.get('standing_resume_source') != expected_standing_sources['standing_resume_source']
            or payload.get('prior_budget_source') != expected_standing_sources['prior_budget_source']
            or payload.get('ceiling_amendment_source') != expected_standing_sources['ceiling_amendment_source']
            or payload.get('retry_scope_source') != expected_standing_sources['retry_scope_source']
            or payload.get('prior_timing_source') != expected_old_timing
            or preparation != {'path': preparation_path,
                               'sha256': _O21_PREPARATION_CONTRACT_SHA256}
            or price_binding != {'path': _O21_FRESH_PRICE_PATH,
                                 'sha256': _O21_FRESH_PRICE_SHA256}
            or fresh_price != price_binding
            or payload.get('price_checked_on') != '2026-11-28'
            or payload.get('caps') != expected_caps
            or payload.get('scope') != expected_scope
            or payload.get('price_review_horizon_utc') != '2026-11-28T09:00:00Z'
            or (dispatch_start, dispatch_end) != expected_dispatch
            or (execution_start, execution_end) != expected_execution
            or dispatch_start != execution_start or dispatch_end >= execution_end
            or not dispatch_start <= derived <= dispatch_end or derived > now
            or quote_completed > derived or quote_horizon != execution_end
            or quote.get('kind') != 'fresh-official-overnight-s1-s3-price-readback-v1'
            or quote.get('status') != 'UNCHANGED' or quote.get('errors') != []
            or quote.get('provider_resource_mutations') != 0
            or quote.get('ledger_writes') != 0 or quote.get('storage_operations') != 0
            or quote.get('spending_or_dispatch_authority') is not False
            or quote.get('quantities_and_financial_ceilings_changed') is not False
            or payload.get('new_reserve_release_authorized') is not False
            or payload.get('proposed_period_only_not_a_passing_run_or_standalone_launch_approval') is not True
            or payload.get('shared_ledger_and_all_retained_commitments_rechecked_for_each_case') is not True
            or payload.get('typed_card_and_both_parent_timing_quote_source_binding_required') is not True
            or payload.get('predecessor_closeout') != {
                'path': source_root + '/unbound-case/O20-CLEANUP-CLOSED-01.json',
                'sha256': '19a4971bd541775771bb8a0d37a10a206158ddcaa1b5664800f8874c5c6ddd9c'}
            or payload.get('closed_ledger_anchor') != {
                'path': source_root + '/unbound-case/budget-ledger-O20-closed-870.snapshot.json',
                'revision': 870,
                'sha256': 'fb269e946fb063e86a97e666c41ce0bea4a62937f0e2fb339ecf8236104dd363'}):
        raise FinancialError('financial_amendment_invalid')
    if not isinstance(price_source, Source):
        raise FinancialError('financial_price_mismatch')
    if (price_source.path, price_source.sha256) != (fresh_price_source.path, fresh_price_source.sha256):
        # Paid cards bind the normalized cost input, whose declared source hash
        # must still point to the exact quote receipt bound by this timing Source.
        try:
            normalized_price = price_source._json_for_validation()
        except (FinancialError, TypeError, ValueError):
            raise FinancialError('financial_price_mismatch') from None
        if (normalized_price.get('source_sha256') != fresh_price_source.sha256
                or normalized_price.get('prices_checked_on') != quote_completed.date().isoformat()):
            raise FinancialError('financial_price_mismatch')
    if isinstance(price_source, CheckedSource):
        if (price_source.valid_until.astimezone(timezone.utc) < execution_end
                or price_source.checked_at.astimezone(timezone.utc).date()
                   != quote_completed.date()):
            raise FinancialError('financial_quote_stale')
        if not existing_authorization:
            price_source.check(now, execution_end, freshness_at=now)
    if (not existing_authorization and not dispatch_start <= now <= dispatch_end
            or (not existing_authorization and now > execution_end)
            or end > execution_end):
        raise FinancialError('financial_authorization_expired')
    return dispatch_start, dispatch_end, execution_end


def _validate_current_ledger_next_timing_proposal(
        ref: Source, *, payload: Mapping[str, Any], budget_amendment: Source,
        resume_source: Source, ceiling_amendment: Source | None,
        retry_scope: Source | None, price_source: Source, now: datetime,
        end: datetime, existing_authorization: bool) -> tuple[datetime, datetime, datetime]:
    """Bind one new derived period to the current instruction and O32 ceiling."""
    if (_CURRENT_LEDGER_NEXT_TIMING_PROPOSAL_SHA256 is None
            or _CURRENT_LEDGER_NEXT_TIMING_PROPOSAL_PATH is None
            or ref.sha256 != _CURRENT_LEDGER_NEXT_TIMING_PROPOSAL_SHA256
            or ref.path != _CURRENT_LEDGER_NEXT_TIMING_PROPOSAL_PATH
            or ceiling_amendment is None):
        raise FinancialError('financial_amendment_invalid')
    try:
        instruction_ref = Source.model_validate(payload.get('current_ledger_instruction_source'))
        total_ceiling_ref = Source.model_validate(payload.get('current_total_ceiling_amendment_source'))
        instruction = instruction_ref._json_for_validation()
    except (FinancialError, TypeError, ValueError):
        raise FinancialError('financial_amendment_invalid') from None
    message = instruction.get('source_message')
    if (instruction_ref.sha256 != _CURRENT_LEDGER_NEXT_INSTRUCTION_SHA256
            or instruction_ref.path != _CURRENT_LEDGER_NEXT_INSTRUCTION_PATH
            or instruction.get('kind') != 'genuine-human-current-ledger-correction-and-next-S1-S3'
            or not isinstance(message, Mapping) or message.get('role') != 'user'
            or message.get('raw_line_sha256') != _CURRENT_LEDGER_NEXT_RAW_LINE_SHA256
            or total_ceiling_ref.sha256 != _O32_TOTAL_CEILING_AMENDMENT_SHA256
            or total_ceiling_ref.path != _O32_TOTAL_CEILING_AMENDMENT_PATH
            or payload.get('current_total_ceiling_eur') != '1000'
            or payload.get('current_batch_cap_eur') != '16'
            or payload.get('current_parent_cap_eur') != '8'
            or payload.get('current_new_reserve_release_eur') != '0'):
        raise FinancialError('financial_amendment_invalid')
    validate_o32_total_ceiling_amendment_source(total_ceiling_ref,
        prior_budget_amendment=budget_amendment,
        prior_ceiling_amendment=ceiling_amendment)
    return _validate_bounded_successor_timing_v2(ref,
        budget_amendment=budget_amendment, resume_source=resume_source,
        ceiling_amendment=ceiling_amendment, retry_scope=retry_scope,
        price_source=price_source, now=now, end=end,
        existing_authorization=existing_authorization,
        current_total_ceiling_eur='1000')


def _validate_o3_epoch_allocation(total_including_candidate: Decimal,
                                  candidate_allocation: Decimal,
                                  exposure_amendment: Source | None) -> None:
    """Keep the EUR48 legacy epoch unless the exact O4 source removes that limit."""
    if candidate_allocation != Decimal('16'):
        raise FinancialError('financial_continuation_exposure_exceeded')
    if exposure_amendment is None:
        if total_including_candidate > Decimal('48'):
            raise FinancialError('financial_continuation_exposure_exceeded')
        return
    validate_o4_retry_cap_removal_source(exposure_amendment)


def validate_o3_legacy_usd_guard_source(ref: Source) -> Source:
    """Validate the approved code-level guard correction; it grants no new reserve."""
    if not isinstance(ref, Source) or ref.sha256 != _O3_LEGACY_USD_GUARD_CORRECTION_SHA256:
        raise FinancialError('financial_amendment_invalid')
    payload = ref.json()
    expected_message = {
        'raw_message': ('Approve the source-bound legacy USD guard correction for the already-approved '
            'EUR400 S1+S3 continuation, with no new reserve release or scope increase. Please continue '
            'until the real run is fully verified. Dont ask me for a card approval anymore. I authorize '
            'you to run the loop and the experiments until you get the S1/S3 done and verified. Dont ask me'),
        'raw_message_sha256': 'ad11fb0754ba0daa5b713938428972d6a63f19f0e43132b14858a96016deab7b',
        'thread_id': 'c9aaaf7d-17b4-441a-b29a-7b3c954b77b3',
        'verification': 'Direct human user message in this execution chat; no inferred message UUID',
    }
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'genuine-human-legacy-usd-guard-correction'
            or payload.get('evidence_id') != 'direct-current-execution-chat-user-legacy-usd-guard-approval'
            or payload.get('approved_by') != 'Katya'
            or payload.get('correction_approved') is not True
            or payload.get('ceiling_amendment_sha256') != _O2_AMENDMENT_SHA256
            or payload.get('continuation_source_sha256') != _O3_CONTINUATION_SHA256
            or payload.get('dispatch_performed') is not False
            or payload.get('funding_applied') is not False
            or payload.get('ledger_mutated') is not False
            or payload.get('no_routine_card_approval_required_within_existing_authority') is not True
            or payload.get('limits_unchanged') != _O3_LEGACY_USD_GUARD_LIMITS
            or payload.get('reviewed_correction_card') != {
                'path': 'tracking/approvals/PRE_DAY_LEGACY_USD_GUARD_FIX_APPROVAL.md',
                'sha256': _O3_LEGACY_USD_GUARD_CARD_SHA256}
            or payload.get('source_message') != expected_message):
        raise FinancialError('financial_amendment_invalid')
    return ref


def _validate_o2_amendment(card: FinancialAuthorization, *, now: datetime,
                           end: datetime, existing_authorization: bool = False) -> Source:
    ref = card.financial_policy_amendment
    if ref is None:
        raise FinancialError('financial_ceiling_exceeded')
    if ref.sha256 != _O2_AMENDMENT_SHA256:
        raise FinancialError('financial_amendment_invalid')
    payload = ref.json()
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'genuine-human-o2-budget-amendment'
            or payload.get('evidence_id') != _O2_EVIDENCE_ID
            or payload.get('approved_by') != 'Katya'
            or payload.get('approved_pending_card') != {
                'path': 'tracking/approvals/PRE_DAY_APPROVAL_CARD_O2_FINANCIAL_UNBLOCK.md',
                'sha256': _O2_PENDING_CARD_SHA256}
            or payload.get('limits') != _O2_LIMITS
            or payload.get('scope') != _O2_SCOPE
            or payload.get('supersedes_policy_source') != {
                'path': '/etc/cloud-network-benchmark/unbound-evidence/unbound-case/operator-case/reviewed-evidence/unbound-case/genuine-human-budget-amendment-O2-01.json',
                'sha256': _O2_SUPERSEDED_AMENDMENT_SHA256}
            or payload.get('change') != {
                'increase_from_interim_302_eur': '98',
                'increase_from_original_chair_300_eur': '100',
                'new_attempts_authorized_by_this_update': 0,
                'new_reserve_release_authorized_eur': '0',
                'new_whole_thesis_and_cash_ceiling_eur': '400',
                'not_an_instruction_to_launch': True,
                'prior_whole_thesis_and_cash_ceiling_eur': '302'}
            or payload.get('source_message') != {
                'raw_message_sha256': 'b111f2c0c080aeda30a021833f4802916ddd20c4a2245e5c86562ded06050813',
                'thread_id': '01a20d07-cdde-7dd0-bbc2-314c1c37dc1f',
                'turn_id': '01a21754-0e00-72c3-b96e-878d1119e8a8',
                'verification': 'Direct human userMessage read with Codex read_thread, not another agent assertion'}
            or payload.get('dispatch_authorized_now') is not False
            or payload.get('financial_authorization_materialized') is not False
            or payload.get('funding_applied') is not False
            or payload.get('ledger_mutated') is not False
            or payload.get('reserve_applied') is not False
            or payload.get('user_reported_billing', {}).get('status')
                != 'user_observation_not_final_invoice_or_VM_absence_proof'):
        raise FinancialError('financial_amendment_invalid')
    first_observed = stamp(datetime.fromisoformat(payload['first_observed_at_utc'].replace('Z', '+00:00')))
    now, end = stamp(now), stamp(end)
    continuation = None
    if card.continuation_authorization is not None:
        continuation = _validate_o3_continuation(card, now=now, end=end,
                                                existing_authorization=existing_authorization)
    elif (card.continuation_exposure_amendment is not None
            or card.continuation_resume_source is not None
            or card.continuation_budget_amendment is not None
            or card.continuation_timing_proposal is not None
            or card.continuation_ceiling_amendment is not None
            or card.continuation_total_ceiling_amendment is not None
            or card.continuation_working_allocation_amendment is not None):
        raise FinancialError('financial_amendment_invalid')
    o9_fields = (card.continuation_resume_source, card.continuation_budget_amendment,
                 card.continuation_timing_proposal)
    o9_enabled = any(value is not None for value in o9_fields)
    if o9_enabled and (continuation is None or any(value is None for value in o9_fields)):
        raise FinancialError('financial_amendment_invalid')
    if o9_enabled:
        budget_ref = card.continuation_budget_amendment
        timing_ref = card.continuation_timing_proposal
        resume_ref = card.continuation_resume_source
        if budget_ref is None or timing_ref is None or resume_ref is None:
            raise FinancialError('financial_amendment_invalid')
        validate_o9_budget_amendment_source(budget_ref)
        dispatch_start, dispatch_end, execution_end = validate_continuation_timing_proposal_source(
            timing_ref, budget_amendment=budget_ref, resume_source=resume_ref,
            ceiling_amendment=card.continuation_ceiling_amendment,
            retry_scope=card.continuation_exposure_amendment,
            price_source=card.price, now=now, end=end,
            existing_authorization=existing_authorization)
        try:
            budget_payload = budget_ref.json()
            budget_recorded_at = stamp(datetime.fromisoformat(budget_payload['recorded_at_utc']))
        except (KeyError, TypeError, ValueError):
            raise FinancialError('financial_amendment_invalid') from None
        if (first_observed != stamp(datetime.fromisoformat(_O2_FIRST_OBSERVED.replace('Z', '+00:00')))
                or first_observed > now or stamp(card.approved_at) < budget_recorded_at
                or stamp(card.valid_from) < dispatch_start
                or (not existing_authorization and not dispatch_start <= now <= dispatch_end)
                or now > execution_end or end > execution_end
                or stamp(card.valid_until) > execution_end):
            raise FinancialError('financial_authorization_expired')
    elif (first_observed != stamp(datetime.fromisoformat(_O2_FIRST_OBSERVED.replace('Z', '+00:00')))
            or first_observed > now
            or (not existing_authorization and now > _O2_LATEST_DISPATCH)
            or now > _O2_POLICY_END or end > _O2_POLICY_END
            or stamp(card.valid_until) > _O2_POLICY_END):
        raise FinancialError('financial_authorization_expired')
    o16_enabled = card.continuation_ceiling_amendment is not None
    o32_enabled = card.continuation_total_ceiling_amendment is not None
    working_allocation_enabled = card.continuation_working_allocation_amendment is not None
    if o32_enabled:
        if not o16_enabled or card.continuation_budget_amendment is None:
            raise FinancialError('financial_amendment_invalid')
        validate_o32_total_ceiling_amendment_source(
            card.continuation_total_ceiling_amendment,
            prior_budget_amendment=card.continuation_budget_amendment,
            prior_ceiling_amendment=card.continuation_ceiling_amendment)
    if working_allocation_enabled:
        if not o32_enabled or not o16_enabled or card.continuation_budget_amendment is None:
            raise FinancialError('financial_amendment_invalid')
        validate_continuation_working_allocation_source(
            card.continuation_working_allocation_amendment,
            total_ceiling_amendment=card.continuation_total_ceiling_amendment,
            prior_budget_amendment=card.continuation_budget_amendment,
            prior_ceiling_amendment=card.continuation_ceiling_amendment)
    project_limit = (Decimal('1000') if o32_enabled else
        Decimal('700') if o16_enabled else
        (Decimal('500') if o9_enabled else Decimal('400')))
    # These EUR caps describe the cumulative family, while stage/run retain
    # their separate fresh-attempt limits.
    working_limit = (Decimal('1000') if o32_enabled else
        project_limit if o16_enabled else
        (Decimal('500') if o9_enabled else (Decimal('400') if continuation else Decimal('302'))))
    batch_limit = (Decimal('1000') if o32_enabled else
        project_limit if o16_enabled else
        (Decimal('500') if o9_enabled else (Decimal('400') if continuation else Decimal('233'))))
    if (card.approved_at < first_observed
            or ceiling(card.caps.project_eur) > project_limit
            or ceiling(card.caps.personal_cash_eur) > project_limit
            or ceiling(card.caps.working_eur) > working_limit
            or ceiling(card.caps.run_eur) > Decimal('8')
            or ceiling(card.caps.batch_eur) > batch_limit
            or ceiling(card.caps.stage_eur) > Decimal('16')
            or (continuation is not None and amount(card.caps.protected_eur) != Decimal('0'))):
        raise FinancialError('financial_ceiling_exceeded')
    entries = card.entries
    starts = {row.get('scheduled_start') for row in entries}
    if (card.batch_id != _O2_FIXED_FAMILY_BATCH_ID
            or len(entries) != 2 or card.approved_run_count != 6
            or {row.get('priority') for row in entries} != {'P0', 'P1'}
            or {row.get('mode') for row in entries} != {'acceptance'}
            or len(starts) != 1
            or len({row.get('campaign_id') for row in entries}) != 2
            or any(row.get('lifetime_cap_seconds') != 4200
                   or set(row.get('run_ids', {})) != {'aws', 'azure', 'gcp'}
                   or len(set(row.get('run_ids', {}).values())) != 3
                   for row in entries)
            or len({run for row in entries for run in row['run_ids'].values()}) != 6):
        raise FinancialError('financial_scope_mismatch')
    if (continuation is not None
            and {row.get('config_id'): row.get('priority') for row in entries} != _O3_CONFIG_PRIORITIES):
        raise FinancialError('financial_scope_mismatch')
    return ref


def _validate_cal_approval(card: FinancialAuthorization, binding: Mapping[str, Any],
                           *, now: datetime, end: datetime) -> None:
    approval, ceiling_ref, prior_ref = (card.cal_approval, card.cal_ceiling_amendment,
                                        card.cal_prior_budget_amendment)
    replacement = card.cal_replacement_decision
    if ((approval is None) == (replacement is None)
            or (replacement is not None and replacement.source.sha256 != _CAL_REPLACEMENT_SOURCE_SHA256)
            or ceiling_ref is None or prior_ref is None
            or card.continuation_total_ceiling_amendment is None
            or card.continuation_authorization is not None
            or prior_ref.sha256 != _O9_BUDGET_AMENDMENT_SHA256):
        raise FinancialError('financial_amendment_invalid')
    validate_o16_ceiling_amendment_source(ceiling_ref, prior_budget_amendment=prior_ref)
    validate_o32_total_ceiling_amendment_source(
        card.continuation_total_ceiling_amendment,
        prior_budget_amendment=prior_ref, prior_ceiling_amendment=ceiling_ref)
    runtime_ref = Source.model_validate(binding.get('runtime', {}).get('runtime_source', {}))
    runtime = runtime_ref.json()
    barrier = runtime.get('measurement_start_barrier', {})
    execution_window = (runtime.get('execution_window_utc')
        or (barrier.get('execution_window') if isinstance(barrier, Mapping) else None))
    dispatch_window = (runtime.get('dispatch_window_utc')
        or (barrier.get('dispatch_window_utc') if isinstance(barrier, Mapping) else None))
    if not isinstance(execution_window, Mapping) or not isinstance(dispatch_window, Mapping):
        raise FinancialError('financial_scope_mismatch')
    try:
        dispatch_start = stamp(datetime.fromisoformat(dispatch_window['not_before_utc'].replace('Z', '+00:00')))
        dispatch_end = stamp(datetime.fromisoformat(dispatch_window['not_after_utc'].replace('Z', '+00:00')))
        execution_start = stamp(datetime.fromisoformat(execution_window['not_before_utc'].replace('Z', '+00:00')))
        execution_end = stamp(datetime.fromisoformat(execution_window['not_after_utc'].replace('Z', '+00:00')))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise FinancialError('financial_scope_mismatch') from None
    # The first CAL uses its exact stage-specific approval record. The one
    # authorized replacement instead carries the genuine instruction Source
    # and a typed predecessor/closed-ledger binding on this financial card.
    if approval is not None:
        payload = approval.json()
        expected = {
            'schema_version': 1, 'kind': 'genuine-human-cal-s1-paid-approval',
            'approved_by': 'Katya', 'evidence_id': card.evidence_id,
            'approved_at': stamp(card.approved_at).isoformat(),
            'valid_from': stamp(card.valid_from).isoformat(),
            'valid_until': stamp(card.valid_until).isoformat(),
            'dispatch_performed': False, 'funding_applied': False, 'ledger_mutated': False,
            'reserve_release_eur': '0', 'case_max_eur': '9.44',
            'o16_ceiling_amendment_sha256': _O16_CEILING_AMENDMENT_SHA256,
            'o9_prior_budget_sha256': _O9_BUDGET_AMENDMENT_SHA256,
            'o32_total_ceiling_amendment_sha256': card.continuation_total_ceiling_amendment.sha256,
            'scope': {'batch_id': card.batch_id, 'stage_id': card.stage_id,
                'ledger_scope_id': card.ledger_scope_id, 'entry': dict(binding),
                'approved_run_count': 3, 'provider_runs': 3, 'vms_per_provider': 2,
                'one_parent': True, 'one_attempt': True,
                'workflow_profile': 'all_cloud_calibration_v1', 'mode': 'calibration',
                'config_id': 'exp-001-calibration', 'lifetime_seconds': 5100,
                'execution_window_utc': dict(execution_window),
                'dispatch_window_utc': dict(dispatch_window),
                'no_acceptance_day_week_or_failure_scope': True},
            'caps': card.caps.model_dump(mode='json'), 'no_new_reserve_or_hold_reset': True,
        }
        if payload != expected:
            raise FinancialError('financial_amendment_invalid')
    if replacement is not None:
        source = replacement.source.json()
        scope = source.get('bounded_operator_interpretation', {})
        decision = source.get('source_message', {})
        standing = source.get('standing_review_policy_source_message', {})
        if (source.get('authority') != 'direct-human-user-message'
                or source.get('kind') != 'genuine-human-CAL-replacement-automatic-plan-and-independent-start-decision'
                or source.get('schema_version') != 1
                or source.get('does_not_apply_funding_or_launch') is not True
                or decision.get('role') != 'user'
                or decision.get('raw_line_sha256') != 'd28d9966943cbc574e8f3e170ba46c9a7f7a2ff625305a3c9fe500076b1237a7'
                or standing.get('role') != 'user'
                or standing.get('raw_line_sha256') != '2aa924fcdab4223053152a6a925d6023b7bcf54f8c0e0502e3b23065cbe9fb1b'
                or scope.get('replacement_paid_CAL_executions') != 1
                or scope.get('same_all_cloud_S1_profile') is not True
                or scope.get('resource_lifetime_seconds') != 5100
                or scope.get('provider_case_max_eur') != '8'
                or scope.get('new_archive_max_eur') != '1.44'
                or scope.get('complete_case_max_eur') != '9.44'
                or scope.get('new_reserve_release_eur') != '0'
                or scope.get('total_and_cumulative_cash_ceiling_eur') != '1000'
                or scope.get('prior_CAL09_liabilities_remain_unknown_and_retained') is not True
                or scope.get('working_funding_only_actual_shortfall_within_case_guard') is not True):
            raise FinancialError('financial_amendment_invalid')
    run_ids = binding.get('run_ids', {})
    if (card.continuation_authorization is not None or len(card.entries) != 1
            or card.approved_run_count != 3 or binding.get('mode') != 'calibration'
            or binding.get('config_id') != 'exp-001-calibration'
            or binding.get('workflow_profile') != 'all_cloud_calibration_v1'
            or binding.get('lifetime_cap_seconds') != 5100
            or set(run_ids) != {'aws', 'azure', 'gcp'}
            or len(set(run_ids.values())) != 3
            or card.batch_id == _O2_FIXED_FAMILY_BATCH_ID
            or ceiling(card.caps.project_eur) > 1000
            or ceiling(card.caps.working_eur) > 1000
            or ceiling(card.caps.personal_cash_eur) > 1000
            or ceiling(card.caps.run_eur) > Decimal('8')
            or ceiling(card.caps.batch_eur) > Decimal('9.44')
            or ceiling(card.caps.stage_eur) > Decimal('9.44')
            or ceiling(card.caps.protected_eur) > 700
            or set(card.caps.providers_eur) != {'aws', 'azure', 'gcp'}
            or any(ceiling(value) > Decimal('1000') for value in card.caps.providers_eur.values())
            or dispatch_start > execution_start or dispatch_end > execution_end
            or stamp(card.valid_from) > dispatch_start
            or stamp(card.valid_until) < dispatch_end + timedelta(seconds=5100)
            or stamp(card.valid_from) > stamp(now) or stamp(card.valid_until) < stamp(end)):
        raise FinancialError('financial_scope_mismatch')


def _validate_o2_batch_identity(prior_financials: list[Mapping[str, Any]],
                                snapshot: Mapping[str, Any]) -> None:
    amendment = snapshot.get('financial_policy_amendment')
    if amendment is None:
        return
    current_authority = snapshot.get('authority', {}).get('sha256')
    continuation = snapshot.get('continuation_authorization')
    continuation_sha = continuation.get('sha256') if isinstance(continuation, Mapping) else None
    for prior in prior_financials:
        previous_amendment = prior.get('financial_policy_amendment')
        if (isinstance(previous_amendment, Mapping)
                and previous_amendment.get('sha256') == amendment.get('sha256')
                and (prior.get('authority', {}).get('sha256') != current_authority
                     or prior.get('batch_id') != snapshot.get('batch_id')
                     or prior.get('stage_id') != snapshot.get('stage_id'))):
            prior_stage = prior.get('stage_id')
            new_exact_card = (
                continuation_sha == _O3_CONTINUATION_SHA256
                and snapshot.get('batch_id') == _O2_FIXED_FAMILY_BATCH_ID
                and prior.get('batch_id') == _O2_FIXED_FAMILY_BATCH_ID
                and isinstance(current_authority, str)
                and current_authority != prior.get('authority', {}).get('sha256')
                and isinstance(prior_stage, str) and prior_stage != snapshot.get('stage_id'))
            if not new_exact_card:
                raise FinancialError('financial_amendment_batch_consumed')


def _validate_cal_history(state: Mapping[str, Any], snapshot: Mapping[str, Any], *,
                          current_reservation_id: str | None = None) -> None:
    """Keep CAL a single source-bound use of the same cumulative ledger."""
    approval = snapshot.get('cal_approval')
    replacement_decision = snapshot.get('cal_replacement_decision')
    authority_sha = snapshot.get('authority', {}).get('sha256')
    if (not isinstance(authority_sha, str)
            or (not isinstance(approval, Mapping) and not isinstance(replacement_decision, Mapping))):
        raise FinancialError('financial_amendment_invalid')
    if state.get('cleanup_blocked') or state.get('budget_blocked'):
        raise FinancialError('financial_outstanding_liability')
    card = FinancialAuthorization.model_validate(Source.model_validate(snapshot['authority']).json())
    candidate_runs = set(card.entries[0].get('run_ids', {}).values())
    current = None
    if current_reservation_id is not None:
        current = state.get('reservations', {}).get(current_reservation_id)
        if not isinstance(current, Mapping):
            raise FinancialError('financial_ledger_invalid')
        financial = current.get('financial', {})
        binding = snapshot.get('binding', {})
        if (current.get('reservation_id') != current_reservation_id
                or financial.get('authority') != snapshot.get('authority')
                or financial.get('cal_approval') != approval
                or financial.get('binding') != binding
                or financial.get('scope_id') != snapshot.get('scope_id')
                or financial.get('batch_id') != snapshot.get('batch_id')
                or financial.get('stage_id') != snapshot.get('stage_id')
                or current.get('child_identities') != binding.get('run_ids')
                or current.get('plan', {}).get('namespaces') != binding.get('namespaces')
                or set(current.get('plan', {}).get('providers', ())) != set(binding.get('run_ids', {}))):
            raise FinancialError('financial_scope_mismatch')
    open_rows = set(state.get('cleanup_open', ()))
    if open_rows - ({current_reservation_id} if current_reservation_id is not None else set()):
        raise FinancialError('financial_outstanding_liability')
    cal_rows = {rid: row for rid, row in state.get('reservations', {}).items()
        if (row.get('financial', {}).get('cal_approval') is not None
            or row.get('financial', {}).get('cal_replacement_decision') is not None)}
    if replacement_decision is not None:
        try:
            decision = CALReplacementFinancialDecision.model_validate(replacement_decision)
        except (ValueError, TypeError):
            raise FinancialError('financial_amendment_invalid') from None
        predecessor_id = decision.predecessor_reservation_id
        predecessor = cal_rows.get(predecessor_id)
        prior_rows = {rid: row for rid, row in cal_rows.items()
            if rid != current_reservation_id}
        if (approval is not None or predecessor is None
                or predecessor.get('financial', {}).get('cal_approval') is None
                or predecessor.get('financial', {}).get('cal_replacement_decision') is not None
                or predecessor_id not in prior_rows):
            raise FinancialError('financial_amendment_batch_consumed')
        # A replacement can follow the preserved unused-restoration chain from
        # the original CAL parent. Validate every edge and require its paid
        # predecessor to be the exact chain endpoint.
        edges: dict[str, str] = {}
        markers: dict[str, Mapping[str, Any]] = {}
        incoming: dict[str, int] = {rid: 0 for rid in prior_rows}
        for rid, row in prior_rows.items():
            if rid == predecessor_id:
                if row.get('financial_terminal_state') is not None:
                    raise FinancialError('financial_amendment_batch_consumed')
                continue
            event = state.get('events', {}).get(f'cancel-unused:{rid}', {})
            marker = event.get('payload', {}).get('cal_unused_replacement', {})
            if row.get('financial_terminal_state') != 'cancelled_unused' or not isinstance(marker, Mapping):
                raise FinancialError('financial_amendment_batch_consumed')
            try:
                source_payload = Source(path=marker.get('source_path'),
                    sha256=marker.get('source_sha256')).json()
            except Exception as exc:
                raise FinancialError('financial_amendment_batch_consumed') from exc
            replacement = source_payload.get('replacement', {})
            if (replacement.get('replaces_reservation_id') != rid
                    or replacement.get('candidate_binding_sha256') != marker.get('candidate_binding_sha256')
                    or marker.get('restored_funding_by_bucket') != replacement.get('funding_by_bucket')):
                raise FinancialError('financial_amendment_batch_consumed')
            consumed_by = marker.get('consumed_by')
            if consumed_by not in prior_rows:
                raise FinancialError('financial_amendment_batch_consumed')
            edges[rid] = consumed_by
            incoming[consumed_by] += 1
            markers[rid] = marker
        roots = [rid for rid, count in incoming.items() if count == 0]
        if len(roots) != 1 or any(count > 1 for count in incoming.values()):
            raise FinancialError('financial_amendment_batch_consumed')
        visited: set[str] = set()
        cursor = roots[0]
        while cursor in edges:
            if cursor in visited:
                raise FinancialError('financial_amendment_batch_consumed')
            visited.add(cursor)
            cursor = edges[cursor]
        visited.add(cursor)
        if cursor != predecessor_id or visited != set(prior_rows):
            raise FinancialError('financial_amendment_batch_consumed')
        for rid, marker in markers.items():
            successor = edges[rid]
            successor_binding = prior_rows[successor].get('financial', {}).get('binding', {})
            if marker.get('candidate_binding_sha256') != digest(successor_binding):
                raise FinancialError('financial_amendment_batch_consumed')
        cleanup_index = _o3_predecessor_cleanup_event_index(
            state.get('events', {}), {predecessor_id: {'aws', 'azure', 'gcp'}})
        _validate_o3_predecessor_terminal(state, predecessor_id, predecessor, cleanup_index)
        if current_reservation_id is not None:
            current = cal_rows.get(current_reservation_id)
            if (current is None or current.get('financial', {}).get('cal_replacement_decision')
                    != decision.model_dump(mode='json')):
                raise FinancialError('financial_scope_mismatch')
        source_matches = [row['cal_replacement_funding'] for row in state.get('source_history', [])
            if isinstance(row, Mapping) and isinstance(row.get('cal_replacement_funding'), Mapping)
            and row['cal_replacement_funding'].get('intent') == {
                'authority_sha256': authority_sha, 'predecessor_reservation_id': predecessor_id,
                'closed_ledger_revision': decision.closed_ledger_revision,
                'closed_ledger_sha256': decision.closed_ledger_sha256}]
        if (len(source_matches) != 1
                or source_matches[0].get('source') != decision.source.model_dump(mode='json')
                or source_matches[0].get('financial_authorization_sha256') != authority_sha
                or source_matches[0].get('normalized_cost_sha256') != decision.normalized_cost_sha256):
            raise FinancialError('financial_amendment_invalid')
        return
    if not isinstance(approval, Mapping):
        raise FinancialError('financial_amendment_invalid')
    if cal_rows:
        # CAL unused restorations form one linear, immutable consumed_by chain.
        # Intermediate markers bind their immediate successor; the final
        # unconsumed marker binds this exact candidate, or current row on replay.
        edges: dict[str, str] = {}
        markers: dict[str, Mapping[str, Any]] = {}
        pending: list[str] = []
        incoming: dict[str, int] = {rid: 0 for rid in cal_rows}
        for rid, record in cal_rows.items():
            if rid == current_reservation_id:
                continue
            event = state.get('events', {}).get(f'cancel-unused:{rid}', {})
            marker = event.get('payload', {}).get('cal_unused_replacement', {})
            if record.get('financial_terminal_state') != 'cancelled_unused' or not isinstance(marker, Mapping):
                raise FinancialError('financial_amendment_batch_consumed')
            ref = marker.get('source_path'), marker.get('source_sha256')
            try:
                source_payload = Source(path=ref[0], sha256=ref[1]).json()
            except Exception as exc:
                raise FinancialError('financial_amendment_batch_consumed') from exc
            replacement = source_payload.get('replacement', {})
            if (replacement.get('replaces_reservation_id') != rid
                    or replacement.get('candidate_binding_sha256') != marker.get('candidate_binding_sha256')
                    or marker.get('restored_funding_by_bucket') != replacement.get('funding_by_bucket')):
                raise FinancialError('financial_amendment_batch_consumed')
            markers[rid] = marker
            consumed_by = marker.get('consumed_by')
            if consumed_by is None:
                pending.append(rid)
            elif consumed_by in cal_rows:
                edges[rid] = consumed_by
                incoming[consumed_by] += 1
            else:
                raise FinancialError('financial_amendment_batch_consumed')
        if current_reservation_id is not None and current_reservation_id in cal_rows:
            endpoint = current_reservation_id
        else:
            if len(pending) != 1:
                raise FinancialError('financial_amendment_batch_consumed')
            endpoint = pending[0]
        roots = [rid for rid in cal_rows if incoming[rid] == 0]
        if len(roots) != 1 or any(count > 1 for count in incoming.values()):
            raise FinancialError('financial_amendment_batch_consumed')
        visited: set[str] = set()
        cursor = roots[0]
        while cursor in edges:
            if cursor in visited:
                raise FinancialError('financial_amendment_batch_consumed')
            visited.add(cursor)
            cursor = edges[cursor]
        visited.add(cursor)
        if cursor != endpoint or visited != set(cal_rows):
            raise FinancialError('financial_amendment_batch_consumed')
        for rid, marker in markers.items():
            successor = edges.get(rid)
            if successor is None:
                expected_binding = snapshot.get('binding', {})
            else:
                successor_binding = cal_rows[successor].get('financial', {}).get('binding', {})
                expected_binding = successor_binding
            if marker.get('candidate_binding_sha256') != digest(expected_binding):
                raise FinancialError('financial_amendment_batch_consumed')
    for reservation_id, record in state.get('reservations', {}).items():
        if reservation_id in cal_rows:
            continue
        existing_runs = set(record.get('child_identities', {}).values())
        if reservation_id != current_reservation_id and candidate_runs & existing_runs:
            raise FinancialError('financial_scope_mismatch')


def transfer_terms(envelope: Mapping[str, Any]) -> tuple[int, int]:
    """Read the source-bound payload cap and separately priced protocol allowance.

    The latter is a conservative *price input*, not a measured bound on SSH or
    provider-billed wire bytes. Both values belong to one two-VM provider run.
    """
    row = envelope.get('result_transfer')
    if not isinstance(row, Mapping) or set(row) != {
            'payload_limit_bytes', 'protocol_overhead_allowance_bytes',
            'protocol_overhead_priced_usd'}:
        raise FinancialError('financial_transfer_allowance_missing')
    payload = row['payload_limit_bytes']
    overhead = row['protocol_overhead_allowance_bytes']
    if (type(payload) is not int or payload <= 0 or type(overhead) is not int or overhead <= 0):
        raise FinancialError('financial_transfer_allowance_invalid')
    component = envelope.get('components', {}).get('traffic_export', {})
    try:
        quantity = amount(component['quantity'])
        price = amount(component['amount_usd'])
        overhead_price = amount(row['protocol_overhead_priced_usd'])
    except (KeyError, TypeError):
        raise FinancialError('financial_transfer_price_invalid') from None
    # The complete priced egress quantity must include the payload AND the
    # protocol/control allowance, even where measured traffic shares this row.
    if (component.get('unit') != 'GB-egress' or quantity * Decimal(1_000_000_000) < payload + overhead
            or price <= 0 or overhead_price <= 0 or overhead_price > price):
        raise FinancialError('financial_transfer_price_invalid')
    return payload, overhead


def require_transfer_capability(envelopes: Mapping[str, Mapping[str, Any]] | None = None) -> None:
    """Fail closed unless the production runner and paid source have a bounded path."""
    from .contracts.execution import SubprocessCommandRunner
    if not callable(getattr(SubprocessCommandRunner, 'run_bounded_copy', None)):
        raise FinancialError('financial_transfer_transport_unavailable')
    if envelopes is not None:
        if not envelopes:
            raise FinancialError('financial_transfer_allowance_missing')
        for envelope in envelopes.values():
            transfer_terms(envelope)


def _serialize(value: Any) -> Any:
    if hasattr(value, 'model_dump'):
        return value.model_dump(mode='json')
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, '__dataclass_fields__'):
        from dataclasses import asdict
        return asdict(value)
    raise TypeError(type(value).__name__)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=_serialize,
                                    separators=(',', ':')).encode()).hexdigest()


def _requires_day_history(binding: Mapping[str, Any]) -> bool:
    mode = str(binding.get('mode', '')).rsplit('.', 1)[-1].lower()
    return mode == 'diagnostic_day'


def _requires_shared_history(binding: Mapping[str, Any]) -> bool:
    mode = str(binding.get('mode', '')).rsplit('.', 1)[-1].lower()
    return mode in {'diagnostic_day', 'short_study'}


def frozen_shared_history_payload(state: Mapping[str, Any]) -> dict[str, Any]:
    required = {'scope_id', 'reservations', 'source_history'}
    if (not required <= set(state) or not isinstance(state.get('scope_id'), str)
            or not isinstance(state.get('reservations'), Mapping)
            or not isinstance(state.get('source_history'), list)):
        raise FinancialError('financial_shared_history_invalid')
    return {'schema_version': 1, 'kind': 'frozen-shared-financial-history',
        'ledger_scope_id': state['scope_id'],
        'reservation_sha256': {key: digest(value) for key, value in sorted(state['reservations'].items())},
        'source_history': list(state['source_history'])}


def _validate_shared_history_snapshot(state: Mapping[str, Any], financial: Mapping[str, Any], *, current_reservation_id: str | None = None) -> None:
    reference = financial.get('shared_history_snapshot')
    if not isinstance(reference, Mapping):
        raise FinancialError('financial_shared_history_missing')
    try:
        source = Source.model_validate(reference)
        payload = source.json()
    except (FinancialError, TypeError, ValueError, OSError):
        raise FinancialError('financial_shared_history_invalid') from None
    if (payload.get('schema_version') != 1
            or payload.get('kind') != 'frozen-shared-financial-history'
            or payload.get('ledger_scope_id') != state.get('scope_id')
            or not isinstance(payload.get('reservation_sha256'), dict)
            or not isinstance(payload.get('source_history'), list)):
        raise FinancialError('financial_shared_history_invalid')
    current = state.get('reservations')
    hashes = payload['reservation_sha256']
    if (not isinstance(current, Mapping)
            or any(not isinstance(key, str) or not isinstance(value, str)
                   or len(value) != 64 for key, value in hashes.items())):
        raise FinancialError('financial_shared_history_stale')
    for reservation_id, expected in hashes.items():
        record = current.get(reservation_id)
        if not isinstance(record, Mapping) or digest(record) != expected:
            raise FinancialError('financial_shared_history_stale')
    prior_sources, live_sources = payload['source_history'], state.get('source_history')
    if (not isinstance(live_sources, list) or len(live_sources) < len(prior_sources)
            or live_sources[:len(prior_sources)] != prior_sources):
        raise FinancialError('financial_shared_history_stale')
    try:
        authority = Source.model_validate(financial['authority'])
        card = _financial_authorization_for_source(authority)
        authorized_bindings = {digest(entry) for entry in card.entries}
        expected_snapshot = card.shared_history_snapshot.model_dump() if card.shared_history_snapshot else None
    except (FinancialError, KeyError, TypeError, ValueError, OSError):
        raise FinancialError('financial_shared_history_invalid') from None
    authority_sha = financial.get('authority', {}).get('sha256')
    binding_cost = financial.get('binding', {}).get('cost_sha256')
    batch_id, stage_id = financial.get('batch_id'), financial.get('stage_id')
    new_reservations = set(current) - set(hashes)
    day_grant = financial.get('day_grant_identity_sha256')
    binding = financial.get('binding', {})
    day_profile = binding.get('workflow_profile') in {_DAY_PROFILE_ID, _DAY_CHECKPOINTED_PROFILE_ID}
    has_day_authority = any((card.day_directive_source, card.day_scope_source,
        card.day_o9_budget_source, card.day_o16_ceiling_source,
        card.day_o32_ceiling_source, card.day_numeric_agreement_source))
    day_grant_required = (_requires_day_history(binding)
        and (day_profile or has_day_authority or ceiling(card.caps.project_eur) > Decimal('300')))
    if day_grant_required and not isinstance(day_grant, str):
        raise FinancialError('financial_day_authority_invalid')
    transition_context = None
    transition = binding.get('runtime', {}).get('execution_source_transition') if isinstance(binding, Mapping) else None
    week_authority = financial.get('week_plan_authority')
    if isinstance(transition, Mapping) and isinstance(week_authority, Mapping):
        try:
            from .week_source_transition import load_transition_history_context
            transition_context = load_transition_history_context(
                transition_ref={"path": transition["path"], "sha256": transition["sha256"]},
                financial_card_ref={"path": financial["authority"]["path"],
                    "sha256": financial["authority"]["sha256"]},
                authority_ref={"path": week_authority["path"], "sha256": week_authority["sha256"]},
                expected_scope_id=state.get('scope_id'), expected_stage_id=stage_id,
                expected_batch_id=batch_id, repository_root=Path(__file__).resolve().parents[2])
        except (KeyError, TypeError, ValueError, OSError):
            transition_context = None
        if transition_context is None:
            raise FinancialError('financial_shared_history_stale')
    for rid in new_reservations:
        row = current[rid]
        prior = row.get('financial') if isinstance(row, Mapping) else None
        prior_binding = prior.get('binding') if isinstance(prior, Mapping) else None
        binding_authorized = isinstance(prior_binding, Mapping) and digest(prior_binding) in authorized_bindings
        if not binding_authorized and transition_context is not None and isinstance(prior_binding, Mapping):
            from .week_source_transition import transition_history_binding_matches
            binding_authorized = transition_history_binding_matches(prior_binding, card.entries,
                context=transition_context)
        transition_identity_valid = True
        if transition_context is not None:
            request = row.get('request') if isinstance(row, Mapping) else None
            transition_identity_valid = (isinstance(row, Mapping)
                and row.get('reservation_id') == rid
                and row.get('child_identities') == prior_binding.get('run_ids')
                and isinstance(request, Mapping)
                and request.get('campaign_id') == prior_binding.get('campaign_id')
                and request.get('config_id') == prior_binding.get('config_id'))
        if (not isinstance(prior, Mapping)
                or prior.get('authority', {}).get('sha256') != authority_sha
                or prior.get('batch_id') != batch_id or prior.get('stage_id') != stage_id
                or prior.get('shared_history_snapshot') != expected_snapshot
                or not isinstance(prior_binding, Mapping)
                or not binding_authorized or not transition_identity_valid
                or (day_grant_required
                    and prior.get('day_grant_identity_sha256') != day_grant)):
            raise FinancialError('financial_shared_history_stale')
    if any(not isinstance(row, Mapping) or row.get('sha256') != binding_cost
           for row in live_sources[len(prior_sources):]):
        raise FinancialError('financial_shared_history_stale')
    if isinstance(day_grant, str):
        for rid, row in current.items():
            if rid == current_reservation_id or not isinstance(row, Mapping):
                continue
            prior = row.get('financial')
            if isinstance(prior, Mapping) and prior.get('day_grant_identity_sha256') == day_grant:
                raise FinancialError('financial_day_grant_consumed')


def validate_day_directive_source(ref: Source) -> Source:
    if (not isinstance(ref, Source) or ref.sha256 != _DAY_DIRECTIVE_SOURCE_SHA256
            or ref.path != _DAY_DIRECTIVE_SOURCE_PATH):
        raise FinancialError('financial_day_directive_invalid')
    try:
        message = ref.json().get('source_message')
        text = message.get('text') if isinstance(message, Mapping) else None
        if (not isinstance(text, str) or message.get('role') != 'user'
                or hashlib.sha256(text.encode('utf-8')).hexdigest() != _DAY_DIRECTIVE_TEXT_SHA256):
            raise FinancialError('financial_day_directive_invalid')
    except (TypeError, ValueError, OSError):
        raise FinancialError('financial_day_directive_invalid') from None
    return ref


def validate_day_numeric_agreement_source(ref: Source) -> tuple[Source, datetime]:
    """Validate the independently captured, transcript-free numeric agreement reference."""
    if (not isinstance(ref, Source) or ref.path != _DAY_NUMERIC_AGREEMENT_REFERENCE_PATH
            or ref.sha256 != _DAY_NUMERIC_AGREEMENT_REFERENCE_SHA256):
        raise FinancialError("financial_day_numeric_agreement_invalid")
    try:
        value = ref.json()
        expected = _DAY_NUMERIC_AGREEMENT_REFERENCE_FIELDS
        expected_fields = set(expected)
        approved_at = stamp(datetime.fromisoformat(str(value.get("approved_at_utc")).replace("Z", "+00:00")))
        if set(value) != expected_fields or value != expected:
            raise FinancialError("financial_day_numeric_agreement_invalid")
    except (FinancialError, TypeError, ValueError, OSError):
        raise FinancialError("financial_day_numeric_agreement_invalid") from None
    return ref, approved_at


def validate_day_ceiling_sources(o9: Source, o16: Source, o32: Source) -> tuple[Source, Source, Source]:
    validate_o9_budget_amendment_source(o9)
    validate_o16_ceiling_amendment_source(o16, prior_budget_amendment=o9)
    validate_o32_total_ceiling_amendment_source(o32,
        prior_budget_amendment=o9, prior_ceiling_amendment=o16)
    return o9, o16, o32


def _validate_day_authority(card: FinancialAuthorization, binding: Mapping[str, Any],
                            *, scope_id: str, now: datetime, end: datetime) -> str:
    fields = (card.day_directive_source, card.day_scope_source, card.day_o9_budget_source,
        card.day_o16_ceiling_source, card.day_o32_ceiling_source, card.shared_history_snapshot)
    profile_id = binding.get("workflow_profile")
    if any(value is None for value in fields) or profile_id not in {_DAY_PROFILE_ID, _DAY_CHECKPOINTED_PROFILE_ID}:
        raise FinancialError("financial_day_authority_missing")
    if profile_id == _DAY_CHECKPOINTED_PROFILE_ID:
        if card.day_numeric_agreement_source is None:
            raise FinancialError("financial_day_numeric_agreement_missing")
        _, numeric_approved_at = validate_day_numeric_agreement_source(card.day_numeric_agreement_source)
        if stamp(card.approved_at) != numeric_approved_at:
            raise FinancialError("financial_day_numeric_agreement_invalid")
    elif card.day_numeric_agreement_source is not None:
        raise FinancialError("financial_day_numeric_agreement_invalid")
    if (card.financial_policy_amendment is not None or card.continuation_authorization is not None
            or card.continuation_exposure_amendment is not None
            or card.continuation_resume_source is not None
            or card.continuation_budget_amendment is not None
            or card.continuation_timing_proposal is not None
            or card.continuation_ceiling_amendment is not None
            or card.continuation_total_ceiling_amendment is not None
            or card.continuation_working_allocation_amendment is not None
            or card.cal_approval is not None or card.cal_ceiling_amendment is not None
            or card.cal_prior_budget_amendment is not None
            or card.cal_replacement_decision is not None):
        raise FinancialError("financial_amendment_invalid")
    try:
        validate_day_directive_source(card.day_directive_source)
        validate_day_ceiling_sources(card.day_o9_budget_source,
            card.day_o16_ceiling_source, card.day_o32_ceiling_source)
        scope = card.day_scope_source.json()
    except (FinancialError, TypeError, ValueError, OSError):
        raise FinancialError("financial_day_authority_invalid") from None
    expected_fields = {"schema_version", "kind", "grant_identity_sha256",
        "instruction_source_sha256", "standing_policy_text_sha256", "ceiling_source_sha256",
        "binding_sha256", "profile_id", "case_limit_eur", "provider_costs_eur",
        "archive_cost_eur", "case_total_eur", "archive_in_other_liabilities",
        "scope_id", "stage_id", "batch_id", "campaign_id", "config_id", "run_ids",
        "operator_finalized_at_utc"}
    if profile_id == _DAY_CHECKPOINTED_PROFILE_ID:
        expected_fields |= {"numeric_agreement_source_sha256", "agreed_expected_case_eur"}
    if set(scope) != expected_fields:
        raise FinancialError("financial_day_scope_invalid")
    grant_id = _DAY_DIRECTIVE_TEXT_SHA256
    if (scope.get("schema_version") != 1
            or scope.get("kind") != "operator-finalized-day-financial-scope"
            or scope.get("grant_identity_sha256") != grant_id
            or scope.get("instruction_source_sha256") != _DAY_DIRECTIVE_SOURCE_SHA256
            or scope.get("standing_policy_text_sha256") != _DAY_STANDING_POLICY_TEXT_SHA256
            or scope.get("ceiling_source_sha256") != card.day_o32_ceiling_source.sha256
            or scope.get("binding_sha256") != digest(binding)
            or scope.get("profile_id") != profile_id
            or (profile_id == _DAY_CHECKPOINTED_PROFILE_ID and
                (scope.get("numeric_agreement_source_sha256") != card.day_numeric_agreement_source.sha256
                 or scope.get("agreed_expected_case_eur") != "34.96"))
            or scope.get("scope_id") != scope_id or scope.get("stage_id") != card.stage_id
            or scope.get("batch_id") != card.batch_id
            or scope.get("campaign_id") != binding.get("campaign_id")
            or scope.get("config_id") != _DAY_CONFIG_ID
            or scope.get("run_ids") != binding.get("run_ids")
            or str(binding.get("mode", "")).rsplit(".", 1)[-1].lower() != "diagnostic_day"
            or binding.get("lifetime_cap_seconds") != (97200 if profile_id == _DAY_CHECKPOINTED_PROFILE_ID else 93600)
            or set(binding.get("run_ids", {})) != {"aws", "azure", "gcp"}
            or len(set(binding.get("run_ids", {}).values())) != 3
            or len(card.entries) != 1 or card.approved_run_count != 3
            or set(binding.get("resources", {})) != {"aws", "azure", "gcp"}
            or any(binding["resources"][provider].get("vms") != 2
                for provider in ("aws", "azure", "gcp"))
            or binding.get("scheduled_start") is None
            or scope.get("archive_in_other_liabilities") is not True):
        raise FinancialError("financial_day_scope_invalid")
    finalized = scope.get("operator_finalized_at_utc")
    try:
        finalized_at = stamp(datetime.fromisoformat(str(finalized).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        raise FinancialError("financial_day_scope_invalid") from None
    if finalized_at > stamp(now):
        raise FinancialError("financial_day_scope_invalid")
    case_limit, archive = amount(scope.get("case_limit_eur")), amount(scope.get("archive_cost_eur"))
    expected_case_limit = (_DAY_CHECKPOINTED_CASE_LIMIT_EUR if profile_id == _DAY_CHECKPOINTED_PROFILE_ID
        else _DAY_CASE_LIMIT_EUR)
    costs = scope.get("provider_costs_eur")
    if (case_limit != expected_case_limit or archive < 0 or not isinstance(costs, Mapping)
            or set(costs) != {"aws", "azure", "gcp"}
            or amount(scope.get("case_total_eur")) != archive + sum((amount(x) for x in costs.values()), Decimal(0))
            or amount(scope.get("case_total_eur")) > case_limit
            or amount(card.caps.project_eur) > _DAY_PROJECT_CEILING_EUR
            or amount(card.caps.working_eur) > _DAY_PROJECT_CEILING_EUR
            or amount(card.caps.personal_cash_eur) > _DAY_PROJECT_CEILING_EUR
            or amount(card.caps.protected_eur) != 0
            or amount(card.caps.run_eur) > expected_case_limit
            or amount(card.caps.batch_eur) > expected_case_limit
            or amount(card.caps.stage_eur) > expected_case_limit
            or amount(card.other_gross_eur) < archive
            or amount(card.other_personal_cash_eur) < archive):
        raise FinancialError("financial_ceiling_exceeded")
    history = card.shared_history_snapshot.json()
    if (history.get("schema_version") != 1 or history.get("kind") != "frozen-shared-financial-history"
            or history.get("ledger_scope_id") != scope_id
            or not isinstance(history.get("reservation_sha256"), dict)
            or not isinstance(history.get("source_history"), list)):
        raise FinancialError("financial_shared_history_invalid")
    return grant_id


def financial_binding(plan: Any, request: Any) -> dict[str, Any]:
    """Exact approval entry, including both effective inputs and original source bytes."""
    campaign = plan.resolved_campaign
    result = {'campaign_id': request.campaign_id, 'config_id': request.config_id,
        'config_sha256': campaign.config_source.sha256, 'resolved_sha256': campaign.resolved_sha256,
        'mode': str(request.mode), 'priority': request.priority,
        'run_ids': dict(plan.child_identities), 'namespaces': dict(plan.namespaces),
        'lifetime_cap_seconds': request.lifetime_cap_seconds,
        'cost_sha256': plan.costs.payload_sha256, 'cost_envelopes_sha256': digest(plan.cost_envelopes),
        'allowance_sha256': digest(plan.allowance),
        'runtime': dict(plan.financial_binding),
        'resources': {str(o.provider): {'provider_config': o.provider_config.model_dump(mode='json'),
            'vms': 2, 'disks': 2, 'public_addresses': 2} for o in campaign.observations},
        'scheduled_start': campaign.scheduled_start.isoformat() if campaign.scheduled_start else None}
    if (str(request.mode) == 'calibration'
            and isinstance(getattr(plan.costs, 'payload', {}).get('calibration_financial_proposal'), Mapping)):
        result['workflow_profile'] = campaign.admission.workflow_profile
    if str(request.mode).rsplit('.', 1)[-1].lower() == 'diagnostic_day':
        result['workflow_profile'] = campaign.admission.workflow_profile
    week_cap = getattr(request, "week_workflow_lifetime_cap_seconds", None)
    if week_cap is not None:
        result['week_workflow_lifetime_cap_seconds'] = week_cap
    return json.loads(json.dumps(result, default=_serialize))


def _financial_authorization_for_source(source: Source) -> FinancialAuthorization:
    """Reuse immutable card parsing only within one verified ledger operation."""
    cache = _SOURCE_VALIDATION_CACHE.get()
    if cache is None:
        return FinancialAuthorization.model_validate(source.json())
    source.read()
    key = (source.path, source.sha256)
    models = cache.setdefault("financial_authorizations", {})
    if key in models:
        return deepcopy(models[key])
    card = FinancialAuthorization.model_validate(source._json_for_validation())
    if len(models) < _FINANCIAL_AUTHORIZATION_MODEL_CACHE_MAX:
        models[key] = deepcopy(card)
    return card


def _read_authority(reference: Mapping[str, Any]) -> tuple[Source, FinancialAuthorization]:
    source = Source(path=reference['source_path'], sha256=reference['source_sha256'])
    return source, _financial_authorization_for_source(source)


def validate_authority(reference: Mapping[str, Any], *, binding: Mapping[str, Any],
                       scope_id: str, now: datetime, end: datetime,
                       quote_freshness_at: datetime | None = None,
                       week_authority_ref: Mapping[str, Any] | None = None,
                       existing_authorization: bool = False) -> tuple[Source, FinancialAuthorization]:
    source, card = _read_authority(reference)
    now, end = stamp(now), stamp(end)
    week_freshness_verified = False
    week_project_ceiling_eur = None
    week_lifetime_cap_seconds = None
    if week_authority_ref is not None:
        try:
            from .week_plan_authority import (FROZEN_REVIEWED_WEEK_PRICE_POLICY,
                validate_financial_freshness_receipt, validate_frozen_reviewed_price_policy)
            policy = week_authority_ref.get("financial_freshness_policy")
            if isinstance(policy, Mapping) and policy.get("policy_id") == FROZEN_REVIEWED_WEEK_PRICE_POLICY:
                authority_path = Path(str(week_authority_ref["path"]))
                if (authority_path.is_symlink() or hashlib.sha256(authority_path.read_bytes()).hexdigest()
                        != week_authority_ref.get("sha256")):
                    raise ValueError("frozen WEEK authority changed")
                authority_document = json.loads(authority_path.read_text(encoding="utf-8"))
                validate_frozen_reviewed_price_policy(policy, authority=authority_document,
                    card=card, now=now, end=end)
                week_project_ceiling_eur = authority_document["approved_project_ceiling_eur"]
                week_lifetime_cap_seconds = authority_document["workflow_lifetime_cap_seconds"]
            else:
                receipt_path = week_authority_ref["financial_freshness_receipt_path"]
                receipt_sha = week_authority_ref["financial_freshness_receipt_sha256"]
                receipt_result = validate_financial_freshness_receipt(receipt_path=Path(receipt_path),
                    receipt_sha256=receipt_sha, authority_ref=dict(week_authority_ref),
                    entry_id=week_authority_ref["entry_id"], now=now, end=end)
                week_project_ceiling_eur = receipt_result["approved_project_ceiling_eur"]
                week_lifetime_cap_seconds = receipt_result["workflow_lifetime_cap_seconds"]
            week_freshness_verified = True
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise FinancialError("financial_week_freshness_invalid") from exc
    if quote_freshness_at is not None and not (stamp(card.valid_from) <= stamp(quote_freshness_at) <= now):
        raise FinancialError('financial_quote_stale')
    if not (stamp(card.approved_at) <= now and stamp(card.valid_from) <= now < stamp(card.valid_until)
            and now <= end <= stamp(card.valid_until)):
        raise FinancialError('financial_authorization_expired')
    if card.ledger_scope_id != scope_id:
        raise FinancialError('financial_scope_mismatch')
    entries = [digest(e) for e in card.entries]
    run_ids = [run for e in card.entries for run in e['run_ids'].values()]
    if (len(set(entries)) != len(entries) or len(set(run_ids)) != len(run_ids)
            or card.approved_run_count != len(run_ids)):
        raise FinancialError('financial_scope_mismatch')
    runtime = binding.get('runtime', {})
    transition = runtime.get('execution_source_transition') if isinstance(runtime, Mapping) else None
    transition_plan = None
    if transition is not None:
        try:
            from .week_source_transition import (current_implementation_source_sha256_for_operation,
                matching_transition_authority_entries,
                validate_transition_plan)
            if (not isinstance(transition, Mapping)
                    or set(transition) != {"path", "sha256", "plan_sha256", "execution_source_sha256",
                        "execution_revision", "initialized_revision"}
                    or transition.get("execution_revision") != runtime.get("implementation_revision")
                    or runtime.get("initialized_revisions") != [transition.get("initialized_revision")]):
                raise ValueError("transition runtime revisions are inconsistent")
            transition_path = Path(str(transition["path"]))
            if (not transition_path.is_absolute() or transition_path.is_symlink()
                    or not transition_path.is_file()):
                raise ValueError("transition plan changed")
            if _SOURCE_VALIDATION_CACHE.get() is not None:
                transition_raw = Source(path=str(transition_path),
                    sha256=transition.get("sha256")).read()
            else:
                transition_raw = transition_path.read_bytes()
            if hashlib.sha256(transition_raw).hexdigest() != transition.get("sha256"):
                raise ValueError("transition plan changed")
            current_source = current_implementation_source_sha256_for_operation(
                Path(__file__).resolve().parents[2])
            if current_source != transition.get("execution_source_sha256"):
                raise ValueError("executing source fingerprint changed")
            transition_plan = validate_transition_plan(transition_path,
                executing_source_sha256=current_source,
                expected_plan_sha256=transition.get("sha256"))
            original = transition_plan["original"]
            initialized_commit = original.get("initialized_commit", original["implementation_commit"])
            if (transition_plan.get("plan_sha256") != transition.get("plan_sha256")
                    or initialized_commit != transition.get("initialized_revision")
                    or transition_plan["replacement"].get("implementation_commit") != transition.get("execution_revision")
                    or transition_plan["replacement"].get("financial_card") != {
                        "path": source.path, "sha256": source.sha256}):
                raise ValueError("transition plan does not bind original initialization and future execution")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise FinancialError('financial_runtime_binding_missing') from exc
    elif runtime.get('initialized_revisions') != [runtime.get('implementation_revision')]:
        raise FinancialError('financial_runtime_binding_missing')
    if (not runtime or not runtime.get('implementation_revision') or not runtime.get('sources')
            or not runtime.get('runtime_source')):
        raise FinancialError('financial_runtime_binding_missing')
    if digest(binding) not in entries:
        if transition_plan is None:
            raise FinancialError('financial_scope_mismatch')
        try:
            approved = matching_transition_authority_entries(binding, card.entries,
                repository_root=Path(__file__).resolve().parents[2])
        except Exception as exc:
            raise FinancialError('financial_scope_mismatch') from exc
        if len(approved) != 1:
            raise FinancialError('financial_scope_mismatch')
        try:
            stage_ref = transition_plan["original"]["stage"]
            stage_path = Path(stage_ref["path"])
            if (not stage_path.is_absolute() or stage_path.is_symlink() or not stage_path.is_file()
                    or hashlib.sha256(stage_path.read_bytes()).hexdigest() != stage_ref.get("sha256")):
                raise ValueError("original WEEK stage source changed")
            stage_bytes = stage_path.read_bytes()
            original_stage = json.loads(stage_bytes)
            matched = [row for row in original_stage.get("entries", [])
                if row.get("run_ids") == binding.get("run_ids")]
            if len(matched) != 1 or matched[0].get("entry_id") not in transition_plan["future_entry_ids"]:
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise FinancialError('financial_scope_mismatch') from exc
    for item in runtime['sources']:
        Source.model_validate(item).read()
    # The complete effective provider/runtime digest is part of the reviewed entry.
    if not runtime.get('effective_runtime_sha256'):
        raise FinancialError('financial_runtime_binding_missing')
    providers = set(binding['run_ids'])
    if set(card.caps.providers_eur) != {p for e in card.entries for p in e['run_ids']}:
        raise FinancialError('financial_scope_mismatch')
    if not providers <= set(card.caps.providers_eur):
        raise FinancialError('financial_scope_mismatch')
    caps = card.caps
    is_day = _requires_day_history(binding)
    is_cal = any((card.cal_approval, card.cal_replacement_decision, card.cal_ceiling_amendment,
                  card.cal_prior_budget_amendment))
    if _requires_shared_history(binding):
        if card.shared_history_snapshot is None:
            raise FinancialError('financial_shared_history_missing')
        history = card.shared_history_snapshot.json()
        if (history.get('schema_version') != 1
                or history.get('kind') != 'frozen-shared-financial-history'
                or history.get('ledger_scope_id') != scope_id
                or not isinstance(history.get('reservation_sha256'), dict)
                or not isinstance(history.get('source_history'), list)):
            raise FinancialError('financial_shared_history_invalid')
    elif card.shared_history_snapshot is not None:
        raise FinancialError('financial_shared_history_invalid')
    day_grant_identity = None
    day_profile = binding.get('workflow_profile') in {_DAY_PROFILE_ID, _DAY_CHECKPOINTED_PROFILE_ID}
    has_day_authority = any((card.day_directive_source, card.day_scope_source, card.day_o9_budget_source,
        card.day_o16_ceiling_source, card.day_o32_ceiling_source, card.day_numeric_agreement_source))
    if week_freshness_verified:
        if (card.financial_policy_amendment is not None
                or card.continuation_authorization is not None
                or card.continuation_exposure_amendment is not None
                or ceiling(caps.project_eur) > Decimal('1010')
                or ceiling(caps.project_eur) != ceiling(str(week_project_ceiling_eur))
                or type(week_lifetime_cap_seconds) is not int
                or binding.get('lifetime_cap_seconds') != week_lifetime_cap_seconds
                or binding.get('week_workflow_lifetime_cap_seconds') != week_lifetime_cap_seconds):
            raise FinancialError('financial_week_authority_invalid')
    if week_freshness_verified:
        pass
    elif is_day and (day_profile or has_day_authority or ceiling(caps.project_eur) > Decimal('300')):
        day_grant_identity = _validate_day_authority(card, binding, scope_id=scope_id, now=now, end=end)
    elif is_cal:
        if (card.financial_policy_amendment is not None
                or card.continuation_authorization is not None
                or card.continuation_exposure_amendment is not None
                or card.continuation_resume_source is not None
                or card.continuation_budget_amendment is not None
                or card.continuation_timing_proposal is not None
                or card.continuation_ceiling_amendment is not None):
            raise FinancialError('financial_amendment_invalid')
        _validate_cal_approval(card, binding, now=now, end=end)
        decision = card.cal_replacement_decision
        if decision is not None and (decision.batch_id != card.batch_id
                or decision.stage_id != card.stage_id
                or decision.run_ids != binding.get('run_ids')
                or decision.normalized_cost_sha256 != binding.get('cost_sha256')):
            raise FinancialError('financial_scope_mismatch')
    elif card.financial_policy_amendment is not None:
        _validate_o2_amendment(card, now=now, end=end,
                               existing_authorization=existing_authorization)
    elif (card.continuation_authorization is not None
            or card.continuation_exposure_amendment is not None
            or card.continuation_resume_source is not None
            or card.continuation_budget_amendment is not None
            or card.continuation_timing_proposal is not None
            or card.continuation_ceiling_amendment is not None
            or card.continuation_total_ceiling_amendment is not None
            or card.continuation_working_allocation_amendment is not None):
        raise FinancialError('financial_amendment_invalid')
    elif ceiling(caps.project_eur) > 300:
        raise FinancialError('financial_ceiling_exceeded')
    if ceiling(caps.working_eur) + liability(caps.protected_eur) > ceiling(caps.project_eur):
        raise FinancialError('financial_ceiling_exceeded')
    for value in caps.providers_eur.values():
        ceiling(value)
    if week_freshness_verified:
        card.price.check(now, end, freshness_at=card.price.checked_at)
    else:
        card.price.check(now, end, freshness_at=quote_freshness_at)
    if card.price.sha256 != binding['cost_sha256']:
        raise FinancialError('financial_price_mismatch')
    prices = card.price.json()
    if (prices.get('currency') != 'USD' or prices.get('refresh_required_before_paid_execution', False)
            or prices.get('prices_checked_on') != stamp(card.price.checked_at).date().isoformat()):
        raise FinancialError('financial_price_mismatch')
    if week_freshness_verified:
        card.fx.check(now, end, freshness_at=card.fx.checked_at)
    else:
        card.fx.check(now, end, freshness_at=quote_freshness_at)
    fx = card.fx.json()
    # Canonical reviewed FX capture must agree with the card, not a free floating factor.
    if (any(fx.get(key) != card.fx.model_dump(mode='json')[key] for key in
           ('currency', 'budget_currency', 'conservative_eur_per_unit', 'official_urls'))
            or stamp(datetime.fromisoformat(fx['checked_at'])) != stamp(card.fx.checked_at)
            or stamp(datetime.fromisoformat(fx['valid_until'])) != stamp(card.fx.valid_until)):
        raise FinancialError('financial_fx_mismatch')
    if week_freshness_verified:
        card.external_liabilities.read()
        if stamp(card.external_liabilities.checked_at) > stamp(now) or stamp(card.external_liabilities.valid_until) < stamp(end):
            raise FinancialError("financial_external_liabilities_mismatch")
    else:
        card.external_liabilities.check(now, end, freshness_at=quote_freshness_at)
    other = card.external_liabilities.json()
    if (other.get('ledger_scope_id') != scope_id or other.get('currency') != 'EUR'
            or amount(other.get('gross_eur')) != amount(card.other_gross_eur)
            or amount(other.get('personal_cash_eur')) != amount(card.other_personal_cash_eur)
            or other.get('excludes_this_ledger') is not True):
        raise FinancialError('financial_external_liabilities_mismatch')
    if amount(card.other_personal_cash_eur) != amount(card.other_gross_eur):
        raise FinancialError('financial_external_liabilities_mismatch')
    amount(card.fx_card_fee_rate); amount(card.fixed_fees_eur)
    return source, card


def validate_paid_financial_plan(plan: Any, request: Any, *, scope_id: str, now: datetime) -> dict | None:
    """Also supports explicit synthetic accounting exercises without provider dispatch."""
    enabled = plan.execution_scope == 'paid_request' or bool(plan.financial_binding)
    if not enabled:
        return None
    try:
        binding = financial_binding(plan, request)
        end = stamp(now) + timedelta(seconds=request.lifetime_cap_seconds)
        paid_ref = plan.prerequisites['paid_authorization']
        week_receipt = plan.prerequisites.get("week_financial_freshness_receipt")
        week_authority = plan.prerequisites.get("week_plan_authority")
        if (getattr(request, "week_workflow_lifetime_cap_seconds", None) is not None
                and week_authority is None):
            raise FinancialError("financial_week_authority_required")
        frozen_reviewed = (isinstance(week_authority, Mapping)
            and isinstance(week_authority.get("financial_freshness_policy"), Mapping)
            and week_authority["financial_freshness_policy"].get("policy_id")
                == "week-frozen-reviewed-cost-v1")
        if week_authority is not None and week_receipt is None and not frozen_reviewed:
            raise FinancialError("financial_week_freshness_invalid")
        if week_receipt is not None:
            if not isinstance(week_authority, Mapping) or not isinstance(week_receipt, Mapping):
                raise FinancialError("financial_week_freshness_invalid")
            if (week_authority.get("financial_freshness_receipt_path") != week_receipt.get("path")
                    or week_authority.get("financial_freshness_receipt_sha256") != week_receipt.get("sha256")
                    or week_authority.get("entry_id") != week_receipt.get("entry_id")):
                raise FinancialError("financial_week_freshness_invalid")
        source, card = validate_authority(paid_ref, binding=binding,
                                         scope_id=scope_id, now=now, end=end,
                                         week_authority_ref=week_authority if week_authority is not None else None)
        if ((week_receipt is not None and card.week_scope_source is None)
                or (week_receipt is None and card.week_scope_source is not None and not frozen_reviewed)):
            raise FinancialError("financial_week_scope_invalid")
        rate = amount(card.fx.conservative_eur_per_unit) * (1 + amount(card.fx_card_fee_rate))
        if any(e['priced_on'] != stamp(card.price.checked_at).date().isoformat()
               for e in plan.cost_envelopes.values()):
            raise FinancialError('financial_price_mismatch')
        by_provider = {p: str(provider_liability(e['components'], rate, amount(card.fixed_fees_eur)))
                       for p, e in plan.cost_envelopes.items()}
        gross = sum((amount(v) for v in by_provider.values()), Decimal(0))
        if week_receipt is not None:
            if card.week_scope_source is None:
                raise FinancialError("financial_week_scope_missing")
            try:
                week_scope = card.week_scope_source._json_for_validation()
                entry_id = week_receipt.get("entry_id")
                rows = [row for row in week_scope.get("entry_costs", [])
                    if isinstance(row, Mapping) and row.get("entry_id") == entry_id]
                expected_entry = {
                    "entry_id": entry_id,
                    "campaign_id": request.campaign_id,
                    "config_id": request.config_id,
                    "config_sha256": plan.resolved_campaign.config_source.sha256,
                    "binding_sha256": digest(binding),
                    "provider_costs_eur": {key: value for key, value in sorted(by_provider.items())},
                }
                if len(rows) != 1 or rows[0] != expected_entry:
                    raise FinancialError("financial_week_scope_entry_mismatch")
            except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
                if isinstance(exc, FinancialError):
                    raise
                raise FinancialError("financial_week_scope_invalid") from exc
        if (card.cal_approval is not None or card.cal_replacement_decision is not None) and gross > Decimal('9.44'):
            raise FinancialError('financial_scope_ceiling_exceeded')
        day_grant_identity = None
        if (str(request.mode).rsplit('.', 1)[-1].lower() == 'diagnostic_day'
                and (card.day_scope_source is not None
                    or binding.get('workflow_profile') in {_DAY_PROFILE_ID, _DAY_CHECKPOINTED_PROFILE_ID}
                    or ceiling(card.caps.project_eur) > Decimal('300'))):
            day_grant_identity = _validate_day_authority(card, binding, scope_id=scope_id,
                now=stamp(now), end=stamp(now) + timedelta(seconds=request.lifetime_cap_seconds))
            day_scope = card.day_scope_source.json()
            actual_provider_costs = {key: str(amount(value)) for key, value in by_provider.items()}
            day_archive = amount(day_scope.get('archive_cost_eur'))
            day_case_total = gross + day_archive
            if (day_scope.get('provider_costs_eur') != actual_provider_costs
                    or day_case_total != amount(day_scope.get('case_total_eur'))
                    or day_archive > amount(card.other_gross_eur)
                    or day_archive > amount(card.other_personal_cash_eur)
                    or day_case_total > amount(day_scope.get('case_limit_eur'))
                    or day_case_total > ceiling(card.caps.run_eur)
                    or day_case_total > ceiling(card.caps.batch_eur)
                    or day_case_total > ceiling(card.caps.stage_eur)):
                raise FinancialError('financial_day_cost_mismatch')
        if gross > ceiling(card.caps.run_eur):
            raise FinancialError('financial_run_ceiling_exceeded')
        if gross + liability(card.other_personal_cash_eur) > ceiling(card.caps.personal_cash_eur):
            raise FinancialError('financial_cash_ceiling_exceeded')
        if (gross + liability(card.other_gross_eur) > ceiling(card.caps.working_eur)
                or gross + liability(card.other_gross_eur) + liability(card.caps.protected_eur)
                > ceiling(card.caps.project_eur)):
            raise FinancialError('financial_project_ceiling_exceeded')
        if gross > ceiling(card.caps.batch_eur) or gross > ceiling(card.caps.stage_eur):
            raise FinancialError('financial_scope_ceiling_exceeded')
        if any(amount(v) > ceiling(card.caps.providers_eur[p]) for p, v in by_provider.items()):
            raise FinancialError('financial_provider_ceiling_exceeded')
        snapshot = {'authority': source.model_dump(), 'binding': binding, 'batch_id': card.batch_id,
            'stage_id': card.stage_id, 'caps': card.caps.model_dump(), 'rate': str(rate),
            'gross_eur': str(gross), 'cash_eur': str(gross), 'providers_eur': by_provider,
            'external_gross_eur': str(liability(card.other_gross_eur)),
            'external_cash_eur': str(liability(card.other_personal_cash_eur)), 'scope_id': scope_id}
        if card.shared_history_snapshot is not None:
            snapshot['shared_history_snapshot'] = card.shared_history_snapshot.model_dump(mode='json')
        if day_grant_identity is not None:
            snapshot['day_grant_identity_sha256'] = day_grant_identity
        if week_authority is not None and (week_receipt is not None or frozen_reviewed):
            snapshot['week_plan_authority'] = week_authority
            if week_receipt is not None:
                snapshot['week_freshness_receipt'] = week_receipt
        if card.financial_policy_amendment is not None:
            snapshot['financial_policy_amendment'] = card.financial_policy_amendment.model_dump()
        if card.continuation_authorization is not None:
            snapshot['continuation_authorization'] = card.continuation_authorization.model_dump()
        if card.continuation_exposure_amendment is not None:
            snapshot['continuation_exposure_amendment'] = card.continuation_exposure_amendment.model_dump()
        if card.continuation_resume_source is not None:
            snapshot['continuation_resume_source'] = card.continuation_resume_source.model_dump()
        if card.continuation_budget_amendment is not None:
            snapshot['continuation_budget_amendment'] = card.continuation_budget_amendment.model_dump()
        if card.continuation_timing_proposal is not None:
            snapshot['continuation_timing_proposal'] = card.continuation_timing_proposal.model_dump()
        if card.continuation_ceiling_amendment is not None:
            snapshot['continuation_ceiling_amendment'] = card.continuation_ceiling_amendment.model_dump()
        if card.continuation_total_ceiling_amendment is not None:
            snapshot['continuation_total_ceiling_amendment'] = (
                card.continuation_total_ceiling_amendment.model_dump())
        if card.continuation_working_allocation_amendment is not None:
            snapshot['continuation_working_allocation_amendment'] = (
                card.continuation_working_allocation_amendment.model_dump())
        if card.cal_approval is not None:
            snapshot['cal_approval'] = card.cal_approval.model_dump()
            snapshot['cal_ceiling_amendment'] = card.cal_ceiling_amendment.model_dump()
            snapshot['cal_prior_budget_amendment'] = card.cal_prior_budget_amendment.model_dump()
        if card.cal_replacement_decision is not None:
            snapshot['cal_replacement_decision'] = card.cal_replacement_decision.model_dump(mode='json')
            snapshot['cal_ceiling_amendment'] = card.cal_ceiling_amendment.model_dump()
            snapshot['cal_prior_budget_amendment'] = card.cal_prior_budget_amendment.model_dump()
        if plan.execution_scope == 'paid_request':
            require_transfer_capability(plan.cost_envelopes)
        return snapshot
    except FinancialError:
        raise
    except (ValueError, TypeError, KeyError, OSError, AttributeError) as exc:
        raise FinancialError('financial_authorization_invalid') from exc


def has_explicit_eur_reserve_release(snapshot: Mapping[str, Any] | None, *, now: datetime) -> bool:
    """Whether the source-bound, currently valid card changes the reserve split."""
    if not isinstance(snapshot, Mapping):
        return False
    try:
        # A snapshot's caps are not authority by themselves. Re-read the human-
        # owned card and require exact scope and typed-cap agreement.
        source = Source.model_validate(snapshot['authority'])
        card = FinancialAuthorization.model_validate(source.json())
        caps = Caps.model_validate(snapshot['caps'])
        if card.continuation_authorization is not None:
            _validate_o2_amendment(card, now=now, end=now, existing_authorization=True)
            return False
        if card.financial_policy_amendment is not None:
            _validate_o2_amendment(card, now=now, end=now)
        elif ceiling(caps.project_eur) > Decimal('300'):
            return False
        return (snapshot.get('scope_id') == card.ledger_scope_id
                and caps == card.caps
                and stamp(card.approved_at) <= stamp(now)
                and stamp(card.valid_from) <= stamp(now) < stamp(card.valid_until)
                and ceiling(caps.project_eur) <= Decimal('400')
                and ceiling(caps.working_eur) + liability(caps.protected_eur)
                <= ceiling(caps.project_eur)
                and ceiling(caps.working_eur) > Decimal('250')
                and liability(caps.protected_eur) < Decimal('50'))
    except (FinancialError, ValueError, TypeError, KeyError):
        return False


def _has_source_bound_o3_continuation(snapshot: Mapping[str, Any] | None, *, now: datetime) -> bool:
    """Permit O3 to use EUR ledger caps without misrepresenting a new reserve release."""
    if not isinstance(snapshot, Mapping):
        return False
    try:
        source = Source.model_validate(snapshot['authority'])
        card = FinancialAuthorization.model_validate(source.json())
        continuation = Source.model_validate(snapshot['continuation_authorization'])
        amendment = Source.model_validate(snapshot['financial_policy_amendment'])
        exposure_amendment = (Source.model_validate(snapshot['continuation_exposure_amendment'])
            if snapshot.get('continuation_exposure_amendment') is not None else None)
        budget_amendment = (Source.model_validate(snapshot['continuation_budget_amendment'])
            if snapshot.get('continuation_budget_amendment') is not None else None)
        timing_proposal = (Source.model_validate(snapshot['continuation_timing_proposal'])
            if snapshot.get('continuation_timing_proposal') is not None else None)
        resume_source = (Source.model_validate(snapshot['continuation_resume_source'])
            if snapshot.get('continuation_resume_source') is not None else None)
        ceiling_amendment = (Source.model_validate(snapshot['continuation_ceiling_amendment'])
            if snapshot.get('continuation_ceiling_amendment') is not None else None)
        total_ceiling_amendment = (Source.model_validate(snapshot['continuation_total_ceiling_amendment'])
            if snapshot.get('continuation_total_ceiling_amendment') is not None else None)
        working_allocation_amendment = (Source.model_validate(
            snapshot['continuation_working_allocation_amendment'])
            if snapshot.get('continuation_working_allocation_amendment') is not None else None)
        caps = Caps.model_validate(snapshot['caps'])
        if (card.continuation_authorization != continuation
                or card.financial_policy_amendment != amendment
                or continuation.sha256 != _O3_CONTINUATION_SHA256
                or amendment.sha256 != _O2_AMENDMENT_SHA256
                or exposure_amendment != card.continuation_exposure_amendment
                or budget_amendment != card.continuation_budget_amendment
                or timing_proposal != card.continuation_timing_proposal
                or resume_source != card.continuation_resume_source
                or ceiling_amendment != card.continuation_ceiling_amendment
                or total_ceiling_amendment != card.continuation_total_ceiling_amendment
                or working_allocation_amendment != card.continuation_working_allocation_amendment
                or caps != card.caps
                or snapshot.get('batch_id') != card.batch_id
                or snapshot.get('stage_id') != card.stage_id
                or snapshot.get('scope_id') != card.ledger_scope_id):
            return False
        if working_allocation_amendment is not None:
            validate_continuation_working_allocation_source(
                working_allocation_amendment,
                total_ceiling_amendment=card.continuation_total_ceiling_amendment,
                prior_budget_amendment=card.continuation_budget_amendment,
                prior_ceiling_amendment=card.continuation_ceiling_amendment)
        _validate_o2_amendment(card, now=now, end=now, existing_authorization=True)
        return True
    except (FinancialError, ValueError, TypeError, KeyError):
        return False


def has_cal_financial_authority(snapshot: Mapping[str, Any] | None, *, now: datetime) -> bool:
    """Validate the separate one-CAL card used by source-bound funding checks."""
    if not isinstance(snapshot, Mapping):
        return False
    try:
        source = Source.model_validate(snapshot['authority'])
        card = FinancialAuthorization.model_validate(source.json())
        binding = card.entries[0]
        _validate_cal_approval(card, binding, now=now, end=now)
        return ((snapshot.get('cal_approval') == (card.cal_approval.model_dump(mode='json')
                        if card.cal_approval is not None else None))
                and snapshot.get('cal_replacement_decision') == (
                    card.cal_replacement_decision.model_dump(mode='json')
                    if card.cal_replacement_decision is not None else None)
                and snapshot.get('cal_ceiling_amendment') == card.cal_ceiling_amendment.model_dump(mode='json')
                and snapshot.get('cal_prior_budget_amendment') == card.cal_prior_budget_amendment.model_dump(mode='json')
                and snapshot.get('continuation_total_ceiling_amendment') ==
                    card.continuation_total_ceiling_amendment.model_dump(mode='json')
                and snapshot.get('scope_id') == card.ledger_scope_id
                and snapshot.get('batch_id') == card.batch_id
                and snapshot.get('stage_id') == card.stage_id)
    except (FinancialError, ValueError, TypeError, KeyError, IndexError):
        return False


def has_cal_cost_source(snapshot: Mapping[str, Any] | None, *, now: datetime) -> bool:
    """Recognize only the non-authorizing CAL proposal source chain for DRAFTs."""
    if not isinstance(snapshot, Mapping):
        return False
    try:
        ceiling_ref = Source.model_validate(snapshot['cal_ceiling_amendment'])
        prior_ref = Source.model_validate(snapshot['cal_prior_budget_amendment'])
        total_ceiling_ref = Source.model_validate(snapshot['continuation_total_ceiling_amendment'])
        if prior_ref.sha256 != _O9_BUDGET_AMENDMENT_SHA256:
            return False
        validate_o16_ceiling_amendment_source(ceiling_ref, prior_budget_amendment=prior_ref)
        validate_o32_total_ceiling_amendment_source(total_ceiling_ref,
            prior_budget_amendment=prior_ref, prior_ceiling_amendment=ceiling_ref)
        return (snapshot.get('kind') == 'non-authorizing-cal-s1-cost-proposal'
                and snapshot.get('reserve_release_eur') == '0'
                and snapshot.get('scope_id') and snapshot.get('batch_id'))
    except (FinancialError, ValueError, TypeError, KeyError):
        return False


def has_o3_continuation_cost_source(snapshot: Mapping[str, Any] | None, *, now: datetime) -> bool:
    """Validate source-bound, non-authorizing planning refs without granting paid admission."""
    if not isinstance(snapshot, Mapping):
        return False
    try:
        continuation = Source.model_validate(snapshot['continuation_authorization'])
        correction = Source.model_validate(snapshot['legacy_usd_guard_correction'])
        exposure_amendment = (Source.model_validate(snapshot['continuation_exposure_amendment'])
            if snapshot.get('continuation_exposure_amendment') is not None else None)
        budget_amendment = (Source.model_validate(snapshot['continuation_budget_amendment'])
            if snapshot.get('continuation_budget_amendment') is not None else None)
        timing_proposal = (Source.model_validate(snapshot['continuation_timing_proposal'])
            if snapshot.get('continuation_timing_proposal') is not None else None)
        resume_source = (Source.model_validate(snapshot['continuation_resume_source'])
            if snapshot.get('continuation_resume_source') is not None else None)
        ceiling_amendment = (Source.model_validate(snapshot['continuation_ceiling_amendment'])
            if snapshot.get('continuation_ceiling_amendment') is not None else None)
        total_ceiling_amendment = (Source.model_validate(snapshot['continuation_total_ceiling_amendment'])
            if snapshot.get('continuation_total_ceiling_amendment') is not None else None)
        working_allocation_amendment = (Source.model_validate(
            snapshot['continuation_working_allocation_amendment'])
            if snapshot.get('continuation_working_allocation_amendment') is not None else None)
        price_source = None
        if timing_proposal is not None:
            timing_payload = timing_proposal._json_for_validation()
            if (timing_proposal.sha256 == _O21_TIMING_PROPOSAL_SHA256
                    or timing_payload.get('kind') == 'derived-bounded-successor-timing-proposal-v2'):
                # The draft path already binds the raw quote to this timing
                # Source; rederive it for this independent funding predicate.
                price_source = Source.model_validate(timing_payload['fresh_price_readback'])
        scope_id = snapshot.get('scope_id')
        if not isinstance(scope_id, str) or not scope_id.strip():
            return False
        validate_o3_continuation_source(continuation, now=now, end=now,
            resume_source=resume_source,
            budget_amendment=budget_amendment, timing_proposal=timing_proposal,
            ceiling_amendment=ceiling_amendment,
            retry_scope=exposure_amendment, price_source=price_source)
        if ceiling_amendment is not None:
            if budget_amendment is None:
                return False
            validate_o16_ceiling_amendment_source(ceiling_amendment,
                prior_budget_amendment=budget_amendment)
        if working_allocation_amendment is not None:
            if (total_ceiling_amendment is None or budget_amendment is None
                    or ceiling_amendment is None):
                return False
            validate_continuation_working_allocation_source(working_allocation_amendment,
                total_ceiling_amendment=total_ceiling_amendment,
                prior_budget_amendment=budget_amendment,
                prior_ceiling_amendment=ceiling_amendment)
        validate_o3_legacy_usd_guard_source(correction)
        if exposure_amendment is not None:
            validate_o4_retry_cap_removal_source(exposure_amendment)
        if any(value is None for value in (budget_amendment, timing_proposal, resume_source)) != all(
                value is None for value in (budget_amendment, timing_proposal, resume_source)):
            return False
        if budget_amendment is not None and exposure_amendment is None:
            return False
        return True
    except (FinancialError, ValueError, TypeError, KeyError):
        return False


def has_day_financial_authority(snapshot: Mapping[str, Any] | None, *, now: datetime) -> bool:
    """Recognize only a fully revalidated, exact DAY card snapshot for the legacy USD guard."""
    if not isinstance(snapshot, Mapping):
        return False
    try:
        authority = Source.model_validate(snapshot["authority"])
        reference = {"source_path": authority.path, "source_sha256": authority.sha256}
        binding = snapshot["binding"]
        scope_id = snapshot["scope_id"]
        if not isinstance(binding, Mapping) or not isinstance(scope_id, str) or not scope_id:
            return False
        lifetime = binding.get("lifetime_cap_seconds")
        if isinstance(lifetime, bool) or not isinstance(lifetime, int) or lifetime <= 0:
            return False
        end = stamp(now) + timedelta(seconds=lifetime)
        source, card = validate_authority(reference, binding=binding, scope_id=scope_id,
            now=now, end=end)
        grant_id = _validate_day_authority(card, binding, scope_id=scope_id, now=now, end=end)
        return (
            str(binding.get("mode", "")).rsplit(".", 1)[-1].lower() == "diagnostic_day"
            and snapshot.get("authority") == source.model_dump()
            and snapshot.get("caps") is not None
            and Caps.model_validate(snapshot["caps"]) == card.caps
            and snapshot.get("scope_id") == card.ledger_scope_id
            and snapshot.get("batch_id") == card.batch_id
            and snapshot.get("stage_id") == card.stage_id
            and snapshot.get("day_grant_identity_sha256") == grant_id
            and snapshot.get("shared_history_snapshot") ==
                card.shared_history_snapshot.model_dump(mode="json")
        )
    except (FinancialError, ValueError, TypeError, KeyError, OSError, AttributeError):
        return False

def has_source_bound_week_project_authority(snapshot: Mapping[str, Any] | None, *, now: datetime) -> bool:
    """Whether the exact complete WEEK authority permits bypassing only legacy USD300."""
    if not isinstance(snapshot, Mapping):
        return False
    try:
        from .week_plan_authority import (AUTHORITY_TYPE, MAX_WEEK_PROJECT_CEILING_EUR,
            validate_financial_freshness_receipt)
        authority_ref = snapshot.get("week_plan_authority")
        receipt_ref = snapshot.get("week_freshness_receipt")
        if not isinstance(authority_ref, Mapping):
            return False
        card_source = Source.model_validate(snapshot["authority"])
        card = FinancialAuthorization.model_validate(card_source.json())
        project = ceiling(card.caps.project_eur)
        authority_path = Path(str(authority_ref.get("path", ""))).absolute()
        authority_raw = authority_path.read_bytes()
        if hashlib.sha256(authority_raw).hexdigest() != authority_ref.get("sha256"):
            return False
        authority = json.loads(authority_raw)
        approved_entries = authority.get("campaign_entries")
        card_entries = card.entries
        approved_campaign_ids = ([row.get("campaign_id") for row in approved_entries
            if isinstance(row, Mapping)] if isinstance(approved_entries, list) else [])
        card_campaign_ids = [row.get("campaign_id") for row in card_entries if isinstance(row, Mapping)]
        if (card.financial_policy_amendment is not None or card.continuation_authorization is not None
                or authority.get("authority_type") != AUTHORITY_TYPE
                or authority.get("approval_status") != "approved"
                or authority.get("authority_id") != authority_ref.get("authority_id")
                or card.stage_id != authority_ref.get("stage_id")
                or card.ledger_scope_id != snapshot.get("scope_id")
                or len(card.entries) != 56 or card.approved_run_count != 168
                or not isinstance(approved_entries, list)
                or len(approved_entries) != 56 or len(approved_campaign_ids) != 56
                or len(set(approved_campaign_ids)) != 56
                or len(card_campaign_ids) != 56 or len(set(card_campaign_ids)) != 56
                or set(approved_campaign_ids) != set(card_campaign_ids)
                or project <= Decimal("300") or project > Decimal(str(MAX_WEEK_PROJECT_CEILING_EUR))
                or project != ceiling(str(authority_ref.get("approved_project_ceiling_eur")))):
            return False
        if (authority.get("authority_type") != AUTHORITY_TYPE
                or authority.get("approval_status") != "approved"
                or authority.get("stage_id") != card.stage_id
                or authority.get("financial_source_sha256") != card_source.sha256
                or authority.get("campaign_entries") != approved_entries
                or authority.get("approved_project_ceiling_eur") != authority_ref.get("approved_project_ceiling_eur")):
            return False
        end = stamp(now) + timedelta(seconds=int(authority_ref.get("workflow_lifetime_cap_seconds", 0)))
        policy = authority_ref.get("financial_freshness_policy")
        if (isinstance(policy, Mapping)
                and policy.get("policy_id") == "week-frozen-reviewed-cost-v1"):
            from .week_plan_authority import validate_frozen_reviewed_price_policy
            authority_doc = json.loads(authority_path.read_text(encoding="utf-8"))
            validate_frozen_reviewed_price_policy(policy, authority=authority_doc,
                card=card, now=now, end=end)
        else:
            if not isinstance(receipt_ref, Mapping):
                return False
            entry_id = authority_ref.get("entry_id")
            if receipt_ref.get("entry_id") != entry_id:
                return False
            validate_financial_freshness_receipt(receipt_path=Path(str(receipt_ref.get("path", ""))),
                receipt_sha256=str(receipt_ref.get("sha256", "")), authority_ref=dict(authority_ref),
                entry_id=str(entry_id), now=now, end=end)
        return True
    except (FinancialError, OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def legacy_usd_budget_exceeded(commitment: Decimal, snapshot: Mapping[str, Any] | None,
                               *, now: datetime) -> bool:
    """Apply the historical USD split unless the current source card replaces it."""
    if has_explicit_eur_reserve_release(snapshot, now=now):
        return False
    if _has_source_bound_o3_continuation(snapshot, now=now):
        return False
    if has_cal_financial_authority(snapshot, now=now):
        return False
    if has_day_financial_authority(snapshot, now=now):
        return False
    if has_source_bound_week_project_authority(snapshot, now=now):
        return False
    return commitment > Decimal('250') or commitment + Decimal('50') > Decimal('300')


def _o3_epoch_group_keys(groups: Mapping[tuple[str, str], list[tuple[str, Mapping[str, Any]]]],
                         candidate_key: tuple[str, str]) -> set[tuple[str, str]]:
    """Select O1/O2 anchors and O3-authorized stages without reclassifying old family cards."""
    anchors = {key for key in groups if key in _O3_EPOCH_ANCHORS}
    for key, rows in groups.items():
        if key == candidate_key or key in _O3_EPOCH_ANCHORS:
            continue
        first_financial = rows[0][1].get('financial', {}) if rows else {}
        continuation_ref = first_financial.get('continuation_authorization')
        if continuation_ref is None:
            continue
        try:
            continuation = Source.model_validate(continuation_ref)
        except (TypeError, ValueError):
            raise FinancialError('financial_continuation_history_invalid') from None
        if continuation.sha256 != _O3_CONTINUATION_SHA256:
            raise FinancialError('financial_continuation_history_invalid')
        anchors.add(key)
    return anchors


def _validate_o3_continuation_history(state: Mapping[str, Any], snapshot: Mapping[str, Any]) -> None:
    """Require the actual closed O1/O2 ledger history before an O3 card can use the shared family."""
    reservations = state.get('reservations')
    if not isinstance(reservations, Mapping):
        raise FinancialError('financial_continuation_history_invalid')
    candidate_authority = snapshot.get('authority', {}).get('sha256')
    candidate_stage = snapshot.get('stage_id')
    candidate_scope = snapshot.get('scope_id')
    candidate_source = snapshot.get('continuation_authorization')
    candidate_exposure_source = snapshot.get('continuation_exposure_amendment')
    candidate_budget_source = snapshot.get('continuation_budget_amendment')
    candidate_ceiling_source = snapshot.get('continuation_ceiling_amendment')
    candidate_total_ceiling_source = snapshot.get('continuation_total_ceiling_amendment')
    candidate_working_allocation_source = snapshot.get('continuation_working_allocation_amendment')
    candidate_timing_source = snapshot.get('continuation_timing_proposal')
    candidate_resume_source = snapshot.get('continuation_resume_source')
    if (not isinstance(candidate_authority, str) or not isinstance(candidate_stage, str)
            or not isinstance(candidate_scope, str) or not isinstance(candidate_source, Mapping)
            or candidate_source.get('sha256') != _O3_CONTINUATION_SHA256
            or snapshot.get('batch_id') != _O2_FIXED_FAMILY_BATCH_ID):
        raise FinancialError('financial_continuation_history_invalid')
    if candidate_exposure_source is not None:
        try:
            validate_o4_retry_cap_removal_source(Source.model_validate(candidate_exposure_source))
        except (FinancialError, TypeError, ValueError):
            raise FinancialError('financial_continuation_history_invalid') from None
    candidate_o9_sources = (candidate_resume_source, candidate_budget_source, candidate_timing_source)
    if any(value is None for value in candidate_o9_sources) != all(value is None for value in candidate_o9_sources):
        raise FinancialError('financial_continuation_history_invalid')
    if candidate_budget_source is not None and candidate_resume_source is not None:
        try:
            resume_ref = Source.model_validate(candidate_resume_source)
            budget_ref = Source.model_validate(candidate_budget_source)
            timing_ref = Source.model_validate(candidate_timing_source)
            validate_o9_resume_source(resume_ref)
            validate_o9_budget_amendment_source(budget_ref)
            candidate_card = (FinancialAuthorization.model_validate(
                Source.model_validate(snapshot['authority']).json())
                if timing_ref.sha256 != _O9_TIMING_PROPOSAL_SHA256 else None)
            validate_continuation_timing_proposal_source(timing_ref,
                budget_amendment=budget_ref, resume_source=resume_ref,
                ceiling_amendment=(Source.model_validate(candidate_ceiling_source)
                    if candidate_ceiling_source is not None else None),
                retry_scope=(Source.model_validate(candidate_exposure_source)
                    if candidate_exposure_source is not None else None),
                price_source=(candidate_card.price if candidate_card is not None else None),
                now=(candidate_card.approved_at if candidate_card is not None else datetime.now(timezone.utc)),
                end=(candidate_card.valid_until if candidate_card is not None else datetime.now(timezone.utc)),
                existing_authorization=True)
        except (FinancialError, TypeError, ValueError):
            raise FinancialError('financial_continuation_history_invalid') from None
    if candidate_ceiling_source is not None:
        try:
            if candidate_budget_source is None:
                raise FinancialError('financial_continuation_history_invalid')
            validate_o16_ceiling_amendment_source(Source.model_validate(candidate_ceiling_source),
                prior_budget_amendment=Source.model_validate(candidate_budget_source))
        except (FinancialError, TypeError, ValueError):
            raise FinancialError('financial_continuation_history_invalid') from None
    if candidate_working_allocation_source is not None:
        try:
            candidate_card = FinancialAuthorization.model_validate(
                Source.model_validate(snapshot['authority']).json())
            working_ref = Source.model_validate(candidate_working_allocation_source)
            total_ref = Source.model_validate(candidate_total_ceiling_source)
            budget_ref = Source.model_validate(candidate_budget_source)
            ceiling_ref = Source.model_validate(candidate_ceiling_source)
            if candidate_card.continuation_working_allocation_amendment != working_ref:
                raise FinancialError('financial_continuation_history_invalid')
            validate_continuation_working_allocation_source(working_ref,
                total_ceiling_amendment=total_ref,
                prior_budget_amendment=budget_ref,
                prior_ceiling_amendment=ceiling_ref)
        except (FinancialError, TypeError, ValueError, KeyError):
            raise FinancialError('financial_continuation_history_invalid') from None
    elif candidate_total_ceiling_source is not None:
        try:
            candidate_card = FinancialAuthorization.model_validate(
                Source.model_validate(snapshot['authority']).json())
            if candidate_card.continuation_working_allocation_amendment is not None:
                raise FinancialError('financial_continuation_history_invalid')
        except (FinancialError, TypeError, ValueError, KeyError):
            raise FinancialError('financial_continuation_history_invalid') from None

    family: list[tuple[str, Mapping[str, Any]]] = []
    for reservation_id, record in reservations.items():
        if not isinstance(record, Mapping):
            raise FinancialError('financial_continuation_history_invalid')
        financial = record.get('financial')
        if not isinstance(financial, Mapping):
            raise FinancialError('financial_legacy_liability_unconverted')
        if financial.get('batch_id') == _O2_FIXED_FAMILY_BATCH_ID:
            if financial.get('scope_id') != candidate_scope:
                raise FinancialError('financial_continuation_history_invalid')
            family.append((reservation_id, record))

    groups: dict[tuple[str, str], list[tuple[str, Mapping[str, Any]]]] = {}
    for reservation_id, record in family:
        financial = record['financial']
        authority = financial.get('authority', {})
        authority_sha = authority.get('sha256') if isinstance(authority, Mapping) else None
        stage_id = financial.get('stage_id')
        if not isinstance(authority_sha, str) or not isinstance(stage_id, str):
            raise FinancialError('financial_continuation_history_invalid')
        groups.setdefault((authority_sha, stage_id), []).append((reservation_id, record))

    candidate_key = (candidate_authority, candidate_stage)
    # The EUR48 continuation epoch is deliberately narrower than the fixed
    # family. Historical cards remain in the normal shared-finance/high-water
    # calculation, but only the two pinned O1/O2 cards and O3-bound cards
    # contribute authorized stage allocations to this epoch.
    candidate_rows = groups.get(candidate_key, [])
    base_allocations: list[Decimal] = []
    continuation_allocations: list[Decimal] = []
    all_runs: set[str] = set()

    def card_for_group(key: tuple[str, str], rows: list[tuple[str, Mapping[str, Any]]], *, predecessor: bool):
        authority_sha, stage_id = key
        if (len(rows) != 2 if predecessor else not 1 <= len(rows) <= 2):
            raise FinancialError('financial_continuation_history_invalid')
        first = rows[0][1]['financial']
        authority_ref = Source.model_validate(first['authority'])
        if authority_ref.sha256 != authority_sha:
            raise FinancialError('financial_continuation_history_invalid')
        raw = authority_ref._json_for_validation()
        card = FinancialAuthorization.model_validate(raw)
        for _, row_record in rows:
            validate_o32_financial_snapshot_binding(row_record['financial'], card)
        if (card.batch_id != _O2_FIXED_FAMILY_BATCH_ID or card.stage_id != stage_id
                or card.ledger_scope_id != candidate_scope
                or len(card.entries) != 2 or card.approved_run_count != 6
                or {entry.get('priority') for entry in card.entries} != {'P0', 'P1'}
                or {entry.get('config_id'): entry.get('priority') for entry in card.entries} != _O3_CONFIG_PRIORITIES
                or {entry.get('mode') for entry in card.entries} != {'acceptance'}
                or len({entry.get('scheduled_start') for entry in card.entries}) != 1
                or any(entry.get('lifetime_cap_seconds') != 4200
                       or set(entry.get('run_ids', {})) != {'aws', 'azure', 'gcp'}
                       or len(set(entry.get('run_ids', {}).values())) != 3
                       for entry in card.entries)
                or len({run for entry in card.entries for run in entry['run_ids'].values()}) != 6):
            raise FinancialError('financial_continuation_history_invalid')
        is_anchor = key in _O3_EPOCH_ANCHORS
        is_continuation = card.continuation_authorization is not None
        if predecessor and (is_anchor == is_continuation):
            raise FinancialError('financial_continuation_history_invalid')
        if is_continuation and card.continuation_authorization.sha256 != _O3_CONTINUATION_SHA256:
            raise FinancialError('financial_continuation_history_invalid')
        card_exposure_source = card.continuation_exposure_amendment
        if card_exposure_source is not None:
            try:
                validate_o4_retry_cap_removal_source(card_exposure_source)
            except FinancialError:
                raise FinancialError('financial_continuation_history_invalid') from None
        card_budget_source = card.continuation_budget_amendment
        card_ceiling_source = card.continuation_ceiling_amendment
        card_total_ceiling_source = card.continuation_total_ceiling_amendment
        card_working_allocation_source = card.continuation_working_allocation_amendment
        card_timing_source = card.continuation_timing_proposal
        card_resume_source = card.continuation_resume_source
        card_o9_sources = (card_resume_source, card_budget_source, card_timing_source)
        if any(value is None for value in card_o9_sources) != all(value is None for value in card_o9_sources):
            raise FinancialError('financial_continuation_history_invalid')
        if card_budget_source is not None and card_resume_source is not None:
            try:
                validate_o9_resume_source(card_resume_source)
                validate_o9_budget_amendment_source(card_budget_source)
                validate_continuation_timing_proposal_source(card_timing_source,
                    budget_amendment=card_budget_source, resume_source=card_resume_source,
                    ceiling_amendment=card_ceiling_source,
                    retry_scope=card_exposure_source, price_source=card.price,
                    now=card.approved_at, end=card.valid_until,
                    existing_authorization=True)
            except FinancialError:
                raise FinancialError('financial_continuation_history_invalid') from None
        if card_ceiling_source is not None:
            try:
                if card_budget_source is None:
                    raise FinancialError('financial_continuation_history_invalid')
                validate_o16_ceiling_amendment_source(card_ceiling_source,
                    prior_budget_amendment=card_budget_source)
            except FinancialError:
                raise FinancialError('financial_continuation_history_invalid') from None
        if card_working_allocation_source is not None:
            try:
                if card_budget_source is None or card_ceiling_source is None or card_total_ceiling_source is None:
                    raise FinancialError('financial_continuation_history_invalid')
                validate_continuation_working_allocation_source(
                    card_working_allocation_source,
                    total_ceiling_amendment=card_total_ceiling_source,
                    prior_budget_amendment=card_budget_source,
                    prior_ceiling_amendment=card_ceiling_source)
            except FinancialError:
                raise FinancialError('financial_continuation_history_invalid') from None
        if amount(card.caps.stage_eur) != Decimal('16'):
            raise FinancialError('financial_continuation_history_invalid')
        if (card.caps.project_eur != first['caps'].get('project_eur')
                or card.caps.model_dump(mode='json') != first.get('caps')
                or ((card.continuation_authorization.model_dump(mode='json')
                     if card.continuation_authorization is not None else None)
                    != first.get('continuation_authorization'))
                or ((card_exposure_source.model_dump(mode='json')
                     if card_exposure_source is not None else None)
                    != first.get('continuation_exposure_amendment'))
                or ((card.financial_policy_amendment.model_dump(mode='json')
                     if card.financial_policy_amendment is not None else None)
                    != first.get('financial_policy_amendment'))
                or ((card_budget_source.model_dump(mode='json')
                     if card_budget_source is not None else None)
                    != first.get('continuation_budget_amendment'))
                or ((card_timing_source.model_dump(mode='json')
                     if card_timing_source is not None else None)
                    != first.get('continuation_timing_proposal'))
                or ((card_resume_source.model_dump(mode='json')
                     if card_resume_source is not None else None)
                    != first.get('continuation_resume_source'))
                or ((card_ceiling_source.model_dump(mode='json')
                     if card_ceiling_source is not None else None)
                    != first.get('continuation_ceiling_amendment'))
                or ((card_total_ceiling_source.model_dump(mode='json')
                     if card_total_ceiling_source is not None else None)
                    != first.get('continuation_total_ceiling_amendment'))
                or ((card_working_allocation_source.model_dump(mode='json')
                     if card_working_allocation_source is not None else None)
                    != first.get('continuation_working_allocation_amendment'))
                or any(row[1]['financial'].get('batch_id') != card.batch_id
                       or row[1]['financial'].get('stage_id') != card.stage_id
                       or row[1]['financial'].get('authority', {}).get('sha256') != authority_sha
                       or row[1]['financial'].get('caps') != card.caps.model_dump(mode='json')
                       or row[1]['financial'].get('continuation_exposure_amendment')
                          != (card_exposure_source.model_dump(mode='json')
                              if card_exposure_source is not None else None)
                       or row[1]['financial'].get('continuation_budget_amendment')
                          != (card_budget_source.model_dump(mode='json')
                              if card_budget_source is not None else None)
                       or row[1]['financial'].get('continuation_timing_proposal')
                          != (card_timing_source.model_dump(mode='json')
                              if card_timing_source is not None else None)
                       or row[1]['financial'].get('continuation_resume_source')
                          != (card_resume_source.model_dump(mode='json')
                              if card_resume_source is not None else None)
                       or row[1]['financial'].get('continuation_ceiling_amendment')
                          != (card_ceiling_source.model_dump(mode='json')
                              if card_ceiling_source is not None else None)
                       or row[1]['financial'].get('continuation_total_ceiling_amendment')
                          != (card_total_ceiling_source.model_dump(mode='json')
                              if card_total_ceiling_source is not None else None)
                       or row[1]['financial'].get('continuation_working_allocation_amendment')
                          != (card_working_allocation_source.model_dump(mode='json')
                              if card_working_allocation_source is not None else None)
                       for row in rows)):
            raise FinancialError('financial_continuation_history_invalid')
        if card.financial_policy_amendment is not None:
            if card.financial_policy_amendment.sha256 != _O2_AMENDMENT_SHA256:
                raise FinancialError('financial_continuation_history_invalid')
        elif ceiling(card.caps.project_eur) > Decimal('300'):
            raise FinancialError('financial_continuation_history_invalid')
        if is_continuation and card.financial_policy_amendment is None:
            raise FinancialError('financial_continuation_history_invalid')

        card_entries = {digest(entry): entry for entry in card.entries}
        seen_campaigns: set[str] = set()
        for reservation_id, record in rows:
            financial = record['financial']
            binding = financial.get('binding')
            if not isinstance(binding, Mapping) or digest(binding) not in card_entries:
                raise FinancialError('financial_continuation_history_invalid')
            campaign_id = binding.get('campaign_id')
            if (not isinstance(campaign_id, str) or campaign_id in seen_campaigns
                    or not isinstance(record.get('reservation_id'), str)
                    or record.get('reservation_id') != reservation_id
                    or record.get('execution_scope') != 'paid_request'
                    or record.get('request', {}).get('campaign_id') != campaign_id
                    or record.get('child_identities') != binding.get('run_ids')
                    or set(record.get('plan', {}).get('providers', [])) != {'aws', 'azure', 'gcp'}):
                raise FinancialError('financial_continuation_history_invalid')
            seen_campaigns.add(campaign_id)
            claim = state.get('campaign_claims', {}).get(campaign_id)
            try:
                from .contracts.admission import ReservationEvidence
                claim_evidence = ReservationEvidence.model_validate(claim['evidence'])
            except (TypeError, ValueError, KeyError):
                raise FinancialError('financial_continuation_history_invalid') from None
            matching_claims = [value for value in state.get('claims', {}).values()
                if isinstance(value, Mapping)
                and value.get('evidence', {}).get('reservation_id', {}).get('value') == reservation_id]
            if (claim_evidence.reservation_id.value != reservation_id
                    or claim_evidence.campaign_id != campaign_id
                    or not matching_claims
                    or any(value.get('fingerprint') != record.get('plan', {}).get('fingerprint')
                           for value in matching_claims)):
                raise FinancialError('financial_continuation_history_invalid')
            runs = set(binding.get('run_ids', {}).values())
            if all_runs & runs:
                raise FinancialError('financial_continuation_history_invalid')
            all_runs.update(runs)
            if predecessor:
                _validate_o3_predecessor_terminal(state, reservation_id, record,
                    predecessor_cleanup_events)
        expected_campaigns = {entry['campaign_id'] for entry in card.entries}
        if ((seen_campaigns != expected_campaigns) if predecessor
                else not seen_campaigns <= expected_campaigns):
            raise FinancialError('financial_continuation_history_invalid')
        return card

    # Detect a pinned anchor appearing under the wrong stage rather than
    # silently treating it as unrelated legacy history.
    for key in groups:
        if key[0] in {anchor[0] for anchor in _O3_EPOCH_ANCHORS} and key not in _O3_EPOCH_ANCHORS:
            raise FinancialError('financial_continuation_history_invalid')
    if not _O3_EPOCH_ANCHORS <= groups.keys():
        raise FinancialError('financial_continuation_history_invalid')
    epoch_groups = _o3_epoch_group_keys(groups, candidate_key)
    predecessor_rows = [
        (reservation_id, record)
        for key, rows in groups.items()
        if key != candidate_key and key in epoch_groups
        for reservation_id, record in rows]
    predecessor_providers = {
        reservation_id: set(record.get('plan', {}).get('providers', []))
        for reservation_id, record in predecessor_rows}
    predecessor_cleanup_events = _o3_predecessor_cleanup_event_index(
        state.get('events'), predecessor_providers)
    for key, rows in groups.items():
        if key == candidate_key or key not in epoch_groups:
            continue
        if key in _O3_EPOCH_ANCHORS:
            card = card_for_group(key, rows, predecessor=True)
            base_allocations.append(amount(card.caps.stage_eur))
        else:
            card = card_for_group(key, rows, predecessor=True)
            continuation_allocations.append(amount(card.caps.stage_eur))
    current_card = card_for_group(candidate_key, candidate_rows, predecessor=False) if candidate_rows else None
    if current_card is not None:
        current_ids = {entry['campaign_id'] for entry in current_card.entries}
        current_snapshot_campaign = snapshot.get('binding', {}).get('campaign_id')
        if current_snapshot_campaign not in current_ids:
            raise FinancialError('financial_continuation_history_invalid')
        if current_card.continuation_authorization is None:
            raise FinancialError('financial_continuation_history_invalid')
        if current_card.continuation_exposure_amendment != (
                Source.model_validate(candidate_exposure_source) if candidate_exposure_source is not None else None):
            raise FinancialError('financial_continuation_history_invalid')
        if current_card.continuation_budget_amendment != (
                Source.model_validate(candidate_budget_source) if candidate_budget_source is not None else None):
            raise FinancialError('financial_continuation_history_invalid')
        if current_card.continuation_timing_proposal != (
                Source.model_validate(candidate_timing_source) if candidate_timing_source is not None else None):
            raise FinancialError('financial_continuation_history_invalid')
        if current_card.continuation_resume_source != (
                Source.model_validate(candidate_resume_source) if candidate_resume_source is not None else None):
            raise FinancialError('financial_continuation_history_invalid')
        if current_card.continuation_ceiling_amendment != (
                Source.model_validate(candidate_ceiling_source) if candidate_ceiling_source is not None else None):
            raise FinancialError('financial_continuation_history_invalid')
        if current_card.continuation_total_ceiling_amendment != (
                Source.model_validate(candidate_total_ceiling_source)
                if candidate_total_ceiling_source is not None else None):
            raise FinancialError('financial_continuation_history_invalid')
        if current_card.continuation_working_allocation_amendment != (
                Source.model_validate(candidate_working_allocation_source)
                if candidate_working_allocation_source is not None else None):
            raise FinancialError('financial_continuation_history_invalid')
    if len(base_allocations) != 2 or sum(base_allocations, Decimal(0)) != Decimal('32'):
        raise FinancialError('financial_continuation_history_invalid')
    candidate_allocation = amount(snapshot.get('caps', {}).get('stage_eur'))
    retained_new_allocation = sum(base_allocations + continuation_allocations, Decimal(0))
    _validate_o3_epoch_allocation(retained_new_allocation + candidate_allocation,
                                  candidate_allocation,
                                  Source.model_validate(candidate_exposure_source)
                                  if candidate_exposure_source is not None else None)


def _o3_predecessor_cleanup_event_index(
        events: Any, reservation_providers: Mapping[str, set[str]]) -> set[tuple[str, str]]:
    """Source-verify predecessor cleanup evidence once in this history validation call."""
    if not isinstance(events, Mapping):
        raise FinancialError('financial_continuation_predecessor_open')
    verified: set[tuple[str, str]] = set()
    for event in events.values():
        payload = event.get('payload') if isinstance(event, Mapping) else None
        if not isinstance(payload, Mapping):
            continue
        reservation_id = payload.get('reservation_id')
        provider = payload.get('provider')
        if (not isinstance(reservation_id, str) or not isinstance(provider, str)
                or reservation_id not in reservation_providers
                or provider not in reservation_providers[reservation_id]):
            continue
        expected_digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode()).hexdigest()
        if event.get('digest') != expected_digest:
            continue
        try:
            Source(path=payload.get('source_path', ''),
                sha256=payload.get('source_sha256', '')).read()
        except (FinancialError, ValueError, OSError):
            continue
        absent_ids = payload.get('absent_resource_ids')
        if (payload.get('cleanup_verified_absent') is True
                and payload.get('billable_resources_present') is False
                and isinstance(payload.get('absence_evidence_id'), str)
                and payload.get('absence_evidence_id').strip()
                and isinstance(absent_ids, list) and absent_ids
                and all(isinstance(item, str) and item.strip() for item in absent_ids)
                and len(set(absent_ids)) == len(absent_ids)):
            verified.add((reservation_id, provider))
    return verified


def _validate_o3_predecessor_terminal(state: Mapping[str, Any], reservation_id: str,
                                      record: Mapping[str, Any],
                                      cleanup_event_index: set[tuple[str, str]]) -> None:
    providers = set(record.get('plan', {}).get('providers', []))
    bills = record.get('provider_billing')
    if (record.get('cleanup_open') is not False or record.get('lifecycle_terminal') is not True
            or reservation_id in state.get('cleanup_open', [])
            or reservation_id in state.get('cleanup_blocked', [])
            or reservation_id in state.get('budget_blocked', [])
            or record.get('provider_cleanup') != {provider: True for provider in providers}
            or not isinstance(bills, Mapping) or set(bills) != providers
            or any(not isinstance(bills.get(provider), Mapping)
                   or type(bills[provider].get('final')) is not bool
                   for provider in providers)):
        raise FinancialError('financial_continuation_predecessor_open')
    events = state.get('events')
    if not isinstance(events, Mapping):
        raise FinancialError('financial_continuation_predecessor_open')
    for provider in providers:
        cleanup_bound = (reservation_id, provider) in cleanup_event_index
        # Unknown final invoices remain represented by the original retained
        # commitment and estimate/actual high-water in check_shared_finances.
        # A missing actual bill is not reinterpreted as zero or as a release.
        if not cleanup_bound:
            raise FinancialError('financial_continuation_predecessor_open')


def _verified_settlement_amounts(record: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Decimal] | None:
    """Use lower actuals only after every provider has final sourced billing and closed cleanup."""
    reservation_id = record.get('reservation_id')
    providers = set(record.get('plan', {}).get('providers', ()))
    bills = record.get('provider_billing')
    if (not providers or not isinstance(bills, Mapping) or set(bills) != providers
            or record.get('cleanup_open') is not False or record.get('lifecycle_terminal') is not True
            or record.get('provider_cleanup') != {name: True for name in providers}
            or reservation_id in state.get('cleanup_open', ())
            or reservation_id in state.get('cleanup_blocked', ())
            or reservation_id in state.get('budget_blocked', ())):
        return None
    # A settlement is impossible unless every provider's bill is final. Avoid
    # scanning unrelated historical events when the current liability stays
    # conservative; no event can convert an unknown invoice into a release.
    if any(not isinstance(bills.get(provider), Mapping)
            or bills[provider].get('final') is not True for provider in providers):
        return None
    events = state.get('events')
    if not isinstance(events, Mapping):
        return None
    provider_events = {provider: [] for provider in providers}
    final_events = {}
    for event_id, candidate in events.items():
        cp = candidate.get('payload') if isinstance(candidate, Mapping) else None
        if not isinstance(cp, Mapping) or cp.get('reservation_id') != reservation_id:
            continue
        provider = cp.get('provider')
        if provider in provider_events:
            provider_events[provider].append(candidate)
            final_events[event_id] = candidate
    actuals: dict[str, Decimal] = {}
    for provider in providers:
        bill = bills.get(provider)
        if not isinstance(bill, Mapping) or bill.get('final') is not True:
            return None
        event = final_events.get(bill.get('event_id'))
        payload = event.get('payload') if isinstance(event, Mapping) else None
        if not isinstance(payload, Mapping):
            return None
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        try:
            Source(path=payload.get('source_path', ''), sha256=payload.get('source_sha256', '')).read()
        except (FinancialError, ValueError, OSError):
            return None
        if (event.get('digest') != digest or payload.get('reservation_id') != reservation_id
                or payload.get('provider') != provider or payload.get('actual') is not True
                or payload.get('billing_final') is not True
                or payload.get('billing_amount_kind') != 'cumulative'
                or payload.get('incurred_usd') is None):
            return None
        try:
            actual = amount(payload['incurred_usd'])
            if actual != amount(bill.get('actual_usd') or 0):
                return None
        except (FinancialError, TypeError, ValueError):
            return None
        actuals[provider] = actual
        cleanup_bound = False
        for candidate in provider_events[provider]:
            cp = candidate.get('payload') if isinstance(candidate, Mapping) else None
            if not isinstance(cp, Mapping) or cp.get('reservation_id') != reservation_id or cp.get('provider') != provider:
                continue
            if candidate.get('digest') != hashlib.sha256(json.dumps(cp, sort_keys=True).encode()).hexdigest():
                continue
            try:
                Source(path=cp.get('source_path', ''), sha256=cp.get('source_sha256', '')).read()
            except (FinancialError, ValueError, OSError):
                continue
            if (cp.get('cleanup_verified_absent') is True and cp.get('billable_resources_present') is False
                    and isinstance(cp.get('absence_evidence_id'), str) and cp.get('absence_evidence_id').strip()
                    and isinstance(cp.get('absent_resource_ids'), list) and cp.get('absent_resource_ids')
                    and all(isinstance(item, str) and item.strip() for item in cp.get('absent_resource_ids', []))
                    and len(set(cp.get('absent_resource_ids', []))) == len(cp.get('absent_resource_ids', []))):
                cleanup_bound = True
                break
        if not cleanup_bound:
            return None
    return actuals


_PARTIAL_REMOVABLE_COMPONENTS = {
    'aws': frozenset({'compute', 'addresses', 'disks'}),
    'azure': frozenset({'compute'}),
    'gcp': frozenset({'compute', 'addresses', 'disks'}),
}

# Exact direct user authority for the bounded current-ledger correction and
# next S1/S3. It authorizes an evidence-bound batch transaction, not launch or
# provider actions. The machine batch must carry this source reference.
_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256: str | None = (
    '49fea80c2e71071c64d9448b4a320b6f0e6b94e37d374245111cb596c4ca41d6')
_PARTIAL_REVALUATION_HUMAN_MESSAGE_ID = 'msg_c11fd729-a522-4b7f-bd01-314f26352a31'
_PARTIAL_REVALUATION_HUMAN_RAW_LINE_SHA256 = (
    'ac58b7e832440262644b219dfef23ed9cfd5a06ee3cdbea59882c4aad4acae05')
_PARTIAL_REVALUATION_HUMAN_TEXT_SHA256 = (
    'aadc6eb2c09f0b11114aff115adb91d87f9d128e1b2050dcb0a882a18e428db2')


def _validate_direct_partial_batch_authority(document: Mapping[str, Any]) -> tuple[Source, dict[str, Any]] | None:
    """Validate one machine batch against the exact direct user authority record."""
    reference = document.get('human_authority_source')
    if reference is None:
        return None
    source, payload = _source_payload(reference,
        reason='financial_partial_revaluation_authority_invalid')
    message = payload.get('source_message')
    text = payload.get('exact_human_text')
    if (_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256 is None
            or source.sha256 != _PARTIAL_REVALUATION_HUMAN_DECISION_SHA256
            or payload.get('schema_version') != 1
            or payload.get('kind') != 'genuine-human-current-ledger-correction-and-next-S1-S3'
            or not isinstance(message, Mapping)
            or message.get('role') != 'user'
            or message.get('line') != 9916
            or message.get('message_id') != _PARTIAL_REVALUATION_HUMAN_MESSAGE_ID
            or message.get('raw_line_sha256') != _PARTIAL_REVALUATION_HUMAN_RAW_LINE_SHA256
            or message.get('text_sha256') != _PARTIAL_REVALUATION_HUMAN_TEXT_SHA256
            or not isinstance(text, str)
            or hashlib.sha256(text.encode()).hexdigest() != _PARTIAL_REVALUATION_HUMAN_TEXT_SHA256
            or payload.get('record_creation_applied_funding') is not False
            or payload.get('record_creation_changed_ledger') is not False
            or payload.get('record_creation_launched_resources') is not False):
        raise FinancialError('financial_partial_revaluation_authority_invalid')
    return source, payload


def partial_revaluation_identity_sha256(record: Mapping[str, Any]) -> str:
    """Hash immutable reservation/cost/authority facts for a partial residual."""
    plan = record.get('plan', {})
    envelopes = plan.get('cost_envelopes', {})
    envelope_identity = {}
    for provider in plan.get('providers', ()):
        envelope = envelopes.get(provider, {})
        envelope_identity[provider] = {
            'source_path': envelope.get('source_path'),
            'source_sha256': envelope.get('source_sha256'),
            'components': {name: {
                'amount_usd': component.get('amount_usd'),
                'funding_bucket': component.get('funding_bucket'),
            } for name, component in sorted(envelope.get('components', {}).items())},
        }
    identity = {
        'reservation_id': record.get('reservation_id'),
        'reserved_cost_usd': record.get('reserved_cost_usd'),
        'funding_moves': record.get('funding_moves'),
        'plan_fingerprint': plan.get('fingerprint'),
        'providers': sorted(plan.get('providers', ())),
        'cost_envelopes': envelope_identity,
        'financial': record.get('financial'),
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _source_payload(reference: Any, *, reason: str) -> tuple[Source, dict[str, Any]]:
    try:
        source = Source.model_validate(reference)
        return source, source.json()
    except (FinancialError, ValueError, TypeError, OSError):
        raise FinancialError(reason) from None


def _partial_revaluation_components(record: Mapping[str, Any], evidence: Mapping[str, Any],
                                    *, scope_id: str) -> tuple[dict[str, dict[str, Decimal]], dict[str, Decimal], dict[str, Decimal]]:
    providers = set(record.get('plan', {}).get('providers', ()))
    if providers != {'aws', 'azure', 'gcp'}:
        raise FinancialError('financial_partial_revaluation_invalid')
    removals = evidence.get('removed_components_by_provider')
    if not isinstance(removals, Mapping) or set(removals) != providers:
        raise FinancialError('financial_partial_revaluation_invalid')
    removed_by_bucket: dict[str, Decimal] = {}
    removed_by_provider: dict[str, Decimal] = {}
    residual_usd_by_provider: dict[str, Decimal] = {}
    envelopes = record['plan']['cost_envelopes']
    funding = {bucket: amount(value) for bucket, value in record.get('funding_moves', {}).items()}
    if not funding:
        raise FinancialError('financial_partial_revaluation_funding_invalid')
    for provider in sorted(providers):
        envelope = envelopes.get(provider)
        if not isinstance(envelope, Mapping):
            raise FinancialError('financial_partial_revaluation_invalid')
        components = envelope.get('components')
        requested = removals.get(provider)
        if not isinstance(components, Mapping) or not isinstance(requested, Mapping):
            raise FinancialError('financial_partial_revaluation_invalid')
        try:
            if envelope.get('source_kind') == 'provider-price-input':
                from .admission import load_cost_inputs, _provider_price_source_row
                request = record.get('request')
                child_ids = record.get('child_identities')
                if (not isinstance(request, Mapping) or not isinstance(child_ids, Mapping)
                        or request.get('source_path') != envelope.get('source_path')
                        or request.get('source_sha256') != envelope.get('source_sha256')):
                    raise ValueError('stored request source differs from provider envelope')
                cost_inputs = load_cost_inputs(Path(envelope['source_path']))
                if cost_inputs.payload_sha256 != envelope.get('source_sha256'):
                    raise ValueError('provider price input hash differs from stored envelope')
                provider_source = _provider_price_source_row(cost_inputs.payload, provider,
                    config_id=request.get('config_id'), run_id=child_ids.get(provider))
                public_envelope = {key: value for key, value in envelope.items()
                    if key not in {'source_path', 'source_sha256'}}
                if not isinstance(provider_source, Mapping) or dict(provider_source) != public_envelope:
                    raise ValueError('provider price template differs from stored envelope')
            elif envelope.get('source_kind') == 'synthetic-test-only':
                source_payload = Source(path=envelope['source_path'],
                    sha256=envelope['source_sha256']).json()
                if source_payload.get('fixture_scope') != 'synthetic-test-only':
                    raise ValueError('synthetic component source lacks fixture scope')
                provider_source = source_payload.get('provider_run_envelopes', {}).get(provider)
            else:
                raise ValueError('unknown component source kind')
        except (FinancialError, KeyError, TypeError, ValueError, OSError):
            raise FinancialError('financial_partial_revaluation_source_invalid') from None
        if not isinstance(provider_source, Mapping):
            raise FinancialError('financial_partial_revaluation_source_invalid')
        source_components = provider_source.get('components')
        if not isinstance(source_components, Mapping) or {
                name: {'amount_usd': component.get('amount_usd'),
                       'funding_bucket': component.get('funding_bucket')}
                for name, component in source_components.items()} != {
                name: {'amount_usd': component.get('amount_usd'),
                       'funding_bucket': component.get('funding_bucket')}
                for name, component in components.items()}:
            raise FinancialError('financial_partial_revaluation_source_invalid')
        removed = Decimal(0)
        residual = Decimal(0)
        for name, component in components.items():
            component_amount = amount(component.get('amount_usd'))
            if name in requested:
                if name not in _PARTIAL_REMOVABLE_COMPONENTS[provider]:
                    raise FinancialError('financial_partial_revaluation_component_forbidden')
                if amount(requested[name]) != component_amount:
                    raise FinancialError('financial_partial_revaluation_component_mismatch')
                bucket = component.get('funding_bucket')
                if not isinstance(bucket, str) or bucket not in funding:
                    raise FinancialError('financial_partial_revaluation_funding_invalid')
                removed_by_bucket[bucket] = removed_by_bucket.get(bucket, Decimal(0)) + component_amount
                removed += component_amount
            else:
                residual += component_amount
        if set(requested) - set(components):
            raise FinancialError('financial_partial_revaluation_component_mismatch')
        if removed <= 0 or residual <= 0:
            raise FinancialError('financial_partial_revaluation_invalid')
        removed_by_provider[provider] = removed
        residual_usd_by_provider[provider] = residual.quantize(Decimal('.0001'), rounding=ROUND_CEILING)
    for bucket, released in removed_by_bucket.items():
        stored = record.get('partial_liability_revaluation')
        stored_payload = stored.get('payload', {}) if isinstance(stored, Mapping) else {}
        if stored_payload.get('event_type') == 'partial_liability_revalued':
            already = amount(stored_payload.get('prior_released_by_bucket', {}).get(bucket, '0'))
        else:
            already = amount(record.get('released_by_bucket', {}).get(bucket, '0'))
        if released > funding[bucket] - already:
            raise FinancialError('financial_partial_revaluation_funding_insufficient')
    return removed_by_bucket, removed_by_provider, residual_usd_by_provider


def validate_partial_revaluation_sources(record: Mapping[str, Any], *, scope_id: str,
        approval_reference: Any, expected_ledger_sha256: str,
        allow_batch: bool = False) -> dict[str, Any]:
    """Validate explicit future approval and source-bound no-VM/fee evidence."""
    approval_source, document = _source_payload(approval_reference,
        reason='financial_partial_revaluation_authority_invalid')
    identity = partial_revaluation_identity_sha256(record)
    rid = record.get('reservation_id')
    direct_authority = None
    is_batch = document.get('kind') == 'explicit-human-partial-liability-revaluation-batch'
    if is_batch:
        direct_authority = _validate_direct_partial_batch_authority(document)
    if (direct_authority is None and (_PARTIAL_REVALUATION_HUMAN_DECISION_SHA256 is None
            or approval_source.sha256 != _PARTIAL_REVALUATION_HUMAN_DECISION_SHA256)):
        raise FinancialError('financial_partial_revaluation_human_decision_unpinned')
    if is_batch:
        if not allow_batch or document.get('scope_id') != scope_id:
            raise FinancialError('financial_partial_revaluation_authority_invalid')
        entries = document.get('entries')
        entry = entries.get(rid) if isinstance(entries, Mapping) else None
        if (not isinstance(entry, Mapping)
                or (direct_authority is not None and len(entries) != 4)):
            raise FinancialError('financial_partial_revaluation_authority_invalid')
        if (direct_authority is not None and set(entry) & {
                'decision', 'authorization_id', 'approved_by', 'approved_at_utc',
                'valid_from_utc', 'valid_until_utc'}):
            raise FinancialError('financial_partial_revaluation_authority_invalid')
        approval = {**document, **entry,
            'kind': 'explicit-human-partial-liability-revaluation',
            'reservation_id': rid,
            'idempotency_key': str(document.get('idempotency_key', '')) + ':' + str(rid)}
        if direct_authority is not None:
            authority = direct_authority[1]
            approval.update({
                'schema_version': 1,
                'decision': 'approved',
                'authorization_id': authority['source_message']['message_id'],
                'approved_by': 'direct-user-record',
                'approved_at_utc': authority['decision_timestamp_utc'],
                'scope_id': document.get('scope_id'),
                'expected_ledger_sha256': document.get('expected_ledger_sha256'),
            })
    else:
        approval = document
    try:
        approved_at = stamp(datetime.fromisoformat(approval['approved_at_utc'].replace('Z', '+00:00')))
        valid_from = stamp(datetime.fromisoformat(approval['valid_from_utc'].replace('Z', '+00:00')))
        valid_until = stamp(datetime.fromisoformat(approval['valid_until_utc'].replace('Z', '+00:00')))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise FinancialError('financial_partial_revaluation_authority_invalid') from None
    if (approval.get('schema_version') != 1
            or approval.get('kind') != 'explicit-human-partial-liability-revaluation'
            or approval.get('decision') != 'approved'
            or not isinstance(approval.get('authorization_id'), str) or not approval['authorization_id'].strip()
            or not isinstance(approval.get('approved_by'), str) or not approval['approved_by'].strip()
            or approval.get('scope_id') != scope_id or approval.get('reservation_id') != rid
            or approval.get('expected_ledger_sha256') != expected_ledger_sha256
            or approval.get('reservation_identity_sha256') != identity
            or approved_at < valid_from or approved_at > valid_until or valid_until <= valid_from
            or not isinstance(approval.get('idempotency_key'), str) or not approval['idempotency_key'].strip()
            or approval.get('funding_disposition') not in {'return_to_remaining', 'withdraw_from_commitment'}):
        raise FinancialError('financial_partial_revaluation_authority_invalid')
    evidence_source, evidence = _source_payload(approval.get('evidence_source'),
        reason='financial_partial_revaluation_evidence_invalid')
    if (evidence.get('schema_version') != 1
            or evidence.get('kind') != 'verified-no-vm-partial-revaluation-evidence'
            or evidence.get('scope_id') != scope_id or evidence.get('reservation_id') != rid
            or evidence.get('expected_ledger_sha256') != expected_ledger_sha256
            or evidence.get('reservation_identity_sha256') != identity
            or evidence.get('no_creation_proved') is not True
            or evidence.get('expiry_unregistered') is not True
            or evidence.get('framework_dispatch_excluded') is not True
            or evidence.get('cleanup_closed') is not True):
        raise FinancialError('financial_partial_revaluation_evidence_invalid')
    providers = set(record.get('plan', {}).get('providers', ()))
    for collection_name in ('provider_no_vm_sources', 'provider_fee_sources'):
        rows = evidence.get(collection_name)
        if not isinstance(rows, Mapping) or set(rows) != providers:
            raise FinancialError('financial_partial_revaluation_evidence_invalid')
        for provider in providers:
            source, payload = _source_payload(rows[provider],
                reason='financial_partial_revaluation_evidence_invalid')
            if payload.get('reservation_id') != rid or payload.get('provider') != provider:
                raise FinancialError('financial_partial_revaluation_evidence_invalid')
            if collection_name == 'provider_no_vm_sources' and (
                    payload.get('no_vm_proved') is not True
                    or payload.get('expiry_unregistered') is not True
                    or payload.get('framework_dispatch_excluded') is not True):
                raise FinancialError('financial_partial_revaluation_evidence_invalid')
            if collection_name == 'provider_fee_sources' and (
                    payload.get('fee_bound') is not True
                    or amount(payload.get('maximum_fee_eur')) < 0):
                raise FinancialError('financial_partial_revaluation_evidence_invalid')
            if collection_name == 'provider_fee_sources':
                original_provider_eur = amount(record['financial']['providers_eur'][provider])
                original_provider_usd = sum((amount(component['amount_usd']) for component in
                    record['plan']['cost_envelopes'][provider]['components'].values()), Decimal(0))
                original_provider_usd = original_provider_usd.quantize(Decimal('.0001'), rounding=ROUND_CEILING)
                retained_margin = max(original_provider_eur - liability(
                    original_provider_usd * amount(record['financial']['rate'])), Decimal(0))
                if amount(payload['maximum_fee_eur']) > retained_margin:
                    raise FinancialError('financial_partial_revaluation_evidence_invalid')
    removals = evidence.get('removed_components_by_provider')
    removed_buckets, removed_providers, residual_usd = _partial_revaluation_components(
        record, evidence, scope_id=scope_id)
    if direct_authority is not None and set(removed_buckets) != {'primary'}:
        raise FinancialError('financial_partial_revaluation_funding_invalid')
    if not isinstance(removals, Mapping):
        raise FinancialError('financial_partial_revaluation_invalid')
    total_removed = sum(removed_buckets.values(), Decimal(0))
    reserved = amount(record['reserved_cost_usd'])
    stored = record.get('partial_liability_revaluation')
    stored_payload = stored.get('payload', {}) if isinstance(stored, Mapping) else {}
    if stored_payload.get('event_type') == 'partial_liability_revalued':
        prior_released_usd = amount(stored_payload.get('prior_released_usd', '0'))
        incurred_at_application = amount(stored_payload.get('incurred_usd_at_application'))
    else:
        prior_released_usd = amount(record.get('released_usd', '0'))
        incurred_at_application = amount(record.get('incurred_usd', '0'))
    if (total_removed <= 0 or total_removed >= reserved
            or total_removed > max(reserved - incurred_at_application
                                   - prior_released_usd, Decimal(0))):
        raise FinancialError('financial_partial_revaluation_funding_insufficient')
    returned = approval.get('funding_by_bucket')
    if not isinstance(returned, Mapping):
        raise FinancialError('financial_partial_revaluation_funding_invalid')
    normalized_returned = {bucket: amount(value) for bucket, value in returned.items()}
    if (normalized_returned != removed_buckets
            or set(normalized_returned) - set(record.get('funding_moves', {}))):
        raise FinancialError('financial_partial_revaluation_funding_invalid')
    residual_by_provider = approval.get('residual_providers_eur')
    financial = record.get('financial', {})
    if not isinstance(residual_by_provider, Mapping) or set(residual_by_provider) != providers:
        raise FinancialError('financial_partial_revaluation_invalid')
    effective_rate = amount(financial.get('rate'))
    for provider in providers:
        amount_eur = amount(residual_by_provider[provider])
        original_eur = amount(financial['providers_eur'][provider])
        original_usd = sum((amount(component['amount_usd']) for component in
            record['plan']['cost_envelopes'][provider]['components'].values()), Decimal(0))
        original_usd = original_usd.quantize(Decimal('.0001'), rounding=ROUND_CEILING)
        margin = max(original_eur - liability(original_usd * effective_rate), Decimal(0))
        minimum = liability(residual_usd[provider] * effective_rate) + margin
        if amount_eur < minimum or amount_eur > original_eur:
            raise FinancialError('financial_partial_revaluation_residual_invalid')
    residual_gross = sum((amount(value) for value in residual_by_provider.values()), Decimal(0))
    original_gross = amount(financial['gross_eur'])
    if not 0 < residual_gross < original_gross:
        raise FinancialError('financial_partial_revaluation_residual_invalid')
    if not record.get('plan', {}).get('providers'):
        raise FinancialError('financial_partial_revaluation_invalid')
    if stored_payload.get('event_type') == 'partial_liability_revalued':
        prior_released_by_bucket = {bucket: amount(value) for bucket, value in
            stored_payload.get('prior_released_by_bucket', {}).items()}
    else:
        prior_released_by_bucket = {bucket: amount(value)
            for bucket, value in record.get('released_by_bucket', {}).items()}
    return {
        'approval_source': approval_source.model_dump(mode='json'),
        'evidence_source': evidence_source.model_dump(mode='json'),
        'approval': approval,
        'evidence': evidence,
        'removed_by_bucket': removed_buckets,
        'removed_by_provider': removed_providers,
        'residual_usd_by_provider': residual_usd,
        'residual_providers_eur': {provider: amount(value)
            for provider, value in residual_by_provider.items()},
        'residual_gross_eur': residual_gross,
        'residual_reserved_cost_usd': reserved - total_removed,
        'funding_disposition': approval['funding_disposition'],
        'valid_from_utc': valid_from,
        'valid_until_utc': valid_until,
        'prior_released_usd': prior_released_usd,
        'prior_released_by_bucket': prior_released_by_bucket,
        'incurred_usd_at_application': incurred_at_application,
        'direct_human_authority_source': (direct_authority[0].model_dump(mode='json')
            if direct_authority is not None else None),
    }


def _verified_partial_liability_revaluation(record: Mapping[str, Any], state: Mapping[str, Any],
                                             *, scope_id: str) -> dict[str, Any] | None:
    stored = record.get('partial_liability_revaluation')
    if stored is None:
        return None
    if not isinstance(stored, Mapping):
        raise FinancialError('financial_partial_revaluation_invalid')
    rid = record.get('reservation_id')
    event_id = stored.get('event_id')
    event = state.get('events', {}).get(event_id) if isinstance(state.get('events'), Mapping) else None
    payload = event.get('payload') if isinstance(event, Mapping) else None
    if (not isinstance(event_id, str) or not isinstance(payload, Mapping)
            or event.get('digest') != hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
            or payload.get('event_type') != 'partial_liability_revalued'
            or payload.get('reservation_id') != rid
            or payload != stored.get('payload')):
        raise FinancialError('financial_partial_revaluation_invalid')
    if (record.get('cleanup_open') is not False or record.get('lifecycle_terminal') is not True
            or record.get('provider_cleanup') != {provider: True for provider in record['plan']['providers']}
            or rid in state.get('cleanup_open', ()) or rid in state.get('cleanup_blocked', ())):
        raise FinancialError('financial_partial_revaluation_invalid')
    approval_source = payload.get('approval_source')
    if not isinstance(approval_source, Mapping):
        raise FinancialError('financial_partial_revaluation_invalid')
    validated = validate_partial_revaluation_sources(record, scope_id=scope_id,
        approval_reference=approval_source,
        expected_ledger_sha256=payload.get('expected_ledger_sha256', ''),
        allow_batch=True)
    expected_event_id = 'partial-liability-revaluation:' + rid + ':' + hashlib.sha256(
        validated['approval']['idempotency_key'].encode()).hexdigest()[:16]
    if (event_id != expected_event_id
            or payload.get('approval_source') != validated['approval_source']
            or payload.get('human_authority_source') != validated['direct_human_authority_source']
            or payload.get('evidence_source') != validated['evidence_source']
            or payload.get('reservation_identity_sha256') != partial_revaluation_identity_sha256(record)
            or payload.get('removed_by_bucket') != {key: str(value) for key, value in
                sorted(validated['removed_by_bucket'].items())}
            or payload.get('residual_providers_eur') != {key: str(value) for key, value in
                sorted(validated['residual_providers_eur'].items())}
            or payload.get('residual_reserved_cost_usd') != str(validated['residual_reserved_cost_usd'])
            or payload.get('residual_gross_eur') != str(validated['residual_gross_eur'])
            or payload.get('funding_disposition') != validated['funding_disposition']
            or amount(payload.get('prior_released_usd')) != validated['prior_released_usd']
            or amount(payload.get('incurred_usd_at_application')) != validated['incurred_usd_at_application']
            or {key: amount(value) for key, value in payload.get('prior_released_by_bucket', {}).items()}
                != validated['prior_released_by_bucket']):
        raise FinancialError('financial_partial_revaluation_invalid')
    preexisting_ids = payload.get('preexisting_event_ids')
    if (not isinstance(preexisting_ids, list) or len(set(preexisting_ids)) != len(preexisting_ids)
            or any(not isinstance(item, str) or not item for item in preexisting_ids)
            or not set(preexisting_ids) <= set(state.get('events', {}))):
        raise FinancialError('financial_partial_revaluation_invalid')
    later_released_by_bucket: dict[str, Decimal] = {}
    later_released_usd = Decimal(0)
    for later_id, later_event in state.get('events', {}).items():
        if later_id in preexisting_ids:
            continue
        later_payload = later_event.get('payload') if isinstance(later_event, Mapping) else None
        if (not isinstance(later_payload, Mapping) or later_payload.get('reservation_id') != rid
                or not isinstance(later_payload.get('released_funding_by_bucket'), Mapping)):
            continue
        release_map = later_payload['released_funding_by_bucket']
        release_total = sum((amount(value) for value in release_map.values()), Decimal(0))
        if release_total <= 0:
            continue
        if (later_event.get('digest') != hashlib.sha256(json.dumps(later_payload, sort_keys=True).encode()).hexdigest()
                or later_payload.get('provider') not in record['plan']['providers']
                or later_payload.get('actual') is not True or later_payload.get('billing_final') is not True
                or later_payload.get('incurred_usd') is None
                or not later_payload.get('release_evidence_id')
                or not later_payload.get('release_source_path')
                or later_payload.get('cleanup_verified_absent') is not True
                or later_payload.get('billable_resources_present') is not False):
            raise FinancialError('financial_partial_revaluation_invalid')
        try:
            Source(path=later_payload.get('source_path', ''),
                sha256=later_payload.get('source_sha256', '')).read()
        except (FinancialError, ValueError, OSError):
            raise FinancialError('financial_partial_revaluation_invalid') from None
        for bucket, value in release_map.items():
            later_released_by_bucket[bucket] = later_released_by_bucket.get(bucket, Decimal(0)) + amount(value)
        later_released_usd += release_total
    expected_released_by_bucket = dict(validated['prior_released_by_bucket'])
    for bucket, value in validated['removed_by_bucket'].items():
        expected_released_by_bucket[bucket] = expected_released_by_bucket.get(bucket, Decimal(0)) + value
    for bucket, value in later_released_by_bucket.items():
        expected_released_by_bucket[bucket] = expected_released_by_bucket.get(bucket, Decimal(0)) + value
    expected_released_by_bucket = {key: value for key, value in expected_released_by_bucket.items() if value}
    if ({key: amount(value) for key, value in record.get('released_by_bucket', {}).items()}
            != expected_released_by_bucket
            or amount(record.get('released_usd', '0')) != validated['prior_released_usd']
                + sum(validated['removed_by_bucket'].values(), Decimal(0)) + later_released_usd):
        raise FinancialError('financial_partial_revaluation_invalid')
    return validated


def record_exposure_eur(record: Mapping[str, Any], financial: Mapping[str, Any], *, rate: Decimal,
                        settlement_actuals: Mapping[str, Decimal] | None = None,
                        partial_revaluation: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return gross and per-provider liability for one already-validated ledger row."""
    reserved_usd = amount(record['reserved_cost_usd'])
    incurred_usd = amount(record.get('incurred_usd', 0))
    retained_margin = max(amount(financial['gross_eur'])
        - liability(reserved_usd * amount(financial['rate'])), Decimal(0))
    conservative = max(amount(financial['gross_eur']),
        liability(max(reserved_usd, incurred_usd) * rate) + retained_margin)
    provider_amounts: dict[str, Decimal] = {}
    for provider in record['plan']['providers']:
        reserved = sum((amount(component['amount_usd']) for component in
            record['plan']['cost_envelopes'][provider]['components'].values()), Decimal(0))
        reserved = reserved.quantize(Decimal('.0001'), rounding=ROUND_CEILING)
        margin = max(amount(financial['providers_eur'][provider])
            - liability(reserved * amount(financial['rate'])), Decimal(0))
        if settlement_actuals is None and partial_revaluation is None:
            billing = record.get('provider_billing', {}).get(provider, {})
            dollars = max(reserved, amount(billing.get('actual_usd') or 0),
                amount(billing.get('estimate_usd') or 0))
            provider_amounts[provider] = max(amount(financial['providers_eur'][provider]),
                liability(dollars * rate) + margin)
        elif settlement_actuals is None:
            billing = record.get('provider_billing', {}).get(provider, {})
            dollars = max(amount(partial_revaluation['residual_usd_by_provider'][provider]),
                amount(billing.get('actual_usd') or 0),
                amount(billing.get('estimate_usd') or 0))
            provider_amounts[provider] = max(
                amount(partial_revaluation['residual_providers_eur'][provider]),
                liability(dollars * rate) + margin)
        else:
            provider_amounts[provider] = liability(amount(settlement_actuals[provider]) * rate) + margin
    if settlement_actuals is not None or partial_revaluation is not None:
        gross = sum(provider_amounts.values(), Decimal(0))
    else:
        gross = conservative
    return {'gross_eur': gross, 'providers_eur': provider_amounts,
        'settled': settlement_actuals is not None,
        'partially_revalued': settlement_actuals is None and partial_revaluation is not None}


def derive_record_exposures_eur(state: Mapping[str, Any], *, scope_id: str,
                                rate: Decimal) -> list[dict[str, Any]]:
    """Read-only validated per-record exposure projection shared by admission and card drafts."""
    records = list(state.get('reservations', {}).values())
    if any(not isinstance(record.get('financial'), dict) for record in records):
        raise FinancialError('financial_legacy_liability_unconverted')
    for record in records:
        validate_stored_commitment(record, scope_id=scope_id)
    effective_rate = max([amount(rate)] + [amount(r['financial']['rate']) for r in records])
    rows = []
    for record in records:
        financial = record['financial']
        if record.get('financial_terminal_state') == 'cancelled_unused':
            continue
        partial = _verified_partial_liability_revaluation(record, state, scope_id=scope_id)
        settlement = _verified_settlement_amounts(record, state)
        exposure = record_exposure_eur(record, financial, rate=effective_rate,
            settlement_actuals=settlement, partial_revaluation=partial)
        rows.append({'reservation_id': record.get('reservation_id'),
            'batch_id': financial['batch_id'], 'stage_id': financial['stage_id'],
            'financial': financial, **exposure})
    return rows


def check_shared_finances(state: dict, snapshot: dict, *, remaining_usd: Decimal,
                          current_reservation_id: str | None = None) -> None:
    """Called under the SAME exclusive ledger lock as the USD reservation."""
    if _requires_shared_history(snapshot.get('binding', {})):
        _validate_shared_history_snapshot(state, snapshot,
            current_reservation_id=current_reservation_id)
    records = list(state['reservations'].values())
    exposures = derive_record_exposures_eur(state, scope_id=state['scope_id'], rate=amount(snapshot['rate']))
    all_prior = [r['financial'] for r in records]
    _validate_o2_batch_identity(all_prior, snapshot)
    if (snapshot.get('cal_approval') is not None
            or snapshot.get('cal_replacement_decision') is not None):
        _validate_cal_history(state, snapshot,
            current_reservation_id=current_reservation_id)
    if snapshot.get('continuation_authorization') is not None:
        _validate_o3_continuation_history(state, snapshot)
    caps = Caps.model_validate(snapshot['caps'])
    # Preserve unresolved maxima and apply the highest reviewed FX rate to old exposure.
    rate = max([amount(snapshot['rate'])] + [amount(f['rate']) for f in all_prior])
    gross = [exposure['gross_eur'] for exposure in exposures]
    external = max([amount(snapshot['external_gross_eur'])] + [amount(f['external_gross_eur']) for f in all_prior])
    cash_external = max([amount(snapshot['external_cash_eur'])] + [amount(f['external_cash_eur']) for f in all_prior])
    future = liability(remaining_usd * rate)
    total = external + sum(gross) + amount(snapshot['gross_eur']) + future
    cash = cash_external + sum(gross) + amount(snapshot['cash_eur']) + future
    # Keep high-water external liabilities across subsequent approval/source changes.
    snapshot['external_gross_eur'], snapshot['external_cash_eur'] = str(external), str(cash_external)
    if total > ceiling(caps.working_eur) or total + liability(caps.protected_eur) > ceiling(caps.project_eur):
        raise FinancialError('financial_project_ceiling_exceeded')
    if cash > ceiling(caps.personal_cash_eur):
        raise FinancialError('financial_cash_ceiling_exceeded')
    for label, cap in [('batch_id', caps.batch_eur), ('stage_id', caps.stage_eur)]:
        used = sum((exposure['gross_eur'] for exposure in exposures
                    if exposure[label] == snapshot[label]), Decimal(0))
        if used + amount(snapshot['gross_eur']) > ceiling(cap):
            raise FinancialError('financial_' + label + '_ceiling_exceeded')
    for provider, value in snapshot['providers_eur'].items():
        used = Decimal(0)
        for exposure in exposures:
            used += amount(exposure['providers_eur'].get(provider, 0))
        if used + amount(value) > ceiling(caps.providers_eur[provider]):
            raise FinancialError('financial_provider_ceiling_exceeded')


def _stored_commitment_validation_key(record: dict, scope_id: str) -> tuple[str, str] | None:
    try:
        canonical = json.dumps(record, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        return None
    return scope_id, hashlib.sha256(canonical).hexdigest()


def validate_stored_commitment(record: dict, *, scope_id: str) -> None:
    """Structural durable-state checks only; cleanup never needs fresh source files."""
    source_cache = _SOURCE_VALIDATION_CACHE.get()
    uncached_reads_before = (source_cache["uncached_source_read_count"]
        if source_cache is not None else None)
    cache_key = (_stored_commitment_validation_key(record, scope_id)
        if source_cache is not None else None)
    # Stored-row timing checks use immutable source/card timestamps; live
    # authority freshness is independently checked by revalidate_financial_record.
    if cache_key is not None:
        if cache_key in source_cache["stored_commitments"]:
            return
    f = record['financial']
    Source.model_validate(f['authority'])
    cal_replacement_decision = f.get('cal_replacement_decision')
    cal_values = (f.get('cal_approval'), f.get('cal_ceiling_amendment'),
                  f.get('cal_prior_budget_amendment'))
    if cal_replacement_decision is not None:
        if any(value is not None for value in (f.get('cal_approval'),)):
            raise FinancialError('financial_ledger_invalid')
        try:
            decision = CALReplacementFinancialDecision.model_validate(cal_replacement_decision)
            approval = Source.model_validate(f['cal_ceiling_amendment'])
            prior_ref = Source.model_validate(f['cal_prior_budget_amendment'])
            stored_card = FinancialAuthorization.model_validate(
                Source.model_validate(f['authority'])._json_for_validation())
            if (decision.source.sha256 != _CAL_REPLACEMENT_SOURCE_SHA256
                    or stored_card.cal_replacement_decision != decision
                    or stored_card.cal_approval is not None
                    or approval.sha256 != _O16_CEILING_AMENDMENT_SHA256
                    or prior_ref.sha256 != _O9_BUDGET_AMENDMENT_SHA256
                    or f.get('continuation_authorization') is not None):
                raise ValueError('replacement card sources do not match')
        except (ValueError, TypeError, KeyError):
            raise FinancialError('financial_ledger_invalid') from None
    elif any(value is not None for value in cal_values):
        if any(value is None for value in cal_values):
            raise FinancialError('financial_ledger_invalid')
        try:
            approval = Source.model_validate(f['cal_approval'])
            ceiling_ref = Source.model_validate(f['cal_ceiling_amendment'])
            prior_ref = Source.model_validate(f['cal_prior_budget_amendment'])
            if (approval.sha256 != f.get('cal_approval', {}).get('sha256')
                    or ceiling_ref.sha256 != _O16_CEILING_AMENDMENT_SHA256
                    or prior_ref.sha256 != _O9_BUDGET_AMENDMENT_SHA256
                    or f.get('continuation_authorization') is not None
                    or cal_replacement_decision is not None):
                raise FinancialError('financial_ledger_invalid')
        except (ValueError, TypeError, KeyError):
            raise FinancialError('financial_ledger_invalid') from None
    if cal_replacement_decision is not None:
        try:
            decision = CALReplacementFinancialDecision.model_validate(cal_replacement_decision)
            if decision.source.sha256 != _CAL_REPLACEMENT_SOURCE_SHA256:
                raise ValueError('CAL replacement source differs')
        except (ValueError, TypeError, KeyError):
            raise FinancialError('financial_ledger_invalid') from None
    if f.get('continuation_authorization') is not None:
        Source.model_validate(f['continuation_authorization'])
        amendment = f.get('financial_policy_amendment')
        if not isinstance(amendment, Mapping) or amendment.get('sha256') != _O2_AMENDMENT_SHA256:
            raise FinancialError('financial_ledger_invalid')
    exposure_amendment = f.get('continuation_exposure_amendment')
    if exposure_amendment is not None:
        if f.get('continuation_authorization') is None:
            raise FinancialError('financial_ledger_invalid')
        try:
            if Source.model_validate(exposure_amendment).sha256 != _O4_RETRY_CAP_REMOVAL_SHA256:
                raise ValueError('source hash differs')
        except (ValueError, TypeError):
            raise FinancialError('financial_ledger_invalid') from None
    budget_amendment = f.get('continuation_budget_amendment')
    timing_proposal = f.get('continuation_timing_proposal')
    resume_source = f.get('continuation_resume_source')
    o9_sources = (resume_source, budget_amendment, timing_proposal)
    if any(value is None for value in o9_sources) != all(value is None for value in o9_sources):
        raise FinancialError('financial_ledger_invalid')
    if budget_amendment is not None and resume_source is not None:
        exposure_ref = f.get('continuation_exposure_amendment')
        if (f.get('continuation_authorization') is None
                or not isinstance(exposure_ref, Mapping)
                or exposure_ref.get('sha256') != _O4_RETRY_CAP_REMOVAL_SHA256):
            raise FinancialError('financial_ledger_invalid')
        try:
            budget_ref = Source.model_validate(budget_amendment)
            timing_ref = Source.model_validate(timing_proposal)
            resume_ref = Source.model_validate(resume_source)
            validate_o9_resume_source(resume_ref)
            validate_o9_budget_amendment_source(budget_ref)
            stored_card = (FinancialAuthorization.model_validate(
                Source.model_validate(f['authority'])._json_for_validation())
                if timing_ref.sha256 != _O9_TIMING_PROPOSAL_SHA256 else None)
            validate_continuation_timing_proposal_source(timing_ref,
                budget_amendment=budget_ref, resume_source=resume_ref,
                ceiling_amendment=(Source.model_validate(f['continuation_ceiling_amendment'])
                    if f.get('continuation_ceiling_amendment') is not None else None),
                retry_scope=Source.model_validate(exposure_ref),
                price_source=(stored_card.price if stored_card is not None else None),
                now=(stored_card.approved_at if stored_card is not None else datetime.now(timezone.utc)),
                end=(stored_card.valid_until if stored_card is not None else datetime.now(timezone.utc)),
                existing_authorization=True)
        except (FinancialError, ValueError, TypeError):
            raise FinancialError('financial_ledger_invalid') from None
    ceiling_amendment = f.get('continuation_ceiling_amendment')
    if ceiling_amendment is not None:
        try:
            budget_ref = Source.model_validate(budget_amendment)
            validate_o16_ceiling_amendment_source(
                Source.model_validate(ceiling_amendment), prior_budget_amendment=budget_ref)
        except (FinancialError, ValueError, TypeError):
            raise FinancialError('financial_ledger_invalid') from None
    total_ceiling_amendment = f.get('continuation_total_ceiling_amendment')
    if total_ceiling_amendment is not None:
        try:
            stored_card = FinancialAuthorization.model_validate(
                Source.model_validate(f['authority'])._json_for_validation())
            total_ceiling_ref = Source.model_validate(total_ceiling_amendment)
            if stored_card.continuation_total_ceiling_amendment != total_ceiling_ref:
                raise FinancialError('financial_ledger_invalid')
            if stored_card.cal_approval is not None or stored_card.cal_replacement_decision is not None:
                prior_budget_ref = stored_card.cal_prior_budget_amendment
                prior_ceiling_ref = stored_card.cal_ceiling_amendment
            else:
                prior_budget_ref = stored_card.continuation_budget_amendment
                prior_ceiling_ref = stored_card.continuation_ceiling_amendment
            if prior_budget_ref is None or prior_ceiling_ref is None:
                raise FinancialError('financial_ledger_invalid')
            validate_o32_total_ceiling_amendment_source(
                total_ceiling_ref, prior_budget_amendment=prior_budget_ref,
                prior_ceiling_amendment=prior_ceiling_ref)
        except (FinancialError, ValueError, TypeError, KeyError):
            raise FinancialError('financial_ledger_invalid') from None
    if (f.get('continuation_total_ceiling_amendment') is not None
            or f.get('continuation_working_allocation_amendment') is not None):
        try:
            stored_card = FinancialAuthorization.model_validate(
                Source.model_validate(f['authority'])._json_for_validation())
            working_allocation_amendment = f.get('continuation_working_allocation_amendment')
            source_ref = (Source.model_validate(working_allocation_amendment)
                if working_allocation_amendment is not None else None)
            if stored_card.continuation_working_allocation_amendment != source_ref:
                raise FinancialError('financial_ledger_invalid')
            if source_ref is not None:
                if (stored_card.continuation_total_ceiling_amendment is None
                        or stored_card.continuation_budget_amendment is None
                        or stored_card.continuation_ceiling_amendment is None):
                    raise FinancialError('financial_ledger_invalid')
                validate_continuation_working_allocation_source(source_ref,
                    total_ceiling_amendment=stored_card.continuation_total_ceiling_amendment,
                    prior_budget_amendment=stored_card.continuation_budget_amendment,
                    prior_ceiling_amendment=stored_card.continuation_ceiling_amendment)
        except (FinancialError, ValueError, TypeError, KeyError):
            raise FinancialError('financial_ledger_invalid') from None
    Caps.model_validate(f['caps'])
    partial = record.get('partial_liability_revaluation')
    if partial is not None:
        if (not isinstance(partial, Mapping) or not isinstance(partial.get('event_id'), str)
                or not isinstance(partial.get('payload'), Mapping)
                or partial['payload'].get('event_type') != 'partial_liability_revalued'
                or partial['payload'].get('reservation_id') != record.get('reservation_id')
                or partial['payload'].get('reservation_identity_sha256') != partial_revaluation_identity_sha256(record)
                or record.get('financial_terminal_state') == 'cancelled_unused'):
            raise FinancialError('financial_ledger_invalid')
    if (f['scope_id'] != scope_id or set(f['providers_eur']) != set(record['plan']['providers'])
            or amount(f['rate']) <= 0 or amount(f['cash_eur']) != amount(f['gross_eur'])
            or sum((amount(v) for v in f['providers_eur'].values()), Decimal(0)) != amount(f['gross_eur'])
            or amount(f['gross_eur']) < liability(amount(record['reserved_cost_usd']) * amount(f['rate']))
            or amount(f['external_cash_eur']) != amount(f['external_gross_eur'])):
        raise FinancialError('financial_ledger_invalid')
    terminal = record.get('financial_terminal_state')
    cancellation = record.get('financial_cancellation')
    if terminal is None:
        if cancellation is not None:
            raise FinancialError('financial_ledger_invalid')
    elif terminal in {'cancelled_unused', 'contradicted'}:
        if (not isinstance(cancellation, dict)
                or cancellation.get('status') != terminal
                or cancellation.get('event_id') != f"cancel-unused:{record.get('reservation_id')}"
                or not isinstance(cancellation.get('proof'), dict)
                or not isinstance(cancellation.get('restored_funding_by_bucket'), dict)
                or not cancellation.get('reservation_snapshot_sha256')):
            raise FinancialError('financial_ledger_invalid')
        try:
            for digest in (cancellation.get('proof_sha256', ''), cancellation.get('reservation_snapshot_sha256', '')):
                if (not isinstance(digest, str) or len(digest) != 64
                        or any(ch not in '0123456789abcdef' for ch in digest)):
                    raise ValueError('cancellation hash invalid')
            restored = {k: amount(v) for k, v in cancellation['restored_funding_by_bucket'].items()}
            if (set(restored) != set(record.get('funding_moves', {}))
                    or restored != {k: amount(v) for k, v in record['funding_moves'].items()}
                    or sum(restored.values(), Decimal(0)) != amount(cancellation.get('restored_funding_usd', -1))):
                raise ValueError('restored funding mismatch')
            proof_digest = hashlib.sha256(json.dumps(cancellation['proof'], sort_keys=True).encode()).hexdigest()
            if proof_digest != cancellation['proof_sha256']:
                raise ValueError('cancellation proof digest mismatch')
            artifacts = cancellation['proof'].get('verified_evidence', {}).get('artifacts')
            if (not isinstance(artifacts, list) or len(artifacts) < 3
                    or any(not isinstance(a, dict) or not a.get('path') for a in artifacts)):
                raise ValueError('cancellation artifacts missing')
            for artifact in artifacts:
                digest = artifact.get('sha256')
                if (not isinstance(digest, str) or len(digest) != 64
                        or any(ch not in '0123456789abcdef' for ch in digest)):
                    raise ValueError('cancellation artifact hash invalid')
            if terminal == 'cancelled_unused':
                original = cancellation.get('reservation_snapshot')
                if not isinstance(original, dict):
                    raise ValueError('cancellation original reservation snapshot missing')
                snapshot = hashlib.sha256(json.dumps(original, sort_keys=True,
                    separators=(',', ':')).encode()).hexdigest()
                if snapshot != cancellation['reservation_snapshot_sha256']:
                    raise ValueError('cancellation original reservation snapshot hash mismatch')
                current = dict(record)
                current.pop('financial_terminal_state', None)
                current.pop('financial_cancellation', None)
                current.pop('released_usd', None)
                current.pop('released_by_bucket', None)
                comparable = dict(original)
                comparable.pop('released_usd', None)
                comparable.pop('released_by_bucket', None)
                if current != comparable:
                    raise ValueError('cancelled reservation source fields changed')
                prior_released = amount(original.get('released_usd', '0'))
                prior_buckets = original.get('released_by_bucket', {})
                expected_buckets = {key: amount(value) for key, value in prior_buckets.items()}
                for key, value in restored.items():
                    expected_buckets[key] = expected_buckets.get(key, Decimal(0)) + value
                if (amount(record.get('released_usd', '0')) != prior_released + amount(record['reserved_cost_usd'])
                        or {key: amount(value) for key, value in record.get('released_by_bucket', {}).items()} != expected_buckets):
                    raise ValueError('cancelled reservation release counters changed')
        except (ValueError, TypeError, KeyError) as exc:
            raise FinancialError('financial_ledger_invalid') from exc
    else:
        raise FinancialError('financial_ledger_invalid')
    if (cache_key is not None and source_cache is not None
            and source_cache["uncached_source_read_count"] == uncached_reads_before
            and len(source_cache["stored_commitments"]) < _STORED_COMMITMENT_VALIDATION_CACHE_MAX_ROWS):
        source_cache["stored_commitments"][cache_key] = True


def revalidate_financial_record(record: dict, *, state: dict, now: datetime, end: datetime,
                                quote_freshness_at: datetime | None = None,
                                existing_retrieval: bool = False) -> None:
    if record.get('execution_scope') == 'offline_simulation':
        return
    try:
        financial = record['financial']
        source = financial['authority']
        receipt_ref = financial.get("week_freshness_receipt")
        week_authority_ref = financial.get("week_plan_authority")
        frozen_week_review = (isinstance(week_authority_ref, Mapping)
            and isinstance(week_authority_ref.get("financial_freshness_policy"), Mapping)
            and week_authority_ref["financial_freshness_policy"].get("policy_id")
                == "week-frozen-reviewed-cost-v1")
        if receipt_ref is not None:
            authority_ref = week_authority_ref
            if not isinstance(authority_ref, Mapping) or not isinstance(receipt_ref, Mapping):
                raise FinancialError("financial_week_freshness_invalid")
            if (authority_ref.get("financial_freshness_receipt_path") != receipt_ref.get("path")
                    or authority_ref.get("financial_freshness_receipt_sha256") != receipt_ref.get("sha256")
                    or authority_ref.get("entry_id") != receipt_ref.get("entry_id")):
                raise FinancialError("financial_week_freshness_invalid")
        # A new provider creation claim checks quote age at that claim. Later
        # stages reuse its durable proof so a retained DAY pair can retrieve
        # after 86,400 seconds while source hashes and approval still recheck.
        proofs = record.get('creation_quote_checked_at', {})
        launch_at = (stamp(quote_freshness_at) if quote_freshness_at is not None else
            max((stamp(datetime.fromisoformat(value)) for value in proofs.values()),
                default=stamp(datetime.fromisoformat(record['evidence']['cap_started_at']['value']))))
        validate_authority({'source_path': source['path'], 'source_sha256': source['sha256']},
            binding=financial['binding'], scope_id=financial['scope_id'], now=now, end=end,
            quote_freshness_at=launch_at,
            week_authority_ref=week_authority_ref if receipt_ref is not None or frozen_week_review else None,
            existing_authorization=True)
        if (state.get('cleanup_blocked') and not existing_retrieval) or state.get('budget_blocked'):
            raise FinancialError('financial_outstanding_liability')
        # Existing records already include this reservation: add no new exposure.
        check_shared_finances(state, {**financial, 'gross_eur':'0', 'cash_eur':'0',
            'providers_eur':dict.fromkeys(financial['providers_eur'], '0')},
            remaining_usd=sum((amount(v) for v in state['funding_remaining'].values()), Decimal(0)),
            current_reservation_id=record.get('reservation_id'))
        require_transfer_capability(record['plan']['cost_envelopes'])
    except FinancialError:
        raise
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise FinancialError('financial_authorization_invalid') from exc
