"""Bounded regression coverage for reviewed WEEK source-alias validation."""
from __future__ import annotations

import copy

from cloud_network_benchmark import week_source_transition
from cloud_network_benchmark.financial_controls import (
    FinancialAuthorization, Source, _begin_ledger_source_validation_scope,
    _end_ledger_source_validation_scope, _financial_authorization_for_source,
)


def test_transition_authority_lookup_checks_only_identity_candidate(tmp_path, monkeypatch):
    code_path = str(tmp_path / "src" / "cloud_network_benchmark" / "campaign.py")
    config_path = str(tmp_path / "configs" / "week.yaml")
    approved_entries = []
    for index in range(56):
        approved_entries.append({
            "campaign_id": f"campaign-{index}",
            "config_id": f"config-{index}",
            "run_ids": {"aws": f"aws-{index}", "azure": f"azure-{index}",
                "gcp": f"gcp-{index}"},
            "cost_sha256": "d" * 64,
            "runtime": {"implementation_revision": "original-revision",
                "initialized_revisions": ["original-revision"],
                "runtime_source": {"path": config_path, "sha256": "c" * 64},
                "sources": [{"path": code_path, "sha256": "a" * 64},
                    {"path": config_path, "sha256": "b" * 64}]},
        })

    current = copy.deepcopy(approved_entries[37])
    current["runtime"]["implementation_revision"] = "future-revision"
    current["runtime"]["execution_source_transition"] = {"plan_sha256": "e" * 64}
    current["runtime"]["sources"][0]["sha256"] = "f" * 64

    original_compare = week_source_transition.same_financial_scope_except_execution_source
    comparisons = []

    def counted_compare(current_binding, approved_binding, *, repository_root):
        comparisons.append(approved_binding)
        return original_compare(current_binding, approved_binding,
            repository_root=repository_root)

    monkeypatch.setattr(week_source_transition,
        "same_financial_scope_except_execution_source", counted_compare)

    assert week_source_transition.matching_transition_authority_entries(current,
        approved_entries, repository_root=tmp_path) == [approved_entries[37]]
    assert comparisons == [approved_entries[37]]

    # Identity narrows the lookup, while the full financial comparison still
    # rejects changes to any other approved financial field.
    changed = copy.deepcopy(current)
    changed["cost_sha256"] = "0" * 64
    assert week_source_transition.matching_transition_authority_entries(changed,
        approved_entries, repository_root=tmp_path) == []
    assert comparisons == [approved_entries[37], approved_entries[37]]

    # A bad immutable identity is rejected before the full source normalization.
    wrong_identity = copy.deepcopy(current)
    wrong_identity["config_id"] = "foreign-config"
    assert week_source_transition.matching_transition_authority_entries(wrong_identity,
        approved_entries, repository_root=tmp_path) == []
    assert len(comparisons) == 2


def test_transition_plan_replay_is_cached_only_for_one_ledger_operation(tmp_path, monkeypatch):
    from tests.unit.test_week_source_transition import _build, _case

    refs = _case(tmp_path)
    _build(tmp_path, refs)
    plan_path = tmp_path / "plan.json"
    plan_sha256 = __import__("hashlib").sha256(plan_path.read_bytes()).hexdigest()
    original_build = week_source_transition.build_transition_plan
    builds = []

    def counted_build(**kwargs):
        builds.append(kwargs)
        return original_build(**kwargs)

    monkeypatch.setattr(week_source_transition, "build_transition_plan", counted_build)

    token = _begin_ledger_source_validation_scope()
    try:
        first = week_source_transition.validate_transition_plan(plan_path,
            executing_source_sha256="2" * 64, expected_plan_sha256=plan_sha256)
        assert len(builds) == 1
        first["plan_sha256"] = "0" * 64
        second = week_source_transition.validate_transition_plan(plan_path,
            executing_source_sha256="2" * 64, expected_plan_sha256=plan_sha256)
        assert len(builds) == 1
        assert second["plan_sha256"] != first["plan_sha256"]
    finally:
        _end_ledger_source_validation_scope(token)

    token = _begin_ledger_source_validation_scope()
    try:
        week_source_transition.validate_transition_plan(plan_path,
            executing_source_sha256="2" * 64, expected_plan_sha256=plan_sha256)
        assert len(builds) == 2
    finally:
        _end_ledger_source_validation_scope(token)


def test_implementation_fingerprint_is_recomputed_after_each_ledger_operation(
        tmp_path, monkeypatch):
    from cloud_network_benchmark import week_plan_authority

    calls = []

    def fingerprint(root):
        calls.append(root)
        return f"fingerprint-{len(calls)}"

    monkeypatch.setattr(week_plan_authority,
        "current_implementation_source_sha256", fingerprint)
    first_scope = _begin_ledger_source_validation_scope()
    try:
        first = week_source_transition.current_implementation_source_sha256_for_operation(tmp_path)
        assert week_source_transition.current_implementation_source_sha256_for_operation(
            tmp_path) == first
        assert len(calls) == 1
    finally:
        _end_ledger_source_validation_scope(first_scope)

    second_scope = _begin_ledger_source_validation_scope()
    try:
        second = week_source_transition.current_implementation_source_sha256_for_operation(tmp_path)
        assert second != first
        assert len(calls) == 2
    finally:
        _end_ledger_source_validation_scope(second_scope)


def test_authorization_model_cache_is_source_bound_and_operation_local(tmp_path, monkeypatch):
    import hashlib

    from tests.financial_helpers import synthetic_finances

    _book, _plans, _card, card_path = synthetic_finances(tmp_path, count=2, paid=True)
    ref = Source(path=str(card_path), sha256=hashlib.sha256(card_path.read_bytes()).hexdigest())
    original_validate = FinancialAuthorization.model_validate.__func__
    calls = []

    def counted_validate(cls, value, *args, **kwargs):
        calls.append(value)
        return original_validate(cls, value, *args, **kwargs)

    monkeypatch.setattr(FinancialAuthorization, "model_validate", classmethod(counted_validate))

    first_scope = _begin_ledger_source_validation_scope()
    try:
        first = _financial_authorization_for_source(ref)
        expected = first.entries[0]["campaign_id"]
        first.entries[0]["campaign_id"] = "SYNTHETIC-MUTATION"
        second = _financial_authorization_for_source(ref)
        assert second.entries[0]["campaign_id"] == expected
        assert len(calls) == 1
    finally:
        _end_ledger_source_validation_scope(first_scope)

    second_scope = _begin_ledger_source_validation_scope()
    try:
        _financial_authorization_for_source(ref)
        assert len(calls) == 2
    finally:
        _end_ledger_source_validation_scope(second_scope)
