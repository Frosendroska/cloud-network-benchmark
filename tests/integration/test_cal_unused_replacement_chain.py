"""Joined CAL unused-allocation replacement qualification.

The integration evidence is always synthetic and local. The complete public
chain runs only on Linux because the production quiescence gate scans /proc.
"""
from __future__ import annotations

import hashlib
import json
import os
import copy
import time
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from cloud_network_benchmark.admission import (
    BudgetLedger,
    CALUnusedAllocationReplacement,
    load_cost_inputs,
)
from cloud_network_benchmark import admission
from tests.integration import test_cal_current_history_funding as current_history
from tests.integration import test_campaign_admission as campaign_fixtures


def _capture_setup_stage(monkeypatch, request):
    captured = {"stages": [], "settings": []}
    original = campaign_fixtures.prepare_stage
    settings_builder = campaign_fixtures.operator_settings
    shared_source = {}
    settings_call_count = 0

    def settings_with_auxiliary_scope(*args, **kwargs):
        nonlocal settings_call_count
        settings_call_count += 1
        settings = settings_builder(*args, **kwargs)
        if not shared_source:
            shared_source["path"] = settings["credential_refresh"]["source"]
        else:
            stable = shared_source["path"]
            settings["ledger"]["path"] = str(
                Path(settings["state_root"]) / "candidate-ledger.json")
            settings["credential_refresh"]["source"] = stable
            for row in settings["approvals"].values():
                if isinstance(row, dict) and "source" in row:
                    row["source"] = stable
            settings["pricing"]["source"] = stable
        settings["stage_inputs"]["calibration"]["azure_auxiliary_cleanup"] = True
        settings["providers"]["azure"]["subscription_id"] = (
            "188a5848-76fb-4d57-8f2a-32c09284d486")
        captured["settings"].append(settings)
        return settings

    def capture(*args, **kwargs):
        stage = original(*args, **kwargs)
        captured["stages"].append(stage)
        return stage

    monkeypatch.setattr(campaign_fixtures, "prepare_stage", capture)
    monkeypatch.setattr(campaign_fixtures, "operator_settings", settings_with_auxiliary_scope)
    return captured


def _variant_proof(tmp_path, payload, name):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(payload, sort_keys=True))
    return path, CALUnusedAllocationReplacement(str(path),
        hashlib.sha256(path.read_bytes()).hexdigest())


def test_generated_cal_replacement_artifacts_match_public_source_shapes(
        repository_root, tmp_path, monkeypatch, request):
    """Keep regression coverage tied to actual prepare_stage output schemas."""
    captured = _capture_setup_stage(monkeypatch, request)
    book, inputs, _review, _bundle, plan_request, now, _before, _card, _approval = (
        current_history._setup(tmp_path, repository_root, monkeypatch, request))
    stage = captured["stages"][0]
    entry = stage["entries"][0]
    scope = stage["azure_auxiliary_cleanup_scope"]

    # The real generated scope includes a separate card_path, while the source
    # object consumed by the validator is precisely the path/hash pair.
    assert set(scope) == {"path", "sha256", "card_path"}
    source, scope_json = admission._cal_json_ref(
        {"path": scope["path"], "sha256": scope["sha256"]},
        "generated Azure cohort scope")
    assert source.sha256 == scope["sha256"]
    assert {row["entry_id"] for row in scope_json["members"]} == {"CAL-S1"}

    parent = json.loads(Path(entry["parent_manifest_path"]).read_text())
    assert "campaign_id" not in entry
    assert parent["campaign_id"] == plan_request[1].campaign_id

    # Reuse the exact production settings and Source refs while directing the
    # new draft into a separate state/results root. This mirrors a successor
    # preparation without overwriting the original card, ledger or evidence.
    candidate_state = tmp_path / "candidate-private"
    candidate_results = tmp_path / "candidate-results"
    candidate_state.mkdir(mode=0o700)
    candidate_results.mkdir(mode=0o700)
    settings = captured["settings"][0]
    candidate_stage = campaign_fixtures.prepare_stage({"stage": "calibration"}, settings,
        repository_root, candidate_state, candidate_results, campaign_fixtures.Clock(now), draft=True)
    campaign_fixtures.register_generated_cleanup(candidate_stage, request)
    candidate_inputs = load_cost_inputs(Path(candidate_stage["cost_input_path"]))
    old_cost = load_cost_inputs(Path(inputs.source_path))
    candidate_cost = load_cost_inputs(Path(candidate_inputs.source_path))
    assert Path(candidate_inputs.source_path) != Path(inputs.source_path)
    assert candidate_stage["stage_id"] != stage["stage_id"]
    old_payload = json.loads(json.dumps(old_cost.payload))
    candidate_payload = json.loads(json.dumps(candidate_cost.payload))
    assert old_payload["calibration_financial_proposal"]["stage_id"] == stage["stage_id"]
    assert candidate_payload["calibration_financial_proposal"]["stage_id"] == candidate_stage["stage_id"]
    candidate_payload["calibration_financial_proposal"]["stage_id"] = stage["stage_id"]
    assert candidate_payload == old_payload
    assert candidate_cost.cost_input_id == old_cost.cost_input_id


