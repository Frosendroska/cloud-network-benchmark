import hashlib
import json
import subprocess
import types
from pathlib import Path

import pytest

from cloud_network_benchmark.week_source_transition import (
    build_transition_plan, validate_transition_plan, execution_source_binding,
)


def _write(tmp_path, name, value):
    path = tmp_path / name
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    path.write_bytes(raw)
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}


def _case(tmp_path, *, terminal_count=2):
    inputs = {}
    for key in ("config_path", "schedule_path", "runtime_config_path", "cost_inputs_path"):
        path = tmp_path / f"input-{key}.json"; path.write_text(key)
        inputs[key] = str(path)
    entries = [{"entry_id": f"E-{i:02}", "row_id": f"R-{i:02}",
        "scenario": "S1" if i % 2 == 0 else "S3", "priority": "P0" if i % 2 == 0 else "P1",
        "launch_at": f"2026-12-{2 + i // 7:02}T13:00:00Z", "scheduled_start": f"2026-12-{2 + i // 7:02}T13:00:00Z",
        "run_ids": {"aws": f"aws-{i}", "azure": f"az-{i}", "gcp": f"gcp-{i}"},
        "config_sha256": "a" * 64, "runtime_config_sha256": "b" * 64,
        "schedule_sha256": "c" * 64, "cost_inputs_sha256": "d" * 64,
        "workflow_lifetime_cap_seconds": 4200, **inputs} for i in range(56)]
    old = {"stage": "week", "stage_id": "week-1", "scope_id": "scope-1",
        "repository_root": str(tmp_path),
        "results_root": str(tmp_path / "results"), "backup_destination": str(tmp_path / "backup"),
        "controller_session_id": "session-1",
        "implementation_source_sha256": "1" * 64, "entries": entries}
    new = {**old, "implementation_source_sha256": "2" * 64}
    journal_entries = {}
    ledger_reservations = {}
    for i in range(terminal_count):
        state = "complete" if i % 2 == 0 else "failed"
        rid = f"hold-{i}"
        binding = {"campaign_id": "campaign", "config_id": f"config-{i}",
            "run_ids": {"aws": f"aws-{i}", "azure": f"az-{i}", "gcp": f"gcp-{i}"},
            "runtime": {"implementation_revision": "1" * 40,
                "initialized_revisions": ["1" * 40],
                "sources": [{"path": str(tmp_path / "src" / "cloud_network_benchmark" / "campaign.py"),
                    "sha256": "e" * 64}]}}
        ledger_reservations[rid] = {"reservation_id": rid, "reserved_cost_usd": "1.00",
            "cleanup_open": False, "financial": {"binding": binding},
            "request": {"campaign_id": "campaign", "config_id": f"config-{i}"},
            "child_identities": binding["run_ids"], "lifecycle_terminal": True,
            "provider_cleanup": {p: True for p in binding["run_ids"]}}
        log_path = tmp_path / f"entry-{i}.log"
        log_path.write_text(json.dumps({"reservation_id": rid, "campaign_id": "campaign",
            "config_id": f"config-{i}", "run_ids": binding["run_ids"]}))
        journal_entries[f"E-{i:02}"] = {"state": state, "export_status": "verified",
            "backup_status": "verified", "aggregate_reservation_ids": [], "result": {
            "cleanup_open": False, "log": str(log_path), "provider_results": {}}}
    journal_entries.update({f"E-{i:02}": {"state": "scheduled"} for i in range(terminal_count, 56)})
    journal = {"stage_id": "week-1", "entries": journal_entries}
    approval = {"decision": "approved", "transition_id": "trans-1", "scope_id": "scope-1",
        "current_source_sha256": "1" * 64, "future_source_sha256": "2" * 64,
        "original_financial_entries": [{"campaign_id": "campaign", "config_id": f"config-{i}",
            "run_ids": {"aws": f"aws-{i}", "azure": f"az-{i}", "gcp": f"gcp-{i}"},
            "runtime": {"implementation_revision": "1" * 40,
                "initialized_revisions": ["1" * 40],
                "sources": [{"path": str(tmp_path / "src" / "cloud_network_benchmark" / "campaign.py"),
                    "sha256": "e" * 64}]}}
            for i in range(56)],
        "original_caps": {"project": "1010", "cash": "1010"}, "cost_payload_sha256": "d" * 64}
    card = {"entries": approval["original_financial_entries"], "caps": approval["original_caps"],
        "price": {"sha256": "d" * 64}}
    original_authority_ref = _write(tmp_path, "original-authority.json", {"authority_id": "old"})
    original_card_ref = _write(tmp_path, "original-card.json", card)
    replacement_authority_ref = _write(tmp_path, "new-authority.json", {"authority_id": "new"})
    replacement_card_ref = _write(tmp_path, "new-card.json", card)
    approval.update(original_authority_sha256=original_authority_ref["sha256"],
        original_card_sha256=original_card_ref["sha256"],
        replacement_authority_sha256=replacement_authority_ref["sha256"],
        replacement_card_sha256=replacement_card_ref["sha256"])
    history_rows = []
    for i in range(terminal_count):
        rid = f"hold-{i}"
        entry_id = f"E-{i:02}"
        row = journal_entries[entry_id]
        binding = approval["original_financial_entries"][i]
        cli_ref = _write(tmp_path, f"entry-{i}.log", {"reservation_id": rid,
            "campaign_id": "campaign", "config_id": f"config-{i}",
            "run_ids": binding["run_ids"], "status": "failed"})
        row["result"]["log"] = cli_ref["path"]
        recovery_ref = _write(tmp_path, f"recovery-{i}.json", {"schema_version": 1, "attempt_id": "campaign",
            "reservation_id": rid, "controller_session_id": "session-1",
            "providers": [{"provider": p, "deployment_id": f"dep-{p}", "journal_reference": f"ref-{p}",
                "expiry_registered": True, "creation_may_have_started": True, "cleanup_open": False}
                for p in binding["run_ids"]]})
        cleanup_ref = _write(tmp_path, f"cleanup-{i}.json", {"attempt_id": "campaign",
            "original_session_id": "session-1", "status": "complete",
            "providers": {p: {"cleanup_open": False, "absence_proved": True,
                "billable_resources_present": False, "reconciled": True} for p in binding["run_ids"]}})
        export_root = tmp_path / "results" / "closed" / entry_id / "export"
        backup_root = tmp_path / "backup" / "week-1" / "closed" / entry_id / "export"
        for root in (export_root, backup_root):
            root.mkdir(parents=True)
            (root / "export-provenance.json").write_text(json.dumps({"evidence_status": "not_validated",
                "transport_status": "integrity_only", "transport_inventory": [], "selection_sha256": None}))
        hold = ledger_reservations[rid]
        history_rows.append({"entry_id": entry_id,
            "journal_row_sha256": hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "result_sha256": hashlib.sha256(json.dumps(row["result"], sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "financial_binding_sha256": hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "lifecycle_report_ref": cli_ref, "cleanup_report_ref": cleanup_ref,
            "recovery_ref": recovery_ref})
    history_ref = _write(tmp_path, "history.json", {"rows": history_rows})
    return (_write(tmp_path, "old-stage.json", old), _write(tmp_path, "old-journal.json", journal),
        _write(tmp_path, "new-stage.json", new), original_authority_ref, original_card_ref,
        replacement_authority_ref, replacement_card_ref, _write(tmp_path, "approval.json", approval),
        _write(tmp_path, "ledger.json", {"reservations": ledger_reservations}), history_ref)


def _build(tmp_path, refs):
    old, journal, new, original_authority, original_card, authority, card, approval, ledger, history = refs
    return build_transition_plan(original_stage_ref=old, original_journal_ref=journal,
        original_authority_ref=original_authority, original_card_ref=original_card,
        replacement_stage_ref=new, replacement_authority_ref=authority,
        replacement_card_ref=card, approval_ref=approval, ledger_evidence_ref=ledger,
        settled_history_ref=history,
        current_source_sha256="1" * 64, future_source_sha256="2" * 64,
        current_source_commit="1" * 40, future_source_commit="2" * 40,
        output_path=tmp_path / "plan.json")


def _build_prechange_first_transition(tmp_path, refs):
    """Generate immutable legacy bytes with the pre-lineage baseline module."""
    repository_root = Path(__file__).resolve().parents[2]
    source = subprocess.run(["git", "show",
        "bf28ba262bc794b4844ee032f89a3754b28d5a14:src/cloud_network_benchmark/week_source_transition.py"],
        cwd=repository_root, check=True, capture_output=True).stdout
    legacy = types.ModuleType("cloud_network_benchmark._legacy_week_source_transition")
    legacy.__package__ = "cloud_network_benchmark"
    exec(compile(source, "legacy_week_source_transition.py", "exec"), legacy.__dict__)
    old, journal, new, original_authority, original_card, authority, card, approval, ledger, history = refs
    return legacy.build_transition_plan(original_stage_ref=old, original_journal_ref=journal,
        original_authority_ref=original_authority, original_card_ref=original_card,
        replacement_stage_ref=new, replacement_authority_ref=authority,
        replacement_card_ref=card, approval_ref=approval, ledger_evidence_ref=ledger,
        settled_history_ref=history, current_source_sha256="1" * 64,
        future_source_sha256="2" * 64, current_source_commit="1" * 40,
        future_source_commit="2" * 40, output_path=tmp_path / "legacy-plan.json")


def test_same_case_transition_preserves_two_settled_rows_and_54_future(tmp_path):
    refs = _case(tmp_path)
    plan = _build_prechange_first_transition(tmp_path, refs)
    # This is the original pre-lineage payload shape used by first transitions.
    # Keep and replay the exact emitted bytes so added second-transition fields
    # cannot invalidate an already pinned first-transition plan.
    legacy_bytes = (tmp_path / "legacy-plan.json").read_bytes()
    assert set(plan["original"]) == {"stage", "journal", "stage_sha256", "journal_sha256",
        "implementation_source_sha256", "implementation_commit"}
    assert all("approved_financial_binding_sha256" not in row for row in plan["settled_history"])
    legacy_digest = hashlib.sha256(legacy_bytes).hexdigest()
    checked = validate_transition_plan(tmp_path / "legacy-plan.json", executing_source_sha256="2" * 64,
        expected_original_source_sha256="1" * 64)
    assert hashlib.sha256((tmp_path / "legacy-plan.json").read_bytes()).hexdigest() == legacy_digest
    assert checked["settled_history"] == plan["settled_history"]
    assert [row["entry_id"] for row in checked["settled_history"]] == ["E-00", "E-01"]
    assert len(checked["future_entry_ids"]) == 54
    assert checked["accounting"]["settled_holds_counted_once"] is True
    provenance = execution_source_binding({"implementation_revision": "2" * 40,
        "initialized_revisions": ["1" * 40]}, transition_plan=checked)
    assert provenance["initialized_revisions"] == ["1" * 40]
    assert provenance["execution_revision"] == "2" * 40
    compatibility_doc = json.loads(legacy_bytes)
    compatibility_doc["original"]["initialized_commit"] = "1" * 40
    compatibility_doc["original"]["prior_transition"] = None
    compatibility_payload = {key: value for key, value in compatibility_doc.items()
        if key != "plan_sha256"}
    compatibility_doc["plan_sha256"] = hashlib.sha256(json.dumps(compatibility_payload,
        sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    compatibility_path = tmp_path / "d223-first-transition-plan.json"
    compatibility_path.write_text(json.dumps(compatibility_doc, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False) + "\n")
    assert validate_transition_plan(compatibility_path, executing_source_sha256="2" * 64,
        expected_original_source_sha256="1" * 64) == compatibility_doc


def test_repeated_same_case_transition_preserves_four_paid_rows_and_initialization_lineage(tmp_path):
    refs = _case(tmp_path, terminal_count=4)
    old, journal, new, old_authority, old_card, authority, card, approval, ledger, history = refs
    # Freeze a genuine first-transition shape with only the first two entries
    # terminal; the next two are still future at that point.
    prior_journal_doc = json.loads(Path(journal["path"]).read_bytes())
    for entry_id in ("E-02", "E-03"):
        prior_journal_doc["entries"][entry_id] = {"state": "scheduled"}
    prior_journal = _write(tmp_path, "prior-journal.json", prior_journal_doc)
    prior_history_doc = json.loads(Path(history["path"]).read_bytes())
    prior_history = _write(tmp_path, "prior-history.json", {"rows": prior_history_doc["rows"][:2]})
    prior_refs = (old, prior_journal, new, old_authority, old_card, authority, card,
        approval, ledger, prior_history)
    previous_plan = _build(tmp_path, prior_refs)
    # Model the stage produced by the previous transition: its source commit is
    # the last execution commit, while initialization remains the earlier commit.
    prior = {"path": str(tmp_path / "plan.json"),
        "sha256": hashlib.sha256((tmp_path / "plan.json").read_bytes()).hexdigest()}
    old_doc = json.loads(Path(new["path"]).read_bytes())
    old_doc["week_source_transition_plan_ref"] = prior
    old_doc["implementation_source_sha256"] = "2" * 64
    old = _write(tmp_path, "second-old-stage.json", old_doc)
    new_doc = json.loads(Path(new["path"]).read_bytes())
    new_doc["implementation_source_sha256"] = "3" * 64
    new = _write(tmp_path, "second-new-stage.json", new_doc)

    ledger_doc = json.loads(Path(ledger["path"]).read_bytes())
    history_doc = json.loads(Path(history["path"]).read_bytes())
    for index in (2, 3):
        entry = json.loads(Path(old_card["path"]).read_bytes())["entries"][index]
        actual = json.loads(json.dumps(entry))
        actual["runtime"].update(implementation_revision="2" * 40,
            execution_source_transition={"path": prior["path"], "sha256": prior["sha256"],
                "plan_sha256": previous_plan["plan_sha256"],
                "execution_source_sha256": "2" * 64,
                "execution_revision": "2" * 40,
                "initialized_revision": "1" * 40},
            sources=[{"path": str(tmp_path / "src" / "cloud_network_benchmark" / "campaign.py"),
                "sha256": "f" * 64}])
        rid = f"hold-{index}"
        ledger_doc["reservations"][rid]["financial"]["binding"] = actual
        history_doc["rows"][index]["financial_binding_sha256"] = hashlib.sha256(
            json.dumps(actual, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        history_doc["rows"][index]["approved_financial_binding_sha256"] = hashlib.sha256(
            json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    ledger = _write(tmp_path, "second-ledger.json", ledger_doc)
    history = _write(tmp_path, "second-history.json", history_doc)
    approval_doc = json.loads(Path(approval["path"]).read_bytes())
    approval_doc.update(current_source_sha256="2" * 64, future_source_sha256="3" * 64,
        transition_id="trans-2", original_authority_sha256=old_authority["sha256"],
        original_card_sha256=old_card["sha256"], replacement_authority_sha256=authority["sha256"],
        replacement_card_sha256=card["sha256"])
    approval2 = _write(tmp_path, "second-approval.json", approval_doc)
    plan_path = tmp_path / "second-plan.json"
    plan = build_transition_plan(original_stage_ref=old, original_journal_ref=journal,
        original_authority_ref=old_authority, original_card_ref=old_card,
        replacement_stage_ref=new, replacement_authority_ref=authority,
        replacement_card_ref=card, approval_ref=approval2, ledger_evidence_ref=ledger,
        settled_history_ref=history, current_source_sha256="2" * 64,
        future_source_sha256="3" * 64, current_source_commit="2" * 40,
        future_source_commit="3" * 40, output_path=plan_path)
    checked = validate_transition_plan(plan_path, executing_source_sha256="3" * 64)
    assert checked["accounting"]["settled_count"] == 4
    assert checked["accounting"]["future_count"] == 52
    assert checked["original"]["implementation_commit"] == "2" * 40
    assert checked["original"]["initialized_commit"] == "1" * 40
    assert checked["settled_history"][0]["financial_binding_sha256"] == checked["settled_history"][0].get("approved_financial_binding_sha256", checked["settled_history"][0]["financial_binding_sha256"])
    assert checked["settled_history"][1]["financial_binding_sha256"] == checked["settled_history"][1].get("approved_financial_binding_sha256", checked["settled_history"][1]["financial_binding_sha256"])
    assert all(row["financial_binding_sha256"] != row["approved_financial_binding_sha256"]
        for row in checked["settled_history"][2:])
    provenance = execution_source_binding({"implementation_revision": "3" * 40,
        "initialized_revisions": ["1" * 40]}, transition_plan=plan)
    assert provenance["initialized_implementation_revision"] == "1" * 40


def test_materialized_stage_journal_keeps_terminal_rows_and_original_files(tmp_path):
    from cloud_network_benchmark.week_source_transition import materialize_transition_stage
    refs = _case(tmp_path)
    plan = _build(tmp_path, refs)
    original_journal = json.loads(open(refs[1]["path"]).read())
    original_stage = json.loads(open(refs[0]["path"]).read())
    materialized = materialize_transition_stage(tmp_path / "plan.json",
        output_directory=tmp_path / "current", executing_source_sha256="2" * 64)
    current_stage = json.loads(open(materialized["prepared_stage_path"]).read())
    current_journal = json.loads(open(materialized["journal_path"]).read())
    from cloud_network_benchmark.campaign import CampaignDriver
    replayed = CampaignDriver()._load_or_create_journal(current_stage,
        tmp_path / "current" / "campaign-journal.json")
    assert replayed["stage_sha256"] == current_journal["stage_sha256"]
    for entry_id in ("E-00", "E-01"):
        assert current_journal["entries"][entry_id] == original_journal["entries"][entry_id]
    assert current_stage["entries"] == original_stage["entries"]
    assert current_journal["source_transition"]["original_journal_sha256"] == plan["original"]["journal_sha256"]
    assert json.loads(open(refs[1]["path"]).read()) == original_journal


def test_self_hashed_plan_cannot_rewrite_settled_financial_or_hold_evidence(tmp_path):
    refs = _case(tmp_path)
    _build(tmp_path, refs)
    plan_path = tmp_path / "plan.json"
    plan = json.loads(plan_path.read_text())
    plan["settled_history"][0]["reservation_holds"][0]["reserved_cost_usd"] = "0.00"
    core = {key: value for key, value in plan.items() if key != "plan_sha256"}
    plan["plan_sha256"] = hashlib.sha256(json.dumps(core, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    plan_path.write_text(json.dumps(plan, sort_keys=True, separators=(",", ":")))
    with pytest.raises(ValueError, match="semantic contents"):
        validate_transition_plan(plan_path, executing_source_sha256="2" * 64,
            expected_original_source_sha256="1" * 64)


def test_execution_source_alias_preserves_real_generated_week_financial_binding(tmp_path):
    from cloud_network_benchmark.financial_controls import digest, financial_binding
    from cloud_network_benchmark.week_source_transition import (same_financial_scope_except_execution_source,
        week_scope_entry_binding_sha256)
    from tests.unit.test_week_financial_freshness import _receipt_fixture

    card_ref, _receipt_ref, _receipt_path, _receipt, _now, _end, _book, plans = _receipt_fixture(tmp_path)
    request, plan = plans[0]
    approved = json.loads(open(plans[0][1].prerequisites["paid_authorization"]["source_path"]).read())["entries"][0]
    current = financial_binding(plan, request)
    current["runtime"]["sources"] = [
        {"path": str(tmp_path / "src/cloud_network_benchmark/campaign.py"), "sha256": "a" * 64},
        {"path": str(tmp_path / "configs/experiment.yaml"), "sha256": "b" * 64},
        {"path": "/foreign/src/cloud_network_benchmark/provider.py", "sha256": "d" * 64}]
    approved["runtime"]["sources"] = [
        {"path": str(tmp_path / "src/cloud_network_benchmark/campaign.py"), "sha256": "c" * 64},
        {"path": str(tmp_path / "configs/experiment.yaml"), "sha256": "b" * 64},
        {"path": "/foreign/src/cloud_network_benchmark/provider.py", "sha256": "d" * 64}]
    current["runtime"]["implementation_revision"] = "future-commit"
    current["runtime"]["execution_source_transition"] = {"plan_sha256": "c" * 64}
    assert same_financial_scope_except_execution_source(current, approved, repository_root=tmp_path)
    assert digest(current) != digest(approved)
    assert week_scope_entry_binding_sha256(current, approved,
        source_transition_validated=True) == digest(approved)
    assert week_scope_entry_binding_sha256(current, approved,
        source_transition_validated=False) == digest(current)
    changed = json.loads(json.dumps(current)); changed["cost_sha256"] = "0" * 64
    assert not same_financial_scope_except_execution_source(changed, approved, repository_root=tmp_path)
    changed = json.loads(json.dumps(current)); changed["runtime"]["runtime_source"]["sha256"] = "0" * 64
    assert not same_financial_scope_except_execution_source(changed, approved, repository_root=tmp_path)
    changed = json.loads(json.dumps(current)); changed["runtime"]["initialized_revisions"] = ["other-original"]
    assert not same_financial_scope_except_execution_source(changed, approved, repository_root=tmp_path)
    changed = json.loads(json.dumps(current)); changed["runtime"]["sources"][1]["sha256"] = "0" * 64
    assert not same_financial_scope_except_execution_source(changed, approved, repository_root=tmp_path)
    changed = json.loads(json.dumps(current)); changed["runtime"]["sources"][2]["sha256"] = "0" * 64
    assert not same_financial_scope_except_execution_source(changed, approved, repository_root=tmp_path)


def test_transition_history_alias_is_limited_to_exact_future_entry_and_source_map(tmp_path):
    from cloud_network_benchmark.week_source_transition import transition_history_binding_matches
    old_revision, new_revision = "o" * 40, "n" * 40
    run_ids = {"aws": "aws-future", "azure": "azure-future", "gcp": "gcp-future"}
    old_code = str(tmp_path / "src/cloud_network_benchmark/campaign.py")
    config_source = str(tmp_path / "configs/study.yaml")
    foreign_code = "/another/repository/src/cloud_network_benchmark/campaign.py"
    approved = {"campaign_id": "campaign-future", "config_id": "config-future",
        "run_ids": run_ids, "runtime": {"implementation_revision": old_revision,
            "initialized_revisions": [old_revision], "runtime_source": {"path": "/fixed/runtime.json",
                "sha256": "a" * 64}, "effective_runtime_sha256": "b" * 64,
            "sources": [{"path": old_code, "sha256": "c" * 64},
                {"path": config_source, "sha256": "d" * 64},
                {"path": foreign_code, "sha256": "e" * 64}]}}
    ref = {"path": "/private/transition.json", "sha256": "f" * 64}
    plan = {"plan_sha256": "1" * 64, "future_entry_ids": ["E-02"],
        "original": {"implementation_commit": old_revision},
        "replacement": {"implementation_commit": new_revision,
            "implementation_source_sha256": "2" * 64}}
    current = json.loads(json.dumps(approved))
    current["runtime"]["implementation_revision"] = new_revision
    current["runtime"]["sources"][0]["sha256"] = "3" * 64
    current["runtime"]["execution_source_transition"] = {**ref,
        "plan_sha256": plan["plan_sha256"], "execution_source_sha256": "2" * 64,
        "execution_revision": new_revision, "initialized_revision": old_revision}
    context = {"repository_root": str(tmp_path), "transition_ref": ref, "plan": plan,
        "replacement_stage": {"entries": [{"entry_id": "E-02", "run_ids": run_ids}]}}
    assert transition_history_binding_matches(current, [approved], context=context)
    no_future = json.loads(json.dumps(context)); no_future["plan"]["future_entry_ids"] = ["E-03"]
    assert not transition_history_binding_matches(current, [approved], context=no_future)
    foreign = json.loads(json.dumps(current)); foreign["runtime"]["sources"][2]["sha256"] = "0" * 64
    assert not transition_history_binding_matches(foreign, [approved], context=context)
    wrong_init = json.loads(json.dumps(current)); wrong_init["runtime"]["initialized_revisions"] = ["x" * 40]
    assert not transition_history_binding_matches(wrong_init, [approved], context=context)


@pytest.mark.parametrize("mutation, message", [
    ("schedule", "entry/config/schedule/cost/cap scope"),
    ("cleanup", "terminal journal bytes"),
    ("active", "active or unknown"),
    ("source", "exact future execution source"),
    ("repository_root", "exact original repository root"),
    ("card", "exact approved financial entries"),
    ("hold", "existing current ledger hold"),
])
def test_transition_rejects_scope_or_settlement_drift(tmp_path, mutation, message):
    refs = list(_case(tmp_path))
    old, journal, new, original_authority, original_card, authority, card, approval, ledger, history = refs
    if mutation == "schedule":
        doc = json.loads(open(new["path"]).read()); doc["entries"][20]["schedule_sha256"] = "e" * 64
        refs[2] = _write(tmp_path, "new-stage-bad.json", doc)
    elif mutation == "cleanup":
        doc = json.loads(open(journal["path"]).read()); doc["entries"]["E-00"]["result"]["cleanup_open"] = True
        refs[1] = _write(tmp_path, "old-journal-bad.json", doc)
    elif mutation == "active":
        doc = json.loads(open(journal["path"]).read()); doc["entries"]["E-02"]["state"] = "running"
        refs[1] = _write(tmp_path, "old-journal-active.json", doc)
    elif mutation == "source":
        doc = json.loads(open(new["path"]).read()); doc["implementation_source_sha256"] = "3" * 64
        refs[2] = _write(tmp_path, "new-stage-source.json", doc)
    elif mutation == "repository_root":
        doc = json.loads(open(new["path"]).read()); doc["repository_root"] = str(tmp_path / "foreign")
        refs[2] = _write(tmp_path, "new-stage-root.json", doc)
    elif mutation == "card":
        doc = json.loads(open(card["path"]).read()); doc["entries"].pop()
        refs[6] = _write(tmp_path, "new-card-bad.json", doc)
    elif mutation == "hold":
        doc = json.loads(open(ledger["path"]).read()); doc["reservations"].clear()
        refs[8] = _write(tmp_path, "ledger-bad.json", doc)
    with pytest.raises(ValueError, match=message):
        _build(tmp_path, refs)


def test_provider_local_week_archive_requires_full_authority_exact_child_and_source(tmp_path):
    from types import SimpleNamespace
    from cloud_network_benchmark.lifecycle_remote import _week_full_authority_admits_archive
    from cloud_network_benchmark.week_plan_authority import AUTHORITY_TYPE, current_implementation_source_sha256

    repository_root = __import__("pathlib").Path(__file__).parents[2]
    source_sha = current_implementation_source_sha256(repository_root)
    document = {"authority_type": AUTHORITY_TYPE, "approval_status": "approved",
        "stage_id": "week-stage", "campaign_scope_sha256": "a" * 64,
        "campaign_entries": [{"providers": {"aws": {}, "azure": {}, "gcp": {}},
            "run_ids": {"aws": "run-aws", "azure": "run-azure", "gcp": "run-gcp"},
            "implementation_source_sha256": source_sha}]}
    ref = _write(tmp_path, "week-authority.json", document)
    ref.update(stage_id="week-stage", campaign_scope_sha256="a" * 64)
    child = SimpleNamespace(run_id="run-azure")
    assert _week_full_authority_admits_archive(reference=ref, provider="azure",
        child=child, repository_root=repository_root)
    assert not _week_full_authority_admits_archive(reference=ref, provider="aws",
        child=SimpleNamespace(run_id="unrelated-run"), repository_root=repository_root)
    bad = {**document, "campaign_entries": [{**document["campaign_entries"][0],
        "implementation_source_sha256": "f" * 64}]}
    bad_ref = _write(tmp_path, "week-authority-stale.json", bad)
    bad_ref.update(stage_id="week-stage", campaign_scope_sha256="a" * 64)
    assert not _week_full_authority_admits_archive(reference=bad_ref, provider="azure",
        child=child, repository_root=repository_root)


def test_full_week_authority_builds_remote_hooks_without_peer_archive_barrier(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace
    from cloud_network_benchmark.lifecycle_remote import build_provider_remote_stages
    from cloud_network_benchmark.post_measurement_barrier import PostMeasurementBarrier
    from cloud_network_benchmark.week_plan_authority import AUTHORITY_TYPE, current_implementation_source_sha256

    repository_root = __import__("pathlib").Path(__file__).parents[2]
    revision = subprocess.run(["git", "-C", str(repository_root), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True).stdout.strip()
    providers = ("aws", "azure", "gcp")
    children = {}
    refs = []
    entries = []
    for provider in providers:
        run_id = f"run-{provider}"
        children[provider] = SimpleNamespace(provider=provider, run_id=run_id,
            deployment_id=f"deployment-{provider}", config_id="cfg", experiment_id="exp",
            config_provenance=SimpleNamespace(implementation_git_commit=SimpleNamespace(value=revision)),
            resolved_observation=SimpleNamespace(provider=provider, mode="short_study",
                config_id="cfg", experiment_id="exp", schedule_entry=None))
        result_root = tmp_path / provider
        result_root.mkdir()
        refs.append(SimpleNamespace(provider=provider, result_path=str(result_root)))
        entries.append({"providers": {name: {} for name in providers}, "run_ids": {provider: run_id},
            "implementation_source_sha256": current_implementation_source_sha256(repository_root)})
    campaign = SimpleNamespace(selected_providers=providers, mode="short_study")
    parent = SimpleNamespace(child_runs=refs)
    authority_doc = {"authority_type": AUTHORITY_TYPE, "approval_status": "approved",
        "stage_id": "week-stage", "campaign_scope_sha256": "a" * 64,
        "campaign_entries": entries}
    authority_ref = _write(tmp_path, "approved-week-authority.json", authority_doc)
    authority_ref.update(stage_id="week-stage", campaign_scope_sha256="a" * 64)
    def forbidden_barrier(*_args, **_kwargs):
        raise AssertionError("approved WEEK archival must not construct a peer archive barrier")
    monkeypatch.setattr(PostMeasurementBarrier, "__init__", forbidden_barrier)
    stages = build_provider_remote_stages(provider="azure", campaign=campaign, parent=parent,
        children=children, runtime={"week_plan_authority": authority_ref}, ledger=object(),
        reservation=object(), runner=object(), clock=object(), repository_root=repository_root,
        recovery_path=tmp_path / "recovery.json",
        archive_sink={"archive_root": str(tmp_path / "archive")})
    assert callable(stages.close) and callable(stages.retrieve)


def test_future_transition_checkout_keeps_original_initialization_revision():
    from cloud_network_benchmark.lifecycle_remote import _expected_checkout_revision
    plan = {"replacement": {"implementation_commit": "2" * 40}}
    assert _expected_checkout_revision("1" * 40, plan) == "2" * 40
    assert _expected_checkout_revision("1" * 40, None) == "1" * 40
