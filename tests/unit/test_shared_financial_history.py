"""Synthetic source-bound DAY/WEEK shared-history admission regressions."""
from dataclasses import replace
from decimal import Decimal

import pytest

from cloud_network_benchmark.financial_controls import (
    FinancialError, check_shared_finances, financial_binding,
    frozen_shared_history_payload, validate_paid_financial_plan,
)
from tests.financial_helpers import NOW, rewrite_card, save, synthetic_finances


@pytest.mark.parametrize("mode", ["diagnostic_day", "short_study"])
def test_day_and_week_financial_entry_points_require_frozen_source(tmp_path, mode):
    book, plans, card, card_path = synthetic_finances(tmp_path, paid=True)
    request, plan = plans[0]
    request = request.model_copy(update={"mode": mode})
    plan = replace(plan, resolved_campaign=plan.resolved_campaign.model_copy(update={"mode": mode}))
    card.update(batch_id=f"SYNTHETIC-{mode}-BATCH", stage_id=f"SYNTHETIC-{mode}-STAGE",
        entries=[financial_binding(plan, request)])
    rewritten = rewrite_card([(request, plan)], card_path, card)
    request, plan = rewritten[0]
    with pytest.raises(FinancialError, match="financial_shared_history_missing"):
        validate_paid_financial_plan(plan, request, scope_id=book.scope_id, now=NOW)

    history_path = tmp_path / f"SYNTHETIC-{mode}-history.json"
    history = frozen_shared_history_payload(book.inspect())
    history_ref = save(history_path, history)
    card["shared_history_snapshot"] = history_ref
    request, plan = rewrite_card([(request, plan)], card_path, card)[0]
    financial = validate_paid_financial_plan(plan, request, scope_id=book.scope_id, now=NOW)
    check_shared_finances(book.inspect(), financial, remaining_usd=Decimal("0"))


@pytest.mark.parametrize("mutation,reason", [
    ("stale", "financial_shared_history_stale"),
    ("wrong_stage", "financial_shared_history_stale"),
])
def test_frozen_history_rejects_stale_or_foreign_stage_rows(tmp_path, mutation, reason):
    from cloud_network_benchmark.financial_controls import _validate_shared_history_snapshot

    from cloud_network_benchmark.contracts.common import ExperimentMode

    book, plans, card, card_path = synthetic_finances(tmp_path, count=2, paid=True)
    paired = []
    for request, plan in plans:
        request = request.model_copy(update={"mode": ExperimentMode.SHORT_STUDY})
        plan = replace(plan, resolved_campaign=plan.resolved_campaign.model_copy(
            update={"mode": ExperimentMode.SHORT_STUDY}))
        paired.append((request, plan))
    card.update(batch_id="SYNTHETIC-WEEK-BATCH", stage_id="SYNTHETIC-WEEK-STAGE",
        entries=[financial_binding(plan, request) for request, plan in paired])
    history_path = tmp_path / "SYNTHETIC-week-history.json"
    history_ref = save(history_path, frozen_shared_history_payload(book.inspect()))
    card["shared_history_snapshot"] = history_ref
    paired = rewrite_card(paired, card_path, card)
    financials = [validate_paid_financial_plan(plan, request, scope_id=book.scope_id, now=NOW)
        for request, plan in paired]
    state = book.inspect()
    # Model the first exact paired WEEK reservation after the frozen baseline.
    # Its row and price-source append are admissible under the same card/stage.
    state["reservations"]["SYNTHETIC-WEEK-FIRST"] = {"financial": financials[0]}
    costs = paired[0][1].costs
    state["source_history"].append({"path": costs.source_path,
        "sha256": costs.payload_sha256, "source_sha256": costs.source_sha256})
    _validate_shared_history_snapshot(state, financials[1])
    if mutation == "stale":
        state["source_history"].append({"path": "SYNTHETIC/changed", "sha256": "a" * 64,
            "source_sha256": "b" * 64})
    else:
        state["reservations"]["SYNTHETIC-FOREIGN-STAGE"] = {"financial": {
            "authority": {"sha256": "f" * 64}, "batch_id": "OTHER", "stage_id": "OTHER"}}
    with pytest.raises(FinancialError, match=reason):
        _validate_shared_history_snapshot(state, financials[1])