def test_cal_pinned_host_proc_exception_rejects_identity_drift(tmp_path, monkeypatch):
    """Exercise the narrow synthetic /proc identity boundary and cap ordering."""
    proc = tmp_path / "synthetic-proc"
    proc.mkdir()
    chains = admission._O29_PROTECTED_PROC_CHAINS
    uid = admission._O29_PROTECTED_PROC_UID
    ticks = admission._O29_PROTECTED_PROC_CLK_TCK
    boot = admission._O29_PROTECTED_PROC_BOOT_ID
    cap_start = max(row[3] for chain in chains.values() for row in chain) / ticks + 1
    monkeypatch.setattr(admission.os, "getuid", lambda: uid)
    monkeypatch.setattr(admission.os, "sysconf", lambda _key: ticks)
    observed_rows = {row[0]: {"pid": row[0], "uid": row[1], "ppid": row[2],
        "start_ticks": row[3], "cmdline_sha256": row[4], "argv0": "", "argc": 1}
        for chain in chains.values() for row in chain}
    monkeypatch.setattr(admission, "_proc_identity",
        lambda _proc, pid: dict(observed_rows[pid]))
    assert admission._cal_pinned_host_proc_exception(proc, 3126005, boot, cap_start)
    assert admission._cal_pinned_host_proc_exception(proc, 3126005, "wrong-boot", cap_start) is None
    monkeypatch.setattr(admission.os, "getuid", lambda: uid + 1)
    assert admission._cal_pinned_host_proc_exception(proc, 3126005, boot, cap_start) is None
    monkeypatch.setattr(admission.os, "getuid", lambda: uid)

    changed_parent = dict(observed_rows[3126005])
    changed_parent["ppid"] += 1
    monkeypatch.setattr(admission, "_proc_identity",
        lambda _proc, pid: dict(changed_parent if pid == 3126005 else observed_rows[pid]))
    assert admission._cal_pinned_host_proc_exception(proc, 3126005, boot, cap_start) is None
    monkeypatch.setattr(admission, "_proc_identity",
        lambda _proc, pid: dict(observed_rows[pid]))

    late_chains = copy.deepcopy(chains)
    chain = list(late_chains[3126005])
    chain[0] = (*chain[0][:3], int(cap_start * ticks), chain[0][4])
    late_chains[3126005] = tuple(chain)
    monkeypatch.setattr(admission, "_O29_PROTECTED_PROC_CHAINS", late_chains)
    assert admission._cal_pinned_host_proc_exception(proc, 3126005, boot, cap_start) is None


