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
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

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


def test_cal_zero_effects_extension_kind_remains_disabled_without_human_source(tmp_path):
    """The explicit unset-pin test boundary cannot enter or mutate the ledger."""
    import cloud_network_benchmark.admission as admission
    proposal_path = tmp_path / "proposal-only-source.json"
    proposal_path.write_text(json.dumps({"schema_version": 1,
        "kind": "cal-unused-zero-effects-extension-v1",
        "extension_authority_source": None,
        # This is the genuine nonzero summary count; the proposal test does not
        # fabricate or claim a complete per-command inventory.
        "lifecycle_result": {"external_calls": 83},
        "retained_action_records_complete": False}, sort_keys=True))
    ledger_path = tmp_path / "untouched-ledger.json"
    before = b"uninitialized disposable sentinel; no successful financial snapshot"
    ledger_path.write_bytes(before)
    book = BudgetLedger(ledger_path, scope_id="proposal-only",
        utc_now=lambda: datetime.now(timezone.utc), monotonic_now=time.monotonic,
        controller_session_id="proposal-only-test")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(admission, "_CAL_ZERO_EFFECTS_DISPOSITION_PIN", None)
    proof = CALUnusedAllocationReplacement(str(proposal_path),
        hashlib.sha256(proposal_path.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="disposition is not explicitly pinned"):
        book.cancel_proven_unlaunched(proof)
    assert ledger_path.read_bytes() == before
    assert not Path(str(ledger_path) + ".lock").exists()

    # Even a synthetic, test-only exact pin cannot make an incomplete proof
    # pass. The test changes this module constant only inside this process.
    incomplete = {"schema_version": 1,
        "kind": "cal-unused-zero-effects-extension-v1",
        "prior": {}, "closure": {}, "replacement": {}}
    consumer_path = tmp_path / "synthetic-consumer-admission.py"
    consumer_path.write_text("# synthetic consumer source identity\n")
    consumer_ref = {"path": str(consumer_path),
        "sha256": hashlib.sha256(consumer_path.read_bytes()).hexdigest()}
    incomplete["consumer_admission_source"] = consumer_ref
    disposition_path = tmp_path / "synthetic-root-disposition.json"
    disposition_path.write_text(json.dumps({
        "kind": "cal-zero-effects-authority-disposition-v1",
        "status": "reviewed_zero_effects_continuation",
        "paid_cal_retry_authorized": False,
        "new_funding_authorized": False,
        "reserve_release_authorized": False,
        "extra_measurement_authorized": False,
        "cap_reset_authorized": False,
        "authority_sources": {"authority_source": None,
            "delegated_user_source": None, "paid_card": None},
        "reviewed_closed_proof_sha256": admission._cal_replacement_digest({
            key: incomplete[key] for key in ("prior", "closure")})},
        sort_keys=True))
    disposition_ref = {"path": str(disposition_path),
        "sha256": hashlib.sha256(disposition_path.read_bytes()).hexdigest()}
    try:
        monkeypatch.setattr(admission, "_CAL_ZERO_EFFECTS_DISPOSITION_PIN",
            (disposition_ref["path"], disposition_ref["sha256"]))
        incomplete["authority_disposition_source"] = disposition_ref
        _, incomplete_proof = _variant_proof(tmp_path, incomplete, "pinned-incomplete")
        with pytest.raises(ValueError, match="scope or terminal proof is malformed"):
            book.cancel_proven_unlaunched(incomplete_proof)
        wrong = dict(incomplete)
        wrong["authority_disposition_source"] = {**disposition_ref,
            "sha256": "0" * 64}
        _, wrong_proof = _variant_proof(tmp_path, wrong, "wrong-disposition-pin")
        with pytest.raises(ValueError, match="disposition is not explicitly pinned"):
            book.cancel_proven_unlaunched(wrong_proof)
        assert ledger_path.read_bytes() == before
        assert not Path(str(ledger_path) + ".lock").exists()
    finally:
        monkeypatch.undo()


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
    original_subprocess_run = subprocess.run
    original_subprocess_popen = subprocess.Popen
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
    test_clock = {"offset": timedelta(0)}
    book = BudgetLedger(disposable_path, scope_id=closure["scope_id"],
        utc_now=lambda: datetime.now(timezone.utc) + test_clock["offset"],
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
    preserved_original = {key: value for key, value in original.items()
        if key not in {"financial_terminal_state", "financial_cancellation",
            "released_usd", "released_by_bucket"}}
    assert restored["financial_cancellation"]["reservation_snapshot"] == preserved_original
    assert {key: value for key, value in restored.items()
        if key not in {"financial_terminal_state", "financial_cancellation",
            "released_usd", "released_by_bucket"}} == preserved_original

    # Consume exactly the source-bound candidate through ordinary public
    # admission, then register each provider's creation claim through F11.
    stage = candidate_stage
    entry = next(row for row in stage["entries"] if row["entry_id"] == "CAL-S1")
    from cloud_network_benchmark.config import resolve_campaign
    from cloud_network_benchmark.lifecycle_runtime import (
        build_admission_request, load_initialized_campaign, load_runtime_config)
    original_runtime_path = Path(entry["runtime_config_path"])
    original_runtime = load_runtime_config(original_runtime_path,
        allow_missing_approval_evidence=True)
    # Draft preparation deliberately creates no approval files. Materialize
    # only temporary readiness/evidence files, then load them through the
    # production runtime parser. Keep the original runtime source identity for
    # the actual candidate binding and never write into its pending paths.
    settings_path = Path(os.environ.get("CNB_CAL_UNUSED_REPLACEMENT_SETTINGS", ""))
    if not settings_path.is_file():
        pytest.fail("set CNB_CAL_UNUSED_REPLACEMENT_SETTINGS to the protected current operator settings")
    operator_settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    if not isinstance(operator_settings, dict):
        pytest.fail("protected operator settings must be a YAML object")
    approvals = operator_settings.get("approvals")
    if not isinstance(approvals, dict):
        pytest.fail("protected operator settings lack current approval declarations")
    for key in ("paid_acceptance", "calibration_authorized"):
        declaration = approvals.get(key)
        if (not isinstance(declaration, dict) or not isinstance(declaration.get("source"), str)
                or not Path(declaration["source"]).is_file()):
            pytest.fail(f"protected operator settings lack the current {key} source")
    import cloud_network_benchmark.campaign_inputs as campaign_inputs
    readiness_dir = tmp_path / "temporary-readiness-evidence"
    readiness_dir.mkdir(mode=0o700)
    synthetic_sources = {}
    declarations = {}
    for key in ("f10_offline", "quota_review"):
        source = readiness_dir / f"{key}-synthetic-nonauthorizing.txt"
        source.write_text(f"SYNTHETIC NONAUTHORIZING TEST BOUNDARY: {key}\n", encoding="utf-8")
        synthetic_sources[key] = source
        declarations[key] = {"confirmed": True, "source": str(source)}
    for key in ("paid_acceptance", "calibration_authorized"):
        declarations[key] = dict(approvals[key])
    declarations["paid_authorization"] = {"confirmed": True, "source": str(card_path)}
    evidence_refs = campaign_inputs._write_evidence(readiness_dir / "evidence", declarations,
        campaign_inputs.provider_scope(operator_settings["providers"]), operator_settings)
    from cloud_network_benchmark.lifecycle_runtime import _constant, _object, _source_path
    runtime = original_runtime
    parsed_evidence = dict(runtime["approval_evidence"])
    for key, value in evidence_refs.items():
        reference = _source_path(original_runtime_path.parent, value,
            f"temporary approval reference {key}")
        evidence = json.loads(reference.read_text(encoding="utf-8"),
            object_pairs_hook=_object, parse_constant=_constant)
        if not isinstance(evidence, dict):
            raise ValueError(f"temporary approval evidence {key} must be a JSON object")
        declared_path = evidence.get("source_path")
        declared_hash = evidence.get("source_sha256")
        if not isinstance(declared_path, str) or not isinstance(declared_hash, str):
            raise ValueError(f"temporary approval evidence {key} lacks its source identity")
        source = _source_path(reference.parent, declared_path,
            f"temporary approval evidence {key} source")
        if hashlib.sha256(source.read_bytes()).hexdigest() != declared_hash:
            raise ValueError(f"temporary approval evidence {key} source hash mismatch")
        parsed_evidence[key] = {**evidence, "source_path": str(source)}
    # The original runtime, approval_refs and runtime_source remain untouched;
    # only the independently source-bound evidence field gains validated TEMP
    # evidence, as it does after normal campaign activation.
    runtime["approval_evidence"] = parsed_evidence
    acceptance = parsed_evidence["paid_acceptance"]
    quality_policy = acceptance.get("cal_quality_policy")
    historical_ref = (quality_policy.get("historical_validation")
        if isinstance(quality_policy, dict) else None)
    if not isinstance(historical_ref, dict):
        pytest.fail("current paid-acceptance evidence lacks its source-bound CAL historical validation")
    historical_path = Path(historical_ref.get("path", ""))
    if (not historical_path.is_absolute() or historical_path.is_symlink()
            or not historical_path.is_file()
            or hashlib.sha256(historical_path.read_bytes()).hexdigest() != historical_ref.get("sha256")):
        pytest.fail("CAL historical validation source is missing or has changed")
    historical_source = json.loads(historical_path.read_text(encoding="utf-8"))
    consumer = historical_source.get("historical_consumer")
    if not isinstance(consumer, dict) or not isinstance(consumer.get("repository_root"), str):
        pytest.fail("CAL historical validation source lacks its consumer checkout")
    historical_root = Path(consumer["repository_root"])
    if (not historical_root.is_absolute() or historical_root.is_symlink()
            or not historical_root.is_dir()):
        pytest.fail("CAL historical consumer checkout is unavailable")
    allowed_git_commands = {
        ("git", "-C", str(historical_root), "rev-parse", "HEAD"),
        ("git", "-C", str(historical_root), "rev-parse", "HEAD^{tree}"),
        ("git", "-C", str(historical_root), "status", "--porcelain", "--untracked-files=all"),
        ("git", "-C", str(historical_root), "show", "HEAD:src/cloud_network_benchmark/validation.py"),
        ("git", "-C", str(historical_root), "show", "HEAD:src/cloud_network_benchmark/build_bundle.py"),
    }
    def guarded_readonly_git(command, *args, **kwargs):
        if (not isinstance(command, (list, tuple)) or tuple(command) not in allowed_git_commands
                or args or kwargs.get("check") is not True
                or kwargs.get("stdout") != subprocess.PIPE
                or kwargs.get("stderr") != subprocess.PIPE
                or kwargs.get("shell", False) is not False
                or kwargs.get("cwd") is not None or kwargs.get("env") is not None):
            raise AssertionError("only source-bound read-only CAL historical Git checks are allowed")
        if set(kwargs) - {"check", "stdout", "stderr", "text", "shell", "cwd", "env"}:
            raise AssertionError("unexpected options on read-only historical Git check")
        monkeypatch.setattr(subprocess, "Popen", original_subprocess_popen)
        try:
            return original_subprocess_run(command, *args, **kwargs)
        finally:
            monkeypatch.setattr(subprocess, "Popen", deny_external)
    monkeypatch.setattr(subprocess, "run", guarded_readonly_git)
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
    emitted_card_evidence = plan.prerequisites["paid_authorization"]
    assert emitted_card_evidence["source_path"] == str(card_path)
    assert emitted_card_evidence["source_sha256"] == card_sha
    assert emitted_card_evidence["evidence_id"]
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
    assert reconciled["source_history"][-1]["path"] == candidate["cost_input"]["path"]
    assert reconciled["source_history"][-1]["sha256"] == costs.payload_sha256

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
            return book.utc_now()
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
        provider = Provider(expiry_request.provider).value
        expiry_evidence.append(ExpiryEvidence(schema_version=2,
            run_id=expiry_request.run_id, deployment_id=expiry_request.deployment_id,
            provider=expiry_request.provider, action=expiry_request.action,
            state="registered",
            registration_id=Evidence[str](value=f"SYNTHETIC-{provider}-expiry"),
            registered_at=Evidence[datetime](value=book.utc_now()),
            expires_at=expiry_request.expires_at, target_selector=expiry_request.target_selector,
            provider_metadata=StructuredEvidence(value={"fixture": "synthetic registration boundary"})))
    for provider in ("aws", "azure", "gcp"):
        claim = book.claim_creation(decision.evidence.reservation_id.value,
            provider=Provider(provider), expiry_requests=expiry_requests,
            expiry_evidence=expiry_evidence)
        assert claim.eligible, (provider, claim.reasons)

    # Replay after successor admission and after advancing the injected public
    # ledger clock by 92 seconds. The exact bytes and receipt remain stable.
    test_clock["offset"] += timedelta(seconds=92)
    committed = book.path.read_bytes()
    replay = book.cancel_proven_unlaunched(proof)
    assert replay == cancellation
    assert book.path.read_bytes() == committed
    after = book.inspect()
    assert after["reservations"][decision.evidence.reservation_id.value]["creation_claims"] == [
        "aws", "azure", "gcp"]
    assert len(after["reservations"]) == len(before_rows) + 1
    assert closed["source_history"] == before["source_history"]
    assert after["source_history"][:-1] == reconciled["source_history"]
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


def test_cal_zero_effects_extension_public_transaction(repository_root, tmp_path,
        monkeypatch, request):
    """Apply v2 against the genuine closed 1139 proof, never a handwritten ledger view."""
    if not Path("/proc/self/stat").is_file():
        pytest.skip("the production CAL replacement gate requires Linux /proc")

    import socket
    import subprocess
    from cloud_network_benchmark.config import resolve_campaign
    from cloud_network_benchmark.lifecycle_runtime import (
        build_admission_request, load_initialized_campaign,
        load_runtime_config)
    original_run, original_popen = subprocess.run, subprocess.Popen
    def deny_external(*_args, **_kwargs):
        raise AssertionError("provider/network commands are forbidden in this TEMP test")
    monkeypatch.setattr(subprocess, "Popen", deny_external)
    monkeypatch.setattr(subprocess, "run", deny_external)
    monkeypatch.setattr(subprocess, "call", deny_external)
    monkeypatch.setattr(socket, "socket", deny_external)

    def required_env(name):
        value = os.environ.get(name)
        if not value or not Path(value).is_file():
            pytest.fail(f"set {name} to the exact root-produced protected TEMP artifact")
        return Path(value)

    proof_path = required_env("CNB_CAL_ZERO_EFFECTS_EXTENSION_PROOF")
    snapshot_path = required_env("CNB_CAL_ZERO_EFFECTS_EXTENSION_LEDGER_SNAPSHOT")
    card_path = required_env("CNB_CAL_ZERO_EFFECTS_EXTENSION_CARD")
    settings_path = required_env("CNB_CAL_ZERO_EFFECTS_EXTENSION_SETTINGS")
    payload = json.loads(proof_path.read_text(encoding="utf-8"))
    proof = CALUnusedAllocationReplacement(str(proof_path),
        hashlib.sha256(proof_path.read_bytes()).hexdigest())
    closure, replacement, prior = payload["closure"], payload["replacement"], payload["prior"]
    snapshot_bytes = snapshot_path.read_bytes()
    assert hashlib.sha256(snapshot_bytes).hexdigest() == closure["expected_ledger_sha256"]
    operative_path = Path(closure["ledger_path"])
    operative_before = operative_path.read_bytes()
    assert hashlib.sha256(operative_before).hexdigest() == closure["expected_ledger_sha256"]
    snapshot_state = json.loads(snapshot_bytes)
    active_cost = load_cost_inputs(Path(snapshot_state["active_cost_source"]["path"]))
    from cloud_network_benchmark.campaign_draft import load_and_verify_draft
    draft = load_and_verify_draft(Path(replacement["draft"]["path"]))
    stage = next(row for row in draft["stages"] if row["stage_id"] == replacement["stage_id"])
    candidate_repository_root = Path(stage["repository_root"])
    entry = next(row for row in stage["entries"] if row["entry_id"] == "CAL-S1")
    clock_offset = {"value": timedelta(0)}
    book_path = tmp_path / "disposable-genuine-1139-ledger.json"
    book = BudgetLedger(book_path, scope_id=closure["scope_id"],
        utc_now=lambda: datetime.now(timezone.utc) + clock_offset["value"],
        monotonic_now=time.monotonic,
        controller_session_id=stage["controller_session_id"])
    book.initialize(active_cost)
    lock_fd = book._lock()
    fd, copied = tempfile.mkstemp(prefix=".closed-1139-", dir=book_path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(snapshot_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(copied, book_path)
        directory_fd = os.open(book_path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(copied):
            os.unlink(copied)
        admission._release_ledger_lock(lock_fd)
    before = book.inspect()
    target_id = prior["reservation_id"]
    target_before = before["reservations"][target_id]
    exact_funding = dict(target_before["funding_moves"])
    original_rows, original_events = copy.deepcopy(before["reservations"]), copy.deepcopy(before["events"])
    source_bytes = book.path.read_bytes()
    assert hashlib.sha256(source_bytes).hexdigest() == closure["expected_ledger_sha256"]

    disposition_ref = payload["authority_disposition_source"]
    assert admission._CAL_ZERO_EFFECTS_DISPOSITION_PIN == (
        disposition_ref["path"], disposition_ref["sha256"])
    monkeypatch.setattr(admission, "_CAL_ZERO_EFFECTS_DISPOSITION_PIN",
        (disposition_ref["path"], disposition_ref["sha256"]))

    def source_ref(path):
        path = Path(path).resolve()
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def write_json(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
        path.chmod(0o600)
        return source_ref(path)

    def seal_test_variant(name, variant):
        disposition = {"kind": "cal-zero-effects-authority-disposition-v1",
            "status": "reviewed_zero_effects_continuation",
            "paid_cal_retry_authorized": False, "new_funding_authorized": False,
            "reserve_release_authorized": False, "extra_measurement_authorized": False,
            "cap_reset_authorized": False,
            "authority_sources": {key: variant["prior"][key] for key in (
                "authority_source", "delegated_user_source", "paid_card")},
            "reviewed_closed_proof_sha256": admission._cal_replacement_digest({
                "prior": variant["prior"], "closure": variant["closure"]})}
        ref = write_json(f"{name}-synthetic-disposition.json", disposition)
        sealed = {**variant, "authority_disposition_source": ref}
        path, altered_proof = _variant_proof(tmp_path, sealed, name)
        monkeypatch.setattr(admission, "_CAL_ZERO_EFFECTS_DISPOSITION_PIN",
            (ref["path"], ref["sha256"]))
        return path, altered_proof

    unchanged = book.path.read_bytes()
    orphan = copy.deepcopy(payload)
    orphan["closure"]["ancestry_reservation_ids"] = ["unrelated-CAL-row"]
    _, orphan_proof = seal_test_variant("v2-orphan-ancestor", orphan)
    with pytest.raises(ValueError, match="ancestry does not enumerate"):
        book.cancel_proven_unlaunched(orphan_proof)
    assert book.path.read_bytes() == unchanged

    accepted = copy.deepcopy(payload)
    accepted_boundary = json.loads(Path(closure["creation_boundary_proof"]["path"]).read_text())
    accepted_boundary["accepted_reviews"] = ["unexpected-accepted-review"]
    accepted["closure"]["creation_boundary_proof"] = write_json(
        "v2-accepted-review-boundary.json", accepted_boundary)
    _, accepted_proof = seal_test_variant("v2-accepted-review", accepted)
    with pytest.raises(ValueError, match="creation boundary proof is incomplete"):
        book.cancel_proven_unlaunched(accepted_proof)
    assert book.path.read_bytes() == unchanged

    unclassified = copy.deepcopy(payload)
    changed_boundary = json.loads(Path(closure["creation_boundary_proof"]["path"]).read_text())
    changed_boundary["provider_creator_paths"]["gcp"] = "unclassified"
    unclassified["closure"]["creation_boundary_proof"] = write_json(
        "v2-unclassified-creator-boundary.json", changed_boundary)
    _, creator_proof = seal_test_variant("v2-unclassified-creator", unclassified)
    with pytest.raises(ValueError, match="creation boundary proof is incomplete"):
        book.cancel_proven_unlaunched(creator_proof)
    assert book.path.read_bytes() == unchanged

    changed_manifest = copy.deepcopy(payload)
    manifest_ref = closure["creation_boundary_proof"]["path"]
    boundary_obj = json.loads(Path(manifest_ref).read_text())
    source_manifest_ref = boundary_obj["source_controlflow"]["source_manifest"]
    source_manifest_obj = json.loads(Path(source_manifest_ref["path"]).read_text())
    source_manifest_obj["commit"] = "0" * 40
    boundary_obj["source_controlflow"]["source_manifest"] = write_json(
        "v2-wrong-original-source-manifest.json", source_manifest_obj)
    changed_manifest["closure"]["creation_boundary_proof"] = write_json(
        "v2-wrong-original-source-boundary.json", boundary_obj)
    _, manifest_proof = seal_test_variant("v2-wrong-original-manifest", changed_manifest)
    with pytest.raises(ValueError, match="manifest differs from original runtime and draft provenance"):
        book.cancel_proven_unlaunched(manifest_proof)
    assert book.path.read_bytes() == unchanged

    monkeypatch.setattr(admission, "_CAL_ZERO_EFFECTS_DISPOSITION_PIN",
        (disposition_ref["path"], disposition_ref["sha256"]))
    changed_consumer = copy.deepcopy(payload)
    changed_consumer["consumer_admission_source"]["sha256"] = "0" * 64
    _, consumer_proof = _variant_proof(tmp_path, changed_consumer, "v2-changed-consumer")
    with pytest.raises(ValueError, match="financial_source_changed|Source hash mismatch|digest"):
        book.cancel_proven_unlaunched(consumer_proof)
    assert book.path.read_bytes() == unchanged

    changed_candidate = copy.deepcopy(payload)
    changed_candidate["replacement"]["candidate_binding_sha256"] = "f" * 64
    _, candidate_proof = _variant_proof(tmp_path, changed_candidate, "v2-changed-candidate")
    with pytest.raises(ValueError, match="candidate binding differs from generated typed Sources"):
        book.cancel_proven_unlaunched(candidate_proof)
    assert book.path.read_bytes() == unchanged

    nonclosed = copy.deepcopy(before)
    ancestor_id = closure["ancestry_reservation_ids"][-1]
    nonclosed["cleanup_open"] = [ancestor_id]
    real_read = book._read
    monkeypatch.setattr(book, "_read", lambda **_kwargs: nonclosed)
    with pytest.raises(ValueError, match="fully closed ledger"):
        book.cancel_proven_unlaunched(proof)
    monkeypatch.setattr(book, "_read", real_read)
    assert book.path.read_bytes() == unchanged

    # The root pin and proof are exact; only disposable ledger bytes are changed.
    monkeypatch.setattr(admission, "_CAL_ZERO_EFFECTS_DISPOSITION_PIN",
        (disposition_ref["path"], disposition_ref["sha256"]))
    cancellation = book.cancel_proven_unlaunched(proof)
    closed = book.inspect()
    assert cancellation["restored_funding_by_bucket"] == exact_funding
    assert closed["reservations"][target_id]["provider_billing"] == target_before["provider_billing"]
    for bucket, value in exact_funding.items():
        assert closed["funding_remaining"][bucket] == str(
            admission._decimal(before["funding_remaining"][bucket]) + admission._decimal(value))
    for rid, row in original_rows.items():
        if rid == target_id:
            assert closed["reservations"][rid]["financial_terminal_state"] == "cancelled_unused"
            continue
        assert closed["reservations"][rid] == row
    for event_id, event in original_events.items():
        assert closed["events"][event_id] == event
    for ancestor in closure["ancestry_reservation_ids"]:
        assert closed["events"][f"cancel-unused:{ancestor}"] == original_events[
            f"cancel-unused:{ancestor}"]
        assert closed["events"][f"cancel-unused:{ancestor}"]["payload"][
            "cal_unused_replacement"]["consumed_by"] == target_id

    settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    assert isinstance(settings, dict) and isinstance(settings.get("approvals"), dict)
    original_runtime_path = Path(entry["runtime_config_path"])
    runtime = load_runtime_config(original_runtime_path, allow_missing_approval_evidence=True)
    declarations = {}
    readiness_dir = tmp_path / "synthetic-readiness-only"
    readiness_dir.mkdir(mode=0o700)
    for key in ("f10_offline", "quota_review"):
        path = readiness_dir / f"{key}.txt"
        path.write_text(f"SYNTHETIC NONAUTHORIZING READINESS: {key}\n")
        declarations[key] = {"confirmed": True, "source": str(path)}
    for key in ("paid_acceptance", "calibration_authorized"):
        declarations[key] = dict(settings["approvals"][key])
    declarations["paid_authorization"] = {"confirmed": True, "source": str(card_path)}
    import cloud_network_benchmark.campaign_inputs as campaign_inputs
    evidence_refs = campaign_inputs._write_evidence(readiness_dir / "evidence", declarations,
        campaign_inputs.provider_scope(settings["providers"]), settings)
    from cloud_network_benchmark.lifecycle_runtime import _constant, _object, _source_path
    evidence = dict(runtime["approval_evidence"])
    for key, value in evidence_refs.items():
        evidence_path = _source_path(original_runtime_path.parent, value,
            f"TEMP approval reference {key}")
        evidence_json = json.loads(evidence_path.read_text(),
            object_pairs_hook=_object, parse_constant=_constant)
        source_path = _source_path(evidence_path.parent, evidence_json["source_path"],
            f"TEMP approval source {key}")
        assert hashlib.sha256(source_path.read_bytes()).hexdigest() == evidence_json["source_sha256"]
        evidence[key] = {**evidence_json, "source_path": str(source_path)}
    runtime["approval_evidence"] = evidence

    # The paid-acceptance historical validator performs only these exact local
    # read-only Git checks. All provider/network/process creation stays denied.
    historical = evidence["paid_acceptance"].get("cal_quality_policy", {}).get(
        "historical_validation")
    assert isinstance(historical, dict)
    historical_path = Path(historical["path"])
    historical_obj = json.loads(historical_path.read_text())
    historical_root = Path(historical_obj["historical_consumer"]["repository_root"])
    allowed_git = {
        ("git", "-C", str(historical_root), "rev-parse", "HEAD"),
        ("git", "-C", str(historical_root), "rev-parse", "HEAD^{tree}"),
        ("git", "-C", str(historical_root), "status", "--porcelain", "--untracked-files=all"),
        ("git", "-C", str(historical_root), "show", "HEAD:src/cloud_network_benchmark/validation.py"),
        ("git", "-C", str(historical_root), "show", "HEAD:src/cloud_network_benchmark/build_bundle.py")}
    def readonly_git(command, *args, **kwargs):
        if (not isinstance(command, (list, tuple)) or tuple(command) not in allowed_git
                or args or kwargs.get("check") is not True
                or kwargs.get("stdout") != subprocess.PIPE or kwargs.get("stderr") != subprocess.PIPE
                or kwargs.get("shell", False) is not False or kwargs.get("cwd") is not None
                or kwargs.get("env") is not None
                or set(kwargs) - {"check", "stdout", "stderr", "text", "shell", "cwd", "env"}):
            raise AssertionError("only pinned read-only historical Git checks are allowed")
        monkeypatch.setattr(subprocess, "Popen", original_popen)
        try:
            return original_run(command, *args, **kwargs)
        finally:
            monkeypatch.setattr(subprocess, "Popen", deny_external)
    monkeypatch.setattr(subprocess, "run", readonly_git)

    parent, children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
        repository_root=candidate_repository_root, config_path=Path(entry["config_path"]),
        schedule_path=Path(entry["schedule_path"]) if entry.get("schedule_path") else None)
    schedule_entry = None
    if entry.get("schedule_path"):
        from cloud_network_benchmark.scheduling import load_schedule
        base, _ = resolve_campaign(Path(entry["config_path"]), candidate_repository_root)
        schedule_entry = load_schedule(Path(entry["schedule_path"]),
            config_paths={base.config_id: Path(entry["config_path"])},
            repository_root=candidate_repository_root)[0]
    campaign, _ = resolve_campaign(Path(entry["config_path"]), candidate_repository_root,
        schedule_entry=schedule_entry)
    costs = load_cost_inputs(Path(entry["cost_inputs_path"]))
    reserve_request, plan = build_admission_request(campaign=campaign,
        parent=parent, children=children, costs=costs, runtime=runtime,
        controller_session_id=stage["controller_session_id"])
    from cloud_network_benchmark.financial_controls import financial_binding
    assert admission._cal_replacement_digest(financial_binding(plan, reserve_request)) \
        == replacement["candidate_binding_sha256"]
    funding_after_cancel = dict(book.inspect()["funding_remaining"])
    review = {"evidence_id": "SYNTHETIC-ROOT-BOUND-ZERO-ADDITION-REVIEW",
        "source_path": str(proof_path), "source_sha256": proof.source_sha256,
        "reviewed_payload_sha256": costs.payload_sha256,
        "scope_id": closure["scope_id"], "status": "reviewed"}
    switched = book.reconcile_cost_source(costs, review)
    assert switched["funding_remaining"] == funding_after_cancel
    assert switched["reservations"] == closed["reservations"]
    assert switched["events"] == closed["events"]
    assert switched["source_history"][:-1] == closed["source_history"]
    decision = book.reserve(reserve_request, plan=plan)
    assert decision.newly_reserved and decision.evidence is not None
    successor_id = decision.evidence.reservation_id.value
    admitted = book.inspect()
    assert admitted["reservations"][successor_id]["funding_moves"] == exact_funding
    assert book.check_stage_fit(successor_id, stage="registration", remaining=plan.allowance).eligible
    assert admitted["events"][f"cancel-unused:{target_id}"]["payload"][
        "cal_unused_replacement"]["consumed_by"] == successor_id
    for ancestor in closure["ancestry_reservation_ids"]:
        assert admitted["events"][f"cancel-unused:{ancestor}"]["payload"][
            "cal_unused_replacement"]["consumed_by"] == target_id

    from cloud_network_benchmark.contracts.admission import ExpiryEvidence
    from cloud_network_benchmark.contracts.common import Evidence, Provider, StructuredEvidence
    from cloud_network_benchmark.lifecycle_runtime import build_provider_workflows
    class NativeClock:
        @staticmethod
        def utc_now():
            return book.utc_now()
        @staticmethod
        def monotonic():
            return time.monotonic()
    workflows = build_provider_workflows(campaign=campaign, parent=parent, children=children,
        costs=costs, runtime=runtime, reservation=decision.evidence, ledger=book,
        runner=object(), clock=NativeClock(), stages=None,
        private_root=Path(entry["private_root"]), cleanup_only=True)
    expiry_requests = [workflows[name]["expiry_request"] for name in ("aws", "azure", "gcp")]
    expiry_evidence = [ExpiryEvidence(schema_version=2, run_id=row.run_id,
        deployment_id=row.deployment_id, provider=row.provider, action=row.action,
        state="registered", registration_id=Evidence[str](value=f"synthetic-{row.provider}-expiry"),
        registered_at=Evidence[datetime](value=book.utc_now()), expires_at=row.expires_at,
        target_selector=row.target_selector,
        provider_metadata=StructuredEvidence(value={"test_boundary": "typed registration"}))
        for row in expiry_requests]
    for provider in ("aws", "azure", "gcp"):
        assert book.claim_creation(successor_id, provider=Provider(provider),
            expiry_requests=expiry_requests, expiry_evidence=expiry_evidence).eligible

    clock_offset["value"] += timedelta(seconds=92)
    committed = book.path.read_bytes()
    assert book.cancel_proven_unlaunched(proof) == cancellation
    assert book.path.read_bytes() == committed
    after = book.inspect()
    assert after["funding_remaining"] == before["funding_remaining"]
    assert after["reservations"][successor_id]["creation_claims"] == ["aws", "azure", "gcp"]
    assert len(after["reservations"]) == len(before["reservations"]) + 1
    assert after["source_history"][:-1] == switched["source_history"]
    assert after["source_history"][-1]["path"] == costs.source_path
    for rid, row in original_rows.items():
        if rid != target_id:
            assert after["reservations"][rid] == row
    for event_id, event in original_events.items():
        assert after["events"][event_id] == event
    restored_target = after["reservations"][target_id]
    assert restored_target["financial_cancellation"]["reservation_snapshot"] == target_before
    assert restored_target["provider_billing"] == target_before["provider_billing"]
    assert all(value is None for row in restored_target["provider_billing"].values()
        for value in (row["actual_usd"], row["estimate_usd"], row["event_id"]))
    assert all(row["final"] is False for row in restored_target["provider_billing"].values())
    assert operative_path.read_bytes() == operative_before
    assert snapshot_path.read_bytes() == snapshot_bytes