def test_transition_history_accepts_two_consecutive_future_reservations_only(tmp_path, monkeypatch):
    import copy
    from cloud_network_benchmark.contracts.common import ExperimentMode
    from cloud_network_benchmark.financial_controls import _validate_shared_history_snapshot
    from cloud_network_benchmark import week_source_transition

    book, plans, card, card_path = synthetic_finances(tmp_path, count=3, paid=True)
    paired = []
    for request, plan in plans:
        request = request.model_copy(update={"mode": ExperimentMode.SHORT_STUDY})
        plan = replace(plan, resolved_campaign=plan.resolved_campaign.model_copy(
            update={"mode": ExperimentMode.SHORT_STUDY}))
        paired.append((request, plan))
    card.update(batch_id="SYNTHETIC-TRANSITION-BATCH", stage_id="SYNTHETIC-TRANSITION-STAGE",
        entries=[financial_binding(plan, request) for request, plan in paired])
    code_path = str(__import__("pathlib").Path(__file__).parents[2]
        / "src" / "cloud_network_benchmark" / "campaign.py")
    history_ref = save(tmp_path / "transition-history.json", frozen_shared_history_payload(book.inspect()))
    card["shared_history_snapshot"] = history_ref
    paired = rewrite_card(paired, card_path, card)
    financials = [validate_paid_financial_plan(plan, request, scope_id=book.scope_id, now=NOW)
        for request, plan in paired]
    approved_entries = card["entries"]
    old_revision = approved_entries[0]["runtime"]["implementation_revision"]
    future_revision = "f" * 40
    transition_ref = {"path": str(tmp_path / "plan.json"), "sha256": "a" * 64}
    transition_meta = {**transition_ref, "plan_sha256": "b" * 64,
        "execution_source_sha256": "c" * 64, "execution_revision": future_revision,
        "initialized_revision": old_revision}
    for item in financials:
        runtime = item["binding"]["runtime"]
        runtime["implementation_revision"] = future_revision
        runtime["execution_source_transition"] = dict(transition_meta)
        runtime["sources"].append({"path": code_path, "sha256": "1" * 64})
        code_sources = [row for row in runtime["sources"] if row["path"] == code_path]
        assert code_sources
        for row in code_sources:
            row["sha256"] = "d" * 64
    financials[2]["week_plan_authority"] = {"path": str(tmp_path / "authority.json"),
        "sha256": "e" * 64}
    future_ids = [f"ENTRY-{i}" for i in range(3)]
    context = {"transition_ref": transition_ref,
        "plan": {"plan_sha256": transition_meta["plan_sha256"], "future_entry_ids": future_ids,
            "original": {"implementation_commit": old_revision},
                "replacement": {"implementation_commit": future_revision,
                    "implementation_source_sha256": transition_meta["execution_source_sha256"]}},
        "replacement_stage": {"entries": [{"entry_id": future_ids[i],
            "run_ids": paired[i][1].child_identities} for i in range(3)]},
        "repository_root": str(__import__("pathlib").Path(__file__).parents[2])}
    calls = []
    monkeypatch.setattr(week_source_transition, "load_transition_history_context",
        lambda **kwargs: calls.append(kwargs) or context)
    assert week_source_transition.same_financial_scope_except_execution_source(
        financials[0]["binding"], approved_entries[0],
        repository_root=__import__("pathlib").Path(__file__).parents[2])
    assert financials[0]["binding"]["runtime"]["initialized_revisions"] == [old_revision]
    assert financials[0]["binding"]["run_ids"] == paired[0][1].child_identities
    assert financials[0]["binding"]["runtime"]["execution_source_transition"] == transition_meta
    assert financials[0]["binding"]["runtime"]["implementation_revision"] == future_revision
    assert week_source_transition.same_financial_scope_except_execution_source(
        financials[0]["binding"], approved_entries[0],
        repository_root=__import__("pathlib").Path(__file__).parents[2])
    assert week_source_transition.transition_history_binding_matches(
        financials[0]["binding"], approved_entries, context=context)
    state = book.inspect()
    for i in range(2):
        reservation = {"reservation_id": f"SYNTHETIC-TRANSITION-{i}",
            "financial": copy.deepcopy(financials[i]),
            "child_identities": financials[i]["binding"]["run_ids"],
            "request": {"campaign_id": financials[i]["binding"]["campaign_id"],
                "config_id": financials[i]["binding"]["config_id"]}}
        state["reservations"][f"SYNTHETIC-TRANSITION-{i}"] = reservation
        cost = paired[i][1].costs
        state["source_history"].append({"path": cost.source_path, "sha256": cost.payload_sha256,
            "source_sha256": cost.source_sha256})
    _validate_shared_history_snapshot(state, financials[2])
    assert len(calls) == 1  # the source plan is replayed once per history check, not once per row

    context["plan"]["future_entry_ids"] = [future_ids[2]]
    with pytest.raises(FinancialError, match="financial_shared_history_stale"):
        _validate_shared_history_snapshot(state, financials[2])

    # The independent F11 freshness consumer applies the same source-bound alias
    # while preserving the original frozen prefix and all non-source fields.
    from cloud_network_benchmark.financial_controls import FinancialAuthorization
    from cloud_network_benchmark.week_financial_freshness import _validate_current_history
    context["plan"]["future_entry_ids"] = future_ids
    authority_path = str(tmp_path / "authority.json")
    authority_ref = {"path": authority_path, "sha256": "e" * 64,
        "financial_source_path": financials[2]["authority"]["path"],
        "financial_source_sha256": financials[2]["authority"]["sha256"],
        "cost_input_sha256": paired[2][1].costs.payload_sha256}
    stage = {"scope_id": book.scope_id, "stage_id": card["stage_id"],
        "ledger_path": str(book.path), "week_source_transition_plan_ref": transition_ref,
        "week_source_transition_plan_sha256": transition_meta["plan_sha256"]}
    card_model = FinancialAuthorization.model_validate(card)
    history_state, _identity, _ownership_unknown, _unresolved = _validate_current_history(
        state, card=card_model, stage=stage, authority_ref=authority_ref)
    assert history_state["reservations"].keys() >= {
        "SYNTHETIC-TRANSITION-0", "SYNTHETIC-TRANSITION-1"}