def test_cal_proc_scan_accepts_only_freshly_confirmed_pid_disappearance(tmp_path, monkeypatch):
    """The CAL scan records only a PID whose proc directory vanished on recheck."""
    pid = 424242

    def proc_root(name):
        root = tmp_path / name
        boot_path = root / "sys" / "kernel" / "random" / "boot_id"
        boot_path.parent.mkdir(parents=True)
        boot_path.write_text(admission._O29_PROTECTED_PROC_BOOT_ID)
        (root / str(pid)).mkdir()
        return root, root / str(pid)

    def scan(root, *, cal=True):
        kwargs = ({"cal_cap_start_monotonic": 2_000_000.0,
            "cal_cap_started_at": "2026-11-30T00:00:00+00:00"} if cal else {})
        return admission._live_proc_quiescence("synthetic-cal-stage", "synthetic-cal-attempt",
            "synthetic-cal-reservation", proc_root=root, **kwargs)

    root, entry = proc_root("vanished")
    def vanish_before_recheck(_proc, _pid):
        entry.rmdir()
        raise FileNotFoundError("synthetic /proc status disappeared")
    monkeypatch.setattr(admission, "_proc_status_uid", vanish_before_recheck)
    result = scan(root)
    assert result["complete"] is True
    assert result["processes"] == []
    assert result["disappeared_processes"] == [{"pid": pid,
        "kind": "proc_entry_disappeared_during_scan",
        "failed_observation": "FileNotFoundError", "proc_entry_recheck": "absent"}]

    root, entry = proc_root("still-present")
    monkeypatch.setattr(admission, "_proc_status_uid",
        lambda _proc, _pid: (_ for _ in ()).throw(FileNotFoundError("status missing")))
    with pytest.raises(ValueError, match="live /proc scan is incomplete"):
        scan(root)
    assert entry.is_dir()

    root, entry = proc_root("reappeared")
    def reappear_before_recheck(_proc, _pid):
        entry.rmdir()
        entry.mkdir()
        raise FileNotFoundError("status raced with proc entry reuse")
    monkeypatch.setattr(admission, "_proc_status_uid", reappear_before_recheck)
    with pytest.raises(ValueError, match="live /proc scan is incomplete"):
        scan(root)
    assert entry.is_dir()

    root, entry = proc_root("unknown-existing")
    monkeypatch.setattr(admission, "_proc_status_uid",
        lambda _proc, _pid: (_ for _ in ()).throw(PermissionError("UID is unreadable")))
    with pytest.raises(ValueError, match="live /proc scan is incomplete"):
        scan(root)
    assert entry.is_dir()

    # The default O29/V2 scan remains fail-closed for the same disappearance.
    root, entry = proc_root("default-disappearance")
    def default_vanish(_proc, _pid):
        entry.rmdir()
        raise FileNotFoundError("status disappeared")
    monkeypatch.setattr(admission, "_proc_status_uid", default_vanish)
    with pytest.raises(ValueError, match="live /proc scan is incomplete"):
        scan(root, cal=False)


