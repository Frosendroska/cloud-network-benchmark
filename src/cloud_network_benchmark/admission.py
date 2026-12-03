"""Offline schedule admission and a small, controller-local budget ledger.

This module deliberately performs no provider, subprocess, or benchmark work.
Callers receive durable evidence before handing work to the lifecycle layer.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from datetime import date
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from pydantic import ValidationError

from .contracts.admission import (ExpiryEvidence, ExpiryRequest, ReservationEvidence,
                                  ReservationRequest)
from .contracts.common import Evidence, ExperimentMode, Provider, StringEvidence
from .scheduling import assess_provider_skew, inspect_schedule, load_schedule
from .financial_controls import (FinancialError, legacy_usd_budget_exceeded,
    validate_paid_financial_plan, check_shared_finances, revalidate_financial_record,
    validate_stored_commitment, transfer_terms, _begin_ledger_source_validation_scope,
    _end_ledger_source_validation_scope, validate_partial_revaluation_sources,
    partial_revaluation_identity_sha256, Source, FinancialAuthorization, amount, digest,
    CALReplacementFinancialDecision, _CAL_REPLACEMENT_SOURCE_SHA256,
    _o3_predecessor_cleanup_event_index, _validate_o3_predecessor_terminal)
from .validation_profiles import DAY_26H_PROFILE, DAY_27H_PROFILE, DAY_PROFILES, PROFILE_SPECS, validate_profile_allowance


_CAL_CURRENT_HISTORY_FUNDING_SOURCE_SHA256 = (
    "0da37ba8da1490baa6ce132056a6fce76873eb98f85eeba3dae64077fd3a9874")
_CAL_DELEGATED_CONTINUATION_SOURCE_SHA256 = (
    "0dca17a100f06943576a839c32677000625366fa73db49eb2b62e604cd75cca7")
# Deliberately unset until a concrete root-reviewed disposition is installed.
# Synthetic transaction tests may patch this exact path/hash pin in-process.
_CAL_ZERO_EFFECTS_DISPOSITION_PIN: tuple[str, str] | None = (
    "/etc/cloud-network-benchmark/unbound-evidence/unbound-case/operator-case/reviewed-evidence/unbound-case/unbound-case/CAL-controller-only-continuation-disposition-03.json",
    "02ea80783213af585a48e44a4ad84a50dad9d251635f73f3699de644926ecb80",
)
_CAL_CURRENT_HISTORY_FUNDING_USD = {
    "primary": Decimal("5.8142"), "uncertainty": Decimal("1.7443"),
    "tax": Decimal("0"), "replacements": Decimal("0"), "optional": Decimal("0")}


def _validated_day_current_history_funding(
        bundle: Mapping[str, Any] | None, financial_plans: Sequence[tuple[Any, Any]] | None,
        inputs: Any, scope_id: str, now: datetime):
    expected_keys = {'operator_scope_source', 'expected_closed_ledger',
        'financial_authorization_sha256', 'normalized_cost_sha256'}
    if not isinstance(bundle, Mapping) or set(bundle) != expected_keys:
        raise ValueError('financial_amendment_invalid: exact DAY current-history source bundle required')
    if not isinstance(financial_plans, Sequence) or len(financial_plans) != 1:
        raise ValueError('financial_amendment_invalid: exactly one generated DAY plan/request is required')
    try:
        scope_source = Source.model_validate(bundle['operator_scope_source'])
        baseline = bundle['expected_closed_ledger']
        if (not isinstance(baseline, Mapping) or set(baseline) != {'revision', 'sha256'}
                or type(baseline['revision']) is not int or baseline['revision'] < 0
                or not isinstance(baseline['sha256'], str)
                or not re.fullmatch(r'[0-9a-f]{64}', baseline['sha256'])
                or bundle['normalized_cost_sha256'] != inputs.payload_sha256
                or not re.fullmatch(r'[0-9a-f]{64}', str(bundle['financial_authorization_sha256']))):
            raise ValueError('invalid closed ledger or exact DAY cost/authority binding')
        plan, request = financial_plans[0]
        if (getattr(plan, 'costs', None) is None
                or plan.costs.payload_sha256 != inputs.payload_sha256
                or plan.costs.source_path != inputs.source_path
                or plan.execution_scope != 'paid_request'):
            raise ValueError('DAY plan does not use the reviewed paid cost Source')
        snapshot = validate_paid_financial_plan(plan, request, scope_id=scope_id, now=now)
        if not isinstance(snapshot, Mapping):
            raise ValueError('DAY plan did not produce a canonical financial snapshot')
        authority = Source.model_validate(snapshot['authority'])
        card = FinancialAuthorization.model_validate(authority.json())
        binding = snapshot['binding']
        proposal = inputs.payload.get('day_financial_proposal')
        profile_id = binding.get('workflow_profile')
        if (not isinstance(proposal, Mapping)
                or authority.sha256 != bundle['financial_authorization_sha256']
                or snapshot.get('scope_id') != scope_id or card.ledger_scope_id != scope_id
                or card.price.path != inputs.source_path or card.price.sha256 != inputs.payload_sha256
                or card.day_scope_source != scope_source
                or str(binding.get('mode', '')).rsplit('.', 1)[-1].lower() != 'diagnostic_day'
                or binding.get('config_id') != 'exp-001-day'
                or profile_id not in DAY_PROFILES
                or proposal.get('profile_id') != profile_id
                or binding.get('lifetime_cap_seconds') != (
                    97200 if profile_id == DAY_27H_PROFILE else 93600)
                or (profile_id == DAY_27H_PROFILE and
                    (card.day_numeric_agreement_source is None
                     or card.day_numeric_agreement_source.model_dump()
                        != proposal.get('numeric_agreement')))
                or (profile_id == DAY_26H_PROFILE and
                    card.day_numeric_agreement_source is not None)
                or len(card.entries) != 1 or card.approved_run_count != 3
                or set(binding.get('run_ids', {})) != {'aws', 'azure', 'gcp'}
                or len(set(binding.get('run_ids', {}).values())) != 3
                or set(binding.get('resources', {})) != {'aws', 'azure', 'gcp'}
                or any(binding['resources'][provider].get('vms') != 2
                    for provider in ('aws', 'azure', 'gcp'))
                or card.batch_id != snapshot.get('batch_id')
                or card.stage_id != snapshot.get('stage_id')):
            raise ValueError('DAY authorization/card/plan scope mismatch')
        scope = scope_source.json()
        if (scope.get('binding_sha256') != digest(binding)
                or scope.get('grant_identity_sha256') != snapshot.get('day_grant_identity_sha256')
                or scope.get('case_total_eur') != str(sum(
                    (amount(v) for v in snapshot['providers_eur'].values()), Decimal(0))
                    + amount(scope.get('archive_cost_eur')))):
            raise ValueError('DAY operator scope differs from generated finance binding')
        return scope_source, dict(baseline), authority, card, dict(snapshot), plan, request
    except Exception as exc:
        raise ValueError('financial_amendment_invalid: exact typed DAY funding validation failed') from exc


def _validated_cal_current_history_funding(
        bundle: Mapping[str, Any] | None, financial_plans: Sequence[tuple[Any, Any]] | None,
        inputs: Any, scope_id: str, now: datetime):
    """Validate the one exact CAL funding exception using a real typed plan."""
    expected_keys = {"source", "expected_closed_ledger", "financial_authorization_sha256",
        "normalized_cost_sha256"}
    if not isinstance(bundle, Mapping) or set(bundle) != expected_keys:
        raise ValueError("financial_amendment_invalid: exact CAL current-history source bundle required")
    if not isinstance(financial_plans, Sequence) or len(financial_plans) != 1:
        raise ValueError("financial_amendment_invalid: exactly one generated CAL plan/request is required")
    try:
        source = Source.model_validate(bundle["source"])
        source.json()
        if source.sha256 != _CAL_CURRENT_HISTORY_FUNDING_SOURCE_SHA256:
            raise ValueError("wrong CAL funding source")
        baseline = bundle["expected_closed_ledger"]
        if (not isinstance(baseline, Mapping) or set(baseline) != {"revision", "sha256"}
                or type(baseline["revision"]) is not int or baseline["revision"] < 0
                or not isinstance(baseline["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", baseline["sha256"])):
            raise ValueError("invalid closed-ledger identity")
        if (bundle["normalized_cost_sha256"] != inputs.payload_sha256
                or not re.fullmatch(r"[0-9a-f]{64}", str(bundle["financial_authorization_sha256"]))):
            raise ValueError("CAL cost or authorization binding mismatch")
        plan, request = financial_plans[0]
        plan_costs = getattr(plan, "costs", None)
        if (plan_costs is None or plan_costs.payload_sha256 != inputs.payload_sha256
                or plan_costs.source_path != inputs.source_path):
            raise ValueError("CAL plan does not use the reconciled cost Source")
        snapshot = validate_paid_financial_plan(plan, request, scope_id=scope_id, now=now)
        if not isinstance(snapshot, Mapping):
            raise ValueError("CAL plan did not produce a canonical financial snapshot")
        authority = Source.model_validate(snapshot["authority"])
        from .financial_controls import FinancialAuthorization
        card = FinancialAuthorization.model_validate(authority.json())
        binding = snapshot["binding"]
        if (authority.sha256 != bundle["financial_authorization_sha256"]
                or snapshot.get("scope_id") != scope_id
                or card.ledger_scope_id != scope_id
                or card.price.path != inputs.source_path
                or card.price.sha256 != inputs.payload_sha256
                or card.cal_approval is None
                or card.continuation_authorization is not None
                or binding.get("mode") != "calibration"
                or binding.get("config_id") != "exp-001-calibration"
                or binding.get("workflow_profile") != "all_cloud_calibration_v1"
                or binding.get("lifetime_cap_seconds") != 5100
                or len(card.entries) != 1 or card.approved_run_count != 3
                or set(binding.get("run_ids", {})) != {"aws", "azure", "gcp"}
                or len(set(binding.get("run_ids", {}).values())) != 3
                or set(binding.get("resources", {})) != {"aws", "azure", "gcp"}
                or any(binding["resources"][provider].get("vms") != 2
                       for provider in ("aws", "azure", "gcp"))
                or card.batch_id != snapshot.get("batch_id")
                or card.stage_id != snapshot.get("stage_id")):
            raise ValueError("CAL authorization/card/plan scope mismatch")
        return source, dict(baseline), authority, card, dict(snapshot), plan, request
    except Exception as exc:
        raise ValueError("financial_amendment_invalid: exact typed CAL funding validation failed") from exc


def _validated_cal_replacement_funding(
        bundle: Mapping[str, Any] | None, financial_plans: Sequence[tuple[Any, Any]] | None,
        inputs: Any, scope_id: str, now: datetime):
    """Validate one replacement CAL decision against the direct human Source and typed card."""
    expected_keys = {"source", "expected_closed_ledger", "prior_reservation_id",
        "financial_authorization_sha256", "normalized_cost_sha256"}
    if not isinstance(bundle, Mapping) or set(bundle) != expected_keys:
        raise ValueError("financial_amendment_invalid: exact CAL replacement decision required")
    if not isinstance(financial_plans, Sequence) or len(financial_plans) != 1:
        raise ValueError("financial_amendment_invalid: exactly one generated replacement CAL plan/request is required")
    try:
        source = Source.model_validate(bundle["source"])
        source.json()
        if source.sha256 != _CAL_REPLACEMENT_SOURCE_SHA256:
            raise ValueError("wrong CAL replacement instruction Source")
        baseline = bundle["expected_closed_ledger"]
        if (not isinstance(baseline, Mapping) or set(baseline) != {"revision", "sha256"}
                or type(baseline["revision"]) is not int or baseline["revision"] < 0
                or not isinstance(baseline["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", baseline["sha256"])):
            raise ValueError("invalid closed-ledger identity")
        plan, request = financial_plans[0]
        if (getattr(plan, "costs", None) is None
                or plan.costs.payload_sha256 != inputs.payload_sha256
                or plan.costs.source_path != inputs.source_path
                or bundle["normalized_cost_sha256"] != inputs.payload_sha256):
            raise ValueError("replacement CAL plan does not use the reconciled cost Source")
        auth = plan.prerequisites.get("paid_authorization", {})
        if (not isinstance(auth, Mapping)
                or auth.get("source_sha256") != bundle["financial_authorization_sha256"]
                or not re.fullmatch(r"[0-9a-f]{64}", str(bundle["financial_authorization_sha256"]))):
            raise ValueError("replacement CAL decision does not bind the typed financial card")
        snapshot = validate_paid_financial_plan(plan, request, scope_id=scope_id, now=now)
        if not isinstance(snapshot, Mapping):
            raise ValueError("replacement CAL plan did not produce a canonical financial snapshot")
        authority = Source.model_validate(snapshot["authority"])
        card = FinancialAuthorization.model_validate(authority.json())
        binding = snapshot["binding"]
        decision = card.cal_replacement_decision
        runtime_ref = Source.model_validate(binding.get("runtime", {}).get("runtime_source", {}))
        runtime = runtime_ref.json()
        runtime_authority = Source.model_validate(runtime.get("calibration_plan_authority_source", {}))
        barrier = runtime.get("measurement_start_barrier", {})
        if (runtime_authority != source
                or runtime.get("workflow_profile") != "all_cloud_calibration_v1"
                or not isinstance(barrier, Mapping)
                or barrier.get("start_policy") != "independent_ready"
                or runtime.get("calibration_manual_review_fallback") is not False):
            raise ValueError("CAL replacement needs the pinned automatic-plan Source, independent-ready barrier, and disabled manual fallback")
        if (decision is None or card.cal_approval is not None
                or decision.source != source
                or decision.predecessor_reservation_id != bundle["prior_reservation_id"]
                or decision.closed_ledger_revision != baseline["revision"]
                or decision.closed_ledger_sha256 != baseline["sha256"]
                or decision.batch_id != card.batch_id
                or decision.stage_id != card.stage_id
                or decision.run_ids != binding.get("run_ids")
                or decision.normalized_cost_sha256 != inputs.payload_sha256
                or authority.sha256 != bundle["financial_authorization_sha256"]
                or snapshot.get("scope_id") != scope_id
                or card.ledger_scope_id != scope_id
                or card.price.path != inputs.source_path
                or card.price.sha256 != inputs.payload_sha256
                or card.continuation_authorization is not None
                or binding.get("mode") != "calibration"
                or binding.get("config_id") != "exp-001-calibration"
                or binding.get("workflow_profile") != "all_cloud_calibration_v1"
                or binding.get("lifetime_cap_seconds") != 5100
                or len(card.entries) != 1 or card.approved_run_count != 3
                or set(binding.get("run_ids", {})) != {"aws", "azure", "gcp"}
                or len(set(binding.get("run_ids", {}).values())) != 3
                or set(binding.get("resources", {})) != {"aws", "azure", "gcp"}
                or any(binding["resources"][provider].get("vms") != 2
                       for provider in ("aws", "azure", "gcp"))
                or card.batch_id != snapshot.get("batch_id")
                or card.stage_id != snapshot.get("stage_id")):
            raise ValueError("CAL replacement Source/card/plan scope mismatch")
        return source, dict(baseline), decision, authority, card, dict(snapshot), plan, request
    except ValueError as exc:
        if str(exc).startswith("CAL replacement needs the pinned automatic-plan Source"):
            raise
        raise ValueError("financial_amendment_invalid: exact typed CAL replacement validation failed") from exc
    except Exception as exc:
        raise ValueError("financial_amendment_invalid: exact typed CAL replacement validation failed") from exc


def _decimal(value: Any, name: str = "money") -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite nonnegative Decimal")
    try:
        result = Decimal(str(value))
    except Exception as exc:
        raise ValueError(f"{name} must be a finite nonnegative Decimal") from exc
    if not result.is_finite() or result < 0:
        raise ValueError(f"{name} must be a finite nonnegative Decimal")
    return result


def _validated_o32_amendment_sources(bundle: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
    """Validate the non-dispatch O32 source chain used for a locked top-up check."""
    from .financial_controls import Source, validate_o32_total_ceiling_amendment_source
    expected_keys = {"total_ceiling_amendment", "prior_budget_amendment", "prior_ceiling_amendment"}
    if not isinstance(bundle, Mapping) or set(bundle) != expected_keys:
        raise ValueError("O32 source bundle must contain exactly the O9, O16 and O32 Sources")
    refs = {key: Source.model_validate(value) for key, value in bundle.items()}
    validated = validate_o32_total_ceiling_amendment_source(
        refs["total_ceiling_amendment"],
        prior_budget_amendment=refs["prior_budget_amendment"],
        prior_ceiling_amendment=refs["prior_ceiling_amendment"])
    return validated, refs


def _validated_continuation_working_allocation(
        financial_plans: Sequence[tuple[Any, Any]] | None, inputs: Any,
        scope_id: str, now: datetime):
    """Recompute both parents' financial snapshots through the production validator."""
    if not isinstance(financial_plans, Sequence) or len(financial_plans) != 2:
        raise ValueError("financial_amendment_invalid: actual two-parent S1/S3 DRAFT plans are required")
    from .financial_controls import (FinancialAuthorization, Source,
        validate_continuation_working_allocation_source)
    canonical = []
    card = source = None
    try:
        for item in financial_plans:
            if (not isinstance(item, Sequence) or len(item) != 2):
                raise ValueError("each financial plan item must be a generated plan/request pair")
            plan, request = item
            plan_costs = getattr(plan, "costs", None)
            if (plan_costs is None or plan_costs.payload_sha256 != inputs.payload_sha256
                    or plan_costs.source_path != inputs.source_path):
                raise ValueError("DRAFT plan does not use the reviewed cost Source")
            snapshot = validate_paid_financial_plan(
                plan, request, scope_id=scope_id, now=now)
            if not isinstance(snapshot, Mapping):
                raise ValueError("DRAFT plan did not produce a canonical financial snapshot")
            authority = Source.model_validate(snapshot["authority"])
            current_card = FinancialAuthorization.model_validate(authority.json())
            current_source = current_card.continuation_working_allocation_amendment
            if (current_source is None
                    or snapshot.get("continuation_working_allocation_amendment")
                       != current_source.model_dump(mode="python")):
                raise ValueError("DRAFT card lacks the standing working-allocation Source")
            validate_continuation_working_allocation_source(current_source,
                total_ceiling_amendment=current_card.continuation_total_ceiling_amendment,
                prior_budget_amendment=current_card.continuation_budget_amendment,
                prior_ceiling_amendment=current_card.continuation_ceiling_amendment)
            if (current_card.ledger_scope_id != scope_id
                    or current_card.price.path != inputs.source_path
                    or current_card.price.sha256 != inputs.payload_sha256
                    or snapshot.get("scope_id") != scope_id
                    or snapshot.get("stage_id") != current_card.stage_id
                    or snapshot.get("batch_id") != current_card.batch_id):
                raise ValueError("DRAFT card, cost Source and ledger scope differ")
            if card is None:
                card, source = current_card, current_source
            elif (current_card != card or current_source != source
                    or snapshot.get("authority", {}).get("sha256")
                       != canonical[0]["authority"].get("sha256")):
                raise ValueError("the pair must use one identical typed card and working Source")
            canonical.append(dict(snapshot))
    except Exception as exc:
        raise ValueError("financial_amendment_invalid: actual typed pair DRAFT validation failed") from exc
    campaign_ids = {row.get("binding", {}).get("campaign_id") for row in canonical}
    expected_campaign_ids = {entry.get("campaign_id") for entry in card.entries}
    if (len(campaign_ids) != 2 or campaign_ids != expected_campaign_ids
            or {entry.get("priority") for entry in card.entries} != {"P0", "P1"}
            or {entry.get("mode") for entry in card.entries} != {"acceptance"}
            or any(set(entry.get("run_ids", {})) != {"aws", "azure", "gcp"}
                   for entry in card.entries)):
        raise ValueError("financial_amendment_invalid: standing Source is limited to its actual S1/S3 six-child pair")
    # Build the pair quote from the two canonical production snapshots. External
    # liabilities remain a shared high-water and are therefore not summed.
    pair = dict(canonical[0])
    pair["gross_eur"] = str(sum((_decimal(row["gross_eur"]) for row in canonical), Decimal("0")))
    pair["cash_eur"] = str(sum((_decimal(row["cash_eur"]) for row in canonical), Decimal("0")))
    pair["providers_eur"] = {provider: str(sum(
        (_decimal(row["providers_eur"][provider]) for row in canonical), Decimal("0")))
        for provider in canonical[0]["providers_eur"]}
    return source, card, pair


def _funding_remaining_after_pair(
        available: Mapping[str, Any], planned: Mapping[str, Decimal | str]) -> dict[str, Decimal]:
    """Subtract actual unrounded bucket allocations, refusing cross-bucket netting."""
    buckets = ("primary", "replacements", "tax", "uncertainty", "optional")
    free = {bucket: _decimal(available.get(bucket, "0")) for bucket in buckets}
    required = {bucket: _decimal(planned.get(bucket, "0")) for bucket in buckets}
    if any(free[bucket] < required[bucket] for bucket in buckets):
        raise ValueError("budget_exhausted: exact pair funding is insufficient in a required bucket")
    return {bucket: free[bucket] - required[bucket] for bucket in buckets}


class _FifoLedgerLockGate:
    """Order same-process waiters while flock remains the actual cross-process lock."""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.next_ticket = 0
        self.serving_ticket = 0
        self.cancelled: set[int] = set()

    def enter(self, deadline: float) -> int:
        with self.condition:
            ticket = self.next_ticket
            self.next_ticket += 1
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("ledger_unavailable: lock timeout")
                    if ticket == self.serving_ticket:
                        return ticket
                    self.condition.wait(remaining)
            except BaseException:
                self.cancelled.add(ticket)
                self._advance_cancelled()
                self.condition.notify_all()
                raise

    def _advance_cancelled(self) -> None:
        while self.serving_ticket in self.cancelled:
            self.cancelled.remove(self.serving_ticket)
            self.serving_ticket += 1

    def cancel(self, ticket: int) -> None:
        with self.condition:
            if ticket == self.serving_ticket:
                self.serving_ticket += 1
                self._advance_cancelled()
            elif ticket > self.serving_ticket:
                self.cancelled.add(ticket)
            self.condition.notify_all()

    def release(self, ticket: int) -> None:
        with self.condition:
            if ticket != self.serving_ticket:
                raise RuntimeError("ledger lock FIFO ticket released out of order")
            self.serving_ticket += 1
            self._advance_cancelled()
            self.condition.notify_all()


_LEDGER_LOCK_REGISTRY_PID = os.getpid()
_LEDGER_LOCK_REGISTRY_GUARD = threading.Lock()
_LEDGER_LOCK_GATES: dict[tuple[int, int], _FifoLedgerLockGate] = {}
_LEDGER_LOCK_TICKETS: dict[tuple[int, int], tuple[_FifoLedgerLockGate, int]] = {}
_LEDGER_SOURCE_SCOPES: dict[tuple[int, int, int], Any] = {}


def _reset_ledger_lock_registry_after_fork() -> None:
    """Discard vanished parent-thread tickets in a forked child process."""
    global _LEDGER_LOCK_REGISTRY_PID, _LEDGER_LOCK_REGISTRY_GUARD
    global _LEDGER_LOCK_GATES, _LEDGER_LOCK_TICKETS, _LEDGER_SOURCE_SCOPES
    _LEDGER_LOCK_REGISTRY_PID = os.getpid()
    _LEDGER_LOCK_REGISTRY_GUARD = threading.Lock()
    _LEDGER_LOCK_GATES = {}
    _LEDGER_LOCK_TICKETS = {}
    _LEDGER_SOURCE_SCOPES = {}


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_ledger_lock_registry_after_fork)


def _ledger_lock_gate(fd: int) -> _FifoLedgerLockGate:
    global _LEDGER_LOCK_REGISTRY_PID
    pid = os.getpid()
    if _LEDGER_LOCK_REGISTRY_PID != pid:
        _reset_ledger_lock_registry_after_fork()
    info = os.fstat(fd)
    key = (info.st_dev, info.st_ino)
    with _LEDGER_LOCK_REGISTRY_GUARD:
        gate = _LEDGER_LOCK_GATES.get(key)
        if gate is None:
            gate = _FifoLedgerLockGate()
            _LEDGER_LOCK_GATES[key] = gate
        return gate


def _register_ledger_lock_ticket(fd: int, gate: _FifoLedgerLockGate, ticket: int) -> None:
    with _LEDGER_LOCK_REGISTRY_GUARD:
        _LEDGER_LOCK_TICKETS[(os.getpid(), fd)] = (gate, ticket)


def _register_ledger_source_scope(fd: int, token: Any) -> None:
    key = (os.getpid(), threading.get_ident(), fd)
    with _LEDGER_LOCK_REGISTRY_GUARD:
        _LEDGER_SOURCE_SCOPES[key] = token


def _release_ledger_lock(fd: int) -> None:
    """Unlock and close a BudgetLedger fd before advancing its local FIFO gate."""
    with _LEDGER_LOCK_REGISTRY_GUARD:
        ticket = _LEDGER_LOCK_TICKETS.pop((os.getpid(), fd), None)
        source_token = _LEDGER_SOURCE_SCOPES.pop((os.getpid(), threading.get_ident(), fd), None)
    gate_error = None
    source_scope_error = None
    try:
        if source_token is not None:
            try:
                _end_ledger_source_validation_scope(source_token)
            except BaseException as exc:
                source_scope_error = exc
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    finally:
        if ticket is not None:
            gate, number = ticket
            try:
                gate.release(number)
            except BaseException as exc:
                gate_error = exc
    if gate_error is not None:
        raise gate_error
    if source_scope_error is not None:
        raise source_scope_error


def _hash(value: str, name: str) -> str:
    if not value or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError(f"{name} must be lowercase SHA-256")
    return value


# The offline exception is intentionally bound to this one reviewed source and
# the four reservations produced by the two failed acceptance attempts.
_UNLAUNCHED_SOURCE_COMMIT = "70267ec9dd58b0149f281fb66a8d2520b19cfd92"
_UNLAUNCHED_SOURCE_TREE = "cfdd9dda76ee4dbb3f42c08d5dcf364d962545ac"
_USER_ACCOUNTING_EXCEPTION_SHA256 = "ae1b1dc8f283ce9926de07e70d72caa85883f78d1b6632a8391e3c4e52a56ac8"
_UNLAUNCHED_RESERVATIONS = {
    "609687d8ec5928cde1915b7d2fc2cc49": ("acceptance-20261123T151109Z-52ef4ee7", "V-S1", "20261123T151109Z-exp-903-c7346234", "exp-903-acceptance"),
    "a331c6b0be290a7723782d478a4c4b33": ("acceptance-20261123T151109Z-52ef4ee7", "V-S3", "20261123T151110Z-exp-003-1e21615c", "exp-003-acceptance"),
    "f26710f8218ba3061a480b21337feebd": ("acceptance-20261123T155244Z-9b22b6f1", "V-S1", "20261123T155244Z-exp-903-4b8ee429", "exp-903-acceptance"),
    "306102d70d8e0cd0533e07e8d1ff4f06": ("acceptance-20261123T155244Z-9b22b6f1", "V-S3", "20261123T155244Z-exp-003-a151b36b", "exp-003-acceptance"),
}
_UNLAUNCHED_SOURCE_ARTIFACT_HASHES = {
    "609687d8ec5928cde1915b7d2fc2cc49": ("41f016f3a5b8570478cf96d2d86aff0097d1b56ef2a1170843ef2b31794076f9", "caa0d57bf858ab5be1cae74b1e67da1e78c4a2b2da16159d8cf38d66a6a7ca88"),
    "a331c6b0be290a7723782d478a4c4b33": ("41f016f3a5b8570478cf96d2d86aff0097d1b56ef2a1170843ef2b31794076f9", "c03360bf6f1966b46685dbb6b8e84e5c89138faa53abe51aa7a3adb9e00fad3e"),
    "f26710f8218ba3061a480b21337feebd": ("b1464ed9ae2909e334bc41cd0af32ec3a4d6e4e68e0b843feb3ad1b24772c8d0", "4e09c0d384650978c96fdd0dd0cbd09720529922b6127610efb15989a8323cb5"),
    "306102d70d8e0cd0533e07e8d1ff4f06": ("b1464ed9ae2909e334bc41cd0af32ec3a4d6e4e68e0b843feb3ad1b24772c8d0", "ac19c357425e6ad85a0894d4baae953534438e5daf643a2d0f604b3578e34ceb"),
}

# Narrow O26 S1 closeout correction. These source hashes pin the published
# original closeout and its three provider receipts; this does not authorize
# any other O26 reservation or imply final provider billing.
# The public source contains synthetic values in place of private evidence pins.
# Historical evidence still has to satisfy the original digest and identity checks.
_O26_S1_RESERVATION = "ef83dbb48e3a177e4ca6d633b390b37c"
_O26_S1_CLOSEOUT_SHA256 = "01c5d23418ed857aaa2fc135fc6a78d386af2670e908b0075bd3e6813d5038be"
_O26_S1_RECEIPTS = {
    "aws": "b90d2f5582e54b9abb9b27ceefb39cba2a8fe6338eb97f1dce79a126a6720ab7",
    "azure": "4b41d6ef8080f4b65da16c00a2b3064bd8a6d1e0e2039468e339c69eddb4f009",
    "gcp": "dcc87499198261a06708e7d6cf14063088466ca1a67902cc8a542665948b426d",
}

# O29 remains outside the active legacy allowlist. These immutable identities
# may only be admitted by a separately reviewed pair validator after a genuine
# human accounting Source is supplied and pinned in code. No runtime field,
# proof-file hash, or CLI flag can activate this branch.
_O29_RESERVATION_IDS = (
    "6d3f3c457207e55d0bab15a8bc7081cb",
    "54954012f8ed029e34c2ee6d79440c50",
)
_O29_STAGE_ID = "acceptance-20261128T153451Z-8a8ba8d6"
_O29_SOURCE_COMMIT = "c6fd3fc6c6de385b69b1fd0ec47a1f5e1f2ca3f8"
_O29_SOURCE_TREE = "b93b31b00b539007921a152c69c835dd00462af0"
_O29_LEDGER_SHA256 = "64416f91be028a074a1425c42291feab7b7ad6befa25eac8e477c4de915ccd3f"
_O29_LEDGER_COUNTS = {"reservations": 151, "claims": 151, "campaign_claims": 151,
    "events": 376, "source_history": 247}
_O29_CLOSEOUT_SHA256 = "553cb9e40638acbf0c9b11be109e90fce20433e7cfadcc31164d4fbe64bff13b"
_O29_TERMINAL_JOURNAL_SHA256 = "20297e4251e494389ab820067f1ac1562a78f3ca2bfbd994a03709bd33ed8bb9"
_O29_RECOVERY_SHA256S = {
    _O29_RESERVATION_IDS[0]: "eb73341ccc2677830d3e8302dec671a1cc18a9efd91cbfbe0e6fd886281adc78",
    _O29_RESERVATION_IDS[1]: "905a35f59671c10995bbe75f7e758f92bf141356087f0ec585fed558bb599827",
}
_O29_MEMBER_IDENTITIES = {
    _O29_RESERVATION_IDS[0]: {
        "attempt_id": "20261128T153451Z-exp-903-66d35a0e",
        "stage_id": _O29_STAGE_ID,
        "entry_id": "V-S1",
        "config_id": "exp-903-acceptance",
        "cap_started_at": "2026-11-28T15:45:15.517395+00:00",
        "cap_start_monotonic": 1491138.306796962,
    },
    _O29_RESERVATION_IDS[1]: {
        "attempt_id": "20261128T153451Z-exp-003-667a49f1",
        "stage_id": _O29_STAGE_ID,
        "entry_id": "V-S3",
        "config_id": "exp-003-acceptance",
        "cap_started_at": "2026-11-28T15:45:17.840894+00:00",
        "cap_start_monotonic": 1491140.630296985,
    },
}
_O29_ACCOUNTING_AUTHORIZATION_PIN: Mapping[str, str] | None = {
    "path": "/etc/cloud-network-benchmark/unbound-evidence/unbound-case/operator-case/reviewed-evidence/unbound-case/genuine-human-unused-accounting-correction-O29-01.json",
    "sha256": "37f4dcdc58f455cbdedf7814adb356b313cacc1a29d4d1f3fc7ffa3876dba8d3",
}
_O29_PAIR_INTERNAL_CONTEXT_TOKEN = object()
_O29_APPROVAL_CONVERSATION_ID = "c9aaaf7d-17b4-441a-b29a-7b3c954b77b3"
_O29_APPROVAL_TURN_ID = 'questionItemId:["request_user_input_async","call_c35a7b3451e6600e4c8d1a9d565b986f",0]'
_O29_APPROVAL_QUESTION_ITEM_ID = '["request_user_input_async","call_c35a7b3451e6600e4c8d1a9d565b986f",0]'
_O29_APPROVAL_MESSAGE_SHA256 = "6decaad413ac6f389dca93ab09ec0b9c689bbe66ab4d064c2c9a37bfd8e137e2"
_O29_APPROVAL_ANSWER = "Unbound private approval response"


def _require_o29_accounting_pin(reservation_id: str) -> None:
    if reservation_id not in _O29_RESERVATION_IDS:
        return
    if _O29_ACCOUNTING_AUTHORIZATION_PIN is None:
        raise ValueError("O29 pair cancellation is inactive: genuine accounting Source pin is absent")
    raise ValueError("O29 members require the exact pair preview/cancel entrypoint")


def _o29_pair_accounting_incomplete(state: Mapping[str, Any]) -> bool:
    """Block new reservations after a partial O29 cancellation transaction."""
    reservations = state.get("reservations", {})
    events = state.get("events", {})
    present = [rid for rid in _O29_RESERVATION_IDS if rid in reservations]
    event_started = any(f"cancel-unused:{rid}" in events for rid in _O29_RESERVATION_IDS)
    if not present and not event_started:
        return False
    records = [reservations[rid] for rid in present]
    started = event_started or any(record.get("financial_terminal_state") is not None
        or record.get("financial_cancellation") is not None for record in records)
    if not started:
        return False
    if set(present) != set(_O29_RESERVATION_IDS):
        return True
    for rid in _O29_RESERVATION_IDS:
        record = reservations[rid]
        cancellation = record.get("financial_cancellation", {})
        event_id = f"cancel-unused:{rid}"
        event = events.get(event_id, {}) if isinstance(events, Mapping) else {}
        payload = event.get("payload", {}) if isinstance(event, Mapping) else {}
        proof = cancellation.get("proof", {}) if isinstance(cancellation, Mapping) else {}
        verified = proof.get("verified_evidence", {}) if isinstance(proof, Mapping) else {}
        if not isinstance(verified, Mapping):
            verified = {}
        artifacts = verified.get("artifacts", []) if isinstance(verified, Mapping) else []
        event_digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        source_artifact_ok = isinstance(artifacts, list) and any(
            isinstance(artifact, Mapping)
            and artifact.get("kind") == "user_accounting_authorization"
            and artifact.get("path") == (_O29_ACCOUNTING_AUTHORIZATION_PIN or {}).get("path")
            and artifact.get("sha256") == (_O29_ACCOUNTING_AUTHORIZATION_PIN or {}).get("sha256")
            for artifact in artifacts)
        if (record.get("financial_terminal_state") != "cancelled_unused"
                or not isinstance(cancellation, Mapping)
                or cancellation.get("status") != "cancelled_unused"
                or cancellation.get("event_id") != event_id
                or verified.get("accounting_source_sha256") != (_O29_ACCOUNTING_AUTHORIZATION_PIN or {}).get("sha256")
                or not source_artifact_ok
                or payload.get("event_type") != "cancelled_unused"
                or payload.get("reservation_id") != rid
                or payload.get("proof_sha256") != cancellation.get("proof_sha256")
                or event.get("digest") != event_digest):
            return True
    return False

# Read-only native Linux observations documenting three same-UID host services
# whose cwd links are protected by the container. These are exact process
# identities and ancestry chains, never PID/command-name allowlists. The
# monotonic cap starts come from the original reservation-side host receipt.
_PROTECTED_PROC_OBSERVATION_SHA256 = "e800dd0f3cce9e3f17de397cacd6b0feb6db4db6e4e60bd459f2e0ae0dbcd9ad"
_PROTECTED_PROC_ANCESTRY_SHA256 = "1003f50bf869526a4556327f42e6ec6e03c8e8722b2e1c9c1c4fc1fae78d7d49"
_PROTECTED_PROC_BOOT_ID = "3c6f618c-acdc-4bf7-86cb-1cec7d066e37"
_PROTECTED_PROC_UID = 25357
_PROTECTED_PROC_CLK_TCK = 100
_PROTECTED_PROC_CAP_START_MONOTONIC = {
    "609687d8ec5928cde1915b7d2fc2cc49": 1058019.737221649,
    "a331c6b0be290a7723782d478a4c4b33": 1058020.530756076,
    "f26710f8218ba3061a480b21337feebd": 1059648.190493621,
    "306102d70d8e0cd0533e07e8d1ff4f06": 1059649.057103963,
}
_PROTECTED_PROC_CAP_START_UTC = {
    "609687d8ec5928cde1915b7d2fc2cc49": "2026-11-23T15:26:36.947817+00:00",
    "a331c6b0be290a7723782d478a4c4b33": "2026-11-23T15:26:37.741353+00:00",
    "f26710f8218ba3061a480b21337feebd": "2026-11-23T15:53:45.401097+00:00",
    "306102d70d8e0cd0533e07e8d1ff4f06": "2026-11-23T15:53:46.267707+00:00",
}
_PROTECTED_PROC_CHAINS = {
    65770: (
        (65770, 25357, 65733, 103471150, "64f9f9dfb401d7753ae68f6e659375efefbfbf1e52721e571d07fc716a505744"),
        (65733, 0, 3981, 103470968, "985d46efd0fbfdaea00309de54db5c770ef8caae78c9fbaed6e18f9e3832c114"),
        (3981, 0, 1, 4207, "78f33eb567dbded8e0ed40803db83dc76ee5b132f1c0cb1c202865bbb7d34e26"),
        (1, 0, 0, 221, "90ad10a68af6136035bdced327eba59509ab8f2e806699c3f6bd4fcd3ca7eac8"),
    ),
    3126005: (
        (3126005, 25357, 1, 89452891, "3127082f907652bfa48e38fddcaf16c3e73b2da5a2d64602eafe88869c222925"),
        (1, 0, 0, 221, "90ad10a68af6136035bdced327eba59509ab8f2e806699c3f6bd4fcd3ca7eac8"),
    ),
    3126006: (
        (3126006, 25357, 3126005, 89452898, "971490059d839d27af3ded30a476216b92689d837b0236a700723fb13640e370"),
        (3126005, 25357, 1, 89452891, "3127082f907652bfa48e38fddcaf16c3e73b2da5a2d64602eafe88869c222925"),
        (1, 0, 0, 221, "90ad10a68af6136035bdced327eba59509ab8f2e806699c3f6bd4fcd3ca7eac8"),
    ),
}
_PROTECTED_SSHD_LISTENER_CMDLINE_SHA256 = frozenset({
    "78f33eb567dbded8e0ed40803db83dc76ee5b132f1c0cb1c202865bbb7d34e26",
    "3bc4eb45b04e48e68e71fd8e2f9a9b03c375e334b52a767cd042a39721c05190",
})

# The public snapshot uses a synthetic readback identity for this
# historical evidence scope.
_O29_PROTECTED_PROC_OBSERVATION_PATH = "private-evidence/native-protected-cwd-observation-O29-01.json"
_O29_PROTECTED_PROC_OBSERVATION_SHA256 = "4deeac0467b4dd2ded6a339f0362ffd473de72490e0c3ce2dfddaecde37df377"
_O29_PROTECTED_PROC_ANCESTRY_PATH = "private-evidence/native-protected-cwd-ancestry-O29-01.json"
_O29_PROTECTED_PROC_ANCESTRY_SHA256 = "6731e1110dd52d1bdfc5700923ec3ed02a0bc526a171efd2b0ffdd4c82bdafa3"
_O29_PROTECTED_PROC_BOOT_ID = "3c6f618c-acdc-4bf7-86cb-1cec7d066e37"
_O29_PROTECTED_PROC_UID = 65534
_O29_PROTECTED_PROC_CLK_TCK = 100
_O29_PROTECTED_PROC_CAP_START_MONOTONIC = {
    _O29_RESERVATION_IDS[0]: 1000.000000001,
    _O29_RESERVATION_IDS[1]: 1000.000000002,
}
_O29_PROTECTED_PROC_CAP_START_UTC = {
    _O29_RESERVATION_IDS[0]: "2000-01-01T00:00:00.000000+00:00",
    _O29_RESERVATION_IDS[1]: "2000-01-01T00:00:00.000000+00:00",
}
_O29_PROTECTED_PROC_CHAINS = {
    3126005: _PROTECTED_PROC_CHAINS[3126005],
    3126006: _PROTECTED_PROC_CHAINS[3126006],
    2000001: (
        (2000001, 65534, 2000002, 50003, "64f9f9dfb401d7753ae68f6e659375efefbfbf1e52721e571d07fc716a505744"),
        (2000002, 0, 2000003, 50002, "985d46efd0fbfdaea00309de54db5c770ef8caae78c9fbaed6e18f9e3832c114"),
        (2000003, 0, 1, 50001, "78f33eb567dbded8e0ed40803db83dc76ee5b132f1c0cb1c202865bbb7d34e26"),
        (1, 0, 0, 221, "90ad10a68af6136035bdced327eba59509ab8f2e806699c3f6bd4fcd3ca7eac8"),
    ),
}


@dataclass(frozen=True)
class UnlaunchedCancellationEvidence:
    """Hash-bound terminal and recovery artifacts for one proven-unused hold."""
    reservation_id: str
    expected_ledger_sha256: str
    source_commit: str
    source_tree: str
    terminal_journal_path: str
    terminal_journal_sha256: str
    recovery_path: str
    recovery_sha256: str
    controller_quiescence_path: str
    controller_quiescence_sha256: str
    campaign_lock_path: str
    campaign_driver_lock_path: str
    authority_receipt_path: str
    authority_receipt_sha256: str
    azure_anchor_path: str | None = None
    azure_anchor_sha256: str | None = None
    azure_settings_path: str | None = None
    azure_settings_sha256: str | None = None


@dataclass(frozen=True)
class CALUnusedAllocationReplacement:
    """One dynamic Source-backed CAL unused-allocation restoration request."""
    source_path: str
    source_sha256: str


def _cal_replacement_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
        default=str).encode()).hexdigest()


def _cal_source_ref(value: Any, label: str) -> tuple[Source, bytes]:
    if not isinstance(value, Mapping) or set(value) != {"path", "sha256"}:
        raise ValueError(f"CAL replacement {label} source reference is malformed")
    source = Source.model_validate(value)
    return source, source.read()


def _cal_json_ref(value: Any, label: str) -> tuple[Source, Mapping[str, Any]]:
    source, raw = _cal_source_ref(value, label)
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, Mapping):
        raise ValueError(f"CAL replacement {label} must contain a JSON object")
    return source, parsed


def _validate_cal_replacement_authorities(prior: Mapping[str, Any]) -> None:
    """Require the two exact existing human Sources that authorize this continuation."""
    original_source, original_raw = _cal_source_ref(prior["authority_source"], "original authority")
    delegated_source, delegated_raw = _cal_source_ref(prior["delegated_user_source"],
        "delegated user authority")
    if (original_source.sha256 != _CAL_CURRENT_HISTORY_FUNDING_SOURCE_SHA256
            or delegated_source.sha256 != _CAL_DELEGATED_CONTINUATION_SOURCE_SHA256
            or b"prepare and start the calibration" not in original_raw.lower()
            or b"authorize u to do that yourself" not in original_raw.lower()
            or b"continue with calibration" not in delegated_raw.lower()
            or b"please fix this" not in delegated_raw.lower()
            or b"make a decision yourself" not in delegated_raw.lower()
            or b"even if it is not perfect" not in delegated_raw.lower()):
        raise ValueError("CAL replacement Source does not bind both human authorization records")


@dataclass(frozen=True)
class O29PairCancellationEvidence:
    """Exact two-member request for the inactive O29 cancellation extension."""
    expected_ledger_sha256: str
    original_ledger_path: str
    closeout_path: str
    closeout_sha256: str
    authority_source_path: str
    authority_source_sha256: str
    members: tuple[UnlaunchedCancellationEvidence, UnlaunchedCancellationEvidence]


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


def _duration(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be finite nonnegative seconds")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{name} must be finite nonnegative seconds")
    return result


def minimum_protocol_seconds(mode: ExperimentMode) -> int:
    return {ExperimentMode.ACCEPTANCE:75, ExperimentMode.SHORT_STUDY:225,
        ExperimentMode.CALIBRATION:950, ExperimentMode.DIAGNOSTIC_DAY:86407}[ExperimentMode(mode)]


@dataclass(frozen=True)
class CostInputs:
    cost_input_id: str
    prices_checked_on: str
    source_path: str
    source_sha256: str
    payload_sha256: str
    payload: Mapping[str, Any]
    source_scope: tuple[str, ...]
    refresh_required: bool


COST_COMPONENTS = (
    "compute", "disks", "addresses", "traffic_export", "tax", "uncertainty", "expiry_cleanup_support",
)


def rounded_provider_cost_total(rows: Mapping[str, Mapping[str, Any]]) -> Decimal:
    """Sum complete provider liabilities after each provider's USD ceiling."""
    return sum((sum((Decimal(str(component["amount_usd"]))
        for component in row["components"].values()), Decimal("0")).quantize(
            Decimal("0.0001"), rounding=ROUND_CEILING)
        for row in rows.values()), Decimal("0"))


def _provider_price_source_row(payload: Mapping[str, Any], provider: str, *,
                              config_id: str, run_id: str) -> Mapping[str, Any] | None:
    """Resolve a saved provider envelope with the same template precedence as admission."""
    source_row = payload.get("provider_run_envelopes", {}).get(provider)
    templates = payload.get("provider_run_envelope_templates", {})
    if templates:
        source_row = templates.get(config_id, {}).get(provider)
        if isinstance(source_row, Mapping):
            if "run_id" in source_row:
                raise ValueError("cost_envelope_invalid: a run template cannot supply a child identity")
            source_row = {**source_row, "run_id": run_id}
    return source_row

AZURE_EXP901_TIMING_PROFILE = "azure_exp901_sweden_acceptance_v1"
AZURE_EXP901_ALLOWANCE = {
    "registration_seconds": 180, "provision_seconds": 240,
    "readiness_seconds": 180, "stabilization_seconds": 60,
    "measurement_seconds": 100, "measurement_shutdown_seconds": 15,
    "retrieval_seconds": 45, "cleanup_seconds": 660,
}
AZURE_EXP901_PROVIDER_LEAD_SECONDS = 120


def validate_timing_profile_allowance(profile: str | None, allowance: Any,
                                      providers: set[str] | None = None) -> None:
    """Enforce the approved full profile vector at the admission boundary."""
    if profile is None:
        return
    if profile != AZURE_EXP901_TIMING_PROFILE:
        raise ValueError("unsupported timing profile")
    if providers is not None and providers != {"azure"}:
        raise ValueError("Azure EXP-901 timing profile requires Azure only")
    if any(getattr(allowance, key, None) != value for key, value in AZURE_EXP901_ALLOWANCE.items()):
        raise ValueError("Azure EXP-901 timing profile requires the exact full workflow allowance vector")
    if getattr(allowance, "provider_leads_seconds", None) != {"azure": AZURE_EXP901_PROVIDER_LEAD_SECONDS}:
        raise ValueError("Azure EXP-901 timing profile requires the exact 120-second provider lead")


def validate_workflow_profile_allowance(profile: str | None, allowance: Any,
                                        providers: set[str]) -> None:
    validate_profile_allowance(profile, allowance, providers)


def _validated_cost_inputs(inputs: CostInputs) -> CostInputs:
    """Re-read the declared source so a copied CostInputs object cannot forge saved bytes."""
    loaded = load_cost_inputs(Path(inputs.source_path))
    if (loaded.payload_sha256 != inputs.payload_sha256 or loaded.source_sha256 != inputs.source_sha256
        or loaded.cost_input_id != inputs.cost_input_id or loaded.source_scope != inputs.source_scope
        or loaded.payload != inputs.payload or loaded.refresh_required != inputs.refresh_required):
        raise ValueError("source_mismatch: saved cost input changed or does not match its validated payload")
    return loaded


def _campaign_provider_regions(campaign: Any) -> dict[str, list[str]]:
    observations = {Provider(item.provider).value: item for item in campaign.observations}
    result: dict[str, list[str]] = {}
    for provider in campaign.selected_providers:
        name = Provider(provider).value
        observation = observations.get(name)
        if observation is None:
            raise ValueError("identity_mismatch: resolved provider observation is missing")
        vm_regions = (observation.provider_config.regions.vm_a, observation.provider_config.regions.vm_b)
        if any(not isinstance(region, str) or not region.strip() for region in vm_regions):
            raise ValueError("identity_mismatch: provider region set must identify both VM locations")
        # Same-zone runs have two VMs in one region; inter-region runs have two.
        regions = sorted(set(vm_regions))
        result[name] = regions
    return result


def _validate_cost_envelopes(plan: "AdmissionPlan", request: ReservationRequest) -> tuple[Decimal, dict[str, Decimal], dict[str, Decimal]]:
    """Validate source-backed per-provider run envelopes and derive funding totals."""
    _validated_cost_inputs(plan.costs)
    selected = {Provider(p).value for p in request.selected_providers}
    if not isinstance(plan.cost_envelopes, Mapping) or set(plan.cost_envelopes) != selected:
        raise ValueError("cost_envelope_missing: one per-provider run envelope is required")
    expected_regions = _campaign_provider_regions(plan.resolved_campaign)
    totals: dict[str, Decimal] = {}
    bucket_totals: dict[str, Decimal] = {}
    support_totals: dict[str, Decimal] = {}
    common_sources: dict[tuple[str, str], Mapping[str, Any]] = {}
    for provider in sorted(selected):
        envelope = plan.cost_envelopes[provider]
        required = {"envelope_id", "provider", "run_id", "priced_on", "source_kind", "source_path",
            "source_sha256", "regions", "unit_basis", "components"}
        expected = required | ({"result_transfer"} if plan.execution_scope == "paid_request" else set())
        if not isinstance(envelope, Mapping) or set(envelope) != expected:
            raise ValueError("cost_envelope_invalid: missing or unknown envelope fields")
        if (not all(isinstance(envelope.get(key), str) and envelope[key].strip() for key in
            ("envelope_id", "provider", "run_id", "priced_on", "source_kind", "source_path", "unit_basis"))
            or envelope["provider"] != provider or envelope["run_id"] != plan.child_identities.get(provider)
            or envelope["unit_basis"] != "one-two-vm-provider-run"
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", envelope["priced_on"])):
            raise ValueError("cost_envelope_invalid: envelope identity, date or unit basis mismatch")
        date.fromisoformat(envelope["priced_on"])
        _hash(envelope["source_sha256"], "cost envelope source hash")
        if envelope["regions"] != expected_regions[provider]:
            raise ValueError("cost_envelope_invalid: provider regions do not match resolved campaign")
        source_path = Path(envelope["source_path"])
        try:
            raw = source_path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != envelope["source_sha256"]:
                raise ValueError("cost_envelope_invalid: source bytes changed")
            source = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("cost_envelope_invalid: envelope source is unavailable") from exc
        if not isinstance(source, Mapping) or source.get("schema_version") != 1:
            raise ValueError("cost_envelope_invalid: invalid envelope source")
        if envelope["source_kind"] == "synthetic-test-only":
            if plan.execution_scope != "offline_simulation" or source.get("fixture_scope") != "synthetic-test-only":
                raise ValueError("cost_envelope_invalid: synthetic cost evidence cannot authorize paid requests")
            source_row = source.get("provider_run_envelopes", {}).get(provider)
        elif envelope["source_kind"] == "provider-price-input":
            if plan.execution_scope != "paid_request" or envelope["source_path"] != plan.costs.source_path or envelope["source_sha256"] != plan.costs.payload_sha256:
                raise ValueError("cost_envelope_invalid: paid envelope must bind the refreshed cost input")
            source_row = _provider_price_source_row(plan.costs.payload, provider,
                config_id=plan.resolved_campaign.config_id,
                run_id=plan.child_identities[provider])
        else:
            raise ValueError("cost_envelope_invalid: unknown source kind")
        if not isinstance(source_row, Mapping):
            raise ValueError("cost_envelope_invalid: source has no matching provider run row")
        public_envelope = {key: value for key, value in envelope.items() if key not in {"source_path", "source_sha256"}}
        if dict(source_row) != public_envelope:
            raise ValueError("cost_envelope_invalid: envelope differs from saved source row")
        if not isinstance(envelope["components"], Mapping) or set(envelope["components"]) != set(COST_COMPONENTS):
            raise ValueError("cost_envelope_invalid: every cost component is required exactly once")
        total = Decimal("0")
        for component_name in COST_COMPONENTS:
            component = envelope["components"][component_name]
            if not isinstance(component, Mapping) or set(component) != {"amount_usd", "quantity", "unit", "inclusion_rule", "funding_bucket"}:
                raise ValueError(f"cost_envelope_invalid: {component_name} requires amount, quantity, unit and inclusion rule")
            amount = _decimal(component["amount_usd"], f"{component_name} amount")
            quantity = _decimal(component["quantity"], f"{component_name} quantity")
            if (quantity <= 0 or not isinstance(component["unit"], str) or not component["unit"].strip()
                or not isinstance(component["inclusion_rule"], str) or not component["inclusion_rule"].strip()
                or component["funding_bucket"] not in plan.funding):
                raise ValueError(f"cost_envelope_invalid: {component_name} scope or funding bucket is missing")
            total += amount
            bucket_totals[component["funding_bucket"]] = bucket_totals.get(component["funding_bucket"], Decimal("0")) + amount
            if component_name == "expiry_cleanup_support": support_totals[provider] = amount
        if plan.execution_scope == "paid_request":
            try:
                transfer_terms(envelope)
            except FinancialError as exc:
                raise ValueError(f"cost_envelope_invalid: {exc.reason}") from exc
        totals[provider] = total.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
        source_key = (envelope["source_path"], envelope["source_sha256"])
        common_sources[source_key] = source
        support = plan.provider_support.get(provider)
        if support is not None:
            support_regions = sorted(support.get("expiry_cost_regions", expected_regions[provider]))
            if support_regions != expected_regions[provider]:
                raise ValueError("cost_envelope_invalid: support region set does not match campaign")
            inclusion_key = "expiry_cost_included_usd" if "expiry_cost_included_usd" in support else "included_usd"
            if inclusion_key in support and _decimal(support[inclusion_key]) != support_totals[provider]:
                raise ValueError("cost_envelope_invalid: support inclusion differs from envelope")
    total = sum(totals.values(), Decimal("0")).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
    if set(bucket_totals) != set(plan.funding) or any(
        bucket_totals.get(bucket, Decimal("0")).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
        != _decimal(amount).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
        for bucket, amount in plan.funding.items()
    ):
        raise ValueError("cost_envelope_invalid: funding moves do not equal sourced component totals")
    if request.estimated_cost_usd.value is None or _decimal(request.estimated_cost_usd.value).quantize(Decimal("0.0001"), rounding=ROUND_CEILING) != total:
        raise ValueError("cost_envelope_invalid: request estimate differs from complete provider envelopes")
    return total, bucket_totals, support_totals


def _week_additive_funding(prior_free: Mapping[str, Any], planned: Mapping[str, Any]) -> tuple[dict[str, Decimal], dict[str, Decimal], dict[str, Decimal]]:
    """Top up only the exact shortfall while preserving every existing free bucket."""
    buckets = {"primary", "replacements", "tax", "uncertainty", "optional"}
    if set(prior_free) - buckets or set(planned) - buckets:
        raise ValueError("financial_week_funding_invalid: unsupported funding bucket")
    before = {key: _decimal(prior_free.get(key, "0"), key) for key in buckets}
    required = {key: _decimal(planned.get(key, "0"), key) for key in buckets}
    if any(value < 0 for value in (*before.values(), *required.values())):
        raise ValueError("financial_week_funding_invalid: funding amounts must be nonnegative")
    incremental = {key: max(required[key] - before[key], Decimal(0)) for key in buckets}
    updated = {key: before[key] + incremental[key] for key in buckets}
    remaining = {key: updated[key] - required[key] for key in buckets}
    return updated, incremental, remaining


def _week_funding_with_rounding(raw_buckets: Mapping[str, Any], rounded_provider_total: Any) -> dict[str, Decimal]:
    """Derive the exact funding buckets from raw costs and F11's provider ceilings."""
    buckets = {key: _decimal(value, f"WEEK {key} funding") for key, value in raw_buckets.items()}
    allowed = {"primary", "replacements", "tax", "uncertainty", "optional"}
    if set(buckets) - allowed or any(value < 0 for value in buckets.values()):
        raise ValueError("financial_week_funding_invalid: invalid raw funding buckets")
    rounded = _decimal(rounded_provider_total, "WEEK rounded provider total")
    ceiling_unit = Decimal("0.0001")
    primary = buckets.get("primary")
    if primary is None:
        raise ValueError("financial_week_funding_invalid: rounded provider costs require a primary bucket")
    result = {key: value.quantize(ceiling_unit, rounding=ROUND_CEILING)
        for key, value in buckets.items() if key != "primary"}
    remainder = rounded - sum(result.values(), Decimal(0))
    if remainder < 0:
        raise ValueError("financial_week_funding_invalid: rounded non-primary buckets exceed provider total")
    result["primary"] = max(primary.quantize(ceiling_unit, rounding=ROUND_CEILING),
        remainder.quantize(ceiling_unit, rounding=ROUND_CEILING))
    return result


def _validate_paid_acceptance_evidence(evidence: Mapping[str, Any], campaign: Any) -> None:
    """Require a source-linked completed acceptance covering this campaign scope."""
    BudgetLedger._validate_gate_evidence(evidence)
    if "accepted_campaigns" in evidence:
        from .acceptance_review import validate_acceptance_scope
        try:
            validate_acceptance_scope(evidence, campaign,
                cal_quality_policy=evidence.get("cal_quality_policy"),
                week_quality_policy=evidence.get("week_engineering_acceptance_policy"))
        except (OSError, KeyError, TypeError, StopIteration) as exc:
            raise ValueError("acceptance source evidence is incomplete or unreadable") from exc
        return
    providers = {Provider(p).value for p in campaign.selected_providers}
    if (evidence.get("status") != "completed" or evidence.get("config_id") != campaign.config_id
        or evidence.get("mode") != ExperimentMode.ACCEPTANCE.value
        or set(evidence.get("providers", ())) != providers):
        raise ValueError("paid acceptance evidence does not match requested mode/config/providers")


def load_cost_inputs(path: Path) -> CostInputs:
    raw = path.read_bytes()
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid cost input JSON") from exc
    required = {"schema_version", "cost_input_id", "prices_checked_on", "source_scope", "source_sha256", "source_identity_kind", "currency", "funding"}
    if not isinstance(data, dict) or set(data) - (required | {"acquired_on", "continuation_sha256", "normalization", "rows", "refresh_required_before_paid_execution", "live_quote", "provider_support", "provider_run_envelopes", "provider_run_envelope_templates", "workflow_profiles", "calibration_financial_proposal", "day_financial_proposal", "workflow_lifetime_cap_seconds"}) or not required <= set(data):
        raise ValueError("invalid cost input fields")
    day_proposal = data.get("day_financial_proposal")
    if day_proposal is not None:
        required_day = {"schema_version", "kind", "directive", "grant_identity_sha256",
            "standing_policy_text_sha256", "o9_budget", "o16_ceiling", "o32_ceiling",
            "shared_history", "scope_id", "profile_id", "case_limit_eur",
            "reserve_release_eur", "funding_applied", "dispatch_authorized"}
        profile_id = day_proposal.get("profile_id") if isinstance(day_proposal, Mapping) else None
        if profile_id == DAY_27H_PROFILE:
            required_day |= {"numeric_agreement", "agreed_expected_case_eur"}
        expected_limit = "90" if profile_id == DAY_27H_PROFILE else "85"
        if (not isinstance(day_proposal, Mapping) or set(day_proposal) != required_day
                or day_proposal.get("schema_version") != 1
                or day_proposal.get("kind") != "non-authorizing-day-financial-proposal"
                or profile_id not in DAY_PROFILES
                or day_proposal.get("case_limit_eur") != expected_limit
                or day_proposal.get("reserve_release_eur") != "0"
                or day_proposal.get("funding_applied") is not False
                or day_proposal.get("dispatch_authorized") is not False
                or not isinstance(day_proposal.get("directive"), Mapping)
                or not isinstance(day_proposal.get("shared_history"), Mapping)):
            raise ValueError("invalid non-authorizing DAY financial proposal")
        if profile_id == DAY_27H_PROFILE:
            from .financial_controls import Source, validate_day_numeric_agreement_source
            try:
                validate_day_numeric_agreement_source(Source.model_validate(day_proposal["numeric_agreement"]))
            except (TypeError, ValueError, OSError) as exc:
                raise ValueError("DAY numeric-agreement reference is missing or changed") from exc
            if day_proposal.get("agreed_expected_case_eur") != "34.96":
                raise ValueError("DAY proposal expected case differs from the bound numeric agreement")
    cal_proposal = data.get('calibration_financial_proposal')
    if cal_proposal is not None:
        if (not isinstance(cal_proposal, Mapping)
                or set(cal_proposal) != {'kind','cal_ceiling_amendment','cal_prior_budget_amendment',
                    'scope_id','batch_id','stage_id','reserve_release_eur'}
                or cal_proposal.get('kind') != 'non-authorizing-cal-s1-cost-proposal'
                or cal_proposal.get('reserve_release_eur') != '0'
                or not all(isinstance(cal_proposal.get(key),str) and cal_proposal[key].strip()
                    for key in ('scope_id','batch_id','stage_id'))
                or not isinstance(cal_proposal.get('cal_ceiling_amendment'),Mapping)
                or not isinstance(cal_proposal.get('cal_prior_budget_amendment'),Mapping)):
            raise ValueError('invalid non-authorizing CAL-S1 cost proposal')
    if data["schema_version"] != 1 or data["currency"] != "USD":
        raise ValueError("unsupported cost input scope")
    if "workflow_lifetime_cap_seconds" in data:
        cap = data["workflow_lifetime_cap_seconds"]
        templates = data.get("provider_run_envelope_templates")
        if (type(cap) is not int or not 1200 <= cap <= 21600
                or not isinstance(templates, dict)
                or set(templates) != {"exp-001-short", "exp-003-short"}):
            raise ValueError("WEEK cost lifetime binding requires a bounded cap and the exact S1/S3 template scope")
    if not isinstance(data["cost_input_id"],str) or not data["cost_input_id"].strip() or not isinstance(data["source_scope"],list) or not data["source_scope"] or any(not isinstance(item,str) or not item.strip() for item in data["source_scope"]):
        raise ValueError("cost input identity and scope must be nonblank")
    try:
        if not isinstance(data["prices_checked_on"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data["prices_checked_on"]):
            raise ValueError("prices_checked_on must use YYYY-MM-DD")
        date.fromisoformat(data["prices_checked_on"])
        if "acquired_on" in data:
            if not isinstance(data["acquired_on"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data["acquired_on"]):
                raise ValueError("acquired_on must use YYYY-MM-DD")
            date.fromisoformat(data["acquired_on"])
    except (TypeError, ValueError) as exc:
        raise ValueError("cost input dates must use ISO YYYY-MM-DD") from exc
    source_hash = _hash(data["source_sha256"], "source_sha256")
    if "continuation_sha256" in data: _hash(data["continuation_sha256"],"continuation_sha256")
    if not isinstance(data["funding"],dict):
        raise ValueError("funding must be a named object")
    for name, value in data["funding"].items():
        if not isinstance(name,str) or not name.strip():
            raise ValueError("funding names must be nonblank")
        _decimal(value, f"funding {name}")
    if not isinstance(data.get("refresh_required_before_paid_execution",False),bool):
        raise ValueError("price refresh status must be boolean")
    if not isinstance(data.get("live_quote",False),bool):
        raise ValueError("live quote status must be boolean")
    if "workflow_profiles" in data:
        bindings = data["workflow_profiles"]
        if not isinstance(bindings, list):
            raise ValueError("workflow_profiles must be a list of fixed profile bindings")
        seen = set()
        for row in bindings:
            if not isinstance(row, Mapping):
                raise ValueError("workflow profile cost binding has an invalid shape")
            profile = row.get("profile_id")
            spec = PROFILE_SPECS.get(profile)
            expected_keys = {"profile_id", "stage", "lifetime_cap_seconds", "allowance"}
            if profile in DAY_PROFILES:
                expected_keys |= {"coordination_reserve_seconds", "provider_registration_timeout_seconds"}
            if set(row) != expected_keys:
                raise ValueError("workflow profile cost binding has an invalid shape")
            if (spec is None or profile in seen or row["stage"] != spec["stage"]
                    or row["lifetime_cap_seconds"] != spec["cap_seconds"]
                    or row["allowance"] != spec["allowance"]
                    or (profile in DAY_PROFILES and (row["coordination_reserve_seconds"] != spec["barrier_seconds"]
                        or row["provider_registration_timeout_seconds"] != spec["provider_registration_seconds"]))):
                raise ValueError("workflow profile cost binding differs from the fixed registered profile")
            seen.add(profile)
    scope_identity_kind=data["source_identity_kind"]
    if not isinstance(scope_identity_kind,str) or not scope_identity_kind.strip():
        raise ValueError("source identity kind must be nonblank")
    return CostInputs(data["cost_input_id"], data["prices_checked_on"], path.as_posix(), source_hash,
                      hashlib.sha256(raw).hexdigest(), data, tuple(data["source_scope"]),
                      bool(data.get("refresh_required_before_paid_execution", False)))


def aws_expiry_cost_handoff(cost_inputs: CostInputs, aws_fixture: Path, regions: Sequence[str], *, reservation_sha256: str, config_id: str | None = None) -> dict[str, Any]:
    """Build the explicit F05 payload; its support amount is included in the reservation."""
    _hash(reservation_sha256, "reservation_sha256")
    if reservation_sha256 != cost_inputs.payload_sha256:
        raise ValueError("source_mismatch")
    raw = aws_fixture.read_bytes()
    fixture = json.loads(raw)
    digest = hashlib.sha256(raw).hexdigest()
    per_region = (_decimal(fixture.get("automation_step_price")) * 2
                  + _decimal(fixture.get("script_second_price")) * 330).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
    if (fixture.get("free_tier_assumed") is not False or not fixture.get("id")
        or fixture.get("planned_steps_per_region") != 2
        or fixture.get("discovery_horizon_seconds_per_region") != 300
        or fixture.get("planned_action_seconds_per_region") != 330
        or fixture.get("currency") != "USD"
        or date.fromisoformat(str(fixture.get("checked_on"))) > date.today()
        or _decimal(fixture.get("worst_planned_cost_per_region")) != per_region):
        raise ValueError("support_cost_missing")
    selected = sorted(set(regions))
    if not selected or len(selected) != len(regions) or any(not item.strip() for item in selected):
        raise ValueError("provider regions must be unique and nonblank")
    included = (per_region * len(selected)).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
    if config_id is not None and cost_inputs.payload.get("provider_run_envelope_templates"):
        funded = cost_inputs.payload["provider_run_envelope_templates"][config_id]["aws"]["components"]["expiry_cleanup_support"]["amount_usd"]
        if _decimal(funded) < included:
            raise ValueError("support_cost_missing: funded AWS expiry allowance is insufficient")
        included = _decimal(funded)
    return {"source_path": cost_inputs.source_path, "source_sha256": reservation_sha256,
            "expiry_input_id": fixture["id"], "expiry_input_sha256": digest,
            "expiry_input_path": str(aws_fixture),
            "expiry_cost_allowance_per_region_usd": float(per_region), "expiry_cost_regions": selected,
            "expiry_cost_included_usd": float(included)}


@dataclass(frozen=True)
class WorkflowAllowance:
    registration_seconds: float
    provision_seconds: float
    readiness_seconds: float
    stabilization_seconds: float
    measurement_seconds: float
    measurement_shutdown_seconds: float
    retrieval_seconds: float
    cleanup_seconds: float
    source_id: str
    provider_leads_seconds: Mapping[str, float]
    completed_stages: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("registration_seconds", "provision_seconds", "readiness_seconds", "stabilization_seconds",
                     "measurement_seconds", "measurement_shutdown_seconds", "retrieval_seconds", "cleanup_seconds"):
            _duration(getattr(self, name), name)
        if self.cleanup_seconds <= 0 or (self.measurement_seconds > 0 and self.measurement_shutdown_seconds <= 0):
            raise ValueError("cleanup must be positive and active measurement requires shutdown grace")
        if self.measurement_seconds == 0 and self.measurement_shutdown_seconds != 0:
            raise ValueError("completed measurement must have zero shutdown remainder")
        if not self.source_id.strip() or not self.provider_leads_seconds:
            raise ValueError("allowance policy and provider leads must be sourced")
        for name, value in self.provider_leads_seconds.items():
            if not name.strip():
                raise ValueError("provider lead identity must be nonblank")
            _duration(value, "provider lead")

    @property
    def total_seconds(self) -> float:
        return sum(getattr(self, name) for name in ("registration_seconds", "provision_seconds", "readiness_seconds",
                   "stabilization_seconds", "measurement_seconds", "measurement_shutdown_seconds", "retrieval_seconds", "cleanup_seconds"))

    @property
    def preparation_seconds(self) -> float:
        return sum(getattr(self, name) for name in ("registration_seconds", "provision_seconds", "readiness_seconds", "stabilization_seconds"))

    def fit_seconds(self, *, now: datetime, scheduled_start: datetime | None = None, preparation_can_overlap: bool = True) -> float:
        """Conservative end-to-end remainder; waiting consumes the same original cap."""
        preparation = self.preparation_seconds
        wait = max(0.0, (_utc(scheduled_start) - _utc(now)).total_seconds()) if scheduled_start else 0.0
        if preparation_can_overlap:
            preparation = max(preparation, wait)
        else:
            preparation += wait
        return preparation + self.measurement_seconds + self.measurement_shutdown_seconds + self.retrieval_seconds + self.cleanup_seconds


@dataclass(frozen=True)
class AdmissionPlan:
    resolved_campaign: Any
    child_identities: Mapping[str, str]
    namespaces: Mapping[str, str]
    costs: CostInputs
    allowance: WorkflowAllowance
    execution_scope: str = "offline_simulation"
    prerequisites: Mapping[str, Any] = field(default_factory=dict)
    funding: Mapping[str, Decimal] = field(default_factory=dict)
    provider_support: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    original_failure: Mapping[str, Any] | None = None
    optional_reviewed: bool = False
    optional_review_evidence: Mapping[str, Any] = field(default_factory=dict)
    observation_id: str | None = None
    cost_envelopes: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    financial_binding: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.execution_scope not in {"offline_simulation", "paid_request"}:
            raise ValueError("unknown execution scope")
        if len(set(self.child_identities.values())) != len(self.child_identities):
            raise ValueError("child identities must be unique")
        if any(not key.strip() or not value.strip() for mapping in (self.child_identities, self.namespaces) for key, value in mapping.items()):
            raise ValueError("provider identities and namespaces must be nonblank")
        if len(set(self.namespaces.values())) != len(self.namespaces):
            raise ValueError("namespace collisions are not allowed")
        if any(not key.strip() for key in self.funding):
            raise ValueError("funding bucket identities must be nonblank")
        for amount in self.funding.values():
            _decimal(amount)


@dataclass(frozen=True)
class AdmissionDecision:
    status: str
    newly_reserved: bool
    evidence: ReservationEvidence | None
    reasons: tuple[str, ...]
    revision: int
    effective_deadline: datetime | None = None


@dataclass(frozen=True)
class StageDecision:
    eligible: bool
    reason_codes: tuple[str, ...]
    effective_deadline: datetime | None
    creation_granted: bool = False


@dataclass(frozen=True)
class CopyHandoff:
    reservation_id: str
    work_deadline: datetime
    cleanup_seconds: float
    retry_artifact_ids: tuple[str, ...]
    refused_artifact_ids: tuple[str, ...]
    preserve_partial_evidence: bool = True
    request_normal_cleanup: bool = True


def bounded_copy_handoff(*, reservation_id: str, cap_end: datetime, provider_trigger: datetime,
                         now: datetime, cleanup_seconds: float, retry_seconds: float,
                         failed_artifact_ids: Sequence[str], already_retried: Sequence[str]) -> CopyHandoff:
    """Describe the existing one-retry copy handoff without executing retrieval."""
    cap_end, provider_trigger, now = _utc(cap_end), _utc(provider_trigger), _utc(now)
    cleanup, retry = _duration(cleanup_seconds, "cleanup_seconds"), _duration(retry_seconds, "retry_seconds")
    if cleanup <= 0 or retry <= 0 or not reservation_id.strip() or len(set(failed_artifact_ids)) != len(failed_artifact_ids):
        raise ValueError("copy policy identity/cleanup is invalid")
    if any(not item.strip() for item in failed_artifact_ids) or any(not item.strip() for item in already_retried):
        raise ValueError("copy artifact identities must be nonblank")
    deadline = min(cap_end, provider_trigger) - timedelta(seconds=cleanup)
    retried = set(already_retried)
    eligible = tuple(sorted(item for item in failed_artifact_ids if item not in retried and item.strip() and now + timedelta(seconds=retry) <= deadline))
    refused = tuple(sorted(set(failed_artifact_ids) - set(eligible)))
    return CopyHandoff(reservation_id, deadline, cleanup, eligible, refused)


@dataclass(frozen=True)
class Reconciliation:
    event_id: str
    reservation_id: str
    provider: Provider
    source_sha256: str
    incurred_usd: Decimal | None = None
    actual: bool = False
    cleanup_verified_absent: bool = False
    billable_resources_present: bool | None = None
    failure: Mapping[str, Any] | None = None
    occurred_at: datetime | None = None
    billing_final: bool = False
    released_funding_by_bucket: Mapping[str, Decimal] = field(default_factory=dict)
    release_evidence_id: str | None = None
    release_source_path: str | None = None
    source_path: str | None = None
    absence_evidence_id: str | None = None
    absent_resource_ids: tuple[str, ...] = ()
    billing_amount_kind: str = "cumulative"
    cleanup_status_reported: bool = False


def _cancellation_json(path_text: str, expected_sha256: str, label: str) -> Mapping[str, Any]:
    path = Path(path_text)
    if (path.is_symlink() or any(parent.is_symlink() for parent in path.parents)
            or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024):
        raise ValueError(f"{label} artifact is unavailable or unsafe")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != _hash(expected_sha256, f"{label} sha256"):
        raise ValueError(f"{label} artifact hash mismatch")
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} artifact must contain an object")
    return value


def _cancellation_spec(reservation_id: str) -> tuple[str, str, str, str] | None:
    legacy = _UNLAUNCHED_RESERVATIONS.get(reservation_id)
    if legacy is not None:
        return legacy
    identity = _O29_MEMBER_IDENTITIES.get(reservation_id)
    if identity is None:
        return None
    return (identity["stage_id"], identity["entry_id"], identity["attempt_id"], identity["config_id"])


def _cancellation_lock_paths(recovery: Mapping[str, Any], stage_id: str,
                            expected_entry: str, *, require_pinned_scope: bool = True) -> tuple[Path, Path]:
    """Derive the two locks held by campaign.py from the immutable provider journals."""
    rows = recovery.get("providers")
    if not isinstance(rows, list) or len(rows) != 3:
        raise ValueError("recovery artifact lacks lock-binding provider rows")
    if require_pinned_scope and not any(spec is not None and spec[0] == stage_id and spec[1] == expected_entry
            for reservation_id in (*_UNLAUNCHED_RESERVATIONS, *_O29_RESERVATION_IDS)
            if (spec := _cancellation_spec(reservation_id))):
        raise ValueError("stage is outside the pinned cancellation scope")
    roots: set[Path] = set()
    for row in rows:
        if not isinstance(row, Mapping) or not isinstance(row.get("journal_reference"), str):
            raise ValueError("recovery artifact lacks original provider journal references")
        journal = Path(row["journal_reference"])
        if not journal.is_absolute() or journal.is_symlink() or any(p.is_symlink() for p in journal.parents):
            raise ValueError("original provider journal reference is unsafe")
        stage_roots = [parent for parent in journal.parents if parent.name == stage_id]
        if len(stage_roots) != 1:
            raise ValueError("provider journal is outside the original stage namespace")
        stage_root = stage_roots[0]
        try:
            relative = journal.relative_to(stage_root)
        except ValueError as exc:
            raise ValueError("provider journal is outside the original stage namespace") from exc
        if (len(relative.parts) < 3 or relative.parts[0] != expected_entry
                or relative.parts[1] != row.get("provider")):
            raise ValueError("provider journal path does not match its provider record")
        roots.add(stage_root)
    if len(roots) != 1:
        raise ValueError("provider journals do not share one original stage root")
    stage_root = roots.pop()
    state_root = stage_root.parent
    return state_root / ".campaign-driver.lock", stage_root / "campaign-journal.lock"


def _load_o29_accounting_source(proof: O29PairCancellationEvidence) -> Mapping[str, Any]:
    pin = _O29_ACCOUNTING_AUTHORIZATION_PIN
    if pin is None:
        raise ValueError("O29 pair cancellation is inactive: genuine accounting Source pin is absent")
    if not isinstance(pin, Mapping) or set(pin) != {"path", "sha256"}:
        raise ValueError("O29 accounting Source pin is malformed")
    path, digest = pin.get("path"), pin.get("sha256")
    if (not isinstance(path, str) or not isinstance(digest, str)
            or proof.authority_source_path != path or proof.authority_source_sha256 != digest
            or digest != _O29_ACCOUNTING_AUTHORIZATION_PIN.get("sha256")):
        raise ValueError("O29 accounting Source differs from the reviewed code pin")
    source = _cancellation_json(path, digest, "O29 accounting authorization Source")
    expected_keys = {
        "schema_version", "kind", "evidence_id", "approved_by", "approved_at_utc",
        "decision", "source_message", "scope", "limits", "authorizes_new_run",
        "authorizes_provider_calls", "authorizes_reserve_release", "claims_invoice_zero",
    }
    if set(source) != expected_keys:
        raise ValueError("O29 accounting Source has unknown or missing fields")
    source_message = source.get("source_message")
    scope = source.get("scope")
    limits = source.get("limits")
    if (source.get("schema_version") != 1
            or source.get("kind") != "genuine-human-o29-unused-accounting-cancellation"
            or not isinstance(source.get("evidence_id"), str) or not source["evidence_id"].strip()
            or not isinstance(source.get("approved_by"), str) or not source["approved_by"].strip()
            or not isinstance(source.get("approved_at_utc"), str)
            or source.get("decision") != "authorize_exact_o29_pair_cancellation_and_funding_reuse"
            or not isinstance(source_message, Mapping)
            or set(source_message) != {"verbatim_text", "raw_message_sha256", "conversation_id", "turn_id"}
            or not isinstance(source_message.get("verbatim_text"), str)
            or not isinstance(source_message.get("conversation_id"), str)
            or source_message.get("conversation_id") != _O29_APPROVAL_CONVERSATION_ID
            or source_message.get("turn_id") != _O29_APPROVAL_TURN_ID
            or source.get("authorizes_new_run") is not False
            or source.get("authorizes_provider_calls") is not False
            or source.get("authorizes_reserve_release") is not False
            or source.get("claims_invoice_zero") is not False):
        raise ValueError("O29 accounting Source is not an exact cancellation-only human decision")
    verbatim_text = source_message["verbatim_text"]
    if hashlib.sha256(verbatim_text.encode("utf-8")).hexdigest() != _O29_APPROVAL_MESSAGE_SHA256:
        raise ValueError("O29 direct human message hash mismatch")
    try:
        message_items = json.loads(verbatim_text)
    except (TypeError, ValueError):
        raise ValueError("O29 direct human message is not valid JSON text") from None
    if not isinstance(message_items, list) or len(message_items) != 1:
        raise ValueError("O29 direct human message must encode exactly one question and answer")
    message_item = message_items[0]
    if (not isinstance(message_item, Mapping)
            or set(message_item) != {"questionItemId", "question", "answer"}
            or message_item.get("questionItemId") != _O29_APPROVAL_QUESTION_ITEM_ID
            or message_item.get("answer") != _O29_APPROVAL_ANSWER
            or not isinstance(message_item.get("question"), str)
            or not all(term in message_item["question"].lower()
                for term in ("o29", "700", "16", "8", "15.14", "reuse"))):
        raise ValueError("O29 accounting Source does not retain the exact pair-specific user answer")
    if source_message.get("raw_message_sha256") != _O29_APPROVAL_MESSAGE_SHA256:
        raise ValueError("O29 direct human message hash field mismatch")
    if not source_message["conversation_id"] or not source_message["turn_id"]:
        raise ValueError("O29 source message does not bind its exact conversation and turn")
    try:
        approved_at = datetime.fromisoformat(source["approved_at_utc"].replace("Z", "+00:00"))
        _utc(approved_at)
    except (TypeError, ValueError):
        raise ValueError("O29 accounting Source approval time is invalid") from None
    expected_scope = {
        "reservation_ids": list(_O29_RESERVATION_IDS),
        "stage_id": _O29_STAGE_ID,
        "source_commit": _O29_SOURCE_COMMIT,
        "source_tree": _O29_SOURCE_TREE,
        "ledger_sha256": _O29_LEDGER_SHA256,
        "closeout_sha256": _O29_CLOSEOUT_SHA256,
        "terminal_journal_sha256": _O29_TERMINAL_JOURNAL_SHA256,
        "recovery_sha256s": _O29_RECOVERY_SHA256S,
    }
    if scope != expected_scope:
        raise ValueError("O29 accounting Source scope differs from the exact pinned pair")
    if limits != {"project_eur": "700", "batch_eur": "16", "parent_eur": "8",
                  "new_reserve_release_eur": "0"}:
        raise ValueError("O29 accounting Source changes an existing financial bound")
    return source


def _load_o29_closeout(proof: O29PairCancellationEvidence) -> Mapping[str, Any]:
    if (proof.closeout_sha256 != _O29_CLOSEOUT_SHA256
            or proof.expected_ledger_sha256 != _O29_LEDGER_SHA256):
        raise ValueError("O29 pair proof does not bind the immutable closed979 inputs")
    closeout = _cancellation_json(proof.closeout_path, proof.closeout_sha256, "O29 closeout")
    if (closeout.get("stage_id") != _O29_STAGE_ID
            or closeout.get("source_revision") != _O29_SOURCE_COMMIT
            or closeout.get("source_tree") != _O29_SOURCE_TREE):
        raise ValueError("O29 closeout stage/source/tree identity mismatch")
    rows = closeout.get("reservation_rows")
    if not isinstance(rows, list) or len(rows) != 2:
        raise ValueError("O29 closeout must contain exactly two reservation rows")
    by_id = {row.get("reservation_id"): row for row in rows if isinstance(row, Mapping)}
    if set(by_id) != set(_O29_RESERVATION_IDS):
        raise ValueError("O29 closeout reservation pair mismatch")
    for rid, row in by_id.items():
        if (row.get("cleanup_open") is not False or row.get("lifecycle_terminal") is not True
                or row.get("provider_cleanup") != {"aws": True, "azure": True, "gcp": True}):
            raise ValueError("O29 closeout does not prove complete sourced cleanup")
    return closeout


def _verify_o29_owner(proof: UnlaunchedCancellationEvidence,
                      recovery: Mapping[str, Any], *, stage_id: str,
                      entry_id: str, attempt_id: str) -> tuple[Mapping[str, Any], Path, Path]:
    owner = _cancellation_json(proof.controller_quiescence_path,
        proof.controller_quiescence_sha256, "O29 controller quiescence")
    driver_path, journal_path = _cancellation_lock_paths(recovery, stage_id, entry_id)
    if (str(driver_path) != proof.campaign_driver_lock_path
            or str(journal_path) != proof.campaign_lock_path):
        raise ValueError("O29 campaign lock paths differ from recovery journals")
    scan = owner.get("proc_scan", {})
    rows = scan.get("processes") if isinstance(scan, Mapping) else None
    locks = owner.get("locks", {})
    try:
        observed = datetime.fromisoformat(owner["observed_at"].replace("Z", "+00:00"))
        fresh = abs((datetime.now(timezone.utc) - _utc(observed)).total_seconds()) <= 90
    except (TypeError, ValueError, KeyError):
        fresh = False
    valid_rows = isinstance(rows, list) and all(
        isinstance(row, Mapping) and type(row.get("pid")) is int and row["pid"] > 0
        and type(row.get("uid")) is int and row["uid"] >= 0
        and type(row.get("start_ticks")) is int and row["start_ticks"] > 0
        and ((isinstance(row.get("cwd"), str) and bool(row["cwd"]))
            or (row.get("cwd") is None
                and _valid_o29_protected_exception_row(row, scan, proof.reservation_id)))
        and isinstance(row.get("cmdline_sha256"), str) and len(row["cmdline_sha256"]) == 64
        and isinstance(row.get("ancestry_pids"), list)
        and all(type(pid) is int and pid > 0 for pid in row["ancestry_pids"])
        and row.get("attempt_scope_match") is False for row in rows)
    pids = [row["pid"] for row in rows] if valid_rows else []
    expected_locks = (("driver", driver_path), ("journal", journal_path))
    if (owner.get("attempt_id") != attempt_id
            or owner.get("controller_session_id") != recovery.get("controller_session_id")
            or owner.get("state") != "terminal" or owner.get("active_processes") != []
            or not fresh or not valid_rows or len(set(pids)) != len(pids)
            or scan.get("proc_root") != "/proc" or scan.get("complete") is not True
            or scan.get("attempt_id") != attempt_id or not scan.get("boot_id")
            or type(scan.get("uid")) is not int or scan.get("process_count") != len(rows)
            or not isinstance(locks, Mapping)):
        raise ValueError("O29 controller is not quiescent or its full /proc proof is incomplete")
    for key, path in expected_locks:
        item = locks.get(key)
        if (not isinstance(item, Mapping) or item.get("path") != str(path)
                or item.get("held_exclusive") is not True
                or type(item.get("device")) is not int or type(item.get("inode")) is not int):
            raise ValueError("O29 controller proof lacks both original exclusive lock identities")
    return owner, driver_path, journal_path


def _verify_o29_member_proof(proof: UnlaunchedCancellationEvidence,
                             record: Mapping[str, Any], *,
                             source: Mapping[str, Any],
                             current_ledger_sha256: str) -> dict[str, Any]:
    rid = proof.reservation_id
    identity = _O29_MEMBER_IDENTITIES.get(rid)
    if identity is None:
        raise ValueError("reservation is outside the exact O29 pair")
    stage_id, entry_id, attempt_id, config_id = (
        identity["stage_id"], identity["entry_id"], identity["attempt_id"], identity["config_id"])
    if (proof.expected_ledger_sha256 != current_ledger_sha256
            or proof.source_commit != _O29_SOURCE_COMMIT or proof.source_tree != _O29_SOURCE_TREE
            or proof.terminal_journal_sha256 != _O29_TERMINAL_JOURNAL_SHA256
            or proof.recovery_sha256 != _O29_RECOVERY_SHA256S[rid]
            or proof.authority_receipt_path != _O29_ACCOUNTING_AUTHORIZATION_PIN["path"]
            or proof.authority_receipt_sha256 != _O29_ACCOUNTING_AUTHORIZATION_PIN["sha256"]):
        raise ValueError("O29 member proof differs from its immutable pair/source pins")
    terminal = _cancellation_json(proof.terminal_journal_path,
        proof.terminal_journal_sha256, "O29 terminal journal")
    recovery = _cancellation_json(proof.recovery_path,
        proof.recovery_sha256, "O29 lifecycle recovery")
    if (recovery.get("attempt_id") != attempt_id or recovery.get("reservation_id") != rid
            or terminal.get("stage_id") != stage_id):
        raise ValueError("O29 member stage, attempt, or reservation identity mismatch")

    request = record.get("request", {})
    evidence = record.get("evidence", {})
    cap = evidence.get("cap_started_at", {})
    try:
        cap_started = _utc(datetime.fromisoformat(str(cap.get("value", "")).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        cap_started = None
    if (record.get("reservation_id") != rid
            or request.get("campaign_id") != attempt_id or request.get("config_id") != config_id
            or request.get("selected_providers") != ["aws", "azure", "gcp"]
            or evidence.get("reservation_id", {}).get("value") != rid
            or evidence.get("campaign_id") != attempt_id or evidence.get("state") != "reserved"
            or cap_started is None
            or cap_started.isoformat(timespec="microseconds") != identity["cap_started_at"]
            or record.get("cap_start_monotonic") != identity["cap_start_monotonic"]):
        raise ValueError("O29 original reservation identity or cap start differs from its exact pin")
    financial = record.get("financial", {})
    binding = financial.get("binding", {}) if isinstance(financial, Mapping) else {}
    runtime = binding.get("runtime", {}) if isinstance(binding, Mapping) else {}
    runtime_source = runtime.get("runtime_source", {}) if isinstance(runtime, Mapping) else {}
    input_digests = terminal.get("input_digests", {}).get(entry_id, {})
    if (financial.get("stage_id") != stage_id or binding.get("campaign_id") != attempt_id
            or binding.get("config_id") != config_id
            or binding.get("config_sha256") != input_digests.get("config_path")
            or binding.get("cost_sha256") != request.get("source_sha256")
            or binding.get("run_ids") != record.get("child_identities")
            or runtime.get("implementation_revision") != _O29_SOURCE_COMMIT
            or runtime.get("initialized_revisions") != [_O29_SOURCE_COMMIT]
            or runtime_source.get("sha256") != input_digests.get("runtime_config_path")):
        raise ValueError("O29 original financial/runtime binding mismatch")

    entry = terminal.get("entries", {}).get(entry_id)
    result = entry.get("result") if isinstance(entry, Mapping) else None
    provider_results = result.get("provider_results") if isinstance(result, Mapping) else None
    if (not isinstance(entry, Mapping) or entry.get("state") != "failed"
            or not isinstance(result, Mapping) or result.get("cleanup_open") is not False
            or not isinstance(provider_results, Mapping)
            or set(provider_results) != {"aws", "azure", "gcp"}):
        raise ValueError("O29 terminal journal does not prove all-provider failed protection")
    for provider, outcome in provider_results.items():
        failure = outcome.get("primary_failure") if isinstance(outcome, Mapping) else None
        if (not isinstance(failure, str) or f"{provider} protect failed" not in failure
                or "operator inspection required before saved-plan apply" not in failure
                or "deadline expired" not in failure
                or any(marker in failure.lower() for marker in (
                    "accepted review", "accepted-review", "apply succeeded", "creation_may_have_started"))):
            raise ValueError("O29 terminal provider outcome is not the pinned pre-apply protection failure")
        if provider == "azure" and "expiry_registration" not in failure:
            raise ValueError("O29 Azure failure lacks its original expiry-registration prefix")

    providers = recovery.get("providers")
    children = record.get("child_identities", {})
    if (not isinstance(providers, list) or len(providers) != 3
            or {row.get("provider") for row in providers if isinstance(row, Mapping)}
                != {"aws", "azure", "gcp"}):
        raise ValueError("O29 recovery does not contain all three providers")
    for row in providers:
        provider = row["provider"]
        if (row.get("deployment_id") != f"{children.get(provider)}-deployment"
                or row.get("expiry_registered") is not False
                or row.get("creation_may_have_started") is not False
                or row.get("cleanup_open") is not False):
            raise ValueError("O29 recovery reports expiry, creation, or cleanup liability")
    owner, driver, journal = _verify_o29_owner(proof, recovery,
        stage_id=stage_id, entry_id=entry_id, attempt_id=attempt_id)
    return {
        "proof_type": "pinned_o29_proven_unused_member_v1", "reservation_id": rid,
        "attempt_id": attempt_id, "stage_id": stage_id, "entry_id": entry_id,
        "source_commit": _O29_SOURCE_COMMIT, "source_tree": _O29_SOURCE_TREE,
        "accounting_source_sha256": _O29_ACCOUNTING_AUTHORIZATION_PIN["sha256"],
        "controller_owner_binding": {"attempt_id": attempt_id,
            "controller_session_id": recovery.get("controller_session_id"),
            "state": "terminal", "driver_lock": dict(owner["locks"]["driver"]),
            "journal_lock": dict(owner["locks"]["journal"])},
        "artifacts": [
            {"kind": "terminal_journal", "path": proof.terminal_journal_path,
             "sha256": proof.terminal_journal_sha256},
            {"kind": "lifecycle_recovery", "path": proof.recovery_path,
             "sha256": proof.recovery_sha256},
            {"kind": "controller_quiescence", "path": proof.controller_quiescence_path,
             "sha256": proof.controller_quiescence_sha256},
            {"kind": "user_accounting_authorization", "path": proof.authority_receipt_path,
             "sha256": proof.authority_receipt_sha256},
        ],
    }


def _load_o29_pair_context(proof: O29PairCancellationEvidence) -> dict[str, Any]:
    if not isinstance(proof, O29PairCancellationEvidence):
        raise ValueError("typed O29 pair cancellation evidence is required")
    source = _load_o29_accounting_source(proof)
    closeout = _load_o29_closeout(proof)
    original = _cancellation_json(proof.original_ledger_path,
        _O29_LEDGER_SHA256, "O29 original ledger snapshot")
    if (not isinstance(proof.members, tuple) or len(proof.members) != 2
            or tuple(member.reservation_id for member in proof.members) != _O29_RESERVATION_IDS):
        raise ValueError("O29 request must contain the exact ordered two-member proof pair")
    if (len(original.get("reservations", {})) != _O29_LEDGER_COUNTS["reservations"]
            or len(original.get("claims", {})) != _O29_LEDGER_COUNTS["claims"]
            or len(original.get("campaign_claims", {})) != _O29_LEDGER_COUNTS["campaign_claims"]
            or len(original.get("events", {})) != _O29_LEDGER_COUNTS["events"]
            or len(original.get("source_history", [])) != _O29_LEDGER_COUNTS["source_history"]
            or original.get("cleanup_open") != [] or original.get("cleanup_blocked") != []):
        raise ValueError("O29 original ledger snapshot counts or cleanup status differ from closed979")
    for member in proof.members:
        if (member.expected_ledger_sha256 != _O29_LEDGER_SHA256
                or member.source_commit != _O29_SOURCE_COMMIT or member.source_tree != _O29_SOURCE_TREE
                or member.terminal_journal_sha256 != _O29_TERMINAL_JOURNAL_SHA256
                or member.recovery_sha256 != _O29_RECOVERY_SHA256S[member.reservation_id]
                or member.authority_receipt_path != proof.authority_source_path
                or member.authority_receipt_sha256 != proof.authority_source_sha256):
            raise ValueError("O29 member proofs do not share the exact source and evidence pins")
    return {"source": source, "closeout": closeout, "original": original,
        "original_ledger_sha256": _O29_LEDGER_SHA256, "proof": proof}


def _validate_o29_pair_ledger_state(original: Mapping[str, Any],
                                    current: Mapping[str, Any]) -> tuple[str, ...]:
    """Accept only the original ledger or its exact one/two member cancellation evolution."""
    reservations0 = original.get("reservations", {})
    reservations = current.get("reservations", {})
    if not isinstance(reservations0, Mapping) or not isinstance(reservations, Mapping):
        raise ValueError("O29 ledger reservation map is malformed")
    if set(reservations0) != set(reservations):
        raise ValueError("O29 cancellation recovery cannot add or remove reservation rows")
    changed_members: list[str] = []
    for rid in _O29_RESERVATION_IDS:
        record = reservations.get(rid)
        if not isinstance(record, Mapping):
            raise ValueError("O29 pair reservation row is missing")
        if record.get("financial_terminal_state") == "cancelled_unused":
            changed_members.append(rid)
    if len(changed_members) not in {0, 1, 2}:
        raise ValueError("O29 partial cancellation state is invalid")
    for rid in reservations0:
        if rid not in _O29_RESERVATION_IDS and reservations[rid] != reservations0[rid]:
            raise ValueError("O29 recovery found unrelated ledger reservation changes")
    allowed_top = {"revision", "reservations", "events", "funding_remaining"}
    if any(current.get(key) != value for key, value in original.items() if key not in allowed_top):
        raise ValueError("O29 recovery found unrelated ledger source/history/claim changes")
    events0 = original.get("events", {})
    events = current.get("events", {})
    if not isinstance(events0, Mapping) or not isinstance(events, Mapping):
        raise ValueError("O29 event history is malformed")
    if any(events.get(key) != value for key, value in events0.items()):
        raise ValueError("O29 recovery changed historical ledger events")
    expected_event_ids = {f"cancel-unused:{rid}" for rid in changed_members}
    if set(events) - set(events0) != expected_event_ids:
        raise ValueError("O29 recovery found non-pair ledger events")
    if current.get("revision") != original.get("revision") + len(changed_members):
        raise ValueError("O29 cancellation ledger revision is not the exact member sequence")
    for rid in _O29_RESERVATION_IDS:
        current_record = reservations[rid]
        original_record = reservations0[rid]
        if rid in changed_members:
            cancellation = current_record.get("financial_cancellation", {})
            if cancellation.get("reservation_snapshot") != original_record:
                raise ValueError("O29 cancellation changed its original reservation snapshot")
            event_id = f"cancel-unused:{rid}"
            event_payload = events[event_id].get("payload", {})
            restoration = {key: _decimal(value) for key, value in
                cancellation.get("restored_funding_by_bucket", {}).items()}
            original_moves = {key: _decimal(value) for key, value in
                original_record.get("funding_moves", {}).items()}
            event_digest = hashlib.sha256(json.dumps(event_payload, sort_keys=True).encode()).hexdigest()
            if (cancellation.get("status") != "cancelled_unused"
                    or cancellation.get("event_id") != event_id
                    or restoration != original_moves
                    or cancellation.get("proof_sha256") != event_payload.get("proof_sha256")
                    or events[event_id].get("digest") != event_digest
                    or cancellation.get("prior_released_usd") != str(_decimal(original_record.get("released_usd", "0")))
                    or cancellation.get("prior_released_by_bucket") != dict(original_record.get("released_by_bucket", {}))):
                raise ValueError("O29 cancellation event, proof, or original funding delta is inconsistent")
        elif current_record != original_record:
            raise ValueError("O29 pending member differs from its original reservation row")
    remaining0 = original.get("funding_remaining", {})
    remaining = current.get("funding_remaining", {})
    if not isinstance(remaining0, Mapping) or not isinstance(remaining, Mapping):
        raise ValueError("O29 funding balances are malformed")
    expected_remaining = {key: _decimal(value) for key, value in remaining0.items()}
    for rid in changed_members:
        for bucket, amount in reservations0[rid].get("funding_moves", {}).items():
            expected_remaining[bucket] = expected_remaining.get(bucket, Decimal(0)) + _decimal(amount)
    if ({key: _decimal(value) for key, value in remaining.items()} != expected_remaining):
        raise ValueError("O29 cancellation funding does not equal exact original restoration")
    incomplete = _o29_pair_accounting_incomplete(current)
    if incomplete != (len(changed_members) == 1):
        raise ValueError("O29 pair accounting terminal state disagrees with member events")
    return tuple(changed_members)


def _proc_identity(proc: Path, pid: int) -> dict[str, Any]:
    stat_text = (proc / str(pid) / "stat").read_text()
    close = stat_text.rfind(")")
    if close < 0 or int(stat_text[:stat_text.find(" ")]) != pid:
        raise ValueError("proc stat identity is malformed or reused")
    fields = stat_text[close + 2:].split()
    ppid, start_ticks = int(fields[1]), int(fields[19])
    status = (proc / str(pid) / "status").read_text()
    uid_line = next(line for line in status.splitlines() if line.startswith("Uid:"))
    proc_uid = int(uid_line.split()[1])
    cmdline = (proc / str(pid) / "cmdline").read_bytes()
    argv = cmdline.rstrip(b"\x00").split(b"\x00") if cmdline else []
    argv0 = argv[0].decode("utf-8", "replace") if argv else ""
    return {"pid": pid, "uid": proc_uid, "ppid": ppid, "start_ticks": start_ticks,
        "cmdline_sha256": hashlib.sha256(cmdline).hexdigest(), "argv0": argv0,
        "argc": len(argv)}


def _proc_status_uid(proc: Path, pid: int) -> int:
    status = (proc / str(pid) / "status").read_text()
    uid_line = next(line for line in status.splitlines() if line.startswith("Uid:"))
    return int(uid_line.split()[1])


def _is_pinned_sshd_listener_title(argv0: Any) -> bool:
    """Match only the two observed OpenSSH listener title forms/counts."""
    return isinstance(argv0, str) and re.fullmatch(
        r"(?:sshd -D \[listener\]|sshd: /usr/sbin/sshd -D \[listener\]) "
        r"[01] of 10-100 startups", argv0) is not None


def _matches_protected_chain_identity(observed: Mapping[str, Any],
                                      expected: tuple[int, int, int, int, str]) -> bool:
    pid, uid, ppid, start_ticks, cmd_sha = expected
    if (observed.get("pid"), observed.get("uid"), observed.get("ppid"),
            observed.get("start_ticks")) != (pid, uid, ppid, start_ticks):
        return False
    if pid == 3981:
        # OpenSSH rewrites the listener's argv title as its startup count
        # changes. The process identity and its bounded title grammar remain
        # fixed; its current, actual cmdline hash is retained in the receipt.
        return (observed.get("argc") == 1
            and observed.get("cmdline_sha256") in _PROTECTED_SSHD_LISTENER_CMDLINE_SHA256
            and _is_pinned_sshd_listener_title(observed.get("argv0")))
    return observed.get("cmdline_sha256") == cmd_sha


def _o29_protected_proc_exception(proc: Path, pid: int, reservation_id: str,
                                  boot_id: str) -> list[dict[str, Any]] | None:
    """Re-read only the exact O29-observed cwd-denied identity and ancestry."""
    chain = _O29_PROTECTED_PROC_CHAINS.get(pid)
    cap_start = _O29_PROTECTED_PROC_CAP_START_MONOTONIC.get(reservation_id)
    if (reservation_id not in _O29_RESERVATION_IDS or chain is None or cap_start is None
            or boot_id != _O29_PROTECTED_PROC_BOOT_ID
            or os.getuid() != _O29_PROTECTED_PROC_UID
            or os.sysconf("SC_CLK_TCK") != _O29_PROTECTED_PROC_CLK_TCK
            or len(_O29_PROTECTED_PROC_OBSERVATION_SHA256) != 64
            or len(_O29_PROTECTED_PROC_ANCESTRY_SHA256) != 64):
        return None
    if any(start_ticks / _O29_PROTECTED_PROC_CLK_TCK >= cap_start
            for _, _, _, start_ticks, _ in chain):
        return None
    live: list[dict[str, Any]] = []
    try:
        for expected in chain:
            observed = _proc_identity(proc, expected[0])
            if not _matches_protected_chain_identity(observed, expected):
                return None
            live.append(observed)
    except (OSError, ValueError, StopIteration, IndexError):
        return None
    return live


def _cal_pinned_host_proc_exception(proc: Path, pid: int, boot_id: str,
                                    cap_start_monotonic: float) -> list[dict[str, Any]] | None:
    """Reuse the exact O29-pinned ancestry for a CAL cap, never its old cap."""
    chain = _O29_PROTECTED_PROC_CHAINS.get(pid)
    if (chain is None or boot_id != _O29_PROTECTED_PROC_BOOT_ID
            or os.getuid() != _O29_PROTECTED_PROC_UID
            or os.sysconf("SC_CLK_TCK") != _O29_PROTECTED_PROC_CLK_TCK
            or not math.isfinite(cap_start_monotonic)
            or any(start_ticks / _O29_PROTECTED_PROC_CLK_TCK >= cap_start_monotonic
                   for _, _, _, start_ticks, _ in chain)):
        return None
    live: list[dict[str, Any]] = []
    try:
        for expected in chain:
            observed = _proc_identity(proc, expected[0])
            if not _matches_protected_chain_identity(observed, expected):
                return None
            live.append(observed)
    except (OSError, ValueError, StopIteration, IndexError):
        return None
    return live


def _valid_cal_pinned_host_proc_row(row: Mapping[str, Any], scan: Mapping[str, Any],
                                    cap_start_monotonic: float,
                                    cap_started_at: str) -> bool:
    chain = _O29_PROTECTED_PROC_CHAINS.get(row.get("pid"))
    ancestry = row.get("infrastructure_ancestry")
    expected_evidence = {
        "observation_path": _O29_PROTECTED_PROC_OBSERVATION_PATH,
        "observation_sha256": _O29_PROTECTED_PROC_OBSERVATION_SHA256,
        "ancestry_path": _O29_PROTECTED_PROC_ANCESTRY_PATH,
        "ancestry_sha256": _O29_PROTECTED_PROC_ANCESTRY_SHA256,
        "boot_id": _O29_PROTECTED_PROC_BOOT_ID,
        "uid": _O29_PROTECTED_PROC_UID,
        "clock_ticks": _O29_PROTECTED_PROC_CLK_TCK,
        "cap_started_at": cap_started_at,
        "cap_start_monotonic": cap_start_monotonic,
    }
    if (chain is None or scan.get("boot_id") != _O29_PROTECTED_PROC_BOOT_ID
            or scan.get("uid") != _O29_PROTECTED_PROC_UID
            or row.get("cwd") is not None
            or row.get("cwd_observation") != "permission_denied_preexisting_infrastructure"
            or row.get("infrastructure_evidence") != expected_evidence
            or not isinstance(ancestry, list) or len(ancestry) != len(chain)
            or any(start / _O29_PROTECTED_PROC_CLK_TCK >= cap_start_monotonic
                   for _, _, _, start, _ in chain)):
        return False
    return (all(isinstance(observed, Mapping)
                and _matches_protected_chain_identity(observed, expected)
                for observed, expected in zip(ancestry, chain))
        and (row.get("uid"), row.get("start_ticks"), row.get("cmdline_sha256"))
            == (chain[0][1], chain[0][3], chain[0][4]))


def _protected_proc_exception(proc: Path, pid: int, reservation_id: str,
                              boot_id: str, *, cal_cap_start_monotonic: float | None = None
                              ) -> list[dict[str, Any]] | None:
    """Return exact live ancestry only for the pinned preexisting host services."""
    if reservation_id in _O29_RESERVATION_IDS:
        return _o29_protected_proc_exception(proc, pid, reservation_id, boot_id)
    if cal_cap_start_monotonic is not None:
        return _cal_pinned_host_proc_exception(proc, pid, boot_id, cal_cap_start_monotonic)
    chain = _PROTECTED_PROC_CHAINS.get(pid)
    cap_start = _PROTECTED_PROC_CAP_START_MONOTONIC.get(reservation_id)
    if (chain is None or cap_start is None or boot_id != _PROTECTED_PROC_BOOT_ID
            or os.getuid() != _PROTECTED_PROC_UID
            or len(_PROTECTED_PROC_OBSERVATION_SHA256) != 64
            or len(_PROTECTED_PROC_ANCESTRY_SHA256) != 64):
        return None
    if chain[0][3] / _PROTECTED_PROC_CLK_TCK >= cap_start:
        return None
    live: list[dict[str, Any]] = []
    try:
        for expected in chain:
            observed = _proc_identity(proc, expected[0])
            if not _matches_protected_chain_identity(observed, expected):
                return None
            live.append(observed)
    except (OSError, ValueError, StopIteration, IndexError):
        return None
    return live


def _valid_protected_exception_row(row: Mapping[str, Any], scan: Mapping[str, Any],
                                   reservation_id: str) -> bool:
    if reservation_id in _O29_RESERVATION_IDS:
        return _valid_o29_protected_exception_row(row, scan, reservation_id)
    chain = _PROTECTED_PROC_CHAINS.get(row.get("pid"))
    cap_start = _PROTECTED_PROC_CAP_START_MONOTONIC.get(reservation_id)
    ancestry = row.get("infrastructure_ancestry")
    evidence = row.get("infrastructure_evidence")
    if (chain is None or cap_start is None or scan.get("boot_id") != _PROTECTED_PROC_BOOT_ID
            or scan.get("uid") != _PROTECTED_PROC_UID
            or row.get("cwd") is not None
            or row.get("cwd_observation") != "permission_denied_preexisting_infrastructure"
            or evidence != {"observation_sha256": _PROTECTED_PROC_OBSERVATION_SHA256,
                "ancestry_sha256": _PROTECTED_PROC_ANCESTRY_SHA256,
                "boot_id": _PROTECTED_PROC_BOOT_ID,
                "uid": _PROTECTED_PROC_UID,
                "clock_ticks": _PROTECTED_PROC_CLK_TCK,
                "cap_started_at": _PROTECTED_PROC_CAP_START_UTC.get(reservation_id),
                "cap_start_monotonic": cap_start}
            or not isinstance(ancestry, list) or len(ancestry) != len(chain)
            or chain[0][3] / _PROTECTED_PROC_CLK_TCK >= cap_start):
        return False
    for observed, expected in zip(ancestry, chain):
        if not isinstance(observed, Mapping) or not _matches_protected_chain_identity(observed, expected):
            return False
    return (row.get("uid"), row.get("start_ticks"), row.get("cmdline_sha256")) == (
        chain[0][1], chain[0][3], chain[0][4])


def _valid_o29_protected_exception_row(row: Mapping[str, Any], scan: Mapping[str, Any],
                                       reservation_id: str) -> bool:
    chain = _O29_PROTECTED_PROC_CHAINS.get(row.get("pid"))
    cap_start = _O29_PROTECTED_PROC_CAP_START_MONOTONIC.get(reservation_id)
    cap_utc = _O29_PROTECTED_PROC_CAP_START_UTC.get(reservation_id)
    ancestry = row.get("infrastructure_ancestry")
    expected_evidence = {
        "observation_path": _O29_PROTECTED_PROC_OBSERVATION_PATH,
        "observation_sha256": _O29_PROTECTED_PROC_OBSERVATION_SHA256,
        "ancestry_path": _O29_PROTECTED_PROC_ANCESTRY_PATH,
        "ancestry_sha256": _O29_PROTECTED_PROC_ANCESTRY_SHA256,
        "boot_id": _O29_PROTECTED_PROC_BOOT_ID,
        "uid": _O29_PROTECTED_PROC_UID,
        "clock_ticks": _O29_PROTECTED_PROC_CLK_TCK,
        "cap_started_at": cap_utc,
        "cap_start_monotonic": cap_start,
    }
    if (reservation_id not in _O29_RESERVATION_IDS or chain is None or cap_start is None
            or cap_utc is None or scan.get("boot_id") != _O29_PROTECTED_PROC_BOOT_ID
            or scan.get("uid") != _O29_PROTECTED_PROC_UID
            or row.get("cwd") is not None
            or row.get("cwd_observation") != "permission_denied_preexisting_infrastructure"
            or row.get("infrastructure_evidence") != expected_evidence
            or not isinstance(ancestry, list) or len(ancestry) != len(chain)
            or any(start_ticks / _O29_PROTECTED_PROC_CLK_TCK >= cap_start
                   for _, _, _, start_ticks, _ in chain)):
        return False
    for observed, expected in zip(ancestry, chain):
        if not isinstance(observed, Mapping) or not _matches_protected_chain_identity(observed, expected):
            return False
    return (row.get("uid"), row.get("start_ticks"), row.get("cmdline_sha256")) == (
        chain[0][1], chain[0][3], chain[0][4])


def _live_proc_quiescence(stage_id: str, attempt_id: str,
                          reservation_id: str,
                          proc_root: Path = Path("/proc"), *,
                          cal_cap_start_monotonic: float | None = None,
                          cal_cap_started_at: str | None = None) -> Mapping[str, Any]:
    """Fail-closed Linux /proc inventory used while both original campaign locks are held."""
    proc = Path(proc_root)
    if not proc.is_dir() or not (proc / "sys/kernel/random/boot_id").is_file():
        raise ValueError("live Linux /proc quiescence proof is unavailable")
    uid = os.getuid()
    boot_id = (proc / "sys/kernel/random/boot_id").read_text().strip()
    rows: list[dict[str, Any]] = []
    disappeared: list[dict[str, Any]] = []
    pids: dict[int, tuple[int, int, str | None, str, list[dict[str, Any]] | None]] = {}
    complete = True
    # Read every same-UID process and its ancestry inputs. An unreadable row
    # invalidates the inventory instead of being silently omitted.
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            # /proc directory ownership can be root for a nondumpable process
            # whose real UID is this controller. Scope by status UID first;
            # unreadable/unknown UID remains inconclusive.
            if _proc_status_uid(proc, pid) != uid:
                continue
            identity = _proc_identity(proc, pid)
            ppid, start_ticks, proc_uid = identity["ppid"], identity["start_ticks"], identity["uid"]
            if proc_uid != uid:
                # Ownership changed or the proc entry was reused during the
                # read; do not infer that the previously observed PID is safe.
                complete = False
                continue
            cmd = (entry / "cmdline").read_bytes().decode("utf-8", "replace")
            cmd_sha = identity["cmdline_sha256"]
            try:
                cwd = os.readlink(entry / "cwd")
                exemption = None
            except PermissionError:
                exemption = _protected_proc_exception(proc, pid, reservation_id, boot_id,
                    cal_cap_start_monotonic=cal_cap_start_monotonic)
                if exemption is None:
                    complete = False
                    continue
                cwd = None
            pids[pid] = (ppid, start_ticks, cwd, cmd_sha, exemption)
        except (OSError, ValueError, StopIteration, IndexError) as exc:
            # Only the source-bound CAL route tolerates a PID that exited
            # during the UID/identity read, and only after a fresh lstat proves
            # its proc directory is gone. Permission errors and an extant or
            # reused proc directory remain inconclusive.
            if (cal_cap_start_monotonic is not None
                    and isinstance(exc, FileNotFoundError)):
                try:
                    entry.lstat()
                except FileNotFoundError:
                    disappeared.append({"pid": pid,
                        "kind": "proc_entry_disappeared_during_scan",
                        "failed_observation": "FileNotFoundError",
                        "proc_entry_recheck": "absent"})
                    continue
                except OSError:
                    pass
            # Processes can disappear during a walk; repeatability is part of
            # the proof, so even a race makes this pass inconclusive.
            complete = False
    for pid, (ppid, start_ticks, cwd, cmd_sha, exemption) in sorted(pids.items()):
        ancestry: list[int] = []
        parent = ppid
        seen: set[int] = set()
        while parent > 0 and parent not in seen and len(ancestry) < 256:
            seen.add(parent)
            ancestry.append(parent)
            parent = pids[parent][0] if parent in pids else 0
        cmd = (proc / str(pid) / "cmdline").read_bytes().decode("utf-8", "replace")
        scope = attempt_id in cmd or stage_id in cmd or bool(cwd and stage_id in cwd)
        row = {"pid": pid, "uid": uid, "start_ticks": start_ticks, "cwd": cwd,
            "cmdline_sha256": cmd_sha, "ancestry_pids": ancestry,
            "attempt_scope_match": scope}
        if exemption is not None:
            row["cwd_observation"] = "permission_denied_preexisting_infrastructure"
            row["infrastructure_ancestry"] = exemption
            if reservation_id in _O29_RESERVATION_IDS:
                row["infrastructure_evidence"] = {
                    "observation_path": _O29_PROTECTED_PROC_OBSERVATION_PATH,
                    "observation_sha256": _O29_PROTECTED_PROC_OBSERVATION_SHA256,
                    "ancestry_path": _O29_PROTECTED_PROC_ANCESTRY_PATH,
                    "ancestry_sha256": _O29_PROTECTED_PROC_ANCESTRY_SHA256,
                    "boot_id": _O29_PROTECTED_PROC_BOOT_ID,
                    "uid": _O29_PROTECTED_PROC_UID,
                    "clock_ticks": _O29_PROTECTED_PROC_CLK_TCK,
                    "cap_started_at": _O29_PROTECTED_PROC_CAP_START_UTC[reservation_id],
                    "cap_start_monotonic": _O29_PROTECTED_PROC_CAP_START_MONOTONIC[reservation_id]}
            elif cal_cap_start_monotonic is not None:
                row["infrastructure_evidence"] = {
                    "observation_path": _O29_PROTECTED_PROC_OBSERVATION_PATH,
                    "observation_sha256": _O29_PROTECTED_PROC_OBSERVATION_SHA256,
                    "ancestry_path": _O29_PROTECTED_PROC_ANCESTRY_PATH,
                    "ancestry_sha256": _O29_PROTECTED_PROC_ANCESTRY_SHA256,
                    "boot_id": _O29_PROTECTED_PROC_BOOT_ID,
                    "uid": _O29_PROTECTED_PROC_UID,
                    "clock_ticks": _O29_PROTECTED_PROC_CLK_TCK,
                    "cap_started_at": cal_cap_started_at,
                    "cap_start_monotonic": cal_cap_start_monotonic}
            else:
                row["infrastructure_evidence"] = {
                    "observation_sha256": _PROTECTED_PROC_OBSERVATION_SHA256,
                    "ancestry_sha256": _PROTECTED_PROC_ANCESTRY_SHA256,
                    "boot_id": _PROTECTED_PROC_BOOT_ID,
                    "uid": _PROTECTED_PROC_UID,
                    "clock_ticks": _PROTECTED_PROC_CLK_TCK,
                    "cap_started_at": _PROTECTED_PROC_CAP_START_UTC[reservation_id],
                    "cap_start_monotonic": _PROTECTED_PROC_CAP_START_MONOTONIC[reservation_id]}
        rows.append(row)
    if not complete or any(row["attempt_scope_match"] for row in rows):
        raise ValueError("live /proc scan is incomplete or finds an active campaign process")
    scan_payload: Any = rows
    result = {"proc_root": "/proc", "complete": True, "uid": uid, "boot_id": boot_id,
        "attempt_id": attempt_id, "process_count": len(rows), "processes": rows}
    if cal_cap_start_monotonic is not None:
        result["disappeared_processes"] = disappeared
        scan_payload = {"processes": rows, "disappeared_processes": disappeared}
    result["scan_sha256"] = hashlib.sha256(
        json.dumps(scan_payload, sort_keys=True).encode()).hexdigest()
    return result


def _verify_unlaunched_cancellation_proof(proof: UnlaunchedCancellationEvidence,
                                          record: Mapping[str, Any]) -> dict[str, Any]:
    reservation_id = proof.reservation_id
    _require_o29_accounting_pin(reservation_id)
    spec = _UNLAUNCHED_RESERVATIONS.get(reservation_id)
    if spec is None:
        raise ValueError("reservation is outside the reviewed unlaunched cancellation scope")
    if (proof.source_commit != _UNLAUNCHED_SOURCE_COMMIT
            or proof.source_tree != _UNLAUNCHED_SOURCE_TREE):
        raise ValueError("pinned production source identity mismatch")
    _hash(proof.expected_ledger_sha256, "expected ledger sha256")
    stage_id, entry_id, attempt_id, config_id = spec
    terminal = _cancellation_json(proof.terminal_journal_path,
        proof.terminal_journal_sha256, "terminal journal")
    recovery = _cancellation_json(proof.recovery_path,
        proof.recovery_sha256, "lifecycle recovery")
    pinned_terminal_sha, pinned_recovery_sha = _UNLAUNCHED_SOURCE_ARTIFACT_HASHES[reservation_id]
    if (proof.terminal_journal_sha256 != pinned_terminal_sha
            or proof.recovery_sha256 != pinned_recovery_sha):
        raise ValueError("terminal/recovery artifact is not the pinned original source")
    owner = _cancellation_json(proof.controller_quiescence_path,
        proof.controller_quiescence_sha256, "controller quiescence")
    authority = _cancellation_json(proof.authority_receipt_path,
        proof.authority_receipt_sha256, "user accounting authorization")
    if terminal.get("stage_id") != stage_id:
        raise ValueError("terminal journal stage identity mismatch")
    campaign_id = record.get("request", {}).get("campaign_id")
    request = record.get("request", {})
    reservation_evidence = record.get("evidence", {})
    pinned_cap_start = _PROTECTED_PROC_CAP_START_UTC.get(reservation_id)
    try:
        observed_cap_start = _utc(datetime.fromisoformat(
            str(reservation_evidence.get("cap_started_at", {}).get("value", "")).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        observed_cap_start = None
    financial = record.get("financial", {})
    binding = financial.get("binding", {}) if isinstance(financial, Mapping) else {}
    runtime = binding.get("runtime", {}) if isinstance(binding, Mapping) else {}
    runtime_source = runtime.get("runtime_source", {}) if isinstance(runtime, Mapping) else {}
    input_digests = terminal.get("input_digests", {}).get(entry_id, {})
    if (campaign_id != attempt_id or request.get("config_id") != config_id
            or request.get("selected_providers") != ["aws", "azure", "gcp"]
            or request.get("source_path") != reservation_evidence.get("source_path")
            or request.get("source_sha256") != reservation_evidence.get("source_sha256")
            or reservation_evidence.get("reservation_id", {}).get("value") != reservation_id
            or pinned_cap_start is None or observed_cap_start is None
            or observed_cap_start.isoformat(timespec="microseconds") != pinned_cap_start
            or reservation_evidence.get("campaign_id") != attempt_id
            or reservation_evidence.get("state") != "reserved"):
        raise ValueError("original reservation source, config, or campaign identity mismatch")
    if (binding.get("campaign_id") != attempt_id or binding.get("config_id") != config_id
            or binding.get("config_sha256") != input_digests.get("config_path")
            or binding.get("cost_sha256") != request.get("source_sha256")
            or binding.get("run_ids") != record.get("child_identities")
            or binding.get("namespaces") != record.get("plan", {}).get("namespaces")
            or runtime.get("implementation_revision") != proof.source_commit
            or runtime.get("initialized_revisions") != [proof.source_commit]
            or runtime_source.get("sha256") != input_digests.get("runtime_config_path")):
        raise ValueError("original financial binding does not match the pinned runtime/config/source")
    if (Path(proof.authority_receipt_path).name != "user-accounting-exception-20261123.json"
            or proof.authority_receipt_sha256 != _USER_ACCOUNTING_EXCEPTION_SHA256
            or not isinstance(authority.get("approved"), str)
            or "independently proven-unused estimates" not in authority["approved"]
            or "EUR154.23" not in authority["approved"]
            or not isinstance(authority.get("not_approved"), list)
            or "Fabricated final zero invoices" not in authority["not_approved"]):
        raise ValueError("user accounting exception receipt identity mismatch")
    if recovery.get("attempt_id") != attempt_id or recovery.get("reservation_id") != reservation_id:
        raise ValueError("recovery reservation or attempt identity mismatch")
    driver_path, journal_path = _cancellation_lock_paths(recovery, stage_id, entry_id)
    if (str(driver_path) != proof.campaign_driver_lock_path
            or str(journal_path) != proof.campaign_lock_path):
        raise ValueError("campaign locks do not derive from the original provider journals")
    scan = owner.get("proc_scan", {})
    process_rows = scan.get("processes") if isinstance(scan, Mapping) else None
    locks = owner.get("locks", {})
    try:
        observed = datetime.fromisoformat(owner["observed_at"].replace("Z", "+00:00"))
        fresh_scan = abs((datetime.now(timezone.utc) - _utc(observed)).total_seconds()) <= 90
    except (ValueError, TypeError, KeyError):
        fresh_scan = False
    rows_valid = (isinstance(process_rows, list) and all(
        isinstance(row, Mapping) and isinstance(row.get("pid"), int) and row["pid"] > 0
        and isinstance(row.get("uid"), int) and row["uid"] >= 0
        and isinstance(row.get("start_ticks"), int) and row["start_ticks"] > 0
        and ((isinstance(row.get("cwd"), str) and bool(row["cwd"]))
            or _valid_protected_exception_row(row, scan, reservation_id))
        and isinstance(row.get("cmdline_sha256"), str) and len(row["cmdline_sha256"]) == 64
        and isinstance(row.get("ancestry_pids"), list)
        and all(isinstance(pid, int) and pid > 0 for pid in row["ancestry_pids"])
        and isinstance(row.get("attempt_scope_match"), bool) for row in process_rows))
    pids = [row["pid"] for row in process_rows] if rows_valid else []
    if (owner.get("attempt_id") != attempt_id
            or owner.get("controller_session_id") != recovery.get("controller_session_id")
            or owner.get("state") != "terminal" or not fresh_scan or not rows_valid
            or scan.get("proc_root") != "/proc" or scan.get("complete") is not True
            or scan.get("attempt_id") != attempt_id or not scan.get("boot_id")
            or not isinstance(scan.get("uid"), int) or scan.get("process_count") != len(process_rows)
            or len(set(pids)) != len(pids) or any(row["attempt_scope_match"] for row in process_rows)
            or owner.get("active_processes") != []
            or not isinstance(locks, Mapping)
            or not isinstance(locks.get("driver"), Mapping)
            or locks["driver"].get("path") != proof.campaign_driver_lock_path
            or locks["driver"].get("held_exclusive") is not True
            or not isinstance(locks["driver"].get("device"), int)
            or not isinstance(locks["driver"].get("inode"), int)
            or not isinstance(locks.get("journal"), Mapping)
            or locks["journal"].get("path") != proof.campaign_lock_path
            or locks["journal"].get("held_exclusive") is not True
            or not isinstance(locks["journal"].get("device"), int)
            or not isinstance(locks["journal"].get("inode"), int)):
        raise ValueError("controller owner is active or its terminal state is unproved")
    entry = terminal.get("entries", {}).get(entry_id)
    result = entry.get("result") if isinstance(entry, Mapping) else None
    failures = result.get("provider_results") if isinstance(result, Mapping) else None
    if (not isinstance(entry, Mapping) or entry.get("state") != "failed"
            or not isinstance(result, Mapping) or result.get("cleanup_open") is not False
            or not isinstance(failures, Mapping) or set(failures) != {"aws", "azure", "gcp"}):
        raise ValueError("terminal journal does not prove complete failed protection")
    for provider, item in failures.items():
        failure = item.get("primary_failure") if isinstance(item, Mapping) else None
        if not isinstance(failure, str) or f"{provider} protect failed" not in failure:
            raise ValueError("terminal provider result is not a protection rejection")
        if any(marker in failure.lower() for marker in ("accepted-review", "approved review",
                "apply succeeded", "creation_may_have_started")):
            raise ValueError("terminal provider outcome includes an accepted gate or creation claim")
        if provider == "azure" and attempt_id.endswith("a151b36b"):
            if "original Azure profile timing anchor is foreign, expired, or already bound" not in failure:
                raise ValueError("Azure rejection does not match the pinned pre-provider anchor guard")
        elif "operator inspection required before saved-plan apply; deadline expired" not in failure:
            raise ValueError("provider rejection is not the pinned pre-apply review timeout")
    providers = recovery.get("providers")
    if (not isinstance(providers, list) or {p.get("provider") for p in providers if isinstance(p, Mapping)}
            != {"aws", "azure", "gcp"} or len(providers) != 3):
        raise ValueError("recovery artifact lacks complete provider coverage")
    children = record.get("child_identities", {})
    for item in providers:
        provider = item["provider"]
        if (item.get("deployment_id") != f"{children.get(provider)}-deployment"
                or item.get("expiry_registered") is not False
                or item.get("creation_may_have_started") is not False
                or item.get("cleanup_open") is not False):
            raise ValueError("recovery artifact reports expiry, creation, or cleanup liability")
    artifacts = [{"kind": "terminal_journal", "path": proof.terminal_journal_path,
                  "sha256": proof.terminal_journal_sha256},
                 {"kind": "lifecycle_recovery", "path": proof.recovery_path,
                  "sha256": proof.recovery_sha256},
                 {"kind": "controller_quiescence", "path": proof.controller_quiescence_path,
                  "sha256": proof.controller_quiescence_sha256},
                 {"kind": "user_accounting_authorization", "path": proof.authority_receipt_path,
                  "sha256": proof.authority_receipt_sha256}]
    if attempt_id.endswith("a151b36b"):
        if not all((proof.azure_anchor_path, proof.azure_anchor_sha256,
                    proof.azure_settings_path, proof.azure_settings_sha256)):
            raise ValueError("Azure anchor rejection requires both saved anchor artifacts")
        anchor = _cancellation_json(proof.azure_anchor_path, proof.azure_anchor_sha256, "Azure anchor")
        settings = _cancellation_json(proof.azure_settings_path, proof.azure_settings_sha256, "Azure settings")
        deployment = settings.get("deployment", {})
        reservation = deployment.get("reservation", {}).get("value", {})
        anchor_origin = datetime.fromisoformat(anchor["origin_utc"])
        cap_start = datetime.fromisoformat(reservation["cap_started_at"]["value"])
        cap_end = datetime.fromisoformat(reservation["expires_at"]["value"])
        mapped_cap = float(anchor["origin_monotonic"]) + (cap_end - anchor_origin).total_seconds()
        configured_cap = float(settings["settings"]["cap_deadline_monotonic"])
        if (anchor.get("reservation_id") != reservation_id or anchor.get("provider_stop_at") is not None
                or reservation.get("reservation_id", {}).get("value") != reservation_id
                or datetime.fromisoformat(anchor["cap_started_at"]) != cap_start
                or datetime.fromisoformat(anchor["cap_expires_at"]) != cap_end
                or configured_cap - mapped_cap <= 1e-6):
            raise ValueError("Azure timing artifacts do not prove the reported pre-provider rejection")
        artifacts.extend([
            {"kind": "azure_anchor", "path": proof.azure_anchor_path, "sha256": proof.azure_anchor_sha256},
            {"kind": "azure_settings", "path": proof.azure_settings_path, "sha256": proof.azure_settings_sha256},
        ])
    return {"proof_type": "pinned_unlaunched_protection_rejection_v1",
            "reservation_id": reservation_id, "campaign_id": campaign_id,
            "source_commit": proof.source_commit, "source_tree": proof.source_tree,
            "terminal_stage_id": stage_id, "terminal_entry_id": entry_id,
            "attempt_id": attempt_id, "providers": ["aws", "azure", "gcp"],
            "controller_owner_binding": {"attempt_id": attempt_id,
                "controller_session_id": recovery.get("controller_session_id"),
                "state": "terminal", "driver_lock": dict(locks["driver"]),
                "journal_lock": dict(locks["journal"])},
            "artifacts": artifacts}


class BudgetLedger:
    """Serialized JSON ledger shared by cooperating processes on one local disk."""
    def __init__(self, path: Path, *, scope_id: str, utc_now: Callable[[], datetime],
                 monotonic_now: Callable[[], float], controller_session_id: str,
                 lock_timeout_seconds: float = 30.0):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.scope_id = scope_id
        self.utc_now = utc_now
        self.monotonic_now = monotonic_now
        self.controller_session_id = controller_session_id
        self.lock_timeout_seconds = _duration(lock_timeout_seconds, "lock_timeout_seconds")
        if self.lock_timeout_seconds <= 0 or not scope_id.strip() or not controller_session_id.strip():
            raise ValueError("ledger scope, session, and positive lock timeout are required")

    def _lock(self, *, initialize: bool = False):
        deadline = time.monotonic() + self.lock_timeout_seconds
        fd = None
        gate = None
        ticket = None
        entered = False
        locked = False
        registered = False
        source_scope_token = None
        source_scope_registered = False
        try:
            if initialize:
                if os.path.lexists(self.path) or os.path.lexists(self.lock_path):
                    raise ValueError("ledger initialization is exclusive")
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            else:
                for path in (self.path, self.lock_path):
                    if path.is_symlink() or not path.exists() or not stat.S_ISREG(path.stat().st_mode):
                        raise ValueError("ledger_unavailable")
                fd = os.open(self.lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
            os.fchmod(fd, 0o600)
            gate = _ledger_lock_gate(fd)
            ticket = gate.enter(deadline)
            entered = True
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("ledger_unavailable: lock timeout")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("ledger_unavailable: lock timeout")
                    time.sleep(min(.01, remaining))
            _register_ledger_lock_ticket(fd, gate, ticket)
            registered = True
            if not initialize:
                try:
                    marker = json.loads(os.pread(fd, 4096, 0).decode("utf-8"))
                    if marker != {"schema_version": 1, "scope_id": self.scope_id}:
                        raise ValueError("ledger_unavailable")
                except Exception as marker_error:
                    raise ValueError("ledger_unavailable") from marker_error
            source_scope_token = _begin_ledger_source_validation_scope()
            _register_ledger_source_scope(fd, source_scope_token)
            source_scope_registered = True
            return fd
        except BaseException as exc:
            if source_scope_token is not None and not source_scope_registered:
                _end_ledger_source_validation_scope(source_scope_token)
            if fd is not None:
                try:
                    if registered:
                        _release_ledger_lock(fd)
                    else:
                        try:
                            if locked:
                                fcntl.flock(fd, fcntl.LOCK_UN)
                        finally:
                            os.close(fd)
                            if entered and gate is not None and ticket is not None:
                                gate.release(ticket)
                except BaseException:
                    # Preserve the acquisition/validation error while still
                    # attempting to hand the gate to its next waiter.
                    if entered and gate is not None and ticket is not None and not registered:
                        try:
                            gate.cancel(ticket)
                        except Exception:
                            pass
            raise

    def _read(self, *, initializing: bool = False) -> dict[str, Any]:
        if initializing:
            return {"schema_version": 1, "scope_id": self.scope_id, "revision": 0,
                    "funding_remaining": {}, "reservations": {}, "claims": {}, "events": {},
                    "cleanup_open": [], "cleanup_blocked": [], "source_history": []}
        try:
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > 16 * 1024 * 1024:
                    raise ValueError("ledger_unavailable")
                chunks = []
                remaining = info.st_size
                while remaining:
                    chunk = os.read(fd, min(remaining, 65536))
                    if not chunk:
                        raise ValueError("ledger_unavailable")
                    chunks.append(chunk)
                    remaining -= len(chunk)
                raw = b"".join(chunks)
            finally:
                os.close(fd)
            def unique(pairs):
                obj = {}
                for key, value in pairs:
                    if key in obj: raise ValueError("ledger_unavailable")
                    obj[key] = value
                return obj
            state = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
        except Exception as exc:
            raise ValueError("ledger_unavailable") from exc
        required = {"schema_version", "scope_id", "revision", "funding_remaining", "reservations", "claims", "events", "cleanup_open", "cleanup_blocked", "source_history"}
        allowed = required | {"campaign_claims", "replacement_counts", "budget_blocked", "active_cost_source"}
        if (not isinstance(state, dict) or not required <= set(state) or set(state) - allowed
            or state.get("schema_version") != 1 or state.get("scope_id") != self.scope_id
            or isinstance(state.get("revision"), bool) or not isinstance(state.get("revision"), int) or state["revision"] < 1
            or not all(isinstance(state.get(key), dict) for key in ("funding_remaining", "reservations", "claims", "events"))
            or not all(isinstance(state.get(key), list) for key in ("cleanup_open", "cleanup_blocked", "source_history"))):
            raise ValueError("ledger_unavailable")
        if any(key in state and not isinstance(state[key], dict) for key in ("campaign_claims","replacement_counts")):
            raise ValueError("ledger_unavailable")
        try:
            if any(key not in {"primary","replacements","tax","uncertainty","optional"} for key in state["funding_remaining"]):
                raise ValueError("ledger_unavailable")
            for amount in state["funding_remaining"].values(): _decimal(amount)
            if (len(set(state["cleanup_open"])) != len(state["cleanup_open"])
                or len(set(state["cleanup_blocked"])) != len(state["cleanup_blocked"])
                or any(item not in state["reservations"] for item in state["cleanup_open"] + state["cleanup_blocked"])):
                raise ValueError("ledger_unavailable")
            for item in state["source_history"]:
                if not isinstance(item, dict) or not item.get("path") or not item["path"].strip():
                    raise ValueError("ledger_unavailable")
                _hash(item.get("sha256", ""), "source history hash")
                _hash(item.get("source_sha256", ""), "source history source hash")
            for event_id, item in state["events"].items():
                if not event_id.strip() or not isinstance(item, dict) or set(item) != {"digest", "payload"}:
                    raise ValueError("ledger_unavailable")
                if not isinstance(item["payload"],dict):
                    raise ValueError("ledger_unavailable")
                _hash(item["digest"], "event digest")
                digest = hashlib.sha256(json.dumps(item["payload"], sort_keys=True).encode()).hexdigest()
                if digest != item["digest"] or item["payload"].get("reservation_id") not in state["reservations"]:
                    raise ValueError("ledger_unavailable")
            for reservation_id, item in state["reservations"].items():
                if not isinstance(item, dict) or item.get("reservation_id") != reservation_id:
                    raise ValueError("ledger_unavailable")
                evidence = ReservationEvidence.model_validate(item.get("evidence"))
                if evidence.reservation_id.value != reservation_id:
                    raise ValueError("ledger_unavailable")
                _decimal(item.get("reserved_cost_usd"), "reserved cost")
                _decimal(item.get("incurred_usd", "0"), "incurred cost")
                _decimal(item.get("released_usd", "0"), "released funding")
                if "financial" in item:
                    validate_stored_commitment(item, scope_id=self.scope_id)
                cancellation = item.get("financial_cancellation")
                if cancellation is not None:
                    event = state["events"].get(cancellation.get("event_id"))
                    payload = event.get("payload", {}) if isinstance(event, Mapping) else {}
                    if (payload.get("event_type") != "cancelled_unused"
                            or payload.get("proof_sha256") != cancellation.get("proof_sha256")
                            or payload.get("reservation_snapshot_sha256") != cancellation.get("reservation_snapshot_sha256")
                            or payload.get("restored_funding_by_bucket") != cancellation.get("restored_funding_by_bucket")):
                        raise ValueError("ledger_unavailable")
                if item.get("execution_scope") == "paid_request":
                    transfers = item.get("result_transfer")
                    if not isinstance(transfers, dict) or set(transfers) != set(item.get("plan", {}).get("providers", [])):
                        raise ValueError("ledger_unavailable")
                    for provider, transfer in transfers.items():
                        cap, overhead = transfer_terms(item["plan"]["cost_envelopes"][provider])
                        if (not isinstance(transfer, dict) or set(transfer) != {"payload_limit_bytes", "protocol_overhead_allowance_bytes", "debited_bytes", "attempts"}
                                or transfer["payload_limit_bytes"] != cap or transfer["protocol_overhead_allowance_bytes"] != overhead
                                or type(transfer["debited_bytes"]) is not int or not 0 <= transfer["debited_bytes"] <= cap
                                or not isinstance(transfer["attempts"], dict)):
                            raise ValueError("ledger_unavailable")
                        charges = 0
                        for attempt_id, charge in transfer["attempts"].items():
                            if (not isinstance(attempt_id, str) or not attempt_id.strip()
                                    or type(charge) is not int or charge < 0):
                                raise ValueError("ledger_unavailable")
                            charges += charge
                        if charges != transfer["debited_bytes"]:
                            raise ValueError("ledger_unavailable")
                _duration(item.get("cap_start_monotonic"), "monotonic activation")
                _duration(item.get("allowance"), "workflow allowance")
                _hash(item.get("plan", {}).get("fingerprint", ""), "plan fingerprint")
                providers = item.get("plan", {}).get("providers", [])
                if not providers or len(set(providers)) != len(providers):
                    raise ValueError("ledger_unavailable")
                ProviderSet = {Provider(provider).value for provider in providers}
                if set(item.get("child_identities", {})) != ProviderSet or set(item.get("plan", {}).get("namespaces", {})) != ProviderSet:
                    raise ValueError("ledger_unavailable")
                if len(set(item.get("creation_claims", []))) != len(item.get("creation_claims", [])) or not set(item.get("creation_claims", [])) <= ProviderSet:
                    raise ValueError("ledger_unavailable")
                if item.get("execution_scope") == "paid_request":
                    proof = item.get("creation_quote_checked_at", {})
                    if not isinstance(proof, dict) or set(proof) != set(item.get("creation_claims", [])):
                        raise ValueError("ledger_unavailable")
                    for checked_at in proof.values():
                        if (not isinstance(checked_at, str)
                                or not evidence.cap_started_at.value <= _utc(datetime.fromisoformat(checked_at)) <= evidence.expires_at.value):
                            raise ValueError("ledger_unavailable")
            for key, claim in state["claims"].items():
                if not key.strip() or not isinstance(claim, dict) or set(claim) != {"fingerprint", "evidence"}:
                    raise ValueError("ledger_unavailable")
                _hash(claim["fingerprint"], "claim fingerprint")
                claim_evidence=ReservationEvidence.model_validate(claim["evidence"])
                if claim_evidence.reservation_id.value not in state["reservations"]:
                    raise ValueError("ledger_unavailable")
            if "campaign_claims" in state:
                for key, claim in state["campaign_claims"].items():
                    if not key.strip() or not isinstance(claim, dict) or set(claim) != {"fingerprint", "evidence"}:
                        raise ValueError("ledger_unavailable")
                    _hash(claim["fingerprint"], "campaign claim fingerprint")
                    claim_evidence=ReservationEvidence.model_validate(claim["evidence"])
                    if claim_evidence.reservation_id.value not in state["reservations"]:
                        raise ValueError("ledger_unavailable")
            if "replacement_counts" in state:
                for provider, count in state["replacement_counts"].items():
                    if provider not in {p.value for p in Provider} or isinstance(count,bool) or not isinstance(count,int) or count < 0:
                        raise ValueError("ledger_unavailable")
            if "budget_blocked" in state and (not isinstance(state["budget_blocked"],list)
                or any(item not in state["reservations"] for item in state["budget_blocked"])):
                raise ValueError("ledger_unavailable")
        except (ValueError, TypeError):
            raise ValueError("ledger_unavailable")
        return state

    def _write(self, state: dict[str, Any]) -> None:
        state["revision"] += 1
        fd, name = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(state, sort_keys=True, separators=(",", ":")))
                stream.flush(); os.fsync(stream.fileno())
            os.replace(name, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY)
            try: os.fsync(directory)
            finally: os.close(directory)
        finally:
            if os.path.exists(name): os.unlink(name)

    def initialize(self, inputs: CostInputs) -> Mapping[str, Any]:
        inputs = _validated_cost_inputs(inputs)
        fd = self._lock(initialize=True)
        try:
            os.write(fd, json.dumps({"schema_version": 1, "scope_id": self.scope_id}, sort_keys=True).encode())
            os.fsync(fd)
            state = self._read(initializing=True)
            funding = inputs.payload.get("funding", {})
            state["funding_remaining"] = {k: str(_decimal(v, k)) for k, v in funding.items() if k in {"primary", "replacements", "tax", "uncertainty", "optional"}}
            state["active_cost_source"] = {"path": inputs.source_path, "sha256": inputs.payload_sha256, "source_sha256": inputs.source_sha256}
            state["source_history"].append({"path": inputs.source_path, "sha256": inputs.payload_sha256, "source_sha256": inputs.source_sha256})
            self._write(state)
            return state
        finally:
            _release_ledger_lock(fd)

    def inspect(self) -> Mapping[str, Any]:
        fd = self._lock()
        try: return self._read()
        finally: _release_ledger_lock(fd)

    def apply_partial_liability_revaluation(self, *, reservation_id: str,
            approval_reference: Mapping[str, Any], expected_ledger_sha256: str) -> Mapping[str, Any]:
        """Apply one explicitly approved residual to a cleanup-closed, no-VM row.

        This records a conservative unresolved-bill liability. It is not invoice
        settlement, cancellation, or an automatic release. The approval source
        must bind the exact pre-transaction ledger bytes and row identity.
        """
        expected_ledger_sha256 = _hash(expected_ledger_sha256, "expected ledger sha256")
        fd = self._lock()
        try:
            state = self._read()
            rec = state["reservations"].get(reservation_id)
            if rec is None:
                raise ValueError("reservation is absent")
            try:
                approval = Source.model_validate(approval_reference).json()
            except Exception:
                raise ValueError("partial revaluation approval source is invalid") from None
            idem = approval.get("idempotency_key")
            event_id = "partial-liability-revaluation:" + reservation_id + ":" + hashlib.sha256(
                str(idem).encode()).hexdigest()[:16]
            existing = state["events"].get(event_id)
            if existing is not None:
                payload = existing.get("payload", {})
                if (payload.get("event_type") == "partial_liability_revalued"
                        and payload.get("approval_source") == dict(approval_reference)):
                    return payload
                raise ValueError("partial revaluation idempotency conflict")
            actual_sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
            if actual_sha != expected_ledger_sha256:
                raise ValueError("ledger snapshot changed; refresh approval against current ledger")
            providers = set(rec.get("plan", {}).get("providers", ()))
            billing = rec.get("provider_billing", {})
            if (providers != {"aws", "azure", "gcp"}
                    or rec.get("financial_terminal_state") or rec.get("financial_cancellation")
                    or rec.get("partial_liability_revaluation")
                    or rec.get("cleanup_open") is not False or rec.get("lifecycle_terminal") is not True
                    or rec.get("provider_cleanup") != {provider: True for provider in providers}
                    or reservation_id in state.get("cleanup_open", ())
                    or reservation_id in state.get("cleanup_blocked", ())
                    or reservation_id in state.get("budget_blocked", ())
                    or rec.get("creation_claims") or rec.get("expiry_fingerprint")
                    or rec.get("expiry_registered")
                    or set(billing) != providers or any(row.get("final") for row in billing.values())):
                raise ValueError("partial revaluation requires closed cleanup, no creation/expiry, and unresolved billing")
            if not isinstance(rec.get("financial"), Mapping):
                raise ValueError("partial revaluation requires a stored financial commitment")
            validated = validate_partial_revaluation_sources(rec, scope_id=self.scope_id,
                approval_reference=approval_reference, expected_ledger_sha256=expected_ledger_sha256)
            approved_now = self.utc_now()
            if (approved_now.tzinfo is None or approved_now.utcoffset() is None
                    or approved_now.astimezone(timezone.utc) < validated["valid_from_utc"]
                    or approved_now.astimezone(timezone.utc) > validated["valid_until_utc"]):
                raise ValueError("partial revaluation approval is outside its validity window")
            removed = validated["removed_by_bucket"]
            if not removed or sum(removed.values(), Decimal(0)) <= 0:
                raise ValueError("partial revaluation has no positive funded reduction")
            for bucket, value in removed.items():
                allocated = _decimal(rec.get("funding_moves", {}).get(bucket, "0"))
                prior = _decimal(rec.get("released_by_bucket", {}).get(bucket, "0"))
                if value > allocated - prior:
                    raise ValueError("partial revaluation exceeds available bucket allocation")
                if bucket not in state["funding_remaining"]:
                    raise ValueError("partial revaluation funding bucket is absent")
            total = sum(removed.values(), Decimal(0))
            if validated["funding_disposition"] == "return_to_remaining":
                for bucket, value in removed.items():
                    state["funding_remaining"][bucket] = str(_decimal(
                        state["funding_remaining"][bucket]) + value)
            released_by_bucket = {bucket: str(value) for bucket, value in
                rec.get("released_by_bucket", {}).items()}
            for bucket, value in removed.items():
                released_by_bucket[bucket] = str(_decimal(released_by_bucket.get(bucket, "0")) + value)
            rec["released_by_bucket"] = released_by_bucket
            rec["released_usd"] = str(_decimal(rec.get("released_usd", "0")) + total)
            payload = {
                "event_type": "partial_liability_revalued",
                "reservation_id": reservation_id,
                "expected_ledger_sha256": expected_ledger_sha256,
                "reservation_identity_sha256": partial_revaluation_identity_sha256(rec),
                "approval_source": validated["approval_source"],
                "evidence_source": validated["evidence_source"],
                "removed_by_bucket": {key: str(value) for key, value in sorted(removed.items())},
                "residual_providers_eur": {key: str(value) for key, value in sorted(
                    validated["residual_providers_eur"].items())},
                "residual_reserved_cost_usd": str(validated["residual_reserved_cost_usd"]),
                "residual_gross_eur": str(validated["residual_gross_eur"]),
                "funding_disposition": validated["funding_disposition"],
                "prior_released_usd": format(validated["prior_released_usd"].normalize(), "f"),
                "prior_released_by_bucket": {key: format(value.normalize(), "f") for key, value in sorted(
                    validated["prior_released_by_bucket"].items())},
                "incurred_usd_at_application": str(validated["incurred_usd_at_application"]),
                "preexisting_event_ids": sorted(event_id for event_id, event in state["events"].items()
                    if event.get("payload", {}).get("reservation_id") == reservation_id),
                "net_funding_remaining_delta_usd": str(total if validated["funding_disposition"]
                    == "return_to_remaining" else Decimal(0)),
            }
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
            state["events"][event_id] = {"digest": digest, "payload": payload}
            rec["partial_liability_revaluation"] = {"event_id": event_id, "payload": payload}
            self._write(state)
            return payload
        finally:
            _release_ledger_lock(fd)

    def apply_partial_liability_revaluations(self, *, approval_reference: Mapping[str, Any],
            expected_ledger_sha256: str) -> Mapping[str, Mapping[str, Any]]:
        """Atomically apply one independently pinned decision across its rows.

        Every row is checked against the same pre-transaction ledger hash and
        its own immutable identity. Either all residuals and bucket movements
        are written together or none are. This avoids fabricating a chain of
        approvals for intermediate ledger revisions.
        """
        expected_ledger_sha256 = _hash(expected_ledger_sha256, "expected ledger sha256")
        fd = self._lock()
        try:
            state = self._read()
            try:
                source = Source.model_validate(approval_reference)
                document = source.json()
            except Exception:
                raise ValueError("partial revaluation batch authority source is invalid") from None
            entries = document.get("entries")
            if (document.get("kind") != "explicit-human-partial-liability-revaluation-batch"
                    or document.get("scope_id") != self.scope_id or not isinstance(entries, Mapping)
                    or not entries or any(not isinstance(rid, str) for rid in entries)):
                raise ValueError("partial revaluation requires a nonempty exact batch authority")
            if document.get("expected_ledger_sha256") != expected_ledger_sha256:
                raise ValueError("batch authority does not bind the expected ledger snapshot")
            event_ids = {rid: "partial-liability-revaluation:" + rid + ":" + hashlib.sha256(
                (str(document.get("idempotency_key", "")) + ":" + rid).encode()).hexdigest()[:16]
                for rid in entries}
            existing = {rid: state["events"].get(event_id) for rid, event_id in event_ids.items()}
            if all(existing.values()):
                result = {}
                for rid, event in existing.items():
                    payload = event.get("payload", {})
                    if (payload.get("event_type") != "partial_liability_revalued"
                            or payload.get("approval_source") != dict(approval_reference)):
                        raise ValueError("partial revaluation batch idempotency conflict")
                    result[rid] = payload
                return result
            if any(existing.values()):
                raise ValueError("partial revaluation batch is incomplete; operator reconciliation required")
            actual_sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
            if actual_sha != expected_ledger_sha256:
                raise ValueError("ledger snapshot changed; refresh the single batch decision")
            validated_rows = {}
            for rid in entries:
                rec = state["reservations"].get(rid)
                if rec is None:
                    raise ValueError("batch row is absent from the pinned ledger")
                providers = set(rec.get("plan", {}).get("providers", ()))
                billing = rec.get("provider_billing", {})
                if (providers != {"aws", "azure", "gcp"}
                        or rec.get("financial_terminal_state") or rec.get("financial_cancellation")
                        or rec.get("partial_liability_revaluation")
                        or rec.get("cleanup_open") is not False or rec.get("lifecycle_terminal") is not True
                        or rec.get("provider_cleanup") != {provider: True for provider in providers}
                        or rid in state.get("cleanup_open", ()) or rid in state.get("cleanup_blocked", ())
                        or rid in state.get("budget_blocked", ()) or rec.get("creation_claims")
                        or rec.get("expiry_fingerprint") or rec.get("expiry_registered")
                        or set(billing) != providers or any(row.get("final") for row in billing.values())
                        or not isinstance(rec.get("financial"), Mapping)):
                    raise ValueError("batch rows require closed cleanup, no creation/expiry, and unresolved billing")
                validated = validate_partial_revaluation_sources(rec, scope_id=self.scope_id,
                    approval_reference=approval_reference,
                    expected_ledger_sha256=expected_ledger_sha256, allow_batch=True)
                now = self.utc_now()
                if (now.tzinfo is None or now.utcoffset() is None
                        or now.astimezone(timezone.utc) < validated["valid_from_utc"]
                        or now.astimezone(timezone.utc) > validated["valid_until_utc"]):
                    raise ValueError("partial revaluation batch decision is outside its validity window")
                for bucket, value in validated["removed_by_bucket"].items():
                    allocated = _decimal(rec.get("funding_moves", {}).get(bucket, "0"))
                    prior = _decimal(rec.get("released_by_bucket", {}).get(bucket, "0"))
                    if value > allocated - prior or bucket not in state["funding_remaining"]:
                        raise ValueError("batch partial revaluation exceeds funded bucket allocation")
                validated_rows[rid] = (rec, validated)

            if (validated_rows and next(iter(validated_rows.values()))[1][
                    "direct_human_authority_source"] is not None
                    and len({row[1]["funding_disposition"] for row in validated_rows.values()}) != 1):
                raise ValueError("direct-authority batch requires one shared funding disposition")

            result = {}
            for rid, (rec, validated) in validated_rows.items():
                removed = validated["removed_by_bucket"]
                total = sum(removed.values(), Decimal(0))
                if validated["funding_disposition"] == "return_to_remaining":
                    for bucket, value in removed.items():
                        state["funding_remaining"][bucket] = str(_decimal(
                            state["funding_remaining"][bucket]) + value)
                released_by_bucket = {bucket: str(value) for bucket, value in
                    rec.get("released_by_bucket", {}).items()}
                for bucket, value in removed.items():
                    released_by_bucket[bucket] = str(_decimal(released_by_bucket.get(bucket, "0")) + value)
                rec["released_by_bucket"] = released_by_bucket
                rec["released_usd"] = str(_decimal(rec.get("released_usd", "0")) + total)
                payload = {
                    "event_type": "partial_liability_revalued", "reservation_id": rid,
                    "expected_ledger_sha256": expected_ledger_sha256,
                    "reservation_identity_sha256": partial_revaluation_identity_sha256(rec),
                    "approval_source": validated["approval_source"],
                    "human_authority_source": validated["direct_human_authority_source"],
                    "evidence_source": validated["evidence_source"],
                    "removed_by_bucket": {key: str(value) for key, value in sorted(removed.items())},
                    "residual_providers_eur": {key: str(value) for key, value in sorted(
                        validated["residual_providers_eur"].items())},
                    "residual_reserved_cost_usd": str(validated["residual_reserved_cost_usd"]),
                    "residual_gross_eur": str(validated["residual_gross_eur"]),
                    "funding_disposition": validated["funding_disposition"],
                    "prior_released_usd": format(validated["prior_released_usd"].normalize(), "f"),
                    "prior_released_by_bucket": {key: format(value.normalize(), "f") for key, value in sorted(
                        validated["prior_released_by_bucket"].items())},
                    "incurred_usd_at_application": str(validated["incurred_usd_at_application"]),
                    "preexisting_event_ids": sorted(event_id for event_id, event in state["events"].items()
                        if event.get("payload", {}).get("reservation_id") == rid),
                    "net_funding_remaining_delta_usd": str(total if validated["funding_disposition"]
                        == "return_to_remaining" else Decimal(0)),
                    "batch_idempotency_key": str(document["idempotency_key"]),
                }
                event_id = event_ids[rid]
                digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
                state["events"][event_id] = {"digest": digest, "payload": payload}
                rec["partial_liability_revaluation"] = {"event_id": event_id, "payload": payload}
                result[rid] = payload
            self._write(state)
            return result
        finally:
            _release_ledger_lock(fd)

    def _acquire_campaign_locks(self, proof: UnlaunchedCancellationEvidence,
                                recovery: Mapping[str, Any], owner: Mapping[str, Any]) -> list[int]:
        spec = _cancellation_spec(proof.reservation_id)
        if spec is None:
            raise ValueError("reservation is outside the reviewed unlaunched cancellation scope")
        stage_id, entry_id = spec[0], spec[1]
        driver, journal = _cancellation_lock_paths(recovery, stage_id, entry_id)
        if str(driver) != proof.campaign_driver_lock_path or str(journal) != proof.campaign_lock_path:
            raise ValueError("campaign lock paths do not match original recovery journal locations")
        rows = owner.get("locks", {})
        if not isinstance(rows, Mapping):
            raise ValueError("controller owner artifact lacks both campaign lock identities")
        descriptors: list[int] = []
        deadline = time.monotonic() + self.lock_timeout_seconds
        try:
            # Match campaign.py lock order: state-root driver, then stage journal.
            for key, path in (("driver", driver), ("journal", journal)):
                lock = rows.get(key)
                if (not isinstance(lock, Mapping) or lock.get("path") != str(path)
                        or lock.get("held_exclusive") is not True or path.is_symlink()
                        or any(parent.is_symlink() for parent in path.parents) or not path.is_file()):
                    raise ValueError("original campaign lock is unavailable or owner proof mismatches")
                fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_dev != lock.get("device")
                        or info.st_ino != lock.get("inode")):
                    os.close(fd)
                    raise ValueError("original campaign lock identity changed")
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        descriptors.append(fd)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            os.close(fd)
                            raise TimeoutError("original campaign lock is owned by another process")
                        time.sleep(min(.01, max(0, deadline - time.monotonic())))
            return descriptors
        except BaseException:
            for fd in reversed(descriptors):
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            raise

    def preview_proven_unlaunched(self, proof: UnlaunchedCancellationEvidence) -> Mapping[str, Any]:
        """Read-only eligibility report; never changes the ledger."""
        return self._cancel_proven_unlaunched(proof, preview=True)

    def cancel_proven_unlaunched(self, proof: UnlaunchedCancellationEvidence | CALUnusedAllocationReplacement) -> Mapping[str, Any]:
        """Apply one reviewed source-bound terminal cancellation transaction."""
        if isinstance(proof, CALUnusedAllocationReplacement):
            return self._cancel_cal_unused_allocation(proof)
        return self._cancel_proven_unlaunched(proof, preview=False)

    def _cancel_cal_unused_allocation(self,
            proof: CALUnusedAllocationReplacement) -> Mapping[str, Any]:
        """Restore one fully proven-unused frozen CAL allocation for its exact next candidate."""
        source = Source(path=proof.source_path, sha256=proof.source_sha256)
        payload = source.json()
        kind = payload.get("kind") if isinstance(payload, Mapping) else None
        extension = kind == "cal-unused-zero-effects-extension-v1"
        expected_top = {"schema_version", "kind", "prior", "closure", "replacement"}
        if extension:
            expected_top |= {"authority_disposition_source", "consumer_admission_source"}
            pin = _CAL_ZERO_EFFECTS_DISPOSITION_PIN
            ref = payload.get("authority_disposition_source")
            pre_prior = payload.get("prior")
            if not isinstance(pre_prior, Mapping):
                pre_prior = {}
            if (pin is None or not isinstance(ref, Mapping)
                    or ref.get("path") != pin[0] or ref.get("sha256") != pin[1]):
                raise ValueError("CAL zero-effects extension disposition is not explicitly pinned")
            disposition_source, disposition = _cal_json_ref(ref, "root authority disposition")
            if (disposition_source.sha256 != pin[1]
                    or disposition.get("kind") != "cal-zero-effects-authority-disposition-v1"
                    or disposition.get("status") != "reviewed_zero_effects_continuation"
                    or disposition.get("paid_cal_retry_authorized") is not False
                    or disposition.get("new_funding_authorized") is not False
                    or disposition.get("reserve_release_authorized") is not False
                    or disposition.get("extra_measurement_authorized") is not False
                    or disposition.get("cap_reset_authorized") is not False
                    or disposition.get("reviewed_closed_proof_sha256") != _cal_replacement_digest({
                        key: payload.get(key) for key in ("prior", "closure")})
                    or disposition.get("authority_sources") != {
                        key: pre_prior.get(key) for key in (
                            "authority_source", "delegated_user_source", "paid_card")}):
                raise ValueError("CAL zero-effects extension disposition is invalid")
        if (set(payload) != expected_top
                or payload.get("schema_version") != 1
                or kind not in {"cal-unused-allocation-replacement-v1",
                    "cal-unused-zero-effects-extension-v1"}):
            raise ValueError("CAL replacement Source schema is unsupported")
        prior, closure, replacement = payload["prior"], payload["closure"], payload["replacement"]
        prior_keys = {"reservation_id", "authority_source", "delegated_user_source", "paid_card",
            "draft", "config", "runtime", "parent_manifest", "recovery", "terminal_journal",
            "lifecycle_result"}
        closure_keys = {"ledger_path", "scope_id", "controller_session_id", "expected_revision",
            "expected_ledger_sha256", "reconcile_events", "absence_receipts", "controller_quiescence",
            "campaign_driver_lock", "campaign_journal_lock", "external_calls", "creation_claims",
            "expiry_registration_count", "incurred_usd", "released_usd", "provider_billing",
            "restored_funding_by_bucket"}
        if extension:
            closure_keys |= {"creation_boundary_proof", "ancestry_reservation_ids"}
        replacement_keys = {"replaces_reservation_id", "candidate_binding_sha256", "draft",
            "config", "runtime", "parent_manifest", "cost_input",
            "stage_id", "entry_id", "workflow_profile", "cap_seconds", "run_ids", "namespaces",
            "funding_by_bucket"}
        if (not isinstance(prior, Mapping) or set(prior) != prior_keys
                or not isinstance(closure, Mapping) or set(closure) != closure_keys
                or not isinstance(replacement, Mapping) or set(replacement) != replacement_keys
                or not isinstance(prior.get("reservation_id"), str)
                or replacement.get("replaces_reservation_id") != prior.get("reservation_id")
                or replacement.get("entry_id") != "CAL-S1"
                or replacement.get("workflow_profile") != "all_cloud_calibration_v1"
                or replacement.get("cap_seconds") != 5100
                or set(replacement.get("run_ids", {})) != {"aws", "azure", "gcp"}
                or set(replacement.get("namespaces", {})) != {"aws", "azure", "gcp"}
                or set(closure.get("reconcile_events", {})) != {"aws", "azure", "gcp"}
                or set(closure.get("absence_receipts", {})) != {"aws", "azure", "gcp"}
                or set(closure.get("provider_billing", {})) != {"aws", "azure", "gcp"}
                or (type(closure.get("external_calls")) is not int
                    or (closure.get("external_calls") != 0 if not extension
                        else closure.get("external_calls") <= 0))
                or closure.get("creation_claims") != []
                or closure.get("expiry_registration_count") != 0
                or _decimal(closure.get("incurred_usd")) != 0
                or _decimal(closure.get("released_usd")) != 0
                or not isinstance(replacement.get("candidate_binding_sha256"), str)):
            raise ValueError("CAL replacement Source scope or terminal proof is malformed")
        for ref in (prior["authority_source"], prior["delegated_user_source"], prior["paid_card"],
                    prior["draft"], prior["config"], prior["runtime"], prior["parent_manifest"],
                    prior["recovery"], prior["terminal_journal"], prior["lifecycle_result"],
                    closure["controller_quiescence"]):
            _cal_source_ref(ref, "artifact")
        _hash(proof.source_sha256, "CAL replacement source sha256")
        _hash(closure.get("expected_ledger_sha256", ""), "closed ledger sha256")
        _hash(replacement["candidate_binding_sha256"], "candidate binding sha256")
        reservation_id = prior["reservation_id"]
        _validate_cal_replacement_authorities(prior)
        boundary = None
        source_manifest = None
        if extension:
            _, boundary = _cal_json_ref(closure["creation_boundary_proof"],
                "creation boundary proof")
            if (boundary.get("kind") != "cal-controller-only-creation-boundary-v1"
                    or boundary.get("external_calls") != closure.get("external_calls")
                    or boundary.get("command_inventory_complete") is not False
                    or boundary.get("initial_owned_resource_state")
                        != "absent_or_verified_fresh_create_scope"
                    or boundary.get("provider_state_basis") != {
                        "aws": "retained_request_state_sha256_none",
                        "gcp": "retained_request_state_sha256_none",
                        "azure": "verified_fresh_create_scope_before_review;request_bytes_unavailable"}
                    or not isinstance(boundary.get("retained_apply_requests"), Mapping)
                    or set(boundary["retained_apply_requests"]) != {"aws", "gcp"}
                    or not isinstance(boundary.get("azure_fresh_create_scope"), Mapping)
                    or boundary.get("accepted_reviews") != []
                    or boundary.get("apply_results") != []
                    or boundary.get("creation_claims") != []
                    or boundary.get("expiry_registrations") != []
                    or boundary.get("missing_azure_request_bytes") is not True
                    or not isinstance(boundary.get("retained_provider_artifacts"), Mapping)
                    or not isinstance(boundary.get("provider_primary_failures"), Mapping)
                    or set(boundary["provider_primary_failures"]) != {"aws", "azure", "gcp"}
                    or boundary.get("provider_creator_paths") != {
                        "aws": "accepted-review-before-apply;expiry-before-provision",
                        "azure": "accepted-review-before-apply;expiry-before-provision",
                        "gcp": "accepted-review-before-apply;expiry-before-provision"}
                    or not isinstance(boundary.get("source_controlflow"), Mapping)
                    or set(boundary["source_controlflow"]) != {"original_admission",
                        "aws", "azure", "gcp", "terraform_plan", "source_manifest"}):
                raise ValueError("CAL zero-effects creation boundary proof is incomplete")
            code_sources = boundary["source_controlflow"]
            _, source_manifest = _cal_json_ref(code_sources["source_manifest"],
                "original executed-source manifest")
            if (source_manifest.get("kind") != "cal-zero-effects-source-manifest-v1"
                    or not isinstance(source_manifest.get("repository_root"), str)
                    or not re.fullmatch(r"[0-9a-f]{40,64}", str(source_manifest.get("commit", "")))
                    or not isinstance(source_manifest.get("initialized_revisions"), list)
                    or set(source_manifest.get("source_files", {})) != {
                        "original_admission", "aws", "azure", "gcp", "terraform_plan"}):
                raise ValueError("CAL zero-effects original source manifest is malformed")
            consumer_admission, _ = _cal_source_ref(payload["consumer_admission_source"],
                "current consumer admission source")
            consumer_path = Path(__file__).resolve()
            if (consumer_admission.path != str(consumer_path)
                    or consumer_admission.sha256 != hashlib.sha256(consumer_path.read_bytes()).hexdigest()):
                raise ValueError("CAL zero-effects consumer admission source identity changed")
            for label, ref in source_manifest["source_files"].items():
                source, _ = _cal_source_ref(ref, f"original {label} source controlflow")
                if code_sources[label]["path"] != source.path or code_sources[label]["sha256"] != source.sha256:
                    raise ValueError("CAL zero-effects source manifest differs from original executed source")
            for provider, ref in boundary["retained_apply_requests"].items():
                _, request_evidence = _cal_json_ref(ref, f"retained {provider} original apply request")
                if request_evidence.get("state_sha256", "not-present") is not None:
                    raise ValueError(f"CAL zero-effects {provider} original request does not prove absent saved state")
            azure_scope_ref = boundary["azure_fresh_create_scope"].get("source")
            _, azure_scope_evidence = _cal_json_ref(azure_scope_ref,
                "Azure pre-review fresh-create scope evidence")
            if (azure_scope_evidence.get("kind") != "azure-preapply-fresh-create-scope-v1"
                    or azure_scope_evidence.get("provider") != "azure"
                    or azure_scope_evidence.get("scope_status") != "validated_create_only"
                    or azure_scope_evidence.get("validated_before_review") is not True
                    or azure_scope_evidence.get("request_bytes_available") is not False
                    or azure_scope_evidence.get("terraform_plan_source_sha256")
                        != source_manifest["source_files"]["terraform_plan"]["sha256"]):
                raise ValueError("CAL zero-effects Azure fresh-create scope proof is incomplete")
        # A completed exact replay must not depend on today's candidate draft
        # status or the age of the original quiescence observation. Check the
        # immutable event and its stored receipt under the ledger lock first.
        replay_fd = self._lock()
        try:
            replay_state = self._read()
            replay_event_id = f"cancel-unused:{reservation_id}"
            replay_event = replay_state.get("events", {}).get(replay_event_id)
            if replay_event is not None:
                replay_payload = replay_event.get("payload", {})
                replay_marker = replay_payload.get("cal_unused_replacement", {})
                replay_record = replay_state.get("reservations", {}).get(reservation_id)
                replay_receipt = (replay_record.get("financial_cancellation")
                    if isinstance(replay_record, Mapping) else None)
                if (replay_marker.get("source_sha256") == proof.source_sha256
                        and replay_marker.get("candidate_binding_sha256")
                            == replacement["candidate_binding_sha256"]
                        and isinstance(replay_receipt, Mapping)
                        and replay_receipt.get("source_sha256") == proof.source_sha256
                        and replay_receipt.get("candidate_binding_sha256")
                            == replacement["candidate_binding_sha256"]
                        and replay_receipt.get("event_id") == replay_event_id):
                    return dict(replay_receipt)
                raise ValueError("CAL unused-allocation replacement conflicts with prior cancellation")
        finally:
            _release_ledger_lock(replay_fd)
        # Historical Sources remain readable after expiry. The new card is validated
        # for current validity by the ordinary paid-plan admission path.
        artifact_values = {}
        for label in ("draft", "config", "runtime", "parent_manifest", "recovery", "terminal_journal",
                      "lifecycle_result"):
            ref, raw = _cal_source_ref(prior[label], f"original {label}")
            artifact_values[label] = (ref, raw)
        draft = json.loads(artifact_values["draft"][1].decode("utf-8"))
        terminal = json.loads(artifact_values["terminal_journal"][1].decode("utf-8"))
        recovery = json.loads(artifact_values["recovery"][1].decode("utf-8"))
        runtime = json.loads(artifact_values["runtime"][1].decode("utf-8"))
        owner_source, owner = _cal_json_ref(closure["controller_quiescence"], "controller quiescence")
        if not isinstance(draft, Mapping) or not isinstance(terminal, Mapping) or not isinstance(recovery, Mapping):
            raise ValueError("CAL replacement original source artifacts are malformed")
        stage_id = None
        record = None
        # The serialized ledger must still be the exact closed baseline named by the Source.
        lock_fds = []
        ledger_fd = None
        try:
            stage_entries = []
            for stage in draft.get("stages", []):
                for entry in stage.get("entries", []):
                    if entry.get("entry_id") == "CAL-S1":
                        stage_entries.append((stage, entry))
            if len(stage_entries) != 1 or stage_entries[0][0].get("stage") != "calibration":
                raise ValueError("CAL replacement original draft is not the unique frozen CAL-S1 stage")
            original_stage, original_entry = stage_entries[0]
            stage_id = original_stage.get("stage_id")
            terminal_entry = (terminal.get("entries", {}).get("CAL-S1")
                if isinstance(terminal.get("entries"), Mapping) else None)
            terminal_result = terminal_entry.get("result") if isinstance(terminal_entry, Mapping) else None
            expected_cleanup_open = False if extension else True
            if (not isinstance(stage_id, str) or not isinstance(terminal_entry, Mapping)
                    or terminal_entry.get("state") != "failed"
                    or not isinstance(terminal_result, Mapping)
                    or terminal_result.get("cleanup_open") is not expected_cleanup_open
                    or (not extension and (not isinstance(recovery.get("initialization_failure"), str)
                        or not recovery["initialization_failure"].strip()))
                    or (extension and (recovery.get("initialization_failure") is not None
                        or any(row.get("creation_may_have_started") is not False
                            or row.get("expiry_registered") is not False
                            or row.get("cleanup_open") is not False
                            for row in recovery.get("providers", []))))):
                raise ValueError("CAL replacement terminal journal is not the original failed CAL-S1")
            for label, path_key in (("config", "config_path"), ("runtime", "runtime_config_path")):
                ref = artifact_values[label][0]
                if Path(original_entry.get(path_key, "")).absolute() != Path(ref.path).absolute():
                    raise ValueError(f"CAL replacement original {label} path differs from the frozen draft")
            entry_hashes = {"config": original_entry.get("config_sha256"),
                "runtime": original_entry.get("runtime_config_sha256")}
            for label, expected in entry_hashes.items():
                if artifact_values[label][0].sha256 != expected:
                    raise ValueError(f"CAL replacement original {label} hash differs from the frozen draft")
            azure_ref = original_stage.get("azure_auxiliary_cleanup_scope")
            if not isinstance(azure_ref, Mapping):
                raise ValueError("CAL replacement draft omits the immutable Azure cohort parent snapshot")
            # Prepared-stage records carry an auxiliary card path alongside
            # the actual source identity. Bind the exact path/hash pair here.
            azure_source, azure_scope = _cal_json_ref({
                "path": azure_ref.get("path"), "sha256": azure_ref.get("sha256")},
                "Azure cohort scope")
            azure_member = next((item for item in azure_scope.get("members", [])
                if item.get("entry_id") == "CAL-S1"), None)
            original_parent_source = artifact_values["parent_manifest"][0]
            original_parent = json.loads(artifact_values["parent_manifest"][1].decode("utf-8"))
            if (azure_member is None
                    or azure_member.get("parent_manifest_path") != original_parent_source.path
                    or azure_member.get("parent_manifest_sha256") != original_parent_source.sha256
                    or azure_member.get("runtime_path") != artifact_values["runtime"][0].path
                    or azure_member.get("runtime_sha256") != artifact_values["runtime"][0].sha256
                    or azure_member.get("config_path") != artifact_values["config"][0].path
                    or azure_member.get("config_sha256") != artifact_values["config"][0].sha256
                    or original_parent.get("campaign_id") != recovery.get("attempt_id")
                    or {ref.get("run_id") for ref in original_parent.get("child_runs", [])}
                        != set(original_entry.get("run_ids", {}).values())):
                raise ValueError("CAL replacement parent/runtime/config differs from immutable cohort member")
            original_result = json.loads(artifact_values["lifecycle_result"][1].decode("utf-8"))
            original_result_reservation = (original_result.get("reservation_id")
                or original_result.get("reservation_evidence", {}).get("reservation_id", {}).get("value"))
            original_result_campaign = original_result.get("campaign_id")
            original_result_runs = original_result.get("run_ids")
            if (not isinstance(original_result, Mapping)
                    or (original_result.get("external_calls") != 0 if not extension
                        else original_result.get("external_calls") != closure.get("external_calls"))
                    or original_result_campaign != recovery.get("attempt_id")
                    or original_result_reservation != reservation_id
                    or original_result_runs != original_entry.get("run_ids")):
                raise ValueError("CAL replacement original lifecycle result does not prove its exact call count and identity")
            if extension:
                failure_text = json.dumps(terminal_result, sort_keys=True).lower()
                failures = boundary.get("provider_primary_failures", {})
                if (not all(isinstance(value, str) and all(phrase in value.lower() for phrase in
                        ("protect failed", "registered expiry evidence", "deadline expired",
                         "operator inspection", "before saved-plan apply")) and value.lower() in failure_text
                        for value in failures.values())
                        or boundary.get("terminal_primary_failure") != terminal_result.get("primary_failure")
                        or boundary.get("external_calls") != original_result.get("external_calls")):
                    raise ValueError("CAL zero-effects proof lacks the genuine pre-apply terminal failure")
            owner_scan = owner.get("proc_scan", {})
            baseline_state = self.inspect()
            baseline_record = baseline_state.get("reservations", {}).get(reservation_id)
            baseline_evidence = (baseline_record.get("evidence", {})
                if isinstance(baseline_record, Mapping) else {})
            baseline_cap_start = (baseline_record.get("cap_start_monotonic")
                if isinstance(baseline_record, Mapping) else None)
            baseline_cap_utc = (baseline_evidence.get("cap_started_at", {}).get("value")
                if isinstance(baseline_evidence, Mapping)
                and isinstance(baseline_evidence.get("cap_started_at"), Mapping) else None)
            owner_disappearances = owner_scan.get("disappeared_processes", [])
            owner_disappearance_ids = [row.get("pid") for row in owner_disappearances
                if isinstance(row, Mapping)] if isinstance(owner_disappearances, list) else []
            owner_disappearances_valid = (isinstance(owner_disappearances, list)
                and len(owner_disappearance_ids) == len(owner_disappearances)
                and len(owner_disappearance_ids) == len(set(owner_disappearance_ids))
                and all(set(row) == {"pid", "kind", "failed_observation", "proc_entry_recheck"}
                    and isinstance(row.get("pid"), int) and row["pid"] > 0
                    and row.get("kind") == "proc_entry_disappeared_during_scan"
                    and row.get("failed_observation") == "FileNotFoundError"
                    and row.get("proc_entry_recheck") == "absent"
                    for row in owner_disappearances))
            if (owner.get("attempt_id") != recovery.get("attempt_id")
                    or owner.get("controller_session_id") != recovery.get("controller_session_id")
                    or owner.get("state") != "terminal" or owner.get("active_processes") != []
                    or owner_scan.get("proc_root") != "/proc"
                    or owner_scan.get("complete") is not True
                    or owner_scan.get("attempt_id") != recovery.get("attempt_id")
                    or not isinstance(baseline_cap_start, (int, float))
                    or not isinstance(baseline_cap_utc, str)
                    or not owner_disappearances_valid
                    or any(row.get("attempt_scope_match") for row in owner_scan.get("processes", []))
                    or any(row.get("cwd") is None and not _valid_cal_pinned_host_proc_row(
                        row, owner_scan, float(baseline_cap_start), baseline_cap_utc)
                        for row in owner_scan.get("processes", []))):
                raise ValueError("CAL replacement lacks fresh terminal controller quiescence")
            candidate_sources = {}
            for label in ("draft", "config", "runtime", "parent_manifest", "cost_input"):
                candidate_sources[label] = _cal_source_ref(replacement[label],
                    f"replacement {label}")
            from .campaign_draft import load_and_verify_draft
            replacement_draft_path = Path(candidate_sources["draft"][0].path)
            replacement_draft = load_and_verify_draft(replacement_draft_path)
            replacement_stages = [row for row in replacement_draft.get("stages", [])
                if row.get("stage_id") == replacement.get("stage_id") and row.get("stage") == "calibration"]
            if len(replacement_stages) != 1 or replacement_stages[0].get("status") not in {
                    "DRAFT_UNAPPROVED", "DRAFT_READY", "READY_FOR_ADMISSION"}:
                raise ValueError("CAL replacement candidate draft is missing or already activated")
            candidate_entries = [row for row in replacement_stages[0].get("entries", [])
                if row.get("entry_id") == "CAL-S1"]
            if len(candidate_entries) != 1:
                raise ValueError("CAL replacement candidate draft must contain exactly one CAL-S1")
            candidate_entry = candidate_entries[0]
            candidate_path_hashes = {
                "config": ("config_path", "config_sha256"),
                "runtime": ("runtime_config_path", "runtime_config_sha256"),
                "cost_input": ("cost_inputs_path", None)}
            for label, (path_key, hash_key) in candidate_path_hashes.items():
                source_ref = candidate_sources[label][0]
                if (Path(candidate_entry.get(path_key, "")).absolute() != Path(source_ref.path).absolute()
                        or (hash_key is not None and candidate_entry.get(hash_key) != source_ref.sha256)):
                    raise ValueError(f"CAL replacement candidate {label} differs from its frozen draft")
            candidate_artifact_hash = replacement_draft.get("artifacts", {}).get(
                str(Path(candidate_sources["cost_input"][0].path).absolute()))
            if candidate_artifact_hash != candidate_sources["cost_input"][0].sha256:
                raise ValueError("CAL replacement candidate cost Source differs from frozen draft")
            # Rebuild the exact typed candidate binding from its normal
            # generated artifacts. This keeps a caller from restoring funds
            # against a guessed digest or a different successor card/runtime.
            from .config import resolve_campaign
            from .lifecycle_runtime import (build_admission_request,
                load_initialized_campaign, load_runtime_config)
            candidate_runtime_path = Path(candidate_sources["runtime"][0].path)
            candidate_runtime = load_runtime_config(candidate_runtime_path,
                allow_missing_approval_evidence=True)
            candidate_parent, candidate_children = load_initialized_campaign(
                Path(candidate_sources["parent_manifest"][0].path),
                repository_root=Path(candidate_entry.get("repository_root")
                    or replacement_stages[0].get("repository_root") or Path(__file__).resolve().parents[2]),
                config_path=Path(candidate_sources["config"][0].path),
                schedule_path=(Path(candidate_entry["schedule_path"])
                    if candidate_entry.get("schedule_path") else None))
            candidate_schedule = None
            if candidate_entry.get("schedule_path"):
                from .scheduling import load_schedule
                base_campaign, _ = resolve_campaign(Path(candidate_sources["config"][0].path),
                    Path(candidate_entry.get("repository_root")
                        or replacement_stages[0].get("repository_root") or Path(__file__).resolve().parents[2]))
                candidate_schedule = load_schedule(Path(candidate_entry["schedule_path"]),
                    config_paths={base_campaign.config_id: Path(candidate_sources["config"][0].path)},
                    repository_root=Path(candidate_entry.get("repository_root")
                        or replacement_stages[0].get("repository_root") or Path(__file__).resolve().parents[2]))[0]
            candidate_campaign, _ = resolve_campaign(
                Path(candidate_sources["config"][0].path),
                Path(candidate_entry.get("repository_root")
                    or replacement_stages[0].get("repository_root") or Path(__file__).resolve().parents[2]),
                schedule_entry=candidate_schedule)
            candidate_costs = load_cost_inputs(Path(candidate_sources["cost_input"][0].path))
            candidate_request, candidate_plan = build_admission_request(
                campaign=candidate_campaign, parent=candidate_parent,
                children=candidate_children, costs=candidate_costs,
                runtime=candidate_runtime,
                controller_session_id=replacement_stages[0].get("controller_session_id"))
            from .financial_controls import financial_binding as _financial_binding
            candidate_financial_binding = _financial_binding(candidate_plan, candidate_request)
            if _cal_replacement_digest(candidate_financial_binding) != replacement["candidate_binding_sha256"]:
                raise ValueError("CAL replacement candidate binding differs from generated typed Sources")
            candidate_azure_ref = replacement_stages[0].get("azure_auxiliary_cleanup_scope")
            if not isinstance(candidate_azure_ref, Mapping):
                raise ValueError("CAL replacement candidate omits its frozen Azure parent scope")
            _candidate_azure_source, candidate_azure = _cal_json_ref({
                "path": candidate_azure_ref.get("path"), "sha256": candidate_azure_ref.get("sha256")},
                "replacement Azure cohort scope")
            candidate_member = next((item for item in candidate_azure.get("members", [])
                if item.get("entry_id") == "CAL-S1"), None)
            if (candidate_member is None
                    or candidate_member.get("parent_manifest_path") != candidate_sources["parent_manifest"][0].path
                    or candidate_member.get("parent_manifest_sha256") != candidate_sources["parent_manifest"][0].sha256
                    or candidate_member.get("config_path") != candidate_sources["config"][0].path
                    or candidate_member.get("runtime_path") != candidate_sources["runtime"][0].path
                    or candidate_member.get("config_sha256") != candidate_sources["config"][0].sha256
                    or candidate_member.get("runtime_sha256") != candidate_sources["runtime"][0].sha256
                    or candidate_entry.get("run_ids") != replacement.get("run_ids")):
                raise ValueError("CAL replacement candidate differs from its immutable Azure parent member")
            if (runtime.get("ledger", {}).get("scope_id") != closure.get("scope_id")
                    or Path(runtime.get("ledger", {}).get("path", "")).absolute()
                        != Path(closure.get("ledger_path", "")).absolute()):
                raise ValueError("CAL replacement ledger lineage differs from the original runtime")
            if (recovery.get("reservation_id") != reservation_id
                    or recovery.get("controller_session_id") != closure.get("controller_session_id")
                    or len(recovery.get("providers", [])) != 3
                    or {row.get("provider") for row in recovery["providers"]} != {"aws", "azure", "gcp"}
                    or any(row.get("expiry_registered") is not False
                        or row.get("creation_may_have_started") is not False for row in recovery["providers"])):
                raise ValueError("CAL replacement recovery does not prove zero claims and expiry registration")
            retained_artifacts = []
            for row in recovery["providers"]:
                for reference_key in ("journal_reference", "cleanup_settings_reference"):
                    reference = row.get(reference_key)
                    if not reference:
                        continue
                    reference_path = Path(reference)
                    if reference_path.exists() or reference_path.is_symlink():
                        if not extension:
                            raise ValueError("CAL replacement original failure created provider/cleanup files")
                        expected_hash = boundary["retained_provider_artifacts"].get(str(reference_path))
                        if (reference_path.is_symlink() or not reference_path.is_file()
                                or not isinstance(expected_hash, str)
                                or hashlib.sha256(reference_path.read_bytes()).hexdigest() != expected_hash):
                            raise ValueError("CAL zero-effects retained provider artifact changed or is unbound")
                        retained_artifacts.append({"kind": f"{row['provider']}_{reference_key}",
                            "path": str(reference_path), "sha256": expected_hash})
                    elif (extension and not (row.get("provider") == "azure"
                            and boundary.get("unavailable_azure_artifact_paths", {}).get(
                                str(reference_path)) == "removed_by_normal_cleanup")):
                        raise ValueError("CAL zero-effects provider recovery artifact is missing")
            if (extension and set(boundary["retained_provider_artifacts"])
                    != {item["path"] for item in retained_artifacts}):
                raise ValueError("CAL zero-effects retained provider inventory differs from recovery")
            lock_paths = _cancellation_lock_paths(recovery, stage_id, "CAL-S1",
                require_pinned_scope=False)
            locks = owner.get("locks", {})
            supplied_locks = (closure["campaign_driver_lock"], closure["campaign_journal_lock"])
            if not isinstance(locks, Mapping):
                raise ValueError("CAL replacement controller quiescence lacks lock identities")
            for key, path, supplied in zip(("driver", "journal"), lock_paths, supplied_locks):
                observed = locks.get(key, {})
                if (not isinstance(supplied, Mapping) or set(supplied) != {"path", "device", "inode"}
                        or supplied.get("path") != str(path)
                        or observed.get("path") != str(path) or observed.get("held_exclusive") is not True
                        or observed.get("device") != supplied.get("device")
                        or observed.get("inode") != supplied.get("inode")
                        or path.is_symlink() or not path.is_file()):
                    raise ValueError("CAL replacement campaign lock identity is not source-bound")
                fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
                info = os.fstat(fd)
                if info.st_dev != supplied["device"] or info.st_ino != supplied["inode"]:
                    os.close(fd)
                    raise ValueError("CAL replacement campaign lock changed")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_fds.append(fd)
            live_scan = _live_proc_quiescence(stage_id, recovery.get("attempt_id", ""), reservation_id,
                cal_cap_start_monotonic=float(baseline_cap_start),
                cal_cap_started_at=baseline_cap_utc)
            if not live_scan.get("complete"):
                raise ValueError("CAL replacement live controller quiescence is incomplete")
            ledger_path = Path(closure["ledger_path"])
            if ledger_path.resolve() != self.path.resolve() or closure.get("scope_id") != self.scope_id:
                # A byte-identical isolated qualification copy is allowed; runtime
                # lineage remains bound by the source while the exact current bytes are checked below.
                if closure.get("scope_id") != self.scope_id:
                    raise ValueError("CAL replacement ledger scope differs")
            ledger_fd = self._lock()
            state = self._read()
            current_sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
            event_id = f"cancel-unused:{reservation_id}"
            record = state.get("reservations", {}).get(reservation_id)
            prior_event = state["events"].get(event_id)
            if prior_event is not None:
                payload0 = prior_event.get("payload", {})
                if (payload0.get("cal_unused_replacement", {}).get("source_sha256") == proof.source_sha256
                        and payload0.get("cal_unused_replacement", {}).get("candidate_binding_sha256")
                            == replacement["candidate_binding_sha256"]):
                    if not isinstance(record, Mapping):
                        raise ValueError("CAL replacement replay reservation is missing")
                    return record.get("financial_cancellation", {})
                raise ValueError("CAL unused-allocation replacement conflicts with prior cancellation")
            if (state.get("revision") != closure.get("expected_revision")
                    or current_sha != closure.get("expected_ledger_sha256")):
                raise ValueError("CAL replacement closed ledger is stale")
            if (state.get("cleanup_open") or state.get("cleanup_blocked") or state.get("budget_blocked")):
                raise ValueError("CAL replacement requires a fully closed ledger")
            rows = state.get("reservations", {})
            record = rows.get(reservation_id)
            if not isinstance(record, dict):
                raise ValueError("CAL replacement original reservation is absent")
            if extension:
                original_financial_binding = record.get("financial", {}).get("binding", {}).get("runtime", {})
                source_tree = draft.get("repository_sources")
                original_source_files = (source_tree.get(source_manifest["repository_root"])
                    if isinstance(source_tree, Mapping) else None)
                if (source_manifest.get("commit") != original_financial_binding.get("implementation_revision")
                        or source_manifest.get("initialized_revisions")
                            != original_financial_binding.get("initialized_revisions")
                        or source_manifest.get("repository_sources_sha256")
                            != _cal_replacement_digest(source_tree)
                        or not isinstance(original_source_files, Mapping)):
                    raise ValueError("CAL zero-effects manifest differs from original runtime and draft provenance")
                for label, ref in source_manifest["source_files"].items():
                    source, _ = _cal_source_ref(ref, f"original {label} source controlflow")
                    try:
                        relative = str(Path(source.path).relative_to(source_manifest["repository_root"]))
                    except ValueError as exc:
                        raise ValueError("CAL zero-effects source lies outside the original repository") from exc
                    if original_source_files.get(relative) != source.sha256:
                        raise ValueError("CAL zero-effects source hash differs from original frozen draft")
            original_cost_path = Path(record.get("request", {}).get("source_path", ""))
            original_cost_sha = record.get("request", {}).get("source_sha256")
            candidate_cost_source = candidate_sources["cost_input"][0]
            if (not original_cost_path.is_absolute() or original_cost_path.is_symlink()
                    or not original_cost_path.is_file()
                    or hashlib.sha256(original_cost_path.read_bytes()).hexdigest() != original_cost_sha):
                raise ValueError("CAL replacement original cost Source bytes are unavailable or changed")
            original_costs = load_cost_inputs(original_cost_path)
            candidate_costs = load_cost_inputs(Path(candidate_cost_source.path))
            original_payload = copy.deepcopy(dict(original_costs.payload))
            candidate_payload = copy.deepcopy(dict(candidate_costs.payload))
            original_proposal = original_payload.get("calibration_financial_proposal")
            candidate_proposal = candidate_payload.get("calibration_financial_proposal")
            if (not isinstance(original_proposal, dict) or not isinstance(candidate_proposal, dict)
                    or original_proposal.get("stage_id") != stage_id
                    or candidate_proposal.get("stage_id") != replacement.get("stage_id")):
                raise ValueError("CAL replacement cost proposals do not bind their original and candidate stages")
            candidate_proposal["stage_id"] = original_proposal["stage_id"]
            if (original_costs.cost_input_id != candidate_costs.cost_input_id
                    or original_payload != candidate_payload):
                raise ValueError("CAL replacement changed normalized cost authority")
            cal_rows = [rid for rid, row in rows.items()
                if row.get("financial", {}).get("cal_approval") is not None]
            if not extension:
                if cal_rows != [reservation_id]:
                    raise ValueError("CAL replacement requires the sole historical CAL reservation")
            else:
                ancestry = closure.get("ancestry_reservation_ids")
                if (not isinstance(ancestry, list) or not ancestry
                        or len(set(ancestry)) != len(ancestry)
                        or reservation_id in ancestry
                        or set(cal_rows) != set(ancestry) | {reservation_id}):
                    raise ValueError("CAL zero-effects ancestry does not enumerate every CAL reservation")
                for index, ancestor_id in enumerate(ancestry):
                    ancestor = rows.get(ancestor_id)
                    successor_id = ancestry[index + 1] if index + 1 < len(ancestry) else reservation_id
                    ancestor_event = state.get("events", {}).get(f"cancel-unused:{ancestor_id}", {})
                    ancestor_marker = ancestor_event.get("payload", {}).get("cal_unused_replacement", {})
                    try:
                        ancestor_source = Source(path=ancestor_marker["source_path"],
                            sha256=ancestor_marker["source_sha256"])
                        ancestor_payload = ancestor_source.json()
                    except Exception as exc:
                        raise ValueError("CAL zero-effects ancestry source is unavailable") from exc
                    if (not isinstance(ancestor, Mapping)
                            or ancestor.get("financial_terminal_state") != "cancelled_unused"
                            or ancestor_marker.get("consumed_by") != successor_id
                            or ancestor_payload.get("replacement", {}).get("replaces_reservation_id") != ancestor_id
                            or ancestor_marker.get("candidate_binding_sha256")
                                != ancestor_payload.get("replacement", {}).get("candidate_binding_sha256")
                            or ancestor_marker.get("restored_funding_by_bucket")
                                != ancestor_payload.get("replacement", {}).get("funding_by_bucket")
                            or successor_id not in rows):
                        raise ValueError("CAL zero-effects ancestry has an orphan, branch, or changed consumed marker")
            financial = record.get("financial", {})
            auth = Source.model_validate(prior["paid_card"])
            original_approval = Source.model_validate(prior["authority_source"])
            old_card = FinancialAuthorization.model_validate(auth.json())
            card_cal_approval = old_card.cal_approval
            history_authorities = [row.get("cal_current_history_funding", {}).get("source")
                for row in state.get("source_history", [])
                if isinstance(row, Mapping) and isinstance(row.get("cal_current_history_funding"), Mapping)]
            if (financial.get("authority") != auth.model_dump()
                    or card_cal_approval is None
                    or financial.get("cal_approval") != card_cal_approval.model_dump()
                    or original_approval.model_dump() not in history_authorities
                    or record.get("reservation_id") != reservation_id
                    or record.get("session") != closure.get("controller_session_id")
                    or record.get("request", {}).get("campaign_id") != recovery.get("attempt_id")
                    or financial.get("binding", {}).get("campaign_id") != recovery.get("attempt_id")
                    or financial.get("scope_id") != closure.get("scope_id")
                    or record.get("request", {}).get("mode") != "calibration"
                    or record.get("request", {}).get("selected_providers") != ["aws", "azure", "gcp"]
                    or set(record.get("plan", {}).get("providers", ())) != {"aws", "azure", "gcp"}
                    or record.get("child_identities") != original_entry.get("run_ids")
                    or record.get("plan", {}).get("namespaces") != financial.get("binding", {}).get("namespaces")
                    or financial.get("binding", {}).get("config_sha256") != artifact_values["config"][0].sha256
                    or record.get("request", {}).get("source_sha256") != financial.get("binding", {}).get("cost_sha256")
                    or record.get("request", {}).get("source_path") != record.get("evidence", {}).get("source_path")
                    or record.get("financial_terminal_state") or record.get("financial_cancellation")
                    or record.get("cleanup_open") is not False or record.get("lifecycle_terminal") is not True
                    or record.get("provider_cleanup") != {name: True for name in ("aws", "azure", "gcp")}
                    or record.get("creation_claims") not in (None, []) or record.get("expiry_fingerprint")
                    or record.get("expiry_registered") or reservation_id in state.get("cleanup_open", ())
                    or reservation_id in (state.get("cleanup_blocked") or ())
                    or reservation_id in (state.get("budget_blocked") or ())
                    or _decimal(record.get("incurred_usd", "0")) != 0
                    or _decimal(record.get("released_usd", "0")) != 0):
                raise ValueError("CAL replacement original reservation is not terminal and unused")
            expected_billing = {name: {"actual_usd": None, "estimate_usd": None,
                "final": False, "event_id": None} for name in ("aws", "azure", "gcp")}
            if (record.get("provider_billing") != expected_billing
                    or closure.get("provider_billing") != expected_billing):
                raise ValueError("CAL replacement cannot infer or fabricate provider billing")
            transfers = record.get("result_transfer", {})
            if any(item.get("debited_bytes", 0) or item.get("attempts") for item in transfers.values()):
                raise ValueError("CAL replacement has result-transfer activity")
            funding = record.get("funding_moves", {})
            if (not funding or closure.get("restored_funding_by_bucket") != funding
                    or replacement.get("funding_by_bucket") != funding):
                raise ValueError("CAL replacement funding differs from the exact unused allocation")
            if extension:
                for ancestor_id in closure["ancestry_reservation_ids"]:
                    ancestor_event = state["events"].get(f"cancel-unused:{ancestor_id}", {})
                    ancestor_marker = ancestor_event.get("payload", {}).get("cal_unused_replacement", {})
                    if (ancestor_marker.get("restored_funding_by_bucket") != funding
                            or rows[ancestor_id].get("funding_moves") != funding):
                        raise ValueError("CAL zero-effects ancestry changed the original bucket allocation")
            for provider in ("aws", "azure", "gcp"):
                receipt_source, receipt = _cal_json_ref(closure["absence_receipts"][provider],
                    f"{provider} absence receipt")
                event_id0 = closure["reconcile_events"][provider]
                event = state["events"].get(event_id0, {}).get("payload", {})
                receipt_absent_ids = receipt.get("absent_resource_ids")
                if extension:
                    try:
                        from .orchestration import SavedLifecycleRecovery
                        from .lifecycle_cleanup import (load_cleanup_settings, _validate_request,
                            _result_is_absent, _gcp_precreation_selector, _expected_journal,
                            _known_resource_ids, _nested_resource_ids, _journal_ids)
                        recovery_model = SavedLifecycleRecovery.validate_unique(recovery)
                        provider_record = next(item for item in recovery_model.providers
                            if item.provider == provider)
                        saved = load_cleanup_settings(Path(provider_record.cleanup_settings_reference or ""))
                        receipt_raw = receipt_source.read()
                        receipt_digest = hashlib.sha256(receipt_raw).hexdigest()
                        expected_receipt_path = Path(provider_record.cleanup_settings_reference).with_name(
                            f"{reservation_id}-{provider}-cleanup-{receipt_digest[:16]}.json")
                        if (receipt.get("schema_version") != 1
                                or receipt.get("provider") != provider
                                or receipt.get("reservation_id") != reservation_id
                                or receipt.get("deployment_id") != provider_record.deployment_id
                                or saved.provider != Provider(provider)
                                or saved.deployment.deployment_id != provider_record.deployment_id
                                or saved.deployment.run_id != original_entry.get("run_ids", {}).get(provider)
                                or saved.reservation.reservation_id.value != reservation_id
                                or saved.reservation.model_dump(mode="json") != ReservationEvidence.model_validate(
                                    record["evidence"]).model_dump(mode="json")
                                or Path(receipt_source.path).resolve() != expected_receipt_path.resolve()
                                or stat.S_IMODE(Path(receipt_source.path).stat().st_mode) & 0o077
                                or event_id0 != f"cleanup-{reservation_id}-{provider}-{receipt_digest[:16]}"
                                or receipt.get("absence_proved") is not True
                                or not isinstance(receipt_absent_ids, list) or not receipt_absent_ids
                                or receipt_absent_ids != sorted(set(receipt_absent_ids))):
                            raise ValueError("F09 receipt differs from original saved cleanup identity")
                        _validate_request(saved)
                        journal_path = Path(provider_record.journal_reference)
                        if provider != "azure":
                            expected_journal = _expected_journal(saved)
                            if (journal_path.is_symlink() or not journal_path.is_file()
                                    or journal_path.resolve() != expected_journal.resolve()):
                                raise ValueError("F09 journal differs from saved provider deployment")
                            journal_state = json.loads(journal_path.read_text(encoding="utf-8"))
                        if provider == "aws":
                            from .providers.aws import AwsCleanupResult
                            result = AwsCleanupResult.model_validate(receipt["cleanup_result"])
                            expected_ids = (_known_resource_ids(journal_path)
                                + _nested_resource_ids(journal_state.get("safety", {}))
                                + _nested_resource_ids(journal_state.get("cleanup_safety_targets", {})))
                            if set(expected_ids) != set(receipt_absent_ids):
                                raise ValueError("AWS F09 absence IDs differ from original cleanup journal")
                            selector = None
                        elif provider == "gcp":
                            from .providers.gcp import GcpCleanupResult
                            result = GcpCleanupResult.model_validate(receipt["cleanup_result"])
                            expected_ids = (_journal_ids(journal_path, "observed_resources")
                                + _journal_ids(journal_path, "observed_disks")
                                + _nested_resource_ids(journal_state.get("templates", {}))
                                + _nested_resource_ids(journal_state.get("observed_resources", {}))
                                + _nested_resource_ids(journal_state.get("observed_disks", [])))
                            selector = _gcp_precreation_selector(provider_record, saved,
                                recovery_model, result, journal_state)
                            if selector:
                                expected_ids = [selector]
                            if (not selector or set(expected_ids) != set(receipt_absent_ids)
                                    or receipt.get("absence_identity_kind") != "source_bound_selector"):
                                raise ValueError("GCP F09 receipt does not bind its exact precreation selector")
                        else:
                            from .azure_provider import AzureCleanupResult
                            result = AzureCleanupResult.model_validate(receipt["cleanup_result"])
                            selector = None
                            if (result.identity.run_id != saved.deployment.run_id
                                    or result.identity.deployment_id != saved.deployment.deployment_id
                                    or result.identity.provider != provider
                                    or not set(saved.expiry_request.target_selector.split(";"))
                                        <= set(receipt_absent_ids)):
                                raise ValueError("Azure F09 result differs from saved cleanup identity")
                        if (provider != "gcp" and receipt.get("absence_identity_kind") != "provider_resource_ids"
                                or not _result_is_absent(Provider(provider), result, receipt_absent_ids,
                                    gcp_precreation_selector=(selector if provider == "gcp" else None))):
                            raise ValueError("typed F09 cleanup result does not prove provider absence")
                    except Exception as exc:
                        raise ValueError(f"CAL zero-effects lacks positive {provider} F09 absence reconciliation") from exc
                else:
                    absence_proof = receipt.get("absence_proof", {})
                    if (receipt.get("kind") != "precreation_source_bound_absence"
                            or receipt.get("provider") != provider or receipt.get("reservation_id") != reservation_id
                            or receipt.get("absence_proved") is not True
                            or not isinstance(absence_proof, Mapping)
                            or absence_proof.get("provider") != provider
                            or absence_proof.get("verified") is not True
                            or not isinstance(receipt_absent_ids, list) or not receipt_absent_ids):
                        raise ValueError(f"CAL replacement lacks positive {provider} absence reconciliation")
                if (event.get("reservation_id") != reservation_id
                        or event.get("provider") != provider
                        or event.get("cleanup_verified_absent") is not True
                        or event.get("billable_resources_present") is not False
                        or event.get("absent_resource_ids") != receipt_absent_ids
                        or event.get("source_sha256") != receipt_source.sha256
                        or event.get("source_path") != receipt_source.path):
                    raise ValueError(f"CAL replacement lacks positive {provider} absence reconciliation")
            replacement_binding = replacement["candidate_binding_sha256"]
            if replacement_binding != _hash(replacement_binding, "candidate binding sha256"):
                raise ValueError("CAL replacement candidate binding digest is malformed")
            total = sum((_decimal(value) for value in funding.values()), Decimal("0"))
            rounded_hold = _decimal(record.get("reserved_cost_usd", "0"))
            if total <= 0 or total > rounded_hold:
                raise ValueError("CAL replacement allocation exceeds the original rounded reservation")
            restored = {bucket: str(_decimal(value)) for bucket, value in funding.items()}
            original_record = json.loads(json.dumps(record, sort_keys=True))
            original_record_sha = hashlib.sha256(json.dumps(original_record, sort_keys=True,
                separators=(",", ":")).encode()).hexdigest()
            verified_artifacts = []
            for name, reference in (("human_cal_authority", prior["authority_source"]),
                    ("delegated_user_authority", prior["delegated_user_source"]),
                    ("paid_card", prior["paid_card"]), ("draft", prior["draft"]),
                    ("config", prior["config"]), ("runtime", prior["runtime"]),
                    ("parent_manifest", prior["parent_manifest"]), ("recovery", prior["recovery"]),
                    ("terminal_journal", prior["terminal_journal"]),
                    ("lifecycle_result", prior["lifecycle_result"])):
                verified_artifacts.append({"kind": name, "path": reference["path"],
                    "sha256": reference["sha256"]})
            for provider, reference in closure["absence_receipts"].items():
                verified_artifacts.append({"kind": f"{provider}_absence_receipt",
                    "path": reference["path"], "sha256": reference["sha256"]})
            verified_artifacts.append({"kind": "controller_quiescence",
                "path": closure["controller_quiescence"]["path"],
                "sha256": closure["controller_quiescence"]["sha256"]})
            if extension:
                verified_artifacts.extend(retained_artifacts)
                for name, reference in (("creation_boundary_proof", closure["creation_boundary_proof"]),
                        ("authority_disposition_source", payload["authority_disposition_source"]),
                        ("consumer_admission_source", payload["consumer_admission_source"])):
                    verified_artifacts.append({"kind": name, "path": reference["path"],
                        "sha256": reference["sha256"]})
            cancellation_proof = {"proof_type": ("cal_unused_zero_effects_extension_v1"
                    if extension else "cal_unused_allocation_replacement_v1"),
                "source_path": proof.source_path, "source_sha256": proof.source_sha256,
                "verified_evidence": {"artifacts": verified_artifacts,
                    "live_proc_quiescence": live_scan,
                    "reconcile_events": dict(closure["reconcile_events"]),
                    "external_calls": closure["external_calls"],
                    "ancestry_reservation_ids": closure.get("ancestry_reservation_ids", [])}}
            cancellation_proof_sha = hashlib.sha256(json.dumps(cancellation_proof,
                sort_keys=True).encode()).hexdigest()
            restored_total = sum((_decimal(value) for value in restored.values()), Decimal("0"))
            for bucket, value in restored.items():
                state["funding_remaining"][bucket] = str(_decimal(state["funding_remaining"].get(bucket, "0"))
                    + _decimal(value))
                released_by_bucket = record.setdefault("released_by_bucket", {})
                released_by_bucket[bucket] = str(_decimal(released_by_bucket.get(bucket, "0"))
                    + _decimal(value))
            cancellation = {"status": "cancelled_unused", "event_id": event_id,
                "source_path": proof.source_path, "source_sha256": proof.source_sha256,
                "reservation_id": reservation_id, "restored_funding_by_bucket": restored,
                "restored_funding_usd": str(restored_total),
                "proof": cancellation_proof, "proof_sha256": cancellation_proof_sha,
                "reservation_snapshot": original_record,
                "reservation_snapshot_sha256": original_record_sha,
                "candidate_binding_sha256": replacement_binding,
                "reconciled_absence_events": dict(closure["reconcile_events"]),
                "provider_billing": expected_billing}
            record["released_usd"] = str(rounded_hold)
            record["financial_terminal_state"] = "cancelled_unused"
            record["financial_cancellation"] = cancellation
            event_payload = {"event_type": "cancelled_unused", "reservation_id": reservation_id,
                "proof_sha256": cancellation_proof_sha,
                "reservation_snapshot_sha256": original_record_sha,
                "restored_funding_by_bucket": restored,
                "cal_unused_replacement": {"source_path": proof.source_path,
                    "source_sha256": proof.source_sha256,
                    "candidate_binding_sha256": replacement_binding,
                    "restored_funding_by_bucket": restored, "consumed_by": None}}
            event_digest = hashlib.sha256(json.dumps(event_payload, sort_keys=True).encode()).hexdigest()
            state["events"][event_id] = {"digest": event_digest, "payload": event_payload}
            self._write(state)
            return cancellation
        finally:
            if ledger_fd is not None:
                _release_ledger_lock(ledger_fd)
            for fd in reversed(lock_fds):
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def preview_proven_unlaunched_pair(self,
                                       proof: O29PairCancellationEvidence) -> Mapping[str, Any]:
        """Read-only exact-pair preview; O29 authority and source pins are mandatory."""
        context = _load_o29_pair_context(proof)
        current = self.inspect()
        completed = _validate_o29_pair_ledger_state(context["original"], current)
        current_sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
        results = []
        for member in proof.members:
            member_proof = member.__class__(**{**member.__dict__,
                "expected_ledger_sha256": current_sha})
            if member.reservation_id in completed:
                # The existing per-member terminal event is checked by the
                # established stable-identity/idempotence path.
                results.append(self._cancel_proven_unlaunched(member_proof, preview=True,
                    _o29_pair_context=context, _o29_pair_token=_O29_PAIR_INTERNAL_CONTEXT_TOKEN))
            else:
                results.append(self._cancel_proven_unlaunched(member_proof, preview=True,
                    _o29_pair_context=context, _o29_pair_token=_O29_PAIR_INTERNAL_CONTEXT_TOKEN))
        return {"status": "pair_partial_recovery_preview" if completed else "pair_eligible_proven_unused",
            "reservation_ids": list(_O29_RESERVATION_IDS), "members": results,
            "completed_member_ids": list(completed), "ledger_sha256": current_sha,
            "new_reservations_blocked_until_both_terminal": bool(completed)}

    def cancel_proven_unlaunched_pair(self,
                                     proof: O29PairCancellationEvidence) -> Mapping[str, Any]:
        """Cancel the exact O29 pair through two durable, idempotent member transactions.

        The admission gate blocks all new reservations after the first durable
        member event and until both member events are terminal and consistent.
        Repeating this exact pair request resumes a partial second member safely.
        """
        context = _load_o29_pair_context(proof)
        state = self.inspect()
        completed = list(_validate_o29_pair_ledger_state(context["original"], state))
        member_results: dict[str, Mapping[str, Any]] = {}
        try:
            for member in proof.members:
                current = self.inspect()
                _validate_o29_pair_ledger_state(context["original"], current)
                current_sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
                member_proof = member.__class__(**{**member.__dict__,
                    "expected_ledger_sha256": current_sha})
                member_results[member.reservation_id] = self._cancel_proven_unlaunched(
                    member_proof, preview=False, _o29_pair_context=context,
                    _o29_pair_token=_O29_PAIR_INTERNAL_CONTEXT_TOKEN)
        except Exception as exc:
            current = self.inspect()
            completed = list(_validate_o29_pair_ledger_state(context["original"], current))
            if completed and len(completed) < len(_O29_RESERVATION_IDS):
                return {"status": "pair_cancellation_incomplete",
                    "completed_member_ids": completed,
                    "pending_member_ids": [rid for rid in _O29_RESERVATION_IDS if rid not in completed],
                    "reason": str(exc), "new_reservations_blocked_until_both_terminal": True,
                    "recovery": "rerun the same exact pair proof after resolving the reported evidence gate"}
            if len(completed) == len(_O29_RESERVATION_IDS):
                return {"status": "pair_cancelled_unused", "reservation_ids": list(_O29_RESERVATION_IDS),
                    "idempotent_after_commit": True,
                    "new_reservations_blocked_until_both_terminal": False}
            raise
        final_state = self.inspect()
        final_completed = _validate_o29_pair_ledger_state(context["original"], final_state)
        if set(final_completed) != set(_O29_RESERVATION_IDS):
            raise ValueError("O29 pair transaction did not reach both terminal accounting events")
        return {"status": "pair_cancelled_unused", "reservation_ids": list(_O29_RESERVATION_IDS),
            "members": member_results, "new_reservations_blocked_until_both_terminal": False}

    def _cancel_proven_unlaunched(self, proof: UnlaunchedCancellationEvidence, *, preview: bool,
                                  _prevalidated_evidence: Mapping[str, Any] | None = None,
                                  _o29_pair_context: Mapping[str, Any] | None = None,
                                  _o29_pair_token: object | None = None) -> Mapping[str, Any]:
        """Restore one exact reviewed allocation after verifying terminal no-launch evidence.

        This is a separate terminal accounting event. It neither writes billing
        facts nor changes the original reservation evidence or financial inputs.
        """
        if not isinstance(proof, UnlaunchedCancellationEvidence):
            raise ValueError("typed unlaunched cancellation evidence is required")
        if proof.reservation_id in _O29_RESERVATION_IDS:
            if (_o29_pair_token is not _O29_PAIR_INTERNAL_CONTEXT_TOKEN
                    or _prevalidated_evidence is not None or not isinstance(_o29_pair_context, Mapping)
                    or not isinstance(_o29_pair_context.get("proof"), O29PairCancellationEvidence)):
                _require_o29_accounting_pin(proof.reservation_id)
                raise ValueError("O29 member cancellation requires the validated pair entrypoint")
            _o29_pair_context = _load_o29_pair_context(_o29_pair_context["proof"])
            pair_member = next((item for item in _o29_pair_context["proof"].members
                if item.reservation_id == proof.reservation_id), None)
            if pair_member is None:
                raise ValueError("O29 member proof is outside the validated pair request")
            expected_member = dict(pair_member.__dict__)
            supplied_member = dict(proof.__dict__)
            expected_member.pop("expected_ledger_sha256", None)
            supplied_member.pop("expected_ledger_sha256", None)
            if expected_member != supplied_member:
                raise ValueError("O29 member proof differs from the validated pair proof")
        else:
            if _o29_pair_context is not None or _o29_pair_token is not None:
                raise ValueError("pair cancellation context is only valid for the exact O29 pair")
            _require_o29_accounting_pin(proof.reservation_id)
        proof_base = {"reservation_id": proof.reservation_id,
            "expected_ledger_sha256": _hash(proof.expected_ledger_sha256, "expected ledger sha256"),
            "source_commit": proof.source_commit, "source_tree": proof.source_tree,
            "terminal_journal_path": proof.terminal_journal_path,
            "terminal_journal_sha256": _hash(proof.terminal_journal_sha256, "terminal journal sha256"),
            "recovery_path": proof.recovery_path,
            "recovery_sha256": _hash(proof.recovery_sha256, "recovery sha256"),
            "azure_anchor_path": proof.azure_anchor_path,
            "azure_anchor_sha256": proof.azure_anchor_sha256,
            "azure_settings_path": proof.azure_settings_path,
            "azure_settings_sha256": proof.azure_settings_sha256}
        owner = _cancellation_json(proof.controller_quiescence_path,
            proof.controller_quiescence_sha256, "controller quiescence")
        recovery = _cancellation_json(proof.recovery_path, proof.recovery_sha256, "lifecycle recovery")
        campaign_fds = self._acquire_campaign_locks(proof, recovery, owner)
        fd = None
        try:
            fd = self._lock()
            state = self._read()
            rec = state["reservations"].get(proof.reservation_id)
            if rec is None:
                raise ValueError("reservation identity mismatch")
            if proof.reservation_id in _O29_RESERVATION_IDS:
                _validate_o29_pair_ledger_state(_o29_pair_context["original"], state)
            if _prevalidated_evidence is not None:
                verified = dict(_prevalidated_evidence)
            elif proof.reservation_id in _O29_RESERVATION_IDS:
                verified = _verify_o29_member_proof(proof, rec,
                    source=_o29_pair_context["source"],
                    current_ledger_sha256=hashlib.sha256(self.path.read_bytes()).hexdigest())
            else:
                verified = _verify_unlaunched_cancellation_proof(proof, rec)
            # Controller inventory files and their fresh live scans can differ
            # between an idempotent retry. Bind stable terminal/recovery/source/
            # authority facts and the exact lock owner identity separately.
            stable_base = {key: value for key, value in proof_base.items()
                if key not in {"expected_ledger_sha256", "controller_quiescence_path",
                    "controller_quiescence_sha256"}}
            stable_verified = {key: value for key, value in verified.items() if key != "artifacts"}
            stable_verified["artifacts"] = [artifact for artifact in verified["artifacts"]
                if artifact.get("kind") != "controller_quiescence"]
            stable_payload = {**stable_base, "verified_evidence": stable_verified}
            stable_digest = hashlib.sha256(json.dumps(stable_payload, sort_keys=True).encode()).hexdigest()
            event_id = f"cancel-unused:{proof.reservation_id}"
            prior_event = state["events"].get(event_id)
            if prior_event is not None:
                if prior_event.get("payload", {}).get("stable_identity_sha256") != stable_digest:
                    raise ValueError("cancellation evidence conflicts with the existing terminal event")
                return rec["financial_cancellation"]
            cancellation_spec = _cancellation_spec(proof.reservation_id)
            if cancellation_spec is None:
                raise ValueError("reservation is outside the reviewed unlaunched cancellation scope")
            verified["live_proc_quiescence"] = _live_proc_quiescence(
                cancellation_spec[0], cancellation_spec[2], proof.reservation_id)
            proof_payload = {**proof_base, "verified_evidence": verified}
            proof_digest = hashlib.sha256(json.dumps(proof_payload, sort_keys=True).encode()).hexdigest()
            actual_ledger_sha256 = hashlib.sha256(self.path.read_bytes()).hexdigest()
            if actual_ledger_sha256 != proof.expected_ledger_sha256:
                raise ValueError("ledger snapshot changed; refresh evidence against the current ledger")
            if (rec.get("financial_terminal_state") or rec.get("terminal_released")
                    or rec.get("creation_claims") or rec.get("expiry_fingerprint")
                    or rec.get("expiry_registered")
                    or rec.get("lifecycle_terminal") is not True or rec.get("cleanup_open") is not False
                    or proof.reservation_id in state.get("cleanup_open", ())
                    or proof.reservation_id in state.get("cleanup_blocked", ())
                    or proof.reservation_id in state.get("budget_blocked", ())):
                raise ValueError("reservation has lifecycle, creation, cleanup, or prior terminal liability")
            providers = set(rec["plan"].get("providers", ()))
            if (providers != {"aws", "azure", "gcp"}
                    or rec.get("provider_cleanup") != {name: True for name in providers}):
                raise ValueError("cancellation requires complete all-provider cleanup")
            billing = rec.get("provider_billing", {})
            if set(billing) != providers or any(
                    row.get("final") or _decimal(row.get("actual_usd") or "0") > 0
                    or _decimal(row.get("estimate_usd") or "0") > 0
                    for row in billing.values()):
                raise ValueError("provider billing evidence is nonzero or already finalized")
            if _decimal(rec.get("incurred_usd", "0")) != 0 or _decimal(rec.get("released_usd", "0")) != 0:
                raise ValueError("reservation has incurred charges or prior releases")
            transfers = rec.get("result_transfer", {})
            if any(item.get("debited_bytes", 0) != 0 or item.get("attempts")
                    for item in transfers.values()):
                raise ValueError("reservation has result-transfer activity")
            original = rec.get("funding_moves", {})
            if not original or any(_decimal(value) > 0 and bucket not in state["funding_remaining"]
                                   for bucket, value in original.items()):
                raise ValueError("original funding allocation cannot be restored safely")
            restored = {bucket: _decimal(value) for bucket, value in original.items()}
            restored_total = sum(restored.values(), Decimal("0"))
            if restored_total <= 0 or restored_total > _decimal(rec["reserved_cost_usd"]):
                raise ValueError("original unused funding allocation is outside its reservation ceiling")
            snapshot_sha256 = hashlib.sha256(json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if preview:
                return {"status": "eligible_proven_unused", "reservation_id": proof.reservation_id,
                    "proof_sha256": proof_digest,
                    "restored_funding_by_bucket": {key: str(value) for key, value in sorted(restored.items())},
                    "restored_funding_usd": str(restored_total),
                    "reservation_snapshot_sha256": snapshot_sha256}
            for bucket, amount in restored.items():
                state["funding_remaining"][bucket] = str(_decimal(state["funding_remaining"].get(bucket, "0")) + amount)
            cancellation = {"status": "cancelled_unused", "event_id": event_id,
                "proof_sha256": proof_digest, "proof": proof_payload,
                "reservation_snapshot_sha256": snapshot_sha256,
                "reservation_snapshot": dict(rec),
                "prior_released_usd": str(_decimal(rec.get("released_usd", "0"))),
                "prior_released_by_bucket": dict(rec.get("released_by_bucket", {})),
                "prior_released_by_bucket_present": "released_by_bucket" in rec,
                "restored_funding_by_bucket": {key: str(value) for key, value in sorted(restored.items())},
                "restored_funding_usd": str(restored_total)}
            rec["released_by_bucket"] = {bucket: str(_decimal(rec.get("released_by_bucket", {}).get(bucket, "0")) + amount)
                for bucket, amount in restored.items()}
            rec["released_usd"] = str(_decimal(rec.get("released_usd", "0"))
                + _decimal(rec["reserved_cost_usd"]))
            rec["financial_terminal_state"] = "cancelled_unused"
            rec["financial_cancellation"] = cancellation
            event_payload = {"event_type": "cancelled_unused", "reservation_id": proof.reservation_id,
                "proof_sha256": proof_digest, "reservation_snapshot_sha256": snapshot_sha256,
                "stable_identity_sha256": stable_digest,
                "restored_funding_by_bucket": cancellation["restored_funding_by_bucket"]}
            event_digest = hashlib.sha256(json.dumps(event_payload, sort_keys=True).encode()).hexdigest()
            state["events"][event_id] = {"digest": event_digest, "payload": event_payload}
            self._write(state)
            return cancellation
        finally:
            if fd is not None:
                _release_ledger_lock(fd)
            for campaign_fd in reversed(campaign_fds):
                fcntl.flock(campaign_fd, fcntl.LOCK_UN); os.close(campaign_fd)

    def retire_o26_s1_and_withdraw(self, *, expected_ledger_sha256: str,
            closeout_path: str, closeout_sha256: str,
            receipt_paths: Mapping[str, str]) -> Mapping[str, Any]:
        """Atomically retire the source-proven-unused O26 S1 hold and withdraw its exact allocation.

        The operation is deliberately one-row and source-pinned. It appends one
        history event, records the gross retirement, and debits exactly the
        same funding buckets in the same locked ledger write, so the released
        allocation never becomes spendable headroom.
        """
        expected_ledger_sha256 = _hash(expected_ledger_sha256, "expected ledger sha256")
        closeout_sha256 = _hash(closeout_sha256, "closeout sha256")
        if closeout_sha256 != _O26_S1_CLOSEOUT_SHA256 or set(receipt_paths) != set(_O26_S1_RECEIPTS):
            raise ValueError("O26 S1 source set is outside the pinned reconciliation")
        closeout = _cancellation_json(closeout_path, closeout_sha256, "O26 closeout")
        if (closeout.get("kind") != "failed-acceptance-attempt-physical-cleanup-and-liability-closeout"
                or closeout.get("real_vms_deployed") != 0
                or closeout.get("budget_holds_released_or_reset") is not False
                or closeout.get("stage_id") != "acceptance-20261128T130953Z-5b9f1be2"
                or _O26_S1_RESERVATION not in {row.get("reservation_id") for row in closeout.get("reservation_rows", [])}):
            raise ValueError("O26 closeout does not prove the pinned no-VM terminal state")
        receipts: dict[str, Mapping[str, Any]] = {}
        for provider, digest in _O26_S1_RECEIPTS.items():
            receipt = _cancellation_json(receipt_paths[provider], digest, f"O26 S1 {provider} receipt")
            if (receipt.get("provider") != provider
                    or receipt.get("reservation_id") != _O26_S1_RESERVATION
                    or receipt.get("absence_proved") is not True
                    or receipt.get("cleanup_result", {}).get("cleanup_state") != "succeeded"):
                raise ValueError(f"O26 S1 {provider} receipt does not prove cleanup absence")
            receipts[provider] = receipt

        event_id = f"cancel-unused:{_O26_S1_RESERVATION}"
        idempotency_key = "o26-s1-retire-withdraw-v1"
        fd = self._lock()
        try:
            raw_sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
            state = self._read()
            if state.get("scope_id") != self.scope_id or state.get("scope_id") != "thesis-primary":
                raise ValueError("ledger scope changed")
            prior = state["events"].get(event_id)
            if prior is not None:
                p = prior.get("payload", {})
                rec = state["reservations"].get(_O26_S1_RESERVATION, {})
                cancellation = rec.get("financial_cancellation", {})
                if raw_sha != expected_ledger_sha256:
                    raise ValueError("ledger snapshot changed; refresh against the current ledger")
                if (p.get("reservation_id") != _O26_S1_RESERVATION
                        or p.get("source_sha256s") != _O26_S1_RECEIPTS
                        or p.get("event_type") != "cancelled_unused"
                        or p.get("idempotency_key") != idempotency_key
                        or p.get("withdrawn_by_bucket") != cancellation.get("restored_funding_by_bucket")
                        or cancellation.get("event_id") != event_id
                        or cancellation.get("status") != "cancelled_unused"
                        or prior.get("digest") != hashlib.sha256(
                            json.dumps(p, sort_keys=True).encode()).hexdigest()):
                    raise ValueError("idempotency key conflicts with existing history")
                return p
            if raw_sha != expected_ledger_sha256:
                raise ValueError("ledger snapshot changed; refresh against the current ledger")
            rec = state["reservations"].get(_O26_S1_RESERVATION)
            if rec is None or rec.get("financial_terminal_state") or rec.get("financial_cancellation"):
                raise ValueError("O26 S1 is absent or already financially terminal")
            providers = {"aws", "azure", "gcp"}
            if (set(rec.get("plan", {}).get("providers", ())) != providers
                    or rec.get("request", {}).get("campaign_id") != "20261128T130953Z-exp-903-671c59e9"
                    or rec.get("lifecycle_terminal") is not True or rec.get("cleanup_open") is not False
                    or rec.get("provider_cleanup") != {p: True for p in providers}
                    or rec.get("creation_claims")
                    or any(isinstance(claim, Mapping) and claim.get("reservation_id") == _O26_S1_RESERVATION
                           for claim in state.get("claims", {}).values())
                    or rec.get("expiry_fingerprint") or rec.get("expiry_registered")):
                raise ValueError("O26 S1 has creation, lifecycle, or cleanup liabilities")
            for provider, receipt in receipts.items():
                eid = f"cleanup-{_O26_S1_RESERVATION}-{provider}-{_O26_S1_RECEIPTS[provider][:16]}"
                event = state["events"].get(eid, {}).get("payload", {})
                if (event.get("reservation_id") != _O26_S1_RESERVATION
                        or event.get("provider") != provider
                        or event.get("source_sha256") != _O26_S1_RECEIPTS[provider]
                        or event.get("absence_evidence_id") is None
                        or event.get("cleanup_verified_absent") is not True
                        or event.get("billable_resources_present") is not False
                        or receipt.get("absence_proved") is not True):
                    raise ValueError(f"current ledger lacks the original {provider} absence event")
            billing = rec.get("provider_billing", {})
            if (set(billing) != providers or any(row.get("final")
                    or _decimal(row.get("actual_usd") or "0") > 0
                    or _decimal(row.get("estimate_usd") or "0") > 0 for row in billing.values())
                    or _decimal(rec.get("incurred_usd", "0")) != 0
                    or _decimal(rec.get("released_usd", "0")) != 0):
                raise ValueError("O26 S1 has billing or prior release; final billing reconciliation is required")
            original = {b: _decimal(v) for b, v in rec.get("funding_moves", {}).items()}
            total = sum(original.values(), Decimal("0"))
            if (not original or any(amount < 0 for amount in original.values())
                    or total <= 0 or total > _decimal(rec["reserved_cost_usd"])):
                raise ValueError("O26 S1 funding allocation is invalid")
            restored = {bucket: str(amount) for bucket, amount in sorted(original.items())}
            snapshot_sha = hashlib.sha256(json.dumps(rec, sort_keys=True,
                separators=(",", ":")).encode()).hexdigest()
            verified = {"proof_type": "o26_s1_zero_creation_and_cleanup_v1",
                "closeout_sha256": _O26_S1_CLOSEOUT_SHA256,
                "source_sha256s": dict(_O26_S1_RECEIPTS),
                "artifacts": [{"kind": "o26_closeout", "path": closeout_path,
                    "sha256": _O26_S1_CLOSEOUT_SHA256}] + [
                    {"kind": f"{provider}_absence_receipt", "path": str(Path(receipt_paths[provider])),
                     "sha256": digest} for provider, digest in sorted(_O26_S1_RECEIPTS.items())]}
            proof_payload = {"reservation_id": _O26_S1_RESERVATION,
                "expected_ledger_sha256": expected_ledger_sha256,
                "idempotency_key": idempotency_key,
                "verified_evidence": verified}
            proof_digest = hashlib.sha256(json.dumps(proof_payload, sort_keys=True).encode()).hexdigest()
            stable_payload = {"reservation_id": _O26_S1_RESERVATION,
                "idempotency_key": idempotency_key,
                "closeout_sha256": _O26_S1_CLOSEOUT_SHA256,
                "source_sha256s": dict(_O26_S1_RECEIPTS)}
            stable_digest = hashlib.sha256(json.dumps(stable_payload, sort_keys=True).encode()).hexdigest()
            event_payload = {"event_type": "cancelled_unused",
                "reservation_id": _O26_S1_RESERVATION, "idempotency_key": idempotency_key,
                "proof_sha256": proof_digest, "reservation_snapshot_sha256": snapshot_sha,
                "stable_identity_sha256": stable_digest,
                "restored_funding_by_bucket": restored,
                "source_sha256s": dict(_O26_S1_RECEIPTS),
                "expected_ledger_sha256": expected_ledger_sha256,
                "closeout_sha256": _O26_S1_CLOSEOUT_SHA256,
                "retired_reserved_cost_usd": str(_decimal(rec["reserved_cost_usd"])),
                "withdrawn_by_bucket": restored,
                "withdrawn_usd": str(total), "net_funding_remaining_delta_usd": "0"}
            for bucket, amount in original.items():
                if amount == 0 and bucket not in state["funding_remaining"]:
                    continue
                if amount > 0 and bucket not in state["funding_remaining"]:
                    raise ValueError("original funding bucket is missing")
                available = _decimal(state["funding_remaining"].get(bucket, "0"))
                if available < 0:
                    raise ValueError("current funding bucket is negative")
            # Preserve the original funding history while preventing this release
            # from becoming newly spendable: restore and withdraw under one lock.
            prior_released_usd = str(_decimal(rec.get("released_usd", "0")))
            prior_released_by_bucket = dict(rec.get("released_by_bucket", {}))
            prior_released_by_bucket_present = "released_by_bucket" in rec
            rec["released_by_bucket"] = {b: str(_decimal(rec.get("released_by_bucket", {}).get(b, "0")) + v)
                for b, v in original.items()}
            rec["released_usd"] = str(_decimal(rec.get("released_usd", "0")) + _decimal(rec["reserved_cost_usd"]))
            rec["financial_terminal_state"] = "cancelled_unused"
            for bucket, amount in original.items():
                if amount == 0 and bucket not in state["funding_remaining"]:
                    continue
                available = _decimal(state["funding_remaining"].get(bucket, "0"))
                restored_balance = available + amount
                withdrawn_balance = restored_balance - amount
                if (restored_balance < amount or withdrawn_balance != available
                        or withdrawn_balance < 0):
                    raise ValueError("exact restored funding cannot be withdrawn safely")
                state["funding_remaining"][bucket] = str(withdrawn_balance)
            rec["financial_cancellation"] = {"status": "cancelled_unused",
                "event_id": event_id, "proof_sha256": proof_digest,
                "proof": proof_payload, "reservation_snapshot_sha256": snapshot_sha,
                "prior_released_usd": prior_released_usd,
                "prior_released_by_bucket": prior_released_by_bucket,
                "prior_released_by_bucket_present": prior_released_by_bucket_present,
                "restored_funding_by_bucket": restored,
                "restored_funding_usd": str(total),
                "withdrawn_by_bucket": restored,
                "closeout_sha256": _O26_S1_CLOSEOUT_SHA256}
            # Snapshot the untouched source row, before terminal fields and
            # release counters, as the existing cancellation invariant expects.
            rec["financial_cancellation"]["reservation_snapshot"] = {
                key: value for key, value in rec.items()
                if key not in {"financial_terminal_state", "financial_cancellation", "released_usd", "released_by_bucket"}}
            digest = hashlib.sha256(json.dumps(event_payload, sort_keys=True).encode()).hexdigest()
            state["events"][event_id] = {"digest": digest, "payload": event_payload}
            self._write(state)
            return event_payload
        finally:
            _release_ledger_lock(fd)

    def reconcile_cost_source(self, inputs: CostInputs, review_evidence: Mapping[str, Any], *,
                              o32_financial_amendment: Mapping[str, Any] | None = None,
                              continuation_working_allocation_amendment: Mapping[str, Any] | None = None,
                              cal_financial_amendment: Mapping[str, Any] | None = None,
                              cal_replacement_financial_decision: Mapping[str, Any] | None = None,
                              day_financial_amendment: Mapping[str, Any] | None = None,
                              financial_plans: Sequence[tuple[Any, Any]] | None = None) -> Mapping[str, Any]:
        """Switch dated cost inputs only with a durable, source-linked human review record.

        O32 may bound only the positive incremental funding delta derived while
        this ledger is locked. The source's full declared funding totals include
        preserved historical allocations and are never treated as new money.
        CAL first use and the one paid replacement are separate source-bound routes.
        """
        inputs = _validated_cost_inputs(inputs)
        self._validate_gate_evidence(review_evidence)
        if (review_evidence.get("reviewed_payload_sha256") != inputs.payload_sha256
            or review_evidence.get("scope_id") != self.scope_id
            or review_evidence.get("status") != "reviewed"):
            raise ValueError("source_mismatch: cost source review does not cover this payload and scope")
        working_source = working_card = working_pair_snapshot = None
        cal_context = day_context = None
        cal_replacement_context = None
        if day_financial_amendment is not None:
            if (cal_replacement_financial_decision is not None
                    or any(value is not None for value in (o32_financial_amendment,
                        continuation_working_allocation_amendment, cal_financial_amendment))):
                raise ValueError("financial_amendment_invalid: DAY, CAL replacement, CAL, O32 and S1/S3 allocation are separate paths")
            day_context = _validated_day_current_history_funding(
                day_financial_amendment, financial_plans, inputs, self.scope_id, self.utc_now())
        if cal_replacement_financial_decision is not None:
            if (day_financial_amendment is not None or o32_financial_amendment is not None
                    or continuation_working_allocation_amendment is not None
                    or cal_financial_amendment is not None):
                raise ValueError("financial_amendment_invalid: CAL replacement is a separate exact funding path")
            cal_replacement_context = _validated_cal_replacement_funding(
                cal_replacement_financial_decision, financial_plans, inputs,
                self.scope_id, self.utc_now())
        if cal_financial_amendment is not None:
            if (o32_financial_amendment is not None
                    or continuation_working_allocation_amendment is not None):
                raise ValueError("financial_amendment_invalid: CAL, O32 and standing allocation are separate paths")
            cal_context = _validated_cal_current_history_funding(
                cal_financial_amendment, financial_plans, inputs, self.scope_id, self.utc_now())
        if continuation_working_allocation_amendment is not None:
            if o32_financial_amendment is not None:
                raise ValueError("financial_amendment_invalid: O32 consumed Source and standing allocation Source are distinct paths")
            working_source, working_card, working_pair_snapshot = _validated_continuation_working_allocation(
                financial_plans, inputs, self.scope_id, self.utc_now())
            if continuation_working_allocation_amendment != working_source.model_dump():
                raise ValueError("financial_amendment_invalid: standalone Source differs from generated DRAFT card")
        fd = self._lock()
        try:
            o32_source = None
            o32_source_refs = None
            if o32_financial_amendment is not None:
                try:
                    o32_source, o32_source_refs = _validated_o32_amendment_sources(
                        o32_financial_amendment)
                except Exception as exc:
                    raise ValueError("financial_amendment_invalid: exact O32 source bundle required") from exc
            state = self._read()
            current = state.get("active_cost_source")
            raw_sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
            cal_source = cal_authority = cal_snapshot = cal_plan = cal_request = None
            cal_card = cal_baseline = None
            replacement_source = replacement_baseline = replacement_decision = None
            replacement_authority = replacement_card = replacement_snapshot = None
            replacement_plan = replacement_request = None
            cal_replacement_record = None
            day_source = day_authority = day_snapshot = day_plan = day_request = day_card = day_baseline = None
            if day_financial_amendment is not None:
                day_context = _validated_day_current_history_funding(
                    day_financial_amendment, financial_plans, inputs, self.scope_id, self.utc_now())
                (day_source, day_baseline, day_authority, day_card,
                 day_snapshot, day_plan, day_request) = day_context
                grant_id = day_snapshot.get("day_grant_identity_sha256")
                intent = {"grant_identity_sha256": grant_id,
                    "operator_scope_sha256": day_source.sha256,
                    "financial_authorization_sha256": day_authority.sha256,
                    "normalized_cost_sha256": inputs.payload_sha256}
                prior_day = [row.get("day_current_history_funding")
                    for row in state.get("source_history", []) if isinstance(row, Mapping)
                    and isinstance(row.get("day_current_history_funding"), Mapping)]
                if prior_day:
                    if (len(prior_day) == 1 and prior_day[0].get("intent") == intent
                            and current and current.get("sha256") == inputs.payload_sha256
                            and current.get("day_current_history_funding") == prior_day[0]):
                        return state
                    raise ValueError("financial_day_grant_consumed")
                if (state.get("scope_id") != self.scope_id
                        or state.get("revision") != day_baseline["revision"]
                        or raw_sha != day_baseline["sha256"]):
                    raise ValueError("ledger snapshot changed; refresh DAY funding reconciliation")
                if state.get("cleanup_open") or state.get("cleanup_blocked") or state.get("budget_blocked"):
                    raise ValueError("DAY funding requires a fully closed ledger")
            if cal_financial_amendment is not None:
                cal_context = _validated_cal_current_history_funding(
                    cal_financial_amendment, financial_plans, inputs, self.scope_id, self.utc_now())
                (cal_source, cal_baseline, cal_authority, cal_card,
                 cal_snapshot, cal_plan, cal_request) = cal_context
                intent = {"source_sha256": cal_source.sha256,
                    "financial_authorization_sha256": cal_authority.sha256,
                    "normalized_cost_sha256": inputs.payload_sha256}
                prior_cal = [row.get("cal_current_history_funding")
                    for row in state.get("source_history", []) if isinstance(row, Mapping)
                    and isinstance(row.get("cal_current_history_funding"), Mapping)]
                if prior_cal:
                    if (len(prior_cal) == 1 and prior_cal[0].get("intent") == intent
                            and current and current.get("sha256") == inputs.payload_sha256
                            and current.get("cal_current_history_funding") == prior_cal[0]):
                        return state
                    raise ValueError("financial_amendment_invalid: CAL funding source is already consumed")
                if (state.get("scope_id") != "thesis-primary"
                        or state.get("revision") != cal_baseline["revision"]
                        or raw_sha != cal_baseline["sha256"]):
                    raise ValueError("ledger snapshot changed; refresh CAL funding reconciliation")
            replacement_history_prepared = False
            if cal_replacement_financial_decision is not None:
                cal_replacement_context = _validated_cal_replacement_funding(
                    cal_replacement_financial_decision, financial_plans, inputs,
                    self.scope_id, self.utc_now())
                (replacement_source, replacement_baseline, replacement_decision,
                 replacement_authority, replacement_card, replacement_snapshot,
                 replacement_plan, replacement_request) = cal_replacement_context
                intent = {"authority_sha256": replacement_authority.sha256,
                    "predecessor_reservation_id": replacement_decision.predecessor_reservation_id,
                    "closed_ledger_revision": replacement_baseline["revision"],
                    "closed_ledger_sha256": replacement_baseline["sha256"]}
                replacement_rows = [row.get("cal_replacement_funding")
                    for row in state.get("source_history", []) if isinstance(row, Mapping)
                    and isinstance(row.get("cal_replacement_funding"), Mapping)]
                if replacement_rows:
                    record = replacement_rows[0]
                    if (len(replacement_rows) == 1 and record.get("intent") == intent
                            and record.get("source") == replacement_source.model_dump(mode="json")
                            and record.get("normalized_cost_sha256") == inputs.payload_sha256
                            and record.get("financial_authorization_sha256") == replacement_authority.sha256
                            and current and current.get("sha256") == inputs.payload_sha256
                            and current.get("cal_replacement_funding") == record):
                        return state
                    raise ValueError("financial_amendment_invalid: CAL replacement funding intent is already consumed")
                if (state.get("scope_id") != "thesis-primary"
                        or state.get("revision") != replacement_baseline["revision"]
                        or raw_sha != replacement_baseline["sha256"]):
                    raise ValueError("ledger snapshot changed; refresh the CAL replacement decision")
                predecessor_id = replacement_decision.predecessor_reservation_id
            if working_source is not None:
                working_source, working_card, working_pair_snapshot = _validated_continuation_working_allocation(
                    financial_plans, inputs, self.scope_id, self.utc_now())
            if current and current.get("sha256") == inputs.payload_sha256:
                if working_source is not None:
                    authority_sha = working_pair_snapshot.get("authority", {}).get("sha256")
                    stage_id = working_pair_snapshot.get("stage_id")
                    matching_intent = [row for row in state.get("source_history", [])
                        if isinstance(row, Mapping)
                        and isinstance(row.get("continuation_working_allocation"), Mapping)
                        and row["continuation_working_allocation"].get("source_sha256") == working_source.sha256
                        and row["continuation_working_allocation"].get("intent", {}).get("authority_sha256")
                            == authority_sha
                        and row["continuation_working_allocation"].get("intent", {}).get("stage_id")
                            == stage_id
                        and row.get("sha256") == inputs.payload_sha256]
                    if matching_intent:
                        return state
                elif cal_context is None and cal_replacement_context is None and day_context is None:
                    return state
            if working_source is not None:
                # A same-source, same-intent replay is recognized above using
                # the persisted standing record. Every first application or
                # mismatched intent still requires the exact original baseline.
                from .financial_controls import validate_continuation_working_allocation_baseline
                try:
                    validate_continuation_working_allocation_baseline(working_source,
                        state=state, raw_sha256=raw_sha, scope_id=self.scope_id)
                except FinancialError:
                    raise ValueError("ledger snapshot changed or correction receipt is invalid; refresh the standing-allocation Source") from None
            if o32_source is not None:
                o32_payload = o32_source.json()
                expected_ledger = o32_payload.get("current_closed_ledger", {})
                if (state.get("revision") != expected_ledger.get("revision")
                        or raw_sha != expected_ledger.get("sha256")
                        or state.get("scope_id") != "thesis-primary"):
                    raise ValueError("ledger snapshot changed; refresh O32 funding reconciliation")
            new_funding = inputs.payload.get("funding", {})
            consumed: dict[str, Decimal] = {}
            for rec in state["reservations"].values():
                for bucket, amount in rec.get("funding_moves", {}).items():
                    released = _decimal(rec.get("released_by_bucket", {}).get(bucket, "0"))
                    consumed[bucket] = consumed.get(bucket, Decimal("0")) + max(_decimal(amount)-released, Decimal("0"))
            updated = {}
            incremental_funding: dict[str, Decimal] = {}
            for bucket in {"primary", "replacements", "tax", "uncertainty", "optional"}:
                target = _decimal(new_funding.get(bucket, "0"))
                old_total = consumed.get(bucket, Decimal("0")) + _decimal(
                    state.get("funding_remaining", {}).get(bucket, "0"))
                incremental_funding[bucket] = max(target - old_total, Decimal("0"))
                remaining = target - consumed.get(bucket, Decimal("0"))
                if remaining < 0:
                    raise ValueError("budget_exhausted: revised source is below preserved commitments")
                if remaining > 0 or bucket in new_funding:
                    updated[bucket] = str(remaining)
            if day_financial_amendment is not None:
                planned_by_bucket: dict[str, Decimal] = {}
                _total, exact_buckets, _support = _validate_cost_envelopes(day_plan, day_request)
                planned_by_bucket.update(exact_buckets)
                prior_free = {bucket: _decimal(state.get('funding_remaining', {}).get(bucket, '0'))
                    for bucket in ('primary', 'replacements', 'tax', 'uncertainty', 'optional')}
                incremental_funding = {bucket: max(
                    planned_by_bucket.get(bucket, Decimal('0')) - prior_free[bucket], Decimal('0'))
                    for bucket in prior_free}
                updated = {bucket: str(prior_free[bucket] + incremental_funding[bucket])
                    for bucket in prior_free if prior_free[bucket] + incremental_funding[bucket] > 0
                    or bucket in state.get('funding_remaining', {})}
                remaining_by_bucket = _funding_remaining_after_pair(updated, planned_by_bucket)
                check_shared_finances(state, day_snapshot,
                    remaining_usd=sum(remaining_by_bucket.values(), Decimal('0')))
            if cal_financial_amendment is not None:
                # A CAL top-up may add only its reviewed increment. It cannot
                # withdraw, reset, or omit any previously free bucket balance.
                for bucket in ("primary", "replacements", "tax", "uncertainty", "optional"):
                    prior_free = _decimal(state.get("funding_remaining", {}).get(bucket, "0"))
                    if bucket not in new_funding:
                        if prior_free:
                            updated[bucket] = str(prior_free)
                    elif _decimal(updated.get(bucket, "0")) < prior_free:
                        raise ValueError("financial_amendment_invalid: CAL cannot withdraw existing free funding")
            if cal_replacement_financial_decision is not None:
                # Preserve every old free bucket and add only the exact USD
                # shortfall required by the new three-provider cost envelope.
                planned_by_bucket: dict[str, Decimal] = {}
                for plan, request in financial_plans:
                    _rounded_total, exact_buckets, _support = _validate_cost_envelopes(plan, request)
                    for bucket, value in exact_buckets.items():
                        planned_by_bucket[bucket] = planned_by_bucket.get(bucket, Decimal("0")) + value
                current_free = {bucket: _decimal(state.get("funding_remaining", {}).get(bucket, "0"))
                    for bucket in ("primary", "replacements", "tax", "uncertainty", "optional")}
                expected_shortfall = {bucket: max(planned_by_bucket.get(bucket, Decimal("0"))
                    - current_free[bucket], Decimal("0")) for bucket in current_free}
                if incremental_funding != expected_shortfall:
                    raise ValueError("financial_amendment_invalid: CAL replacement may fund only the actual cost shortfall")
                for bucket in current_free:
                    if bucket not in new_funding:
                        if current_free[bucket]:
                            updated[bucket] = str(current_free[bucket])
                    elif _decimal(updated.get(bucket, "0")) < current_free[bucket]:
                        raise ValueError("financial_amendment_invalid: CAL replacement cannot withdraw existing free funding")
                remaining_after_replacement = _funding_remaining_after_pair(updated, planned_by_bucket)
                decision_intent = {"authority_sha256": replacement_authority.sha256,
                    "predecessor_reservation_id": replacement_decision.predecessor_reservation_id,
                    "closed_ledger_revision": replacement_baseline["revision"],
                    "closed_ledger_sha256": replacement_baseline["sha256"]}
                cal_replacement_record = {"source": replacement_source.model_dump(mode="json"),
                    "intent": decision_intent,
                    "financial_authorization_sha256": replacement_authority.sha256,
                    "normalized_cost_sha256": inputs.payload_sha256,
                    "incremental_funding_usd": {key: str(value)
                        for key, value in incremental_funding.items()},
                    "required_cost_usd": {key: str(planned_by_bucket.get(key, Decimal("0")))
                        for key in current_free},
                    "no_reserve_release_or_hold_reset": True}
                # Check the new typed decision with the normal high-water finance
                # calculation. The old CAL09 exposure remains in this state.
                probe_source = {"path": inputs.source_path, "sha256": inputs.payload_sha256,
                    "source_sha256": inputs.source_sha256,
                    "cal_replacement_funding": cal_replacement_record}
                probe_history = {**probe_source, "review_evidence_id": review_evidence["evidence_id"]}
                probe_state = {**state, "funding_remaining": {key: str(value)
                    for key, value in updated.items()},
                    "active_cost_source": probe_source,
                    "source_history": [*state.get("source_history", []), probe_history]}
                check_shared_finances(probe_state, replacement_snapshot,
                    remaining_usd=sum(remaining_after_replacement.values(), Decimal("0")))
            if working_source is not None:
                from .financial_controls import validate_continuation_working_allocation_funding
                try:
                    validate_continuation_working_allocation_funding(incremental_funding)
                except FinancialError as exc:
                    raise ValueError("financial_funding_limit_exceeded: standing allocation " + exc.reason) from None
                authority_sha = working_pair_snapshot.get("authority", {}).get("sha256")
                stage_id = working_pair_snapshot.get("stage_id")
                if not isinstance(authority_sha, str) or not isinstance(stage_id, str):
                    raise ValueError("financial_amendment_invalid: DRAFT intent identity missing")
                working_history = [row.get("continuation_working_allocation")
                    for row in state.get("source_history", []) if isinstance(row, Mapping)
                    and isinstance(row.get("continuation_working_allocation"), Mapping)
                    and row["continuation_working_allocation"].get("source_sha256") == working_source.sha256]
                intent = {"authority_sha256": authority_sha, "stage_id": stage_id}
                if any(row.get("intent") == intent for row in working_history):
                    raise ValueError("financial_amendment_invalid: funding intent already reconciled")
                if any(row.get("cost_source_sha256") == inputs.payload_sha256
                        for row in working_history):
                    raise ValueError("financial_amendment_invalid: cost Source already used by another funding intent")
                if not working_history:
                    # The exact baseline and any prior correction events were
                    # verified above while the production ledger lock is held.
                    pass
                else:
                    raise ValueError("financial_amendment_invalid: only the first standing allocation is qualified")
                # The production shared-finance calculation is the locked EUR1000
                # high-water check before this funding mutation, using the actual
                # generated DRAFT snapshot and retained historical maxima.
                planned_by_bucket: dict[str, Decimal] = {}
                for plan, request in financial_plans:
                    _rounded_total, exact_buckets, _support = _validate_cost_envelopes(plan, request)
                    for bucket, value in exact_buckets.items():
                        planned_by_bucket[bucket] = planned_by_bucket.get(bucket, Decimal("0")) + value
                remaining_by_bucket = _funding_remaining_after_pair(updated, planned_by_bucket)
                after_pair_free_usd = sum(remaining_by_bucket.values(), Decimal("0"))
                check_shared_finances(state, working_pair_snapshot,
                    remaining_usd=after_pair_free_usd)
            if day_financial_amendment is not None:
                pass
            elif o32_source is not None:
                from .financial_controls import validate_o32_incremental_funding
                try:
                    validate_o32_incremental_funding(incremental_funding)
                except FinancialError as exc:
                    raise ValueError("financial_funding_limit_exceeded: O32 " + exc.reason) from None
            elif cal_source is not None:
                if (any(incremental_funding[bucket] > _CAL_CURRENT_HISTORY_FUNDING_USD[bucket]
                        for bucket in _CAL_CURRENT_HISTORY_FUNDING_USD)
                        or sum(incremental_funding.values(), Decimal("0")) > Decimal("7.5585")):
                    raise ValueError("financial_funding_limit_exceeded: CAL incremental funding exceeds its exact source")
                _rounded_total, exact_buckets, _support = _validate_cost_envelopes(
                    cal_plan, cal_request)
                remaining_after_cal = _funding_remaining_after_pair(updated, exact_buckets)
                # This is the exact paid-plan snapshot returned by the typed
                # validator above; shared headroom is recomputed against retained
                # commitments while the source and ledger locks are both active.
                check_shared_finances(state, cal_snapshot,
                    remaining_usd=sum(remaining_after_cal.values(), Decimal("0")))
            elif (working_source is None and cal_replacement_context is None and day_context is None
                    and raw_sha in {"4eaf460e2311c2b0fbda4e41ff284a9684783b5c888616c5dc405ca8254b7336",
                              "d2bed458fcb3ac25e512dd01f04ed6d9514e5cdb78e54ae32874291dd1f59b3c"}
                    and any(value > 0 for value in incremental_funding.values())):
                raise ValueError("financial_amendment_invalid: source-bound O32/standing allocation Source required")
            elif (working_source is None and cal_replacement_context is None and day_context is None
                    and any(value > 0 for value in incremental_funding.values())
                    and any(isinstance(row, Mapping)
                        and isinstance(row.get("o32_financial_amendment"), Mapping)
                        for row in state.get("source_history", []))):
                raise ValueError("financial_amendment_invalid: O32-descended funding requires a standing Source")
            if working_source is not None:
                funding_buckets = ("primary", "replacements", "tax", "uncertainty", "optional")
                funding_before = {key: _decimal(state.get("funding_remaining", {}).get(key, "0"))
                    for key in funding_buckets}
            state["funding_remaining"] = updated
            source_record = {"path": inputs.source_path, "sha256": inputs.payload_sha256,
                "source_sha256": inputs.source_sha256}
            history_record = {**source_record, "review_evidence_id": review_evidence["evidence_id"]}
            if o32_source_refs is not None:
                source_record["o32_financial_amendment"] = {
                    key: value.model_dump() for key, value in o32_source_refs.items()}
                history_record["o32_financial_amendment"] = {
                    key: value.model_dump() for key, value in o32_source_refs.items()}
            if working_source is not None:
                funding_after = {key: _decimal(updated.get(key, "0")) for key in funding_buckets}
                standing_record = {"source_sha256": working_source.sha256,
                    "intent": {"authority_sha256": authority_sha, "stage_id": stage_id},
                    "baseline_ledger_sha256": working_source.json()["current_closed_ledger"]["sha256"],
                    "cost_source_sha256": inputs.payload_sha256,
                    "incremental_funding_usd": {key: str(value)
                        for key, value in incremental_funding.items()},
                    "funding_before_usd": {key: str(value) for key, value in funding_before.items()},
                    "funding_after_reconciliation_usd": {key: str(value)
                        for key, value in funding_after.items()},
                    "unused_funding_withdrawn_usd": {key: str(max(
                        funding_before.get(key, Decimal("0")) - funding_after.get(key, Decimal("0")),
                        Decimal("0"))) for key in set(funding_before) | set(funding_after)}}
                source_record["continuation_working_allocation"] = standing_record
                history_record["continuation_working_allocation"] = standing_record
            if day_source is not None:
                funding_buckets = ("primary", "replacements", "tax", "uncertainty", "optional")
                funding_before = (dict(prior_free) if day_source is not None else
                    {key: _decimal(state.get("funding_remaining", {}).get(key, "0"))
                     for key in funding_buckets})
                funding_after = {key: _decimal(updated.get(key, "0")) for key in funding_buckets}
                day_record = {"operator_scope_source": day_source.model_dump(),
                    "intent": {"grant_identity_sha256": day_snapshot["day_grant_identity_sha256"],
                        "operator_scope_sha256": day_source.sha256,
                        "financial_authorization_sha256": day_authority.sha256,
                        "normalized_cost_sha256": inputs.payload_sha256},
                    "baseline_ledger": day_baseline,
                    "incremental_funding_usd": {key: str(value) for key, value in incremental_funding.items()},
                    "funding_before_usd": {key: str(value) for key, value in funding_before.items()},
                    "funding_after_reconciliation_usd": {key: str(value) for key, value in funding_after.items()},
                    "no_reserve_release_or_hold_reset": True}
                source_record["day_current_history_funding"] = day_record
                history_record["day_current_history_funding"] = day_record
            if cal_source is not None:
                cal_record = {"source": cal_source.model_dump(),
                    "intent": {"source_sha256": cal_source.sha256,
                        "financial_authorization_sha256": cal_authority.sha256,
                        "normalized_cost_sha256": inputs.payload_sha256},
                    "baseline_ledger": cal_baseline,
                    "incremental_funding_usd": {key: str(value)
                        for key, value in incremental_funding.items()},
                    "no_reserve_release_or_hold_reset": True}
                source_record["cal_current_history_funding"] = cal_record
                history_record["cal_current_history_funding"] = cal_record
            if cal_replacement_financial_decision is not None:
                source_record["cal_replacement_funding"] = cal_replacement_record
                history_record["cal_replacement_funding"] = cal_replacement_record
            state["active_cost_source"] = source_record
            state["source_history"].append(history_record)
            self._write(state)
            return state
        finally: _release_ledger_lock(fd)

    def reconcile_week_funding(self, inputs: CostInputs, *, week_authority: Mapping[str, Any],
                               expected_closed_ledger: Mapping[str, Any],
                               financial_plans: Sequence[tuple[Any, Any]]) -> Mapping[str, Any]:
        """Apply one explicit additive funding top-up for a fully approved WEEK.

        This entry point is intentionally separate from activation and reserve:
        it accepts only a validated whole-campaign authority plus all 56 typed
        plans, verifies the closed-ledger byte/revision anchor under the ledger
        lock, and adds only a derived shortfall. It never resets prior funding
        or reservation history.
        """
        inputs = _validated_cost_inputs(inputs)
        required_authority = {"document", "path", "sha256", "scope", "scope_sha256",
            "financial_source_path", "financial_source_sha256", "approved_project_ceiling_eur",
            "workflow_lifetime_cap_seconds", "ledger_source_identity", "financial_freshness_policy",
            "validity"}
        if (not isinstance(week_authority, Mapping) or set(week_authority) != required_authority
                or not isinstance(week_authority.get("document"), Mapping)
                or not isinstance(week_authority.get("scope"), Mapping)
                or not isinstance(expected_closed_ledger, Mapping)
                or set(expected_closed_ledger) != {"revision", "sha256"}
                or type(expected_closed_ledger.get("revision")) is not int
                or not re.fullmatch(r"[0-9a-f]{64}", str(expected_closed_ledger.get("sha256", "")))
                or not isinstance(financial_plans, Sequence) or len(financial_plans) != 56):
            raise ValueError("financial_week_funding_invalid: exact authority, closed baseline and 56 plans required")
        document = week_authority["document"]
        if (document.get("authority_type") != "paired-week-full-campaign-v2"
                or document.get("approval_status") != "approved"
                or document.get("cost_input_sha256") != inputs.payload_sha256
                or document.get("financial_source_sha256") != week_authority.get("financial_source_sha256")
                or week_authority.get("scope_sha256") != document.get("campaign_scope_sha256")):
            raise ValueError("financial_week_funding_invalid: authority does not bind this exact cost input/scope")
        from .financial_controls import FinancialAuthorization, financial_binding, provider_liability
        week_financial_scope = document.get("week_financial_scope")
        scope_source = week_financial_scope.get("source") if isinstance(week_financial_scope, Mapping) else None
        if not isinstance(scope_source, Mapping):
            raise ValueError("financial_week_funding_invalid: complete source-bound WEEK financial scope required")
        card_source_path = week_authority["financial_source_path"]
        card_source_sha = week_authority["financial_source_sha256"]
        if (not isinstance(card_source_path, str) or not re.fullmatch(r"[0-9a-f]{64}", str(card_source_sha))
                or hashlib.sha256(Path(card_source_path).read_bytes()).hexdigest() != card_source_sha):
            raise ValueError("financial_week_funding_invalid: exact paid card source is unavailable or changed")
        card = FinancialAuthorization.model_validate_json(Path(card_source_path).read_bytes())
        scope_doc = card.week_scope_source._json_for_validation() if card.week_scope_source is not None else {}
        if (card.stage_id != document.get("stage_id") or card.batch_id != scope_doc.get("batch_id")
                or card.ledger_scope_id != self.scope_id or card.week_scope_source is None
                or card.week_scope_source.model_dump(mode="json") != scope_source
                or card.price.sha256 != inputs.payload_sha256 or len(card.entries) != 56
                or card.approved_run_count != 168
                or Decimal(str(card.caps.project_eur)) != Decimal(str(week_authority["approved_project_ceiling_eur"]))
                or Decimal(str(card.caps.project_eur)) > Decimal("1010")):
            raise ValueError("financial_week_funding_invalid: paid card is outside the approved whole-WEEK scope")
        authority_path = Path(str(week_authority["path"]))
        authority_raw = authority_path.read_bytes()
        if hashlib.sha256(authority_raw).hexdigest() != week_authority["sha256"]:
            raise ValueError("financial_week_funding_stale: approved authority changed")
        authority_document = json.loads(authority_raw)
        if authority_document != dict(document):
            raise ValueError("financial_week_funding_invalid: validated authority DTO differs from source bytes")
        decision_path = Path(str(document.get("decision_source_path", "")))
        if (decision_path.is_symlink() or not decision_path.is_file()
                or hashlib.sha256(decision_path.read_bytes()).hexdigest()
                    != document.get("decision_source_sha256")):
            raise ValueError("financial_week_funding_stale: human decision source changed")
        decision = json.loads(decision_path.read_text(encoding="utf-8"))
        if (decision.get("decision") != "approved"
                or decision.get("authority_id") != document.get("authority_id")
                or decision.get("stage_id") != document.get("stage_id")
                or decision.get("draft_sha256") != document.get("draft_sha256")
                or decision.get("week_financial_scope") != week_financial_scope):
            raise ValueError("financial_week_funding_invalid: human decision does not bind this WEEK scope")
        approved_entries = {digest(row) for row in card.entries}
        observed_bindings: set[str] = set()
        raw_planned_by_bucket = {bucket: Decimal(0) for bucket in
            ("primary", "replacements", "tax", "uncertainty", "optional")}
        provider_gross = {provider: Decimal(0) for provider in card.caps.providers_eur}
        rate = amount(card.fx.conservative_eur_per_unit) * (1 + amount(card.fx_card_fee_rate))
        week_gross = Decimal(0)
        rounded_provider_total = Decimal(0)
        for plan, request in financial_plans:
            if (getattr(plan, "execution_scope", None) != "paid_request"
                    or getattr(getattr(plan, "costs", None), "payload_sha256", None) != inputs.payload_sha256
                    or getattr(plan.costs, "source_path", None) != inputs.source_path
                    or str(getattr(request, "mode", "")).rsplit(".", 1)[-1].lower() != "short_study"):
                raise ValueError("financial_week_funding_invalid: every plan must be a paid WEEK request on this source")
            binding = financial_binding(plan, request)
            binding_hash = digest(binding)
            if binding_hash not in approved_entries or binding_hash in observed_bindings:
                raise ValueError("financial_week_funding_invalid: plan binding is unapproved or duplicated")
            observed_bindings.add(binding_hash)
            _total, raw_buckets, _support = _validate_cost_envelopes(plan, request)
            rounded_provider_total += _total
            for bucket, value in raw_buckets.items():
                raw_planned_by_bucket[bucket] += value
            for provider, envelope in plan.cost_envelopes.items():
                cost = provider_liability(envelope["components"], rate, amount(card.fixed_fees_eur))
                provider_gross[provider] += cost
                week_gross += cost
        if observed_bindings != approved_entries:
            raise ValueError("financial_week_funding_invalid: supplied plans do not cover the exact 56 approved entries")
        planned_by_bucket = _week_funding_with_rounding(raw_planned_by_bucket,
            rounded_provider_total)
        declared_funding = {bucket: _decimal(inputs.payload.get("funding", {}).get(bucket, "0"))
            for bucket in planned_by_bucket}
        if declared_funding != planned_by_bucket:
            raise ValueError("financial_week_funding_invalid: frozen cost funding does not equal the derived 56-entry plan")
        if (week_gross != amount(scope_doc.get("provider_stage_total_eur"))
                or provider_gross != {key: amount(value) for key, value in scope_doc.get("provider_stage_costs_eur", {}).items()}
                or week_gross + amount(scope_doc.get("new_week_archive_eur")) != amount(scope_doc.get("case_total_eur"))
                or amount(scope_doc.get("case_total_eur")) > Decimal(str(week_authority["approved_project_ceiling_eur"]))):
            raise ValueError("financial_week_funding_invalid: derived provider plus archive case differs from approval")
        fd = self._lock()
        try:
            state = self._read()
            raw_sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
            intent = {"week_authority_sha256": week_authority["sha256"],
                "financial_source_sha256": card_source_sha, "cost_input_sha256": inputs.payload_sha256,
                "baseline_revision": expected_closed_ledger["revision"],
                "baseline_sha256": expected_closed_ledger["sha256"]}
            prior = [row.get("week_current_history_funding") for row in state.get("source_history", [])
                if isinstance(row, Mapping) and isinstance(row.get("week_current_history_funding"), Mapping)]
            current = state.get("active_cost_source")
            if prior:
                if (len(prior) == 1 and prior[0].get("intent") == intent and current
                        and current.get("sha256") == inputs.payload_sha256
                        and current.get("week_current_history_funding") == prior[0]):
                    return state
                raise ValueError("financial_week_funding_consumed: a different WEEK funding intent already exists")
            card_path = Path(card_source_path)
            if (card_path.is_symlink() or not card_path.is_file()
                    or hashlib.sha256(card_path.read_bytes()).hexdigest() != card_source_sha):
                raise ValueError("financial_week_funding_stale: paid card source changed")
            if (state.get("scope_id") != self.scope_id
                    or state.get("revision") != expected_closed_ledger["revision"]
                    or raw_sha != expected_closed_ledger["sha256"]):
                raise ValueError("financial_week_funding_stale: closed ledger baseline changed")
            if (state.get("cleanup_open") or state.get("cleanup_blocked") or state.get("budget_blocked")
                    or any(row.get("cleanup_open") or row.get("launch_uncertain")
                        or row.get("financial_state_unresolved")
                        or row.get("ledger_reconciliation_required")
                        for row in state.get("reservations", {}).values())):
                raise ValueError("financial_week_funding_blocked: existing ledger is not fully closed")
            buckets = tuple(planned_by_bucket)
            prior_free = {bucket: _decimal(state.get("funding_remaining", {}).get(bucket, "0"))
                for bucket in buckets}
            updated, incremental, _ = _week_additive_funding(prior_free, planned_by_bucket)
            remaining_after = {bucket: updated[bucket] - raw_planned_by_bucket.get(bucket, Decimal(0))
                for bucket in buckets}
            if any(value < 0 for value in remaining_after.values()):
                raise ValueError("financial_week_funding_invalid: rounded funding does not cover raw component debits")
            snapshot = {"binding": {"mode": "short_study"},
                "shared_history_snapshot": card.shared_history_snapshot.model_dump(),
                "authority": {"path": card_source_path, "sha256": card_source_sha},
                "scope_id": self.scope_id, "batch_id": card.batch_id, "stage_id": card.stage_id,
                "caps": card.caps.model_dump(), "rate": str(rate), "gross_eur": str(week_gross),
                "cash_eur": str(week_gross),
                "providers_eur": {key: str(value) for key, value in provider_gross.items()},
                "external_gross_eur": card.other_gross_eur,
                "external_cash_eur": card.other_personal_cash_eur}
            check_shared_finances(state, snapshot,
                remaining_usd=sum(remaining_after.values(), Decimal(0)))
            record = {"intent": intent, "baseline_ledger": dict(expected_closed_ledger),
                "incremental_funding_usd": {key: str(value) for key, value in incremental.items()},
                "funding_before_usd": {key: str(value) for key, value in prior_free.items()},
                "funding_after_reconciliation_usd": {key: str(value) for key, value in updated.items()},
                "no_reserve_release_or_hold_reset": True}
            state["funding_remaining"] = {key: str(value) for key, value in updated.items()
                if value > 0 or key in state.get("funding_remaining", {})}
            source_record = {"path": inputs.source_path, "sha256": inputs.payload_sha256,
                "source_sha256": inputs.source_sha256, "week_current_history_funding": record}
            state["active_cost_source"] = source_record
            state["source_history"].append({**source_record, "review_evidence_id":
                f"week-approved-funding:{week_authority['sha256']}"})
            self._write(state)
            return state
        finally:
            _release_ledger_lock(fd)

    def reserve(self, request: ReservationRequest, *, plan: AdmissionPlan) -> AdmissionDecision:
        campaign = plan.resolved_campaign
        if (request.timing_profile != campaign.admission.timing_profile
                or request.workflow_profile != campaign.admission.workflow_profile):
            return AdmissionDecision("rejected", False, None, ("identity_mismatch",), 0)
        try:
            validate_timing_profile_allowance(request.timing_profile, plan.allowance,
                {Provider(p).value for p in request.selected_providers})
            validate_workflow_profile_allowance(request.workflow_profile, plan.allowance,
                {Provider(p).value for p in request.selected_providers})
        except ValueError:
            return AdmissionDecision("rejected", False, None, ("workflow_time_insufficient",), 0)
        if request.config_id != campaign.config_id or request.mode != campaign.mode or request.priority != campaign.admission.priority:
            return AdmissionDecision("rejected", False, None, ("identity_mismatch",), 0)
        if (request.lifetime_cap_seconds != campaign.admission.lifetime_cap_seconds
                or request.timing_profile != campaign.admission.timing_profile
                or request.workflow_profile != campaign.admission.workflow_profile):
            return AdmissionDecision("rejected", False, None, ("identity_mismatch",), 0)
        if request.timing_profile:
            if (request.experiment_id != campaign.experiment_id or request.context != campaign.context
                    or request.scenario != campaign.scenario
                    or request.config_sha256 != campaign.config_source.sha256
                    or request.resolved_sha256 != campaign.resolved_sha256):
                return AdmissionDecision("rejected", False, None, ("identity_mismatch",), 0)
        if {Provider(p) for p in request.selected_providers} != {Provider(p) for p in campaign.selected_providers}:
            return AdmissionDecision("rejected", False, None, ("identity_mismatch",), 0)
        if campaign.admission.cost_input_id != plan.costs.cost_input_id:
            return AdmissionDecision("rejected", False, None, ("source_mismatch",), 0)
        if request.workflow_profile is not None:
            profile_bindings = plan.costs.payload.get("workflow_profiles", [])
            if not any(isinstance(row, Mapping) and row.get("profile_id") == request.workflow_profile
                    for row in profile_bindings):
                return AdmissionDecision("rejected", False, None, ("source_mismatch",), 0)
        source_entry = campaign.schedule_entry.value
        if campaign.admission.requires_schedule:
            if source_entry is None or request.schedule_entry_id.value != source_entry.entry_id:
                return AdmissionDecision("rejected", False, None, ("identity_mismatch",), 0)
        elif request.schedule_entry_id.value is not None and source_entry is None:
            return AdmissionDecision("rejected", False, None, ("identity_mismatch",), 0)
        configured_hash = campaign.admission.cost_input_sha256.value
        if configured_hash is not None and configured_hash != plan.costs.source_sha256:
            return AdmissionDecision("rejected", False, None, ("source_mismatch",), 0)
        configured_estimate = campaign.admission.estimated_cost_usd.value
        if configured_estimate is not None and request.estimated_cost_usd.value != configured_estimate:
            return AdmissionDecision("rejected", False, None, ("source_mismatch",), 0)
        if request.source_sha256 != plan.costs.payload_sha256 or request.source_path != plan.costs.source_path:
            return AdmissionDecision("rejected", False, None, ("source_mismatch",), 0)
        try:
            envelope_total, envelope_buckets, envelope_support = _validate_cost_envelopes(plan, request)
        except ValueError as exc:
            reason = "source_mismatch" if "source_mismatch" in str(exc) else "cost_envelope_invalid"
            return AdmissionDecision("rejected", False, None, (reason,), 0)
        try:
            financial = validate_paid_financial_plan(plan, request, scope_id=self.scope_id,
                                                    now=self.utc_now())
        except FinancialError as exc:
            return AdmissionDecision("rejected", False, None, (exc.reason,), 0)
        reasons = []
        support_components: list[Decimal] = []
        if plan.execution_scope == "paid_request":
            if plan.costs.refresh_required: reasons.append("price_refresh_required")
            required = {ExperimentMode.ACCEPTANCE:{"f10_offline","paid_authorization","quota_review"},
                ExperimentMode.SHORT_STUDY:{"f10_offline","paid_authorization","quota_review","common_n","study_window"},
                ExperimentMode.CALIBRATION:{"f10_offline","paid_authorization","quota_review","calibration_authorized"},
                ExperimentMode.DIAGNOSTIC_DAY:{"f10_offline","paid_authorization","quota_review","common_n","diagnostic_day_authorized","size_export_review"}}[ExperimentMode(campaign.mode)]
            if ExperimentMode(campaign.mode) != ExperimentMode.ACCEPTANCE:
                required.add("paid_acceptance")
            if not required <= set(plan.prerequisites) or any(not isinstance(plan.prerequisites.get(k), Mapping) for k in required):
                reasons.append("prerequisite_pending")
            else:
                try:
                    for key in required: self._validate_gate_evidence(plan.prerequisites[key])
                    if "paid_acceptance" in required:
                        _validate_paid_acceptance_evidence(plan.prerequisites["paid_acceptance"], campaign)
                except (ValueError, OSError, KeyError, StopIteration):
                    reasons.append("prerequisite_pending")
            if plan.optional_reviewed is False and request.priority in {"P2", "P3"}: reasons.append("optional_review_required")
            for provider in request.selected_providers:
                support = plan.provider_support.get(Provider(provider).value)
                if (not support or not support.get("source_sha256")
                    or not ({"included_usd", "expiry_cost_included_usd"} & set(support))):
                    reasons.append("support_cost_missing")
                elif (support.get("source_sha256") != plan.costs.payload_sha256
                    or support.get("source_path") != plan.costs.source_path):
                    reasons.append("support_cost_missing")
                else:
                    try:
                        _hash(support["source_sha256"], "support source hash")
                        include_key = "expiry_cost_included_usd" if "expiry_cost_included_usd" in support else "included_usd"
                        support_amount = _decimal(support[include_key], "provider support inclusion")
                        # GCP's native STOP templates have an explicitly priced
                        # zero support line. The complete source envelope was
                        # re-read above; a missing/unpriced line is never zero.
                        if (not support["source_path"].strip()
                                or (support_amount == 0 and Provider(provider) != Provider.GCP)):
                            raise ValueError("support inclusion must be sourced and priced")
                        if Provider(provider) == Provider.AWS:
                            support_scope = plan.costs.payload.get("provider_support", {}).get("aws", {})
                            if (not support.get("expiry_input_id")
                                or support.get("expiry_input_sha256") != support_scope.get("sha256")
                                or _hash(support.get("expiry_input_sha256", ""), "provider support hash") != support_scope.get("sha256")
                                or not support.get("expiry_cost_regions")
                                or len(set(support["expiry_cost_regions"])) != len(support["expiry_cost_regions"])):
                                raise ValueError("AWS support evidence does not match its dated fixture")
                            per_region = _decimal(support_scope.get("per_region_usd"), "AWS support rate")
                            if support_amount < (per_region * len(support["expiry_cost_regions"])):
                                raise ValueError("AWS support inclusion undercounts selected regions")
                        if support_amount != envelope_support.get(Provider(provider).value):
                            raise ValueError("support inclusion differs from per-provider envelope")
                        support_components.append(support_amount)
                    except (KeyError, ValueError, AttributeError):
                        reasons.append("support_cost_missing")
        if request.priority in {"P2", "P3"}:
            if plan.execution_scope != "paid_request" or not plan.optional_reviewed or set(plan.funding) != {"optional"}:
                reasons.append("optional_review_required")
            required_optional = {"execution_review", "analysis_review", "budget_review", "primary_protection"}
            if not required_optional <= set(plan.optional_review_evidence):
                reasons.append("optional_review_required")
            else:
                try:
                    for key in required_optional:
                        self._validate_gate_evidence(plan.optional_review_evidence[key])
                except ValueError:
                    reasons.append("optional_review_required")
        elif "optional" in plan.funding:
            reasons.append("budget_exhausted")
        if campaign.mode in {ExperimentMode.SHORT_STUDY, ExperimentMode.DIAGNOSTIC_DAY} and campaign.admission.requires_common_n and campaign.benchmark.common_n.state != "frozen":
            reasons.append("calibration_pending")
        selected = {Provider(p).value for p in request.selected_providers}
        if set(plan.child_identities) != selected or set(plan.namespaces) != selected or set(plan.allowance.provider_leads_seconds) != selected:
            reasons.append("identity_mismatch")
        min_measurement = minimum_protocol_seconds(campaign.mode)
        if plan.allowance.stabilization_seconds != 60 or plan.allowance.measurement_shutdown_seconds <= 0 or plan.allowance.measurement_seconds < min_measurement + plan.allowance.measurement_shutdown_seconds:
            reasons.append("workflow_time_insufficient")
        if plan.allowance.completed_stages:
            reasons.append("workflow_time_insufficient")
        if campaign.admission.requires_schedule and campaign.scheduled_start is None:
            reasons.append("schedule_pending")
        if reasons:
            return AdmissionDecision("pending", False, None, tuple(sorted(set(reasons))), 0)
        fd = self._lock()
        try:
            state = self._read()
            if state.get("budget_blocked"):
                return AdmissionDecision("rejected", False, None, ("budget_exhausted",), state["revision"])
            if _o29_pair_accounting_incomplete(state):
                return AdmissionDecision("rejected", False, None,
                    ("accounting_pair_incomplete",), state["revision"])
            mode = ExperimentMode(campaign.mode)
            key = request.campaign_id if mode in {ExperimentMode.CALIBRATION, ExperimentMode.DIAGNOSTIC_DAY} or request.schedule_entry_id.value is None else request.schedule_entry_id.value
            plan_payload = {"scope": plan.execution_scope, "prerequisites": dict(plan.prerequisites),
                "funding": {k: str(v) for k,v in plan.funding.items()}, "children": dict(plan.child_identities),
                "config_source_sha256": campaign.config_source.sha256, "resolved_sha256": campaign.resolved_sha256,
                "schedule_entry": source_entry.model_dump(mode="json") if source_entry else None,
                "namespaces": dict(plan.namespaces), "allowance": {"registration":plan.allowance.registration_seconds,
                "provision":plan.allowance.provision_seconds,"readiness":plan.allowance.readiness_seconds,
                "stabilization":plan.allowance.stabilization_seconds,"measurement":plan.allowance.measurement_seconds,
                "shutdown":plan.allowance.measurement_shutdown_seconds,"retrieval":plan.allowance.retrieval_seconds,
                "cleanup":plan.allowance.cleanup_seconds,"source_id":plan.allowance.source_id,
                "provider_leads":dict(plan.allowance.provider_leads_seconds)},
                "provider_support":dict(plan.provider_support), "original_failure":plan.original_failure,
                "cost_envelopes":dict(plan.cost_envelopes), "financial": financial,
                "optional_reviewed":plan.optional_reviewed,"optional_review_evidence":dict(plan.optional_review_evidence),
                "observation_id":plan.observation_id,"scheduled_start":campaign.scheduled_start.isoformat() if campaign.scheduled_start else None}
            fingerprint = hashlib.sha256(json.dumps({"request": request.model_dump(mode="json"), "source": plan.costs.payload_sha256, "plan":plan_payload}, sort_keys=True, default=str).encode()).hexdigest()
            prior = state["claims"].get(key) or state.get("campaign_claims",{}).get(request.campaign_id)
            if prior:
                prior_evidence = ReservationEvidence.model_validate(prior["evidence"])
                prior_record = state["reservations"].get(prior_evidence.reservation_id.value, {})
                if prior_record.get("financial_terminal_state"):
                    return AdmissionDecision("rejected", False, None,
                        ("reservation_terminal",), state["revision"])
                if prior["fingerprint"] != fingerprint:
                    return AdmissionDecision("rejected", False, None, ("duplicate_conflict",), state["revision"])
                ev = prior_evidence
                return AdmissionDecision("reserved", False, ev, (), state["revision"])
            cal_replacement_events = [(event_id, event)
                for event_id, event in state.get("events", {}).items()
                if isinstance(event, Mapping) and isinstance(event.get("payload"), Mapping)
                and isinstance(event["payload"].get("cal_unused_replacement"), Mapping)]
            pending_cal_replacement = [(event_id, event) for event_id, event in cal_replacement_events
                if event["payload"]["cal_unused_replacement"].get("consumed_by") is None]
            if len(pending_cal_replacement) > 1:
                return AdmissionDecision("rejected", False, None,
                    ("financial_amendment_batch_consumed",), state["revision"])
            if pending_cal_replacement:
                _replacement_event_id, replacement_event = pending_cal_replacement[0]
                marker = replacement_event["payload"]["cal_unused_replacement"]
                try:
                    source_payload = Source(path=marker["source_path"],
                        sha256=marker["source_sha256"]).json()
                    replacement = source_payload["replacement"]
                    from .financial_controls import digest as financial_digest
                    binding = financial.get("binding", {}) if isinstance(financial, Mapping) else {}
                    eligible = (financial is not None
                        and financial_digest(binding) == marker.get("candidate_binding_sha256")
                        and replacement.get("candidate_binding_sha256") == marker.get("candidate_binding_sha256")
                        and replacement.get("run_ids") == dict(plan.child_identities)
                        and replacement.get("namespaces") == dict(plan.namespaces)
                        and replacement.get("cost_input", {}).get("sha256") == plan.costs.payload_sha256
                        and replacement.get("cost_input", {}).get("path") == plan.costs.source_path
                        and replacement.get("config", {}).get("sha256") == campaign.config_source.sha256
                        and replacement.get("funding_by_bucket") == {
                            key: str(value) for key, value in plan.funding.items()}
                        and replacement.get("stage_id") == financial.get("stage_id")
                        and replacement.get("entry_id") == "CAL-S1"
                        and campaign.mode == ExperimentMode.CALIBRATION
                        and campaign.admission.workflow_profile == "all_cloud_calibration_v1"
                        and campaign.admission.lifetime_cap_seconds == 5100
                        and {Provider(p) for p in request.selected_providers}
                            == {Provider.AWS, Provider.AZURE, Provider.GCP})
                except (ValueError, KeyError, TypeError, ValidationError, FinancialError):
                    eligible = False
                if not eligible:
                    return AdmissionDecision("rejected", False, None,
                        ("financial_amendment_batch_consumed",), state["revision"])
            active_source = state.get("active_cost_source")
            if active_source and (active_source.get("path") != plan.costs.source_path or active_source.get("sha256") != plan.costs.payload_sha256):
                return AdmissionDecision("rejected", False, None, ("source_mismatch",), state["revision"])
            if campaign.admission.requires_schedule and _utc(self.utc_now()) >= _utc(campaign.scheduled_start):
                return AdmissionDecision("missed", False, None, ("slot_missed",), state["revision"])
            if state.get("cleanup_blocked"):
                return AdmissionDecision("rejected", False, None, ("cleanup_open",), state["revision"])
            current_spent = sum((_decimal(v.get("incurred_usd", "0")) for v in state["reservations"].values()), Decimal("0"))
            current_active = sum((max(_decimal(v["reserved_cost_usd"]) - _decimal(v.get("incurred_usd", "0")) - _decimal(v.get("released_usd", "0")), Decimal("0")) for v in state["reservations"].values()), Decimal("0"))
            unresolved_prior = bool(state.get("cleanup_blocked")) or any(
                v.get("cleanup_open") and v.get("session") != self.controller_session_id for v in state["reservations"].values())
            if (request.incurred_cost_usd.value is not None and _decimal(request.incurred_cost_usd.value) != current_spent
                or request.active_reserved_usd.value is not None and _decimal(request.active_reserved_usd.value) != current_active
                or request.outstanding_cleanup != unresolved_prior):
                return AdmissionDecision("rejected", False, None, ("source_mismatch",), state["revision"])
            namespaces = set(plan.namespaces.values())
            if any(namespaces & set(record.get("plan", {}).get("namespaces", {}).values()) for record in state["reservations"].values()):
                return AdmissionDecision("rejected", False, None, ("identity_mismatch",), state["revision"])
            replacement_of = None
            context = str(getattr(campaign.context, "value", campaign.context))
            funding_buckets=set(plan.funding)
            if request.priority in {"P0","P1"} and context != "replacement" and not funding_buckets <= {"primary","tax","uncertainty"}:
                return AdmissionDecision("rejected",False,None,("budget_exhausted",),state["revision"])
            if context == "replacement" and not funding_buckets <= {"replacements","tax","uncertainty"}:
                return AdmissionDecision("rejected",False,None,("budget_exhausted",),state["revision"])
            if request.priority in {"P2","P3"} and funding_buckets != {"optional"}:
                return AdmissionDecision("rejected",False,None,("optional_review_required",),state["revision"])
            if context == "replacement":
                failure = plan.original_failure or {}
                replaced_run = campaign.replacement_context.replaces_run_id if campaign.replacement_context else None
                provider = replaced_run.rsplit("-", 1)[-1] if replaced_run else ""
                replacement_of = failure.get("original_reservation_id")
                original = state["reservations"].get(replacement_of)
                failed_attempt = original.get("failures_by_provider", {}).get(provider, {}) if original else {}
                failure_event = state.get("events", {}).get(failure.get("failure_event_id"), {})
                failure_payload = failure_event.get("payload", {})
                if ExperimentMode(campaign.mode) != ExperimentMode.SHORT_STUDY or not original or original.get("context") == "replacement":
                    return AdmissionDecision("rejected", False, None, ("identity_mismatch",), state["revision"])
                if (not failed_attempt or failed_attempt.get("run_id") != replaced_run or failure.get("failed_run_id") != replaced_run
                    or failure.get("failed_provider") != provider
                    or not failure_event or failure_payload.get("reservation_id") != replacement_of
                    or failure_payload.get("provider") != provider
                    or failure_payload.get("source_sha256") != failure.get("failure_source_sha256")
                    or failure_payload.get("failure") != failed_attempt
                    or not campaign.replacement_context
                    or failed_attempt.get("observation_id") != campaign.replacement_context.observation_id
                    or failure.get("observation_id") != campaign.replacement_context.observation_id
                    or (plan.observation_id is not None and plan.observation_id != campaign.replacement_context.observation_id)):
                    return AdmissionDecision("rejected", False, None, ("prerequisite_pending",), state["revision"])
                if original.get("request", {}).get("mode") != ExperimentMode.SHORT_STUDY.value or original.get("request", {}).get("priority") not in {"P0", "P1"}:
                    return AdmissionDecision("rejected", False, None, ("identity_mismatch",), state["revision"])
                if original.get("cleanup_open") or replacement_of in state.get("cleanup_blocked", []):
                    return AdmissionDecision("rejected", False, None, ("cleanup_open",), state["revision"])
                if (selected != {provider} or not original or original.get("child_identities", {}).get(provider) != replaced_run
                    or plan.child_identities.get(provider) == replaced_run or original.get("replacement_claimed")):
                    return AdmissionDecision("rejected", False, None, ("duplicate_conflict",), state["revision"])
                if state.get("replacement_counts", {}).get(provider, 0) >= 3:
                    return AdmissionDecision("rejected", False, None, ("optional_review_required",), state["revision"])
            if any(v.get("cleanup_open") and v.get("session") != self.controller_session_id for v in state["reservations"].values()):
                return AdmissionDecision("rejected", False, None, ("controller_session_changed",), state["revision"])
            price = envelope_total
            if sum(support_components, Decimal("0")) > price:
                return AdmissionDecision("rejected", False, None, ("support_cost_missing",), state["revision"])
            if price <= 0 or not plan.funding:
                return AdmissionDecision("rejected", False, None, ("support_cost_missing",), state["revision"])
            if request.estimated_cost_usd.value is not None and _decimal(request.estimated_cost_usd.value).quantize(Decimal("0.0001"), rounding=ROUND_CEILING) != price:
                return AdmissionDecision("rejected", False, None, ("source_mismatch",), state["revision"])
            active = sum((max(_decimal(v["reserved_cost_usd"]) - _decimal(v.get("incurred_usd", "0")) - _decimal(v.get("released_usd", "0")), Decimal("0")) for v in state["reservations"].values()), Decimal("0"))
            spent = sum((_decimal(v.get("incurred_usd", "0")) for v in state["reservations"].values()), Decimal("0"))
            remaining = sum((_decimal(v) for v in state["funding_remaining"].values()), Decimal("0"))
            commitment = active + spent + remaining
            if legacy_usd_budget_exceeded(commitment, financial, now=self.utc_now()):
                return AdmissionDecision("rejected", False, None, ("budget_exhausted",), state["revision"])
            if financial is not None:
                try:
                    check_shared_finances(state, financial, remaining_usd=max(remaining-price, Decimal("0")))
                except (FinancialError, ValueError, KeyError, TypeError) as exc:
                    reason = exc.reason if isinstance(exc, FinancialError) else "financial_ledger_invalid"
                    return AdmissionDecision("rejected", False, None, (reason,), state["revision"])
            # Sample monotonic first: its original cap must end no later than
            # the UTC cap sampled afterwards. Reuse this one anchor for every
            # derived deadline instead of adding sequential read latency.
            cap_start = _duration(self.monotonic_now(), "monotonic activation")
            now = _utc(self.utc_now())
            deadline = min([now + timedelta(seconds=request.lifetime_cap_seconds)] + [now + timedelta(seconds=request.lifetime_cap_seconds - float(v)) for v in plan.allowance.provider_leads_seconds.values()])
            workflow_seconds = plan.allowance.fit_seconds(now=now, scheduled_start=campaign.scheduled_start)
            if workflow_seconds > request.lifetime_cap_seconds or workflow_seconds > (deadline-now).total_seconds():
                return AdmissionDecision("rejected", False, None, ("workflow_time_insufficient",), state["revision"])
            rid = hashlib.sha256(f"{self.scope_id}:{key}:{fingerprint}".encode()).hexdigest()[:32]
            evidence = ReservationEvidence(schema_version=2, campaign_id=request.campaign_id,
                timing_profile=request.timing_profile,
                workflow_profile=request.workflow_profile,
                reservation_id=Evidence[str](value=rid), state="reserved", reserved_cost_usd=Evidence[float](value=float(price)),
                cap_started_at=Evidence[datetime](value=now), expires_at=Evidence[datetime](value=now+timedelta(seconds=request.lifetime_cap_seconds)),
                cap_start_policy_id=StringEvidence(value="reservation-activation-before-provider-expiry"), source_path=request.source_path,
                source_sha256=request.source_sha256, reasons=[])
            rec = {"reservation_id": rid, "evidence": evidence.model_dump(mode="json"), "reserved_cost_usd": str(price), "incurred_usd": "0", "session": self.controller_session_id,
                   "cap_start_monotonic": cap_start, "cap_seconds": request.lifetime_cap_seconds,
                   "provider_trigger_monotonic": cap_start + min(request.lifetime_cap_seconds-float(v) for v in plan.allowance.provider_leads_seconds.values()),
                   "scheduled_start_monotonic": cap_start + max(0.0, (_utc(campaign.scheduled_start)-now).total_seconds()) if campaign.scheduled_start else None,
                   "allowance": workflow_seconds,
                   "funding_moves": {k: str(v) for k, v in plan.funding.items()},
                   "allowance_fields": {"registration_seconds":plan.allowance.registration_seconds,"provision_seconds":plan.allowance.provision_seconds,
                   "readiness_seconds":plan.allowance.readiness_seconds,"stabilization_seconds":plan.allowance.stabilization_seconds,
                   "measurement_seconds":plan.allowance.measurement_seconds,"measurement_shutdown_seconds":plan.allowance.measurement_shutdown_seconds,
                   "retrieval_seconds":plan.allowance.retrieval_seconds,"cleanup_seconds":plan.allowance.cleanup_seconds}, "cleanup_open": False,
            "request": request.model_dump(mode="json"), "provider_leads":dict(plan.allowance.provider_leads_seconds),
                   "provider_cleanup":{}, "provider_billing":{name:{"actual_usd":None,"estimate_usd":None,"final":False,"event_id":None} for name in selected},
                   "child_identities":dict(plan.child_identities), "plan": {"fingerprint": fingerprint,
                   "providers": [Provider(p).value for p in request.selected_providers], "support": plan.provider_support,
                   "cost_envelopes":dict(plan.cost_envelopes),"component_buckets":{k:str(v) for k,v in envelope_buckets.items()},
                   "namespaces":dict(plan.namespaces), "scheduled_start": campaign.scheduled_start.isoformat() if campaign.scheduled_start else None,
                   "effective_deadline": deadline.isoformat()}}
            # Activation precedes provider expiry registration; until sourced cleanup
            # proves absence, a controller restart must conservatively block launches.
            rec["cleanup_open"] = True
            rec["execution_scope"] = plan.execution_scope
            if financial is not None:
                rec["financial"] = financial
            if plan.execution_scope == "paid_request":
                rec["creation_quote_checked_at"] = {}
                rec["result_transfer"] = {provider: {
                    "payload_limit_bytes": transfer_terms(envelope)[0],
                    "protocol_overhead_allowance_bytes": transfer_terms(envelope)[1],
                    "debited_bytes": 0, "attempts": {}}
                    for provider, envelope in plan.cost_envelopes.items()}
            rec["provider_cleanup"] = {name: False for name in selected}
            state["cleanup_open"].append(rid)
            rec["context"] = str(getattr(campaign.context,"value",campaign.context))
            rec["replacement_context"] = campaign.replacement_context.model_dump(mode="json") if campaign.replacement_context else None
            state["reservations"][rid] = rec
            if replacement_of:
                original = state["reservations"][replacement_of]
                original["replacement_claimed"] = rid
                counts = state.setdefault("replacement_counts", {})
                failed_provider = plan.original_failure["failed_provider"]
                counts[failed_provider] = counts.get(failed_provider, 0) + 1
            for bucket, amount in plan.funding.items():
                remaining = _decimal(state["funding_remaining"].get(bucket, "0"))
                if amount > remaining:
                    return AdmissionDecision("rejected", False, None, ("budget_exhausted",), state["revision"])
            for bucket, amount in plan.funding.items():
                state["funding_remaining"][bucket] = str(_decimal(state["funding_remaining"][bucket]) - _decimal(amount))
            state["claims"][key] = {"fingerprint": fingerprint, "evidence": evidence.model_dump(mode="json")}
            state.setdefault("campaign_claims",{})[request.campaign_id] = state["claims"][key]
            state["source_history"].append({"path": plan.costs.source_path, "sha256": plan.costs.payload_sha256, "source_sha256": plan.costs.source_sha256})
            if pending_cal_replacement:
                replacement_event_id, replacement_event = pending_cal_replacement[0]
                marker = replacement_event["payload"]["cal_unused_replacement"]
                marker["consumed_by"] = rid
                replacement_event["digest"] = hashlib.sha256(json.dumps(
                    replacement_event["payload"], sort_keys=True).encode()).hexdigest()
            self._write(state)
            return AdmissionDecision("reserved", True, evidence, (), state["revision"], deadline)
        finally:
            _release_ledger_lock(fd)

    def check_stage_fit(self, reservation_id: str, *, stage: str, remaining: WorkflowAllowance) -> StageDecision:
        if stage not in {"registration", "preparation", "measurement", "retrieval", "cleanup"}:
            raise ValueError("unknown stage")
        fd = self._lock()
        try:
            state = self._read()
            rec = state["reservations"].get(reservation_id)
            if not rec: return StageDecision(False, ("ledger_unavailable",), None)
            if rec.get("financial_terminal_state") in {"cancelled_unused", "contradicted"} and stage != "cleanup":
                return StageDecision(False, ("reservation_terminal",), None)
            if stage != "cleanup":
                try:
                    revalidate_financial_record(rec, state=state, now=self.utc_now(),
                        end=datetime.fromisoformat(rec["evidence"]["expires_at"]["value"]),
                        existing_retrieval=(stage == "retrieval"))
                except FinancialError as exc:
                    return StageDecision(False, (exc.reason,), None)
        finally:
            _release_ledger_lock(fd)
        originals = rec.get("allowance_fields", {})
        remain_fields = {"registration_seconds":remaining.registration_seconds,"provision_seconds":remaining.provision_seconds,
            "readiness_seconds":remaining.readiness_seconds,"stabilization_seconds":remaining.stabilization_seconds,
            "measurement_seconds":remaining.measurement_seconds,"measurement_shutdown_seconds":remaining.measurement_shutdown_seconds,
            "retrieval_seconds":remaining.retrieval_seconds,"cleanup_seconds":remaining.cleanup_seconds}
        reasons = []
        if any(name not in originals or value > originals[name] for name, value in remain_fields.items()):
            reasons.append("workflow_time_insufficient")
        stage_prefixes = {"registration": (), "preparation": ("registration",),
            "measurement": ("registration", "preparation"),
            "retrieval": ("registration", "preparation", "measurement"),
            "cleanup": ("registration", "preparation", "measurement", "retrieval")}
        expected_completed = stage_prefixes[stage]
        if tuple(remaining.completed_stages) != expected_completed:
            reasons.append("workflow_time_insufficient")
        completed = {"preparation": ("registration_seconds",),
            "measurement": ("registration_seconds","provision_seconds","readiness_seconds","stabilization_seconds"),
            "retrieval": ("registration_seconds","provision_seconds","readiness_seconds","stabilization_seconds","measurement_seconds","measurement_shutdown_seconds"),
            "cleanup": ("registration_seconds","provision_seconds","readiness_seconds","stabilization_seconds","measurement_seconds","measurement_shutdown_seconds","retrieval_seconds")}.get(stage, ())
        if any(remain_fields[name] != 0 for name in completed): reasons.append("workflow_time_insufficient")
        current = {"registration": {"registration_seconds"},
            "preparation": {"provision_seconds", "readiness_seconds", "stabilization_seconds"},
            "measurement": {"measurement_seconds", "measurement_shutdown_seconds"},
            "retrieval": {"retrieval_seconds"}, "cleanup": {"cleanup_seconds"}}[stage]
        future_by_stage = {"registration": {"provision_seconds", "readiness_seconds", "stabilization_seconds", "measurement_seconds", "measurement_shutdown_seconds", "retrieval_seconds", "cleanup_seconds"},
            "preparation": {"measurement_seconds", "measurement_shutdown_seconds", "retrieval_seconds", "cleanup_seconds"},
            "measurement": {"retrieval_seconds", "cleanup_seconds"}, "retrieval": {"cleanup_seconds"}, "cleanup": set()}[stage]
        if any(remain_fields[name] != originals[name] for name in future_by_stage):
            reasons.append("workflow_time_insufficient")
        if any(remain_fields[name] <= 0 for name in current):
            reasons.append("workflow_time_insufficient")
        if stage == "cleanup" and remaining.cleanup_seconds <= 0: reasons.append("workflow_time_insufficient")
        evidence = ReservationEvidence.model_validate(rec["evidence"])
        deadline = datetime.fromisoformat(rec["plan"].get("effective_deadline", evidence.expires_at.value.isoformat()))
        if rec.get("provider_deadline"):
            deadline = min(deadline, datetime.fromisoformat(rec["provider_deadline"]))
        if rec["session"] != self.controller_session_id: reasons.append("controller_session_changed")
        now = _utc(self.utc_now())
        monotonic_now = _duration(self.monotonic_now(), "monotonic time")
        elapsed = monotonic_now - rec["cap_start_monotonic"]
        live = min(rec.get("cap_seconds", rec["allowance"]), rec.get("provider_trigger_monotonic", rec["cap_start_monotonic"]+rec["allowance"]) - rec["cap_start_monotonic"]) - elapsed
        if elapsed < 0:
            reasons.append("controller_session_changed")
        minimum_measurement = minimum_protocol_seconds(ExperimentMode(rec["request"]["mode"]))
        if stage in {"registration", "preparation", "measurement"} and remaining.measurement_seconds < minimum_measurement + remaining.measurement_shutdown_seconds:
            reasons.append("workflow_time_insufficient")
        schedule_start = datetime.fromisoformat(rec["plan"].get("scheduled_start")) if rec["plan"].get("scheduled_start") else None
        wait_remaining = max(0.0, rec["scheduled_start_monotonic"] - monotonic_now) if rec.get("scheduled_start_monotonic") is not None else 0.0
        remaining_total = remaining.fit_seconds(now=now, preparation_can_overlap=stage in {"registration", "preparation", "measurement"})
        if stage in {"registration", "preparation", "measurement"}:
            remaining_total += max(0.0, wait_remaining - remaining.preparation_seconds)
        if live <= 0 or remaining_total > live: reasons.append("workflow_time_insufficient")
        return StageDecision(not reasons, tuple(reasons), deadline)

    def debit_result_transfer(self, reservation_id: str, *, provider: Provider | str,
                              attempt_id: str, maximum_payload_bytes: int) -> bool:
        """Durably consume a complete attempt's maximum before any remote payload.

        Unknown/partial attempts retain the full debit. The attempt identity is
        never reusable, even after controller restart or successful cleanup.
        """
        name = Provider(provider).value
        if (not attempt_id or type(maximum_payload_bytes) is not int
                or maximum_payload_bytes < 0):
            raise ValueError("invalid result-transfer attempt")
        fd = self._lock()
        try:
            state = self._read()
            rec = state["reservations"].get(reservation_id)
            if not rec or rec.get("execution_scope") != "paid_request" or name not in rec.get("result_transfer", {}):
                return False
            if (rec.get("session") != self.controller_session_id or rec.get("lifecycle_terminal")
                    or rec.get("terminal_released") or rec.get("financial_terminal_state")
                    or rec.get("provider_cleanup", {}).get(name)
                    or state.get("budget_blocked")):
                return False
            try:
                revalidate_financial_record(rec, state=state, now=self.utc_now(),
                    end=datetime.fromisoformat(rec["evidence"]["expires_at"]["value"]),
                    existing_retrieval=True)
            except FinancialError:
                return False
            transfer = rec["result_transfer"][name]
            if attempt_id in transfer["attempts"]:
                return False
            if transfer["debited_bytes"] >= transfer["payload_limit_bytes"]:
                return False
            next_total = transfer["debited_bytes"] + maximum_payload_bytes
            if next_total > transfer["payload_limit_bytes"]:
                blocked = state.setdefault("budget_blocked", [])
                if reservation_id not in blocked:
                    blocked.append(reservation_id)
                    self._write(state)
                return False
            transfer["attempts"][attempt_id] = maximum_payload_bytes
            transfer["debited_bytes"] = next_total
            self._write(state)
            return True
        finally:
            _release_ledger_lock(fd)

    def claim_creation(self, reservation_id: str, *, provider: Provider, expiry_requests: Sequence[ExpiryRequest], expiry_evidence: Sequence[ExpiryEvidence]) -> StageDecision:
        fd = self._lock()
        try:
            state = self._read(); rec = state["reservations"].get(reservation_id)
            if not rec: return StageDecision(False,("ledger_unavailable",),None)
            if rec.get("financial_terminal_state"):
                return StageDecision(False,("reservation_terminal",),None)
            provider_name = Provider(provider).value
            claim_now = _utc(self.utc_now())
            new_paid_claim = (rec.get("execution_scope") == "paid_request"
                              and provider_name not in rec.get("creation_claims", []))
            try:
                revalidate_financial_record(rec, state=state, now=claim_now,
                    end=datetime.fromisoformat(rec["evidence"]["expires_at"]["value"]),
                    quote_freshness_at=claim_now if new_paid_claim else None)
            except FinancialError as exc:
                return StageDecision(False, (exc.reason,), None)
            evidence_now = ReservationEvidence.model_validate(rec["evidence"])
            if evidence_now.state != "reserved" or rec.get("terminal_released") or rec.get("lifecycle_terminal"):
                return StageDecision(False,("reservation_terminal",),evidence_now.expires_at.value)
            effective_deadline = min(evidence_now.expires_at.value,
                datetime.fromisoformat(rec["plan"].get("effective_deadline", evidence_now.expires_at.value.isoformat())))
            if Provider(provider).value not in rec["plan"]["providers"]:
                return StageDecision(False,("identity_mismatch",),evidence_now.expires_at.value)
            if rec["session"] != self.controller_session_id:
                return StageDecision(False,("controller_session_changed",),evidence_now.expires_at.value)
            fields = rec["allowance_fields"]
            remaining = WorkflowAllowance(0, fields["provision_seconds"], fields["readiness_seconds"],
                fields["stabilization_seconds"], fields["measurement_seconds"], fields["measurement_shutdown_seconds"],
                fields["retrieval_seconds"], fields["cleanup_seconds"], "durable-reservation", rec["provider_leads"], ("registration",))
            minimum = minimum_protocol_seconds(ExperimentMode(rec["request"]["mode"]))
            if remaining.measurement_seconds < minimum + remaining.measurement_shutdown_seconds:
                return StageDecision(False,("workflow_time_insufficient",),evidence_now.expires_at.value)
            monotonic_now = _duration(self.monotonic_now(), "monotonic time")
            elapsed = monotonic_now - rec["cap_start_monotonic"]
            if elapsed < 0:
                return StageDecision(False,("controller_session_changed",),effective_deadline)
            live = min(rec.get("cap_seconds",rec["allowance"]), rec.get("provider_trigger_monotonic",rec["cap_start_monotonic"]+rec["allowance"])-rec["cap_start_monotonic"]) - elapsed
            wait = max(0.0, rec["scheduled_start_monotonic"]-monotonic_now) if rec.get("scheduled_start_monotonic") is not None else 0.0
            required_fit = remaining.fit_seconds(now=_utc(self.utc_now()), preparation_can_overlap=True) + max(0.0, wait-remaining.preparation_seconds)
            if live <= 0 or required_fit > live:
                return StageDecision(False,("workflow_time_insufficient",),evidence_now.expires_at.value)
            fit = StageDecision(True,(),effective_deadline)
            if state.get("cleanup_blocked"):
                return StageDecision(False,("cleanup_open",),fit.effective_deadline)
            providers = set(rec["plan"]["providers"])
            reqs = {Provider(r.provider).value:r for r in expiry_requests}
            evs = {Provider(e.provider).value:e for e in expiry_evidence}
            if len(reqs) != len(expiry_requests) or len(evs) != len(expiry_evidence) or set(reqs) != providers or set(evs) != providers: return StageDecision(False,("expiry_required",),None)
            expiry_fingerprint = hashlib.sha256(json.dumps({"requests":[reqs[k].model_dump(mode="json") for k in sorted(reqs)],"evidence":[evs[k].model_dump(mode="json") for k in sorted(evs)]},sort_keys=True,default=str).encode()).hexdigest()
            if rec.get("expiry_fingerprint") and rec["expiry_fingerprint"] != expiry_fingerprint:
                return StageDecision(False,("expiry_mismatch",),effective_deadline)
            previously_accepted_expiry = rec.get("expiry_fingerprint") == expiry_fingerprint
            utc_now = _utc(self.utc_now())
            clock_discrepancy_added = False
            for name in providers:
                req, ev = reqs[name], evs[name]
                requested_expiry = _utc(req.expires_at.value) if req.expires_at.value is not None else None
                effective_expiry = _utc(ev.expires_at.value) if ev.expires_at.value is not None else None
                if (ev.state != "registered" or ev.run_id != req.run_id or ev.deployment_id != req.deployment_id
                    or ev.provider != req.provider or ev.action != req.action
                    or ev.target_selector != req.target_selector or req.reservation_id.value != reservation_id
                    or req.resource_namespace != rec["plan"]["namespaces"].get(name)
                    or req.run_id != rec["child_identities"].get(name)):
                    return StageDecision(False,("expiry_mismatch",),None)
                if effective_expiry != requested_expiry:
                    # Azure Automation OneTime schedules have minute precision. Accept
                    # only its exact UTC floor, with provider metadata binding that
                    # effective instant to this unmodified source-bound request.
                    if name != Provider.AZURE.value or requested_expiry is None or effective_expiry is None:
                        return StageDecision(False,("expiry_mismatch",),None)
                    metadata = ev.provider_metadata.value
                    try:
                        metadata_requested = datetime.fromisoformat(metadata["requested_trigger"].replace("Z", "+00:00"))
                        metadata_effective = datetime.fromisoformat(metadata["trigger"].replace("Z", "+00:00"))
                        from .azure_provider import _azure_schedule_trigger
                        exact_floor = (metadata.get("mechanism") == "azure_automation_once_deallocate"
                            and metadata.get("reservation_id") == reservation_id
                            and metadata.get("source_sha256") == evidence_now.source_sha256
                            and metadata.get("resource_group") == req.resource_namespace
                            and metadata.get("target_ids") == req.target_selector.split(";")
                            and metadata_requested.utcoffset() == timedelta(0)
                            and metadata_effective.utcoffset() == timedelta(0)
                            and _utc(metadata_requested) == requested_expiry
                            and _utc(metadata_effective) == effective_expiry
                            and _azure_schedule_trigger(requested_expiry) == effective_expiry)
                    except (KeyError, TypeError, ValueError, AttributeError):
                        exact_floor = False
                    if not exact_floor:
                        return StageDecision(False,("expiry_mismatch",),None)
                cap_start = ReservationEvidence.model_validate(rec["evidence"]).cap_started_at.value
                if (ev.registered_at.value is None or _utc(ev.registered_at.value) < _utc(cap_start)
                    or (_utc(ev.registered_at.value) > utc_now and not previously_accepted_expiry) or req.expires_at.value is None
                    or _utc(req.expires_at.value) <= _utc(ev.registered_at.value)):
                    return StageDecision(False,("expiry_mismatch",),None)
            if previously_accepted_expiry and any(_utc(ev.registered_at.value) > utc_now for ev in evs.values()):
                discrepancies = rec.setdefault("utc_clock_discrepancies", [])
                for name, ev in evs.items():
                    registered_at = _utc(ev.registered_at.value)
                    if registered_at > utc_now:
                        discrepancy = {"kind":"utc_behind_previously_accepted_registration", "provider":name,
                            "registered_at":registered_at.isoformat(), "observed_at":utc_now.isoformat(),
                            "behind_seconds":(registered_at-utc_now).total_seconds(), "expiry_fingerprint":expiry_fingerprint}
                        if discrepancy not in discrepancies:
                            discrepancies.append(discrepancy)
                            clock_discrepancy_added = True
            # Use the registered provider's effective instant (which may be an
            # Azure minute floor) for every subsequent deadline and monotonic fit.
            effective_expiries = [_utc(evs[name].expires_at.value) for name in sorted(evs)]
            deadline = min([ReservationEvidence.model_validate(rec["evidence"]).expires_at.value] + effective_expiries)
            for name, req in reqs.items():
                lead = _duration(rec["provider_leads"].get(name, -1), "provider lead")
                cap_end = ReservationEvidence.model_validate(rec["evidence"]).expires_at.value
                if _utc(req.expires_at.value) != cap_end - timedelta(seconds=lead):
                    return StageDecision(False,("expiry_mismatch",),deadline)
            # The original request/cap lead check above stays exact. Clamp the
            # durable monotonic trigger to the earlier registered provider instant.
            cap_evidence = ReservationEvidence.model_validate(rec["evidence"])
            effective_trigger_mono = rec["cap_start_monotonic"] + (
                deadline - cap_evidence.cap_started_at.value
            ).total_seconds()
            rec["provider_trigger_monotonic"] = min(
                rec.get("provider_trigger_monotonic", effective_trigger_mono),
                effective_trigger_mono,
            )
            live = min(rec.get("cap_seconds", rec["allowance"]),
                rec["provider_trigger_monotonic"] - rec["cap_start_monotonic"]) - elapsed
            if live <= 0 or required_fit > live:
                return StageDecision(False,("workflow_time_insufficient",),deadline)
            # The locked mode-specific remaining-work fit above is compared against the
            # immutable monotonic cap/trigger; do not subtract elapsed time from the
            # original workflow estimate or consult wall-clock UTC for eligibility.
            rec["provider_deadline"] = deadline.isoformat()
            rec["expiry_fingerprint"] = expiry_fingerprint
            claims = rec.setdefault("creation_claims", [])
            if provider_name in claims:
                if clock_discrepancy_added:
                    self._write(state)
                return StageDecision(True,("creation_already_claimed",),deadline,False)
            claims.append(provider_name)
            if new_paid_claim:
                rec["creation_quote_checked_at"][provider_name] = claim_now.isoformat()
            rec["cleanup_open"] = True
            if reservation_id not in state["cleanup_open"]: state["cleanup_open"].append(reservation_id)
            self._write(state)
            return StageDecision(True,(),deadline,True)
        finally: _release_ledger_lock(fd)

    def reconcile(self, event: Reconciliation) -> ReservationEvidence:
        if (not event.event_id.strip() or not event.reservation_id.strip() or not isinstance(event.actual, bool)
            or not isinstance(event.billing_final, bool) or not isinstance(event.released_funding_by_bucket, Mapping)
            or event.billing_amount_kind not in {"cumulative", "delta"}):
            raise ValueError("reconciliation identity/status is invalid")
        if event.occurred_at is None: raise ValueError("reconciliation timestamp is required")
        occurred_at = _utc(event.occurred_at)
        _hash(event.source_sha256,"source_sha256")
        if not event.source_path or not event.source_path.strip():
            raise ValueError("reconciliation source path is required")
        if event.cleanup_verified_absent and (not event.absence_evidence_id or not event.absence_evidence_id.strip()
            or not event.absent_resource_ids or len(set(event.absent_resource_ids)) != len(event.absent_resource_ids)
            or any(not item.strip() for item in event.absent_resource_ids)):
            raise ValueError("complete cleanup requires sourced absence evidence for every billable resource")
        if event.incurred_usd is not None: _decimal(event.incurred_usd)
        release_total = sum((_decimal(v, "released funding") for v in event.released_funding_by_bucket.values()), Decimal("0"))
        if release_total and (not event.billing_final or not event.actual or event.incurred_usd is None
            or not event.release_evidence_id or not event.release_source_path or not event.release_source_path.strip()):
            raise ValueError("unused funding release requires final sourced billing and cleanup evidence")
        if release_total and (not event.release_evidence_id.strip() or not event.release_source_path.strip()):
            raise ValueError("unused funding release evidence must be nonblank")
        fd=self._lock()
        try:
            state=self._read(); payload={"reservation_id":event.reservation_id,"provider":Provider(event.provider).value,"source_sha256":event.source_sha256,
                "incurred_usd":None if event.incurred_usd is None else str(event.incurred_usd),"actual":event.actual,
                "cleanup_verified_absent":event.cleanup_verified_absent,"billable_resources_present":event.billable_resources_present,
                "cleanup_status_reported":event.cleanup_status_reported,"failure":event.failure,
                "occurred_at":occurred_at.isoformat(),"billing_final":event.billing_final,
                "billing_amount_kind":event.billing_amount_kind,
                "released_funding_by_bucket":{k:str(v) for k,v in sorted(event.released_funding_by_bucket.items())},
                "release_evidence_id":event.release_evidence_id,"release_source_path":event.release_source_path,
                "source_path":event.source_path,"absence_evidence_id":event.absence_evidence_id,
                "absent_resource_ids":list(event.absent_resource_ids)}
            digest=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
            old=state["events"].get(event.event_id)
            if old:
                if old["digest"]!=digest: raise ValueError("duplicate_conflict")
                return ReservationEvidence.model_validate(state["reservations"][event.reservation_id]["evidence"])
            rec=state["reservations"].get(event.reservation_id)
            if rec is None: raise ValueError("identity_mismatch")
            if rec.get("financial_terminal_state") == "cancelled_unused":
                contradiction = ((event.incurred_usd is not None and _decimal(event.incurred_usd) > 0)
                    or event.billable_resources_present is True
                    or (event.actual and event.incurred_usd is None)
                    or (event.billing_final and event.incurred_usd is None)
                    or (event.cleanup_status_reported and not event.cleanup_verified_absent
                        and event.billable_resources_present is None))
                if not contradiction:
                    raise ValueError("cancelled reservation cannot resume reconciliation")
                rec["financial_terminal_state"] = "contradicted"
                rec["financial_cancellation"]["status"] = "contradicted"
                rec["released_usd"] = rec["financial_cancellation"]["prior_released_usd"]
                rec["released_by_bucket"] = rec["financial_cancellation"]["prior_released_by_bucket"]
                blocked = state.setdefault("budget_blocked", [])
                if event.reservation_id not in blocked:
                    blocked.append(event.reservation_id)
                if release_total:
                    self._write(state)
                    raise ValueError("cancelled reservation contradiction cannot release funding")
                if event.billing_final and event.incurred_usd is None:
                    self._write(state)
                    raise ValueError("unknown final billing reinstated the conservative hold")
            elif rec.get("financial_cancellation") and release_total:
                raise ValueError("cancelled reservation allocation cannot receive a second refund")
            provider = Provider(event.provider).value
            if provider not in rec["plan"]["providers"]: raise ValueError("identity_mismatch")
            bill = rec.setdefault("provider_billing", {name:{"actual_usd":None,"estimate_usd":None,"final":False,"event_id":None,"history":[]} for name in rec["plan"]["providers"]})[provider]
            if event.billing_final and (not event.actual or event.incurred_usd is None):
                raise ValueError("final provider billing requires an actual sourced charge")
            if bill.get("final") and event.billing_final and (bill.get("actual_usd") != str(_decimal(event.incurred_usd)) or bill.get("event_id") != event.event_id):
                raise ValueError("conflicting_final_billing")
            if event.incurred_usd is not None:
                amount = _decimal(event.incurred_usd)
                bill.setdefault("history", []).append({"event_id":event.event_id,"amount_usd":str(amount),
                    "actual":event.actual,"billing_final":event.billing_final,"amount_kind":event.billing_amount_kind,
                    "source_sha256":event.source_sha256,"occurred_at":occurred_at.isoformat()})
                if not bill.get("final"):
                    amount_key = "actual_usd" if event.actual else "estimate_usd"
                    previous = _decimal(bill.get(amount_key) or "0")
                    if event.billing_final:
                        # A final cumulative bill supersedes provisional estimates/actuals;
                        # a final delta adds only to known actual charges, never estimates.
                        final_amount = amount if event.billing_amount_kind == "cumulative" else _decimal(bill.get("actual_usd") or "0") + amount
                        bill["actual_usd"] = str(final_amount)
                    else:
                        next_amount = previous + amount if event.billing_amount_kind == "delta" else max(previous, amount)
                        bill[amount_key] = str(next_amount)
            if event.billing_final and not bill.get("final"):
                bill["final"] = True
                bill["event_id"] = event.event_id
            rec["incurred_usd"] = str(sum((
                _decimal(v.get("actual_usd") or "0") if v.get("final") else
                max(_decimal(v.get("actual_usd") or "0"), _decimal(v.get("estimate_usd") or "0"))
                for v in rec["provider_billing"].values()), Decimal("0")))
            if _decimal(rec["incurred_usd"]) > _decimal(rec["reserved_cost_usd"]):
                blocked=state.setdefault("budget_blocked",[])
                if event.reservation_id not in blocked: blocked.append(event.reservation_id)
            if event.failure is not None:
                if not isinstance(event.failure, Mapping) or not event.failure:
                    raise ValueError("failure evidence must be structured")
                secret_key = re.compile(r"(?i)(password|passwd|token|secret|credential|private[_-]?key|access[_-]?key)")
                def inspect_secret(value: Any, key: str = "") -> bool:
                    if secret_key.search(key): return True
                    if isinstance(value, Mapping): return any(inspect_secret(v, str(k)) for k,v in value.items())
                    if isinstance(value, (list, tuple)): return any(inspect_secret(v) for v in value)
                    return isinstance(value, str) and (("-----BEGIN " in value and "PRIVATE KEY-----" in value) or bool(re.search(r"(?i)(password|passwd|token|secret|credential)\s*[:=]", value)))
                if inspect_secret(event.failure): raise ValueError("failure evidence contains secret-bearing material")
                provider = Provider(event.provider).value
                rec.setdefault("failures", []).append({"provider":provider,"evidence":dict(event.failure)})
                rec.setdefault("failures_by_provider", {})[provider] = dict(event.failure)
                rec.setdefault("failure", dict(event.failure))
                rec.setdefault("failure_provider", provider)
                rec["cleanup_open"] = True
                if event.reservation_id not in state["cleanup_blocked"]: state["cleanup_blocked"].append(event.reservation_id)
            if event.cleanup_verified_absent and event.billable_resources_present is False:
                rec["provider_cleanup"][provider] = True
                if all(rec["provider_cleanup"].get(name) is True for name in rec["plan"]["providers"]):
                    rec["cleanup_open"]=False
                    rec["lifecycle_terminal"] = True
                    if event.reservation_id in state["cleanup_open"]: state["cleanup_open"].remove(event.reservation_id)
                    if event.reservation_id in state["cleanup_blocked"]: state["cleanup_blocked"].remove(event.reservation_id)
                elif event.reservation_id not in state["cleanup_blocked"]:
                    state["cleanup_blocked"].append(event.reservation_id)
            elif event.billable_resources_present is True:
                rec["provider_cleanup"][provider] = False
                rec["cleanup_open"] = True
                if event.reservation_id not in state["cleanup_open"]: state["cleanup_open"].append(event.reservation_id)
                if event.reservation_id not in state["cleanup_blocked"]: state["cleanup_blocked"].append(event.reservation_id)
            elif event.billable_resources_present is None and event.cleanup_status_reported:
                rec["provider_cleanup"][provider] = False
                rec["cleanup_open"] = True
                if event.reservation_id not in state["cleanup_open"]: state["cleanup_open"].append(event.reservation_id)
                if event.reservation_id not in state["cleanup_blocked"]: state["cleanup_blocked"].append(event.reservation_id)
            if release_total:
                if not (event.cleanup_verified_absent and event.billable_resources_present is False
                    and all(rec["provider_cleanup"].get(name) is True for name in rec["plan"]["providers"])
                    and all(rec["provider_billing"].get(name,{}).get("final") for name in rec["plan"]["providers"])):
                    raise ValueError("unused funding requires final billing and all-provider cleanup")
                available = max(_decimal(rec["reserved_cost_usd"]) - _decimal(rec.get("incurred_usd", "0")) - _decimal(rec.get("released_usd", "0")), Decimal("0"))
                if release_total > available:
                    raise ValueError("released funding exceeds the proved unused reservation ceiling")
                for bucket, amount in event.released_funding_by_bucket.items():
                    if bucket not in rec.get("funding_moves", {}) or _decimal(amount) > _decimal(rec["funding_moves"][bucket]) - _decimal(rec.setdefault("released_by_bucket", {}).get(bucket, "0")):
                        raise ValueError("released funding does not match the original bucket allocation")
                    state["funding_remaining"][bucket] = str(_decimal(state["funding_remaining"].get(bucket, "0")) + _decimal(amount))
                    rec["released_by_bucket"][bucket] = str(_decimal(rec["released_by_bucket"].get(bucket, "0")) + _decimal(amount))
                rec["released_usd"] = str(_decimal(rec.get("released_usd", "0")) + release_total)
                rec["terminal_released"] = True
                ev = ReservationEvidence.model_validate(rec["evidence"])
                ev = ev.model_copy(update={"state":"released", "reasons":["all_provider_final_billing_and_cleanup_verified"]})
                rec["evidence"] = ev.model_dump(mode="json")
            state["events"][event.event_id]={"digest":digest,"payload":payload}
            self._write(state)
            return ReservationEvidence.model_validate(rec["evidence"])
        finally: _release_ledger_lock(fd)

    @staticmethod
    def _validate_gate_evidence(evidence: Mapping[str, Any]) -> None:
        if not isinstance(evidence, Mapping) or not evidence.get("evidence_id") or not evidence.get("source_path"):
            raise ValueError("gate evidence must have source identity")
        _hash(evidence.get("source_sha256", ""), "source_sha256")


def preview(schedule: Path, config_map: Path, cost_inputs: Path, now: datetime, *, root: Path) -> dict[str, Any]:
    mapping=json.loads(config_map.read_text(encoding="utf-8"))
    paths={key:(root/value if not Path(value).is_absolute() else Path(value)) for key,value in mapping.items()}
    entries=load_schedule(schedule,config_paths=paths,repository_root=root)
    campaigns={}
    for entry in entries:
        from .config import resolve_campaign
        campaigns[entry.entry_id]=resolve_campaign(paths[entry.config_id],root,schedule_entry=entry)[0]
    inspection=inspect_schedule(entries,campaigns_by_entry_id=campaigns,now=now)
    costs=load_cost_inputs(cost_inputs)
    pending={k:list(v) for k,v in inspection.pending_by_entry.items()}
    for entry in entries:
        campaign=campaigns[entry.entry_id]
        blockers=pending.setdefault(entry.entry_id, [])
        if campaign.admission.requires_primary_review and "primary_review_pending" not in blockers:
            blockers.append("primary_review_pending")
        if campaign.admission.cost_input_sha256.value is None or campaign.admission.estimated_cost_usd.value is None:
            blockers.append("config_cost_unavailable_resolved_by_f11_sidecar")
        blockers.extend(f"launch_blocker:{item}" for item in campaign.launch_blockers if f"launch_blocker:{item}" not in blockers)
        pending[entry.entry_id]=sorted(set(blockers))
    reasons={reason for values in pending.values() for reason in values} | {"prerequisite_pending"}
    if costs.refresh_required:
        reasons.add("price_refresh_required")
    invalid_reasons = [*(f"schedule_error:{item}" for item in inspection.errors),
        *(f"namespace_collision:{item}" for item in inspection.namespace_collisions)]
    return {"status":"invalid" if invalid_reasons else "inspectable","paid_eligible":False,"entries":[e.model_dump(mode="json") for e in entries],"pending":pending,
            "cost_input":{"id":costs.cost_input_id,"sha256":costs.payload_sha256,"prices_checked_on":costs.prices_checked_on,"refresh_required":costs.refresh_required},
            "schedule":{"complete_primary_week":inspection.complete_primary_week,"errors":list(inspection.errors),"missed_entries":list(inspection.missed_entries),
                        "simultaneous_vm_demand":dict(inspection.simultaneous_vm_demand),
                        "execution_identities":{key:{"campaign_id":value.campaign_id,"children":dict(value.child_identities),
                            "resources":dict(value.resource_namespaces),"state":dict(value.state_namespaces),"results":dict(value.result_namespaces)}
                            for key,value in inspection.identities_by_entry.items()},
                        "namespace_collisions":list(inspection.namespace_collisions)},
            "reason_codes":sorted(reasons | set(invalid_reasons)),"external_calls":0}


def main(argv: Sequence[str] | None = None) -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="command",required=True)
    p=sub.add_parser("preview",help="read-only local schedule preview")
    p.add_argument("--schedule",required=True,type=Path);p.add_argument("--config-map",required=True,type=Path);p.add_argument("--cost-inputs",required=True,type=Path);p.add_argument("--now",required=True)
    c=sub.add_parser("cancel-unused",help="review or apply one source-bound proven-unlaunched cancellation")
    c.add_argument("--ledger",required=True,type=Path)
    c.add_argument("--scope-id",required=True)
    c.add_argument("--controller-session-id",required=True)
    c.add_argument("--proof",required=True,type=Path,help="private JSON UnlaunchedCancellationEvidence object")
    c.add_argument("--apply",action="store_true",help="apply the terminal accounting event; default is read-only preview")
    cp=sub.add_parser("cancel-unused-pair",help="review or apply the exact source-bound O29 accounting pair")
    cp.add_argument("--ledger",required=True,type=Path)
    cp.add_argument("--scope-id",required=True)
    cp.add_argument("--controller-session-id",required=True)
    cp.add_argument("--proof",required=True,type=Path,help="private JSON O29PairCancellationEvidence object")
    cp.add_argument("--apply",action="store_true",help="apply both terminal events; default is read-only preview")
    a=sub.add_parser("accounting-report",help="read-only accounting report from the ledger and private source records")
    a.add_argument("--ledger",required=True,type=Path)
    a.add_argument("--scope-id",required=True,help="F11 ledger scope")
    a.add_argument("--controller-session-id",required=True)
    a.add_argument("--project-scope-id",required=True,help="scope bound to private observed and forecast records")
    a.add_argument("--reported-observation",required=True,type=Path,help="private user-reported account-level observation JSON")
    a.add_argument("--forecasts",required=True,type=Path,help="private source-bound stage forecast rows JSON")
    o=sub.add_parser("retire-o26-s1-withdraw",help="retire the exact source-pinned O26 S1 unused hold and withdraw its allocation")
    o.add_argument("--ledger",required=True,type=Path)
    o.add_argument("--scope-id",required=True)
    o.add_argument("--controller-session-id",required=True)
    o.add_argument("--expected-ledger-sha256",required=True)
    o.add_argument("--closeout",required=True,type=Path)
    o.add_argument("--aws-receipt",required=True,type=Path)
    o.add_argument("--azure-receipt",required=True,type=Path)
    o.add_argument("--gcp-receipt",required=True,type=Path)
    o.add_argument("--apply",action="store_true",help="apply the atomic transaction; without this flag, fail closed")
    args=parser.parse_args(argv)
    try:
        if args.command == "cancel-unused":
            if args.proof.is_symlink() or not args.proof.is_file():
                raise ValueError("cancellation proof file must be a regular non-symlink file")
            proof_payload = json.loads(args.proof.read_text(encoding="utf-8"))
            if isinstance(proof_payload, Mapping) and proof_payload.get("kind") == "cal-unused-allocation-replacement-v1":
                proof = CALUnusedAllocationReplacement(source_path=str(args.proof.resolve()),
                    source_sha256=hashlib.sha256(args.proof.read_bytes()).hexdigest())
            else:
                proof = UnlaunchedCancellationEvidence(**proof_payload)
            ledger = BudgetLedger(args.ledger, scope_id=args.scope_id,
                utc_now=lambda: datetime.now(timezone.utc), monotonic_now=time.monotonic,
                controller_session_id=args.controller_session_id)
            report = (ledger.cancel_proven_unlaunched(proof) if args.apply
                else ledger.preview_proven_unlaunched(proof))
            print(json.dumps(report, sort_keys=True, separators=(",", ":")))
            return 0
        if args.command == "cancel-unused-pair":
            if args.proof.is_symlink() or not args.proof.is_file():
                raise ValueError("pair cancellation proof file must be a regular non-symlink file")
            payload = json.loads(args.proof.read_text(encoding="utf-8"))
            members = tuple(UnlaunchedCancellationEvidence(**item) for item in payload.pop("members", ()))
            pair = O29PairCancellationEvidence(**{**payload, "members": members})
            ledger = BudgetLedger(args.ledger, scope_id=args.scope_id,
                utc_now=lambda: datetime.now(timezone.utc), monotonic_now=time.monotonic,
                controller_session_id=args.controller_session_id)
            report = (ledger.cancel_proven_unlaunched_pair(pair) if args.apply
                else ledger.preview_proven_unlaunched_pair(pair))
            print(json.dumps(report, sort_keys=True, separators=(",", ":")))
            return 0
        if args.command == "accounting-report":
            from .accounting_report import build_accounting_report, render_accounting_report
            ledger = BudgetLedger(args.ledger, scope_id=args.scope_id,
                utc_now=lambda: datetime.now(timezone.utc), monotonic_now=time.monotonic,
                controller_session_id=args.controller_session_id)
            state = ledger.inspect()
            report = build_accounting_report(state, args.reported_observation, args.forecasts,
                expected_scope_id=args.project_scope_id)
            print(json.dumps(render_accounting_report(report), sort_keys=True, separators=(",", ":")))
            return 0
        if args.command == "retire-o26-s1-withdraw":
            if not args.apply:
                raise ValueError("--apply is required; obtain a fresh reviewed ledger hash first")
            ledger = BudgetLedger(args.ledger, scope_id=args.scope_id,
                utc_now=lambda: datetime.now(timezone.utc), monotonic_now=time.monotonic,
                controller_session_id=args.controller_session_id)
            report = ledger.retire_o26_s1_and_withdraw(
                expected_ledger_sha256=args.expected_ledger_sha256,
                closeout_path=str(args.closeout), closeout_sha256=_O26_S1_CLOSEOUT_SHA256,
                receipt_paths={"aws": str(args.aws_receipt), "azure": str(args.azure_receipt),
                    "gcp": str(args.gcp_receipt)})
            print(json.dumps(report, sort_keys=True, separators=(",", ":")))
            return 0
        now=datetime.fromisoformat(args.now.replace("Z","+00:00")); _utc(now)
        report=preview(args.schedule,args.config_map,args.cost_inputs,now,root=Path.cwd())
        print(json.dumps(report,sort_keys=True,separators=(",",":")))
        return 2 if report["status"] == "invalid" else 0
    except Exception as exc:
        print(json.dumps({"status":"invalid","paid_eligible":False,"reason_codes":["invalid_schedule"],"error":str(exc)},sort_keys=True),file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