@pytest.mark.parametrize("field,reason", [
    ("stage_eur", "financial_scope_ceiling_exceeded"),
    ("personal_cash_eur", "financial_cash_ceiling_exceeded"),
])
def test_day_and_week_typed_stage_and_cash_caps_fail_closed(tmp_path, field, reason):
    book, plans, card, card_path = synthetic_finances(tmp_path, paid=True)
    request, plan = plans[0]
    request = request.model_copy(update={"mode": "diagnostic_day"})
    plan = replace(plan, resolved_campaign=plan.resolved_campaign.model_copy(update={"mode": "diagnostic_day"}))
    history_path = tmp_path / "SYNTHETIC-day-history.json"
    card["shared_history_snapshot"] = save(history_path, frozen_shared_history_payload(book.inspect()))
    card["batch_id"], card["stage_id"] = "SYNTHETIC-DAY-BATCH", "SYNTHETIC-DAY-STAGE"
    card["entries"] = [financial_binding(plan, request)]
    card["caps"][field] = "0.55"
    request, plan = rewrite_card([(request, plan)], card_path, card)[0]
    with pytest.raises(FinancialError, match=reason):
        validate_paid_financial_plan(plan, request, scope_id=book.scope_id, now=NOW)


@pytest.mark.parametrize("limit,reason", [
    ("stage_eur", "financial_stage_id_ceiling_exceeded"),
    ("personal_cash_eur", "financial_cash_ceiling_exceeded"),
])
def test_paired_week_reservations_share_the_frozen_stage_and_cash_limits(tmp_path, limit, reason):
    from cloud_network_benchmark.admission import WorkflowAllowance
    from cloud_network_benchmark.contracts.common import ExperimentMode
    from cloud_network_benchmark.contracts.common import Provider

    book, plans, card, card_path = synthetic_finances(tmp_path, count=2, paid=True)
    paired = []
    for request, plan in plans:
        campaign = plan.resolved_campaign.model_copy(update={"mode": ExperimentMode.SHORT_STUDY})
        allowance = WorkflowAllowance(10, 20, 10, 60, 226, 1, 10, 10,
            "SYNTHETIC-WEEK-POLICY", dict.fromkeys(plan.child_identities, 60))
        request = request.model_copy(update={"mode": ExperimentMode.SHORT_STUDY})
        gates = {key: {"evidence_id": f"SYNTHETIC-{key}", "source_path": f"SYNTHETIC/{key}",
            "source_sha256": "a" * 64} for key in ("f10_offline", "quota_review", "common_n", "study_window")}
        gates["paid_acceptance"] = {"evidence_id": "SYNTHETIC-acceptance",
            "source_path": "SYNTHETIC/acceptance", "source_sha256": "b" * 64,
            "status": "completed", "config_id": campaign.config_id,
            "mode": ExperimentMode.ACCEPTANCE.value,
            "providers": [Provider(p).value for p in campaign.selected_providers]}
        paired.append((request, replace(plan, resolved_campaign=campaign, allowance=allowance,
            prerequisites=gates)))
    card.update(batch_id="SYNTHETIC-WEEK-BATCH", stage_id="SYNTHETIC-WEEK-STAGE",
        entries=[financial_binding(plan, request) for request, plan in paired])
    card["caps"][limit] = "0.60" if limit == "stage_eur" else "1.08"
    history_path = tmp_path / "SYNTHETIC-week-shared-history.json"
    card["shared_history_snapshot"] = save(history_path, frozen_shared_history_payload(book.inspect()))
    paired = rewrite_card(paired, card_path, card)
    first = book.reserve(paired[0][0], plan=paired[0][1])
    assert first.status == "reserved", first.reasons
    second = book.reserve(paired[1][0], plan=paired[1][1])
    assert second.reasons == (reason,)
    assert len(book.inspect()["reservations"]) == 1