def test_cal_unused_replacement_full_public_chain(repository_root, tmp_path, monkeypatch, request):
    """Exercise restoration, ordinary history checks, replay and successor admission.

    The host-dependent chain deliberately skips at entry on Darwin. Its Linux
    fixture is supplied by the source-bound TEMP proof builder used for the
    current 1133 qualification; no handwritten successful ledger snapshot is
    accepted by this test.
    """
    if not Path("/proc/self/stat").is_file():
        pytest.skip("the production CAL replacement gate requires Linux /proc")

    import socket
    import subprocess
    def deny_external(*_args, **_kwargs):
        raise AssertionError("provider command or network access is forbidden in this TEMP test")
    monkeypatch.setattr(subprocess, "Popen", deny_external)
    monkeypatch.setattr(subprocess, "run", deny_external)
    monkeypatch.setattr(subprocess, "call", deny_external)
    monkeypatch.setattr(socket, "socket", deny_external)

    # A real proof is created by run_lifecycle plus source-bound precreation
    # cleanup. Refuse a fake or incomplete handoff instead of testing a stub.
    proof_path = Path(os.environ.get("CNB_CAL_UNUSED_REPLACEMENT_PROOF", ""))
    card_path = Path(os.environ.get("CNB_CAL_UNUSED_REPLACEMENT_CARD", ""))
    snapshot_path = Path(os.environ.get("CNB_CAL_UNUSED_REPLACEMENT_LEDGER_SNAPSHOT", ""))
    if not proof_path.is_file():
        pytest.fail(
            "set CNB_CAL_UNUSED_REPLACEMENT_PROOF to the source file produced by the "
            "current TEMP proof builder")
    if not card_path.is_file():
        pytest.fail("set CNB_CAL_UNUSED_REPLACEMENT_CARD to the newly generated typed CAL card")
    if not snapshot_path.is_file():
        pytest.fail("set CNB_CAL_UNUSED_REPLACEMENT_LEDGER_SNAPSHOT to the immutable closed snapshot")

    payload = json.loads(proof_path.read_text())
    proof = CALUnusedAllocationReplacement(str(proof_path),
        hashlib.sha256(proof_path.read_bytes()).hexdigest())
    closure = payload["closure"]
    snapshot_bytes = snapshot_path.read_bytes()
    assert hashlib.sha256(snapshot_bytes).hexdigest() == closure["expected_ledger_sha256"]
    operative_path = Path(closure["ledger_path"])
    operative_before = operative_path.read_bytes()
    assert hashlib.sha256(operative_before).hexdigest() == closure["expected_ledger_sha256"]
    disposable_path = tmp_path / "disposable-closed-ledger.json"
    snapshot_state = json.loads(snapshot_bytes)
    active_cost = load_cost_inputs(Path(snapshot_state["active_cost_source"]["path"]))
    candidate = payload["replacement"]
    from cloud_network_benchmark.campaign_draft import load_and_verify_draft
    candidate_draft = load_and_verify_draft(Path(candidate["draft"]["path"]))
    candidate_stage = next(row for row in candidate_draft["stages"]
        if row["stage_id"] == candidate["stage_id"])
    test_clock = {"now": datetime.now(timezone.utc)}
    book = BudgetLedger(disposable_path, scope_id=closure["scope_id"],
        utc_now=lambda: test_clock["now"],
        monotonic_now=time.monotonic,
        controller_session_id=candidate_stage["controller_session_id"])
    book.initialize(active_cost)
    lock_fd = book._lock()
    replacement_fd, replacement_name = tempfile.mkstemp(
        prefix=".closed-snapshot-", dir=disposable_path.parent)
    try:
        os.fchmod(replacement_fd, 0o600)
        with os.fdopen(replacement_fd, "wb") as stream:
            stream.write(snapshot_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(replacement_name, disposable_path)
        directory_fd = os.open(disposable_path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(replacement_name):
            os.unlink(replacement_name)
        admission._release_ledger_lock(lock_fd)
    before = book.inspect()
    original = before["reservations"][payload["prior"]["reservation_id"]]
    before_events = dict(before["events"])
    before_rows = dict(before["reservations"])
    exact_funding = dict(original["funding_moves"])
    cap_started_at = original["evidence"]["cap_started_at"]["value"]
    live_scan = admission._live_proc_quiescence(
        payload["replacement"]["stage_id"],
        json.loads(Path(payload["prior"]["recovery"]["path"]).read_text())["attempt_id"],
        payload["prior"]["reservation_id"],
        cal_cap_start_monotonic=float(original["cap_start_monotonic"]),
        cal_cap_started_at=cap_started_at)
    assert live_scan["complete"] and live_scan["proc_root"] == "/proc"
    assert all(row["cwd"] is not None or admission._valid_cal_pinned_host_proc_row(
        row, live_scan, float(original["cap_start_monotonic"]), cap_started_at)
        for row in live_scan["processes"])

    unchanged = book.path.read_bytes()
    # Source phrases without their pinned original hash cannot authorize the
    # public cancellation call.
    delegated_raw = Path(payload["prior"]["delegated_user_source"]["path"]).read_bytes()
    lookalike = tmp_path / "delegated-lookalike.txt"
    lookalike.write_bytes(delegated_raw + b" ")
    wrong_authority = json.loads(json.dumps(payload))
    wrong_authority["prior"]["delegated_user_source"] = {
        "path": str(lookalike), "sha256": hashlib.sha256(lookalike.read_bytes()).hexdigest()}
    _, wrong_authority_proof = _variant_proof(tmp_path, wrong_authority, "wrong-authority")
    with pytest.raises(ValueError, match="does not bind both human authorization records"):
        book.cancel_proven_unlaunched(wrong_authority_proof)

    stale = json.loads(json.dumps(payload))
    stale["closure"]["expected_ledger_sha256"] = "0" * 64
    _, stale_proof = _variant_proof(tmp_path, stale, "stale-baseline")
    with pytest.raises(ValueError, match="ledger is stale"):
        book.cancel_proven_unlaunched(stale_proof)

    changed_funding = json.loads(json.dumps(payload))
    changed_funding["replacement"]["funding_by_bucket"]["unapproved"] = "0.01"
    _, changed_funding_proof = _variant_proof(tmp_path, changed_funding, "changed-funding")
    with pytest.raises(ValueError, match="funding differs from the exact unused allocation"):
        book.cancel_proven_unlaunched(changed_funding_proof)

    # Seed only failing ledger views through bounded fault injection. They are
    # never written and must be rejected before the public route mutates bytes.
    real_read = book._read
    open_state = json.loads(json.dumps(before))
    open_state["cleanup_open"] = [payload["prior"]["reservation_id"]]
    monkeypatch.setattr(book, "_read", lambda **_kwargs: open_state)
    with pytest.raises(ValueError, match="fully closed ledger"):
        book.cancel_proven_unlaunched(proof)
    monkeypatch.setattr(book, "_read", real_read)
    positive_bill_state = json.loads(json.dumps(before))
    positive_bill_state["reservations"][payload["prior"]["reservation_id"]][
        "provider_billing"]["aws"]["actual_usd"] = "0.01"
    monkeypatch.setattr(book, "_read", lambda **_kwargs: positive_bill_state)
    with pytest.raises(ValueError, match="cannot infer or fabricate provider billing"):
        book.cancel_proven_unlaunched(proof)
    monkeypatch.setattr(book, "_read", real_read)
    assert book.path.read_bytes() == unchanged

    cancellation = book.cancel_proven_unlaunched(proof)
    closed = book.inspect()
    restored = closed["reservations"][payload["prior"]["reservation_id"]]
    assert cancellation["status"] == "cancelled_unused"
    assert cancellation["restored_funding_by_bucket"] == exact_funding
    assert admission._decimal(original["funding_moves"].get("primary", "0")) \
        <= admission._decimal(original["reserved_cost_usd"])
    assert sum((admission._decimal(value) for value in exact_funding.values()),
        admission.Decimal("0")) <= admission._decimal(original["reserved_cost_usd"])
    assert restored["provider_billing"] == original["provider_billing"]
    assert all(value is None for row in restored["provider_billing"].values()
        for value in (row["actual_usd"], row["estimate_usd"], row["event_id"]))
    assert all(row["final"] is False for row in restored["provider_billing"].values())
    for bucket, amount in exact_funding.items():
        assert closed["funding_remaining"][bucket] == str(
            admission._decimal(before["funding_remaining"][bucket]) + admission._decimal(amount))
    assert {key: value for key, value in closed["reservations"].items()
        if key != payload["prior"]["reservation_id"]} == {
            key: value for key, value in before_rows.items()
            if key != payload["prior"]["reservation_id"]}
    assert {key: value for key, value in closed["events"].items()
        if key not in before_events} == {
            f"cancel-unused:{payload['prior']['reservation_id']}": closed["events"][
                f"cancel-unused:{payload['prior']['reservation_id']}"]}
    assert all(closed["events"][key] == value for key, value in before_events.items())
    assert restored["failures"] == original["failures"]

    # Consume exactly the source-bound candidate through ordinary public
    # admission, then register each provider's creation claim through F11.
    stage = candidate_stage
    entry = next(row for row in stage["entries"] if row["entry_id"] == "CAL-S1")
    from cloud_network_benchmark.config import resolve_campaign
    from cloud_network_benchmark.lifecycle_runtime import (
        build_admission_request, load_initialized_campaign, load_runtime_config)
    runtime = load_runtime_config(Path(entry["runtime_config_path"]),
        allow_missing_approval_evidence=True)
    parent, children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
        repository_root=repository_root, config_path=Path(entry["config_path"]),
        schedule_path=Path(entry["schedule_path"]) if entry.get("schedule_path") else None)
    schedule_entry = None
    if entry.get("schedule_path"):
        from cloud_network_benchmark.scheduling import load_schedule
        base, _ = resolve_campaign(Path(entry["config_path"]), repository_root)
        schedule_entry = load_schedule(Path(entry["schedule_path"]),
            config_paths={base.config_id: Path(entry["config_path"])},
            repository_root=repository_root)[0]
    campaign, _ = resolve_campaign(Path(entry["config_path"]), repository_root,
        schedule_entry=schedule_entry)
    costs = load_cost_inputs(Path(entry["cost_inputs_path"]))
    reserve_request, plan = build_admission_request(campaign=campaign, parent=parent,
        children=children, costs=costs, runtime=runtime,
        controller_session_id=stage["controller_session_id"])
    card_sha = hashlib.sha256(card_path.read_bytes()).hexdigest()
    plan = plan.__class__(**{**plan.__dict__, "prerequisites": {
        **plan.prerequisites, "paid_authorization": {
            "source_path": str(card_path), "source_sha256": card_sha}}})
    from cloud_network_benchmark.financial_controls import financial_binding
    candidate_binding = financial_binding(plan, reserve_request)
    assert admission._cal_replacement_digest(candidate_binding) == candidate["candidate_binding_sha256"]

    # The generated successor has a distinct stage-bound cost path/hash. Use
    # the existing public source-reconciliation API to switch active inputs;
    # require exact zero incremental funding and preserve every bucket.
    funding_before_reconcile = dict(book.inspect()["funding_remaining"])
    review = {"evidence_id": "CAL-UNUSED-REPLACEMENT-PROOF-SOURCE",
        "source_path": proof.source_path,
        "source_sha256": proof.source_sha256,
        "reviewed_payload_sha256": costs.payload_sha256,
        "scope_id": closure["scope_id"], "status": "reviewed"}
    reconciled = book.reconcile_cost_source(costs, review)
    assert reconciled["active_cost_source"]["path"] == costs.source_path
    assert reconciled["active_cost_source"]["sha256"] == costs.payload_sha256
    assert reconciled["funding_remaining"] == funding_before_reconcile
    assert reconciled["reservations"] == closed["reservations"]
    assert reconciled["events"] == closed["events"]
    assert reconciled["source_history"][:-1] == closed["source_history"]
    assert len(reconciled["source_history"]) == len(closed["source_history"]) + 1

    decision = book.reserve(reserve_request, plan=plan)
    assert decision.newly_reserved and decision.evidence is not None
    admitted_record = book.inspect()["reservations"][decision.evidence.reservation_id.value]
    assert admitted_record["funding_moves"] == exact_funding
    assert admitted_record["financial"]["authority"]["sha256"] == card_sha
    assert book.check_stage_fit(decision.evidence.reservation_id.value,
        stage="registration", remaining=plan.allowance).eligible
    from cloud_network_benchmark.contracts.admission import ExpiryEvidence
    from cloud_network_benchmark.contracts.common import Evidence, Provider, StructuredEvidence
    class NativeClock:
        @staticmethod
        def utc_now():
            return datetime.now(timezone.utc)
        @staticmethod
        def monotonic():
            return time.monotonic()
    from cloud_network_benchmark.lifecycle_runtime import build_provider_workflows
    workflows = build_provider_workflows(campaign=campaign, parent=parent, children=children,
        costs=costs, runtime=runtime, reservation=decision.evidence, ledger=book,
        runner=object(), clock=NativeClock(), stages=None,
        private_root=Path(entry["private_root"]), cleanup_only=True)
    expiry_requests = [workflows[name]["expiry_request"] for name in ("aws", "azure", "gcp")]
    expiry_evidence = []
    for expiry_request in expiry_requests:
        provider = expiry_request.provider.value
        expiry_evidence.append(ExpiryEvidence(schema_version=2,
            run_id=expiry_request.run_id, deployment_id=expiry_request.deployment_id,
            provider=expiry_request.provider, action=expiry_request.action,
            state="registered",
            registration_id=Evidence[str](value=f"SYNTHETIC-{provider}-expiry"),
            registered_at=Evidence[datetime](value=datetime.now(timezone.utc)),
            expires_at=expiry_request.expires_at, target_selector=expiry_request.target_selector,
            provider_metadata=StructuredEvidence(value={"fixture": "synthetic registration boundary"})))
    for provider in ("aws", "azure", "gcp"):
        claim = book.claim_creation(decision.evidence.reservation_id.value,
            provider=Provider(provider), expiry_requests=expiry_requests,
            expiry_evidence=expiry_evidence)
        assert claim.eligible, (provider, claim.reasons)

    # Replay after successor admission and after advancing the injected public
    # ledger clock by 92 seconds. The exact bytes and receipt remain stable.
    from datetime import timedelta
    test_clock["now"] += timedelta(seconds=92)
    committed = book.path.read_bytes()
    replay = book.cancel_proven_unlaunched(proof)
    assert replay == cancellation
    assert book.path.read_bytes() == committed
    after = book.inspect()
    assert after["reservations"][decision.evidence.reservation_id.value]["creation_claims"] == [
        "aws", "azure", "gcp"]
    assert len(after["reservations"]) == len(before_rows) + 1
    assert closed["source_history"] == before["source_history"]
    assert after["source_history"][:-1] == closed["source_history"]
    assert after["source_history"][-1]["path"] == candidate["cost_input"]["path"]
    assert after["source_history"][-1]["sha256"] == costs.payload_sha256
    for bucket in exact_funding:
        assert after["funding_remaining"][bucket] == before["funding_remaining"][bucket]
    assert after["events"][cancellation["event_id"]]["payload"][
        "cal_unused_replacement"]["source_sha256"] == proof.source_sha256
    second_candidate = json.loads(json.dumps(payload))
    second_candidate["replacement"]["candidate_binding_sha256"] = "f" * 64
    _, second_candidate_proof = _variant_proof(tmp_path, second_candidate, "second-candidate")
    after_successor = book.path.read_bytes()
    with pytest.raises(ValueError, match="conflicts with prior cancellation"):
        book.cancel_proven_unlaunched(second_candidate_proof)
    assert book.path.read_bytes() == after_successor
    assert operative_path.read_bytes() == operative_before
    assert snapshot_path.read_bytes() == snapshot_bytes

